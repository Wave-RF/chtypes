package ocifetch

// layout.go — the cache (docs/guides/fetch-v1.md §1): a standard OCI image
// layout (oci-layout, index.json, blobs/sha256/<hex>) plus
// unpacked/sha256/<manifest-hex>/ beside blobs. Blobs and unpacked
// directories install by temp-then-rename; index.json is written by atomic
// rename, then re-read and re-applied, never in place, so two concurrent
// fetches racing the same cache both survive. The durable source of truth
// for --offline and resolve_installed is each unpacked directory's own
// verified.json record, never index.json (§6).

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"time"
)

const ociLayoutContent = `{"imageLayoutVersion":"1.0.0"}` + "\n"

// ociLayoutIndex is the OCI image layout's index.json: a plain list of
// manifest descriptors, deduplicated by digest.
type ociLayoutIndex struct {
	SchemaVersion int          `json:"schemaVersion"`
	Manifests     []Descriptor `json:"manifests"`
}

// verifiedRecord is the durable proof that one unpacked directory was
// verified once: under which key, against which digests, and the predicate
// that was checked. Its on-disk form is the one canonical record every
// binding reads and writes (spec/fetch-v1/schema/verified.schema.json,
// docs/guides/fetch-v1.md §1): see recordWire, encodeRecord and
// decodeRecord. It is written when the directory is created; a record that
// a reader cannot accept is replaced after a successful re-verify.
type verifiedRecord struct {
	Schema        int
	Platform      string
	Version       string
	Channel       string // "" is written as null
	Build         string
	LibraryPath   string // the library's file name, relative to the unpacked directory
	LibrarySHA256 string
	LibraryBytes  int64
	Digests       Digests // an empty digest is written as null
	Predicate     map[string]any
	SignedBy      string // "" is written as null (allow-unsigned only)
}

// recordWire is verified.json exactly: every member present, null where the
// schema allows it.
type recordWire struct {
	Schema        int            `json:"schema"`
	Platform      string         `json:"platform"`
	Version       string         `json:"version"`
	Channel       *string        `json:"channel"`
	Build         string         `json:"build"`
	Library       string         `json:"library"`
	LibrarySHA256 string         `json:"library_sha256"`
	LibraryBytes  int64          `json:"library_bytes"`
	Digests       digestsWire    `json:"digests"`
	SignedBy      *string        `json:"signed_by"`
	Predicate     map[string]any `json:"predicate"`
}

type digestsWire struct {
	Index          *string `json:"index"`
	Manifest       string  `json:"manifest"`
	Layer          string  `json:"layer"`
	Bundle         *string `json:"bundle"`
	BundleManifest *string `json:"bundle_manifest"`
}

var (
	recordHexPattern      = regexp.MustCompile(`^[0-9a-f]{64}$`)
	recordVersionPattern  = regexp.MustCompile(`^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$`)
	recordRequiredMembers = []string{"schema", "platform", "version", "channel", "build", "library", "library_sha256", "library_bytes", "digests", "signed_by", "predicate"}
	recordRequiredDigests = []string{"index", "manifest", "layer", "bundle", "bundle_manifest"}
)

func nullable[T ~string](v T) *string {
	if v == "" {
		return nil
	}
	s := string(v)
	return &s
}

func unnull(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

// encodeRecord renders rec as the canonical verified.json.
func encodeRecord(rec verifiedRecord) ([]byte, error) {
	pred := rec.Predicate
	if pred == nil {
		pred = map[string]any{}
	}
	return json.Marshal(recordWire{
		Schema:        active().recordSchema,
		Platform:      rec.Platform,
		Version:       rec.Version,
		Channel:       nullable(rec.Channel),
		Build:         rec.Build,
		Library:       rec.LibraryPath,
		LibrarySHA256: rec.LibrarySHA256,
		LibraryBytes:  rec.LibraryBytes,
		Digests: digestsWire{
			Index:          nullable(rec.Digests.Index),
			Manifest:       string(rec.Digests.Manifest),
			Layer:          string(rec.Digests.Layer),
			Bundle:         nullable(rec.Digests.Bundle),
			BundleManifest: nullable(rec.Digests.BundleManifest),
		},
		SignedBy:  nullable(rec.SignedBy),
		Predicate: pred,
	})
}

// decodeRecord accepts exactly the canonical record of the active contract's
// schema (1 for v1; 2 for the dev channel, rule r5, so neither reads the other's). Anything else
// (unparsable, another schema, a missing member, a member of the wrong
// type, a rule broken) is an error, which every caller treats as an ABSENT
// record, never as a failure by itself.
func decodeRecord(b []byte) (*verifiedRecord, error) {
	if err := checkNoDuplicateKeys(b); err != nil {
		return nil, err
	}
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	for _, k := range recordRequiredMembers {
		if _, ok := raw[k]; !ok {
			return nil, fmt.Errorf("verified.json: missing member %q", k)
		}
	}
	var rawDigests map[string]json.RawMessage
	if err := json.Unmarshal(raw["digests"], &rawDigests); err != nil {
		return nil, fmt.Errorf("verified.json: digests: %w", err)
	}
	for _, k := range recordRequiredDigests {
		if _, ok := rawDigests[k]; !ok {
			return nil, fmt.Errorf("verified.json: missing digests member %q", k)
		}
	}
	var w recordWire
	if err := json.Unmarshal(b, &w); err != nil {
		return nil, err
	}
	if want := active().recordSchema; w.Schema != want {
		return nil, fmt.Errorf("verified.json: schema %d is not %d", w.Schema, want)
	}
	if _, ok := platformByKey(w.Platform); !ok {
		return nil, fmt.Errorf("verified.json: platform %q is not one of v1's", w.Platform)
	}
	if !recordVersionPattern.MatchString(w.Version) {
		return nil, fmt.Errorf("verified.json: version %q is not four-part", w.Version)
	}
	if w.Build == "" {
		return nil, fmt.Errorf("verified.json: empty build")
	}
	if w.Library == "" || !filepath.IsLocal(w.Library) || strings.ContainsAny(w.Library, `/\`) {
		return nil, fmt.Errorf("verified.json: library %q is not a plain relative file name", w.Library)
	}
	if !recordHexPattern.MatchString(w.LibrarySHA256) {
		return nil, fmt.Errorf("verified.json: library_sha256 is not 64 lowercase hex")
	}
	if w.LibraryBytes < 0 {
		return nil, fmt.Errorf("verified.json: negative library_bytes")
	}
	if w.Predicate == nil {
		return nil, fmt.Errorf("verified.json: predicate is not an object")
	}
	for name, d := range map[string]*string{"index": w.Digests.Index, "bundle": w.Digests.Bundle, "bundle_manifest": w.Digests.BundleManifest} {
		if d != nil && !Digest(*d).Valid() {
			return nil, fmt.Errorf("verified.json: digests.%s %q is not sha256:<hex>", name, *d)
		}
	}
	if !Digest(w.Digests.Manifest).Valid() || !Digest(w.Digests.Layer).Valid() {
		return nil, fmt.Errorf("verified.json: digests.manifest and digests.layer must be sha256:<hex>")
	}
	return &verifiedRecord{
		Schema:        w.Schema,
		Platform:      w.Platform,
		Version:       w.Version,
		Channel:       unnull(w.Channel),
		Build:         w.Build,
		LibraryPath:   w.Library,
		LibrarySHA256: w.LibrarySHA256,
		LibraryBytes:  w.LibraryBytes,
		Digests: Digests{
			Index:          Digest(unnull(w.Digests.Index)),
			Manifest:       Digest(w.Digests.Manifest),
			Layer:          Digest(w.Digests.Layer),
			Bundle:         Digest(unnull(w.Digests.Bundle)),
			BundleManifest: Digest(unnull(w.Digests.BundleManifest)),
		},
		Predicate: w.Predicate,
		SignedBy:  unnull(w.SignedBy),
	}, nil
}

// Digests carries every content digest a Resolved value names (§1.3).
type Digests struct {
	Index          Digest `json:"index,omitempty"`
	Manifest       Digest `json:"manifest"`
	Layer          Digest `json:"layer"`
	Bundle         Digest `json:"bundle,omitempty"`
	BundleManifest Digest `json:"bundle_manifest,omitempty"`
}

// layout wraps one cache directory (the user cache, or a read-only system
// directory) with the operations this package needs on it.
type layout struct {
	dir      string
	readOnly bool
}

func newLayout(dir string, readOnly bool) *layout {
	return &layout{dir: dir, readOnly: readOnly}
}

func (l *layout) blobPath(d Digest) string {
	return filepath.Join(l.dir, "blobs", "sha256", d.Hex())
}

func (l *layout) unpackedDir(manifestDigest Digest) string {
	return filepath.Join(l.dir, UnpackedDirName(), manifestDigest.Hex())
}

// UnpackedDirName is CacheUnpackedDir's leaf form, split out so layout.go
// never hand-parses the generated constant's "unpacked/sha256" path.
func UnpackedDirName() string { return CacheUnpackedDir }

// ensureSkeleton creates dir (if absent) and writes oci-layout and empty
// blobs/unpacked directories. A read-only layout never calls this.
func (l *layout) ensureSkeleton() error {
	if l.readOnly {
		return fmt.Errorf("chtypes: %s is a read-only cache directory", l.dir)
	}
	if err := os.MkdirAll(filepath.Join(l.dir, "blobs", "sha256"), dirMode); err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Join(l.dir, UnpackedDirName()), dirMode); err != nil {
		return err
	}
	layoutFile := filepath.Join(l.dir, "oci-layout")
	if _, err := os.Stat(layoutFile); os.IsNotExist(err) {
		if werr := writeFileAtomic(l.dir, layoutFile, []byte(ociLayoutContent)); werr != nil {
			return werr
		}
	}
	return nil
}

// blobReadObserver, when not nil, is told of every blob readBlob reads: the
// test seam that counts an offline miss's blob reads (public issue #690).
// Only tests set it.
var blobReadObserver func(layoutDir string, d Digest, n int)

// readBlob returns a blob's content if present in this layout.
func (l *layout) readBlob(d Digest) ([]byte, bool) {
	b, err := os.ReadFile(l.blobPath(d))
	if err != nil {
		return nil, false
	}
	if blobReadObserver != nil {
		blobReadObserver(l.dir, d, len(b))
	}
	return b, true
}

// writeBlob installs content at its content-addressed path by
// temp-then-rename. A blob already present is left untouched (content at a
// given digest never changes).
func (l *layout) writeBlob(d Digest, content []byte) error {
	dest := l.blobPath(d)
	if _, err := os.Stat(dest); err == nil {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(dest), dirMode); err != nil {
		return err
	}
	return writeFileAtomic(filepath.Dir(dest), dest, content)
}

// writeFileAtomic writes content to a temp file under dir, then renames it
// onto dest, so a reader never observes a partially written file.
func writeFileAtomic(dir, dest string, content []byte) error {
	tmp, err := createTempFile(dir, ".tmp-")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	ok := false
	defer func() {
		if !ok {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(content); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpName, dest); err != nil {
		return err
	}
	ok = true
	return nil
}

// addIndexEntry merges desc into index.json by a read-check-rename loop:
// read the current file, merge, write a temp file, optionally let a test
// hook simulate a concurrent writer, then rename only if the file has not
// changed since the read — otherwise re-read the now-current file and retry
// the merge against it. This is the "written by atomic rename, then re-read
// and re-applied" rule (§1): two fetches racing the same cache both survive,
// because a losing attempt re-merges onto the winner's result rather than
// clobbering it.
func (l *layout) addIndexEntry(desc Descriptor, beforeRename func()) error {
	indexPath := filepath.Join(l.dir, "index.json")
	for {
		before, _ := os.ReadFile(indexPath) // absent is treated as an empty index
		idx := parseIndexOrEmpty(before)
		mergeDescriptor(&idx, desc)
		out, err := json.Marshal(idx)
		if err != nil {
			return err
		}
		out = append(out, '\n')
		tmp, err := createTempFile(l.dir, ".tmp-index-")
		if err != nil {
			return err
		}
		if _, err := tmp.Write(out); err != nil {
			_ = tmp.Close()
			_ = os.Remove(tmp.Name())
			return err
		}
		if err := tmp.Close(); err != nil {
			_ = os.Remove(tmp.Name())
			return err
		}
		if beforeRename != nil {
			beforeRename()
		}
		current, _ := os.ReadFile(indexPath)
		if !bytes.Equal(current, before) {
			_ = os.Remove(tmp.Name())
			continue // someone else wrote in the meantime; re-merge onto their result
		}
		if err := os.Rename(tmp.Name(), indexPath); err != nil {
			_ = os.Remove(tmp.Name())
			return err
		}
		return nil
	}
}

func parseIndexOrEmpty(b []byte) ociLayoutIndex {
	var idx ociLayoutIndex
	if len(b) == 0 {
		idx.SchemaVersion = 2
		return idx
	}
	if err := json.Unmarshal(b, &idx); err != nil {
		idx = ociLayoutIndex{SchemaVersion: 2}
	}
	return idx
}

func mergeDescriptor(idx *ociLayoutIndex, desc Descriptor) {
	for _, existing := range idx.Manifests {
		if existing.Digest == desc.Digest {
			return
		}
	}
	idx.Manifests = append(idx.Manifests, desc)
}

// zeroXMinorPattern matches a 0.x registry directory's per-line entry, `26.8`.
var zeroXMinorPattern = regexp.MustCompile(`^[0-9]+\.[0-9]+$`)

// zeroXShape names the `<minor>/manifest.json` a 0.x registry directory holds,
// when dir has that shape: no oci-layout, no unpacked/, and at least one
// `<minor>/manifest.json` (the first by name). A missing oci-layout alone is
// not the shape (a Python-written 1.x cache has none), and a directory that
// has unpacked/ is a 1.x cache whoever wrote it. It is "" for anything else,
// including a directory that is missing or cannot be read.
func zeroXShape(dir string) string {
	for _, name := range []string{"oci-layout", "unpacked"} {
		if _, err := os.Lstat(filepath.Join(dir, name)); !errors.Is(err, fs.ErrNotExist) {
			return ""
		}
	}
	entries, err := os.ReadDir(dir) // sorted by name
	if err != nil {
		return ""
	}
	for _, e := range entries {
		if !e.IsDir() || !zeroXMinorPattern.MatchString(e.Name()) {
			continue
		}
		if fi, err := os.Stat(filepath.Join(dir, e.Name(), "manifest.json")); err == nil && fi.Mode().IsRegular() {
			return e.Name() + "/manifest.json"
		}
	}
	return ""
}

// zeroXHint is the sentence a CHTYPES_ARTIFACT_MISSING answer from a cache with
// the 0.x shape carries (docs/guides/fetch-v1.md, "Upgrading from 0.x"), or ""
// when dir does not have it.
func zeroXHint(dir string) string {
	shape := zeroXShape(dir)
	if shape == "" {
		return ""
	}
	return fmt.Sprintf("%s holds a 0.x registry (%s); chtypes 1.x uses an OCI layout at "+
		"${XDG_CACHE_HOME:-~/.cache}/chtypes/v1 — point CHTYPES_CACHE at an empty or 1.x directory.", dir, shape)
}

// readIndexEntries lists every descriptor currently in index.json, for the
// pre-seed case: an entry with no corresponding unpacked/ directory yet is
// verified and unpacked on first use (§1).
func (l *layout) readIndexEntries() []Descriptor {
	b, err := os.ReadFile(filepath.Join(l.dir, "index.json"))
	if err != nil {
		return nil
	}
	return parseIndexOrEmpty(b).Manifests
}

// listAllBlobDigests lists every blob l's own blobs/sha256/ directory
// holds, as "sha256:<hex>" digests — not only the ones index.json's
// top-level "manifests" array names. A referrer manifest (one with its own
// "subject" field) is a real blob in a plain OCI layout, but a layout
// generated directly from fixture content, rather than by `oras copy -r`
// against a live registry, has no obligation to also list it in index.json
// — discovering it locally means scanning every blob (layout.go's
// findLocalBundle), the same way layer/config blobs are already found by
// digest rather than by a directory listing.
func (l *layout) listAllBlobDigests() []Digest {
	entries, err := os.ReadDir(filepath.Join(l.dir, "blobs", "sha256"))
	if err != nil {
		return nil
	}
	out := make([]Digest, 0, len(entries))
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		out = append(out, Digest("sha256:"+e.Name()))
	}
	return out
}

// writeVerifiedRecord writes verified.json into unpackDir (already populated
// by unpackLibrary) and moves the directory into place as manifestDigest's
// unpacked directory (installDir). If the destination already holds a record
// a reader accepts (another fetch landed on the same manifest digest first)
// and atLeastAsTrusted(that record's signer, rec's signer) holds, unpackDir is
// discarded and the existing directory is left untouched. Any other entry
// there, one WITHOUT an acceptable record (a foreign, torn or older-format
// one, or another manifest's) or one less trusted than what is being installed, is moved aside and
// replaced, its stored revocation carried over. unpackDir is consumed either
// way: it is never left behind, even on an error.
//
// kept reports that an entry already there stayed; onDisk is the entry as it
// stands afterwards, its record read back from disk:
// the caller reports that one, never the one it was about to write.
func (l *layout) writeVerifiedRecord(manifestDigest Digest, unpackDir string, rec verifiedRecord, atLeastAsTrusted func(existing, incoming string) bool) (onDisk *installedEntry, kept bool, err error) {
	dest := l.unpackedDir(manifestDigest)
	keep := func(existing *verifiedRecord) bool {
		return existing.Digests.Manifest == manifestDigest && atLeastAsTrusted(existing.SignedBy, rec.SignedBy)
	}
	if keptRecord(dest, keep) {
		_ = os.RemoveAll(unpackDir)
		onDisk, err = readBack(dest)
		return onDisk, true, err
	}
	out, err := encodeRecord(rec)
	if err == nil {
		err = os.MkdirAll(filepath.Dir(dest), dirMode)
	}
	if err == nil {
		err = writeFileAtomic(unpackDir, filepath.Join(unpackDir, CacheVerifiedRecord), out)
	}
	if err != nil {
		_ = os.RemoveAll(unpackDir)
		return nil, false, err
	}
	if kept, err = installDir(unpackDir, dest, keep); err != nil {
		return nil, false, err
	}
	onDisk, err = readBack(dest)
	return onDisk, kept, err
}

// installRounds bounds how many times a call puts its build in place. Each time
// but the first follows another process taking the entry's place, so a handful
// is plenty.
const installRounds = 8

// installUntilUsable installs the build in unpackDir (writeVerifiedRecord) until
// the entry read back is one whose signer usable accepts, and returns it.
//
// Installers cannot swap two directories at once, so one of them can move away an
// entry that landed just after it looked, and a build this call does not trust
// can take the place before that entry is back (docs/guides/fetch-v1.md §1). The
// caller still holds the layer it verified: unpack unpacks it again, and the build
// goes in again with no second download. An entry removed meanwhile is the same
// case.
func (l *layout) installUntilUsable(manifestDigest Digest, unpackDir string, rec verifiedRecord, atLeastAsTrusted func(existing, incoming string) bool, usable func(signedBy string) bool, unpack func() (*unpackResult, error)) (onDisk *installedEntry, kept bool, err error) {
	for round := 1; ; round++ {
		onDisk, kept, err = l.writeVerifiedRecord(manifestDigest, unpackDir, rec, atLeastAsTrusted)
		var gone *entryGoneError
		switch {
		case err == nil && usable(onDisk.rec.SignedBy):
			return onDisk, kept, nil
		case err != nil && (!errors.As(err, &gone) || round == installRounds):
			return nil, false, err
		case round == installRounds:
			return nil, false, newCacheError(onDisk.dir, ReasonContended, "", nil)
		}
		up, uerr := unpack()
		if uerr != nil {
			return nil, false, uerr
		}
		unpackDir = up.dir
	}
}

// entryGoneError is a read of the entry an install step just left that found
// none: another process removed it.
type entryGoneError struct{ err error }

func (e *entryGoneError) Error() string { return e.err.Error() }
func (e *entryGoneError) Unwrap() error { return e.err }

// readBack reads the entry an install step just left at dir. Another installer
// may be replacing that entry at this very moment (it moves the old directory
// aside, then renames its own into place), so an entry that cannot be read is
// looked at again for a little while before it is an error.
func readBack(dir string) (*installedEntry, error) {
	var lastErr error
	for range readBackAttempts {
		rec, err := readVerifiedRecord(dir)
		if err == nil {
			return &installedEntry{dir: dir, rec: *rec}, nil
		}
		lastErr = err
		time.Sleep(readBackPause)
	}
	return nil, &entryGoneError{lastErr}
}

const (
	readBackAttempts = 200 // two seconds in all
	readBackPause    = 10 * time.Millisecond
)

// keptRecord is the install step's one question, asked wherever it meets an
// entry at the path it installs to: does dir hold an acceptable record that
// keep says may stay?
func keptRecord(dir string, keep func(*verifiedRecord) bool) bool {
	rec, err := readVerifiedRecord(dir)
	return err == nil && keep(rec)
}

// sameRecord reports whether a and b are written the same.
func sameRecord(a, b verifiedRecord) bool {
	x, xerr := encodeRecord(a)
	y, yerr := encodeRecord(b)
	return xerr == nil && yerr == nil && bytes.Equal(x, y)
}

// installDirAttempts bounds installDir's retries: each one follows another
// process changing the destination under it, so a handful is plenty.
const installDirAttempts = 8

// installStepObserver, when not nil, is told of the moments at which another
// process can change dest under installDir: before a rename onto it ("rename"),
// before what stands there is moved aside ("move-aside") and after a rename
// that succeeded ("renamed"), and before what was moved aside is put back
// ("put-back").
// The test seam that puts another installer's entry there at exactly that
// moment; only tests set it.
var installStepObserver func(step, dest string)

func observeInstallStep(step, dest string) {
	if installStepObserver != nil {
		installStepObserver(step, dest)
	}
}

// installDir moves src, a complete directory carrying its verified.json, to
// dest by rename, and never removes an entry keep says may stay, because
// another process may be using it (public issue #482). Several processes may
// install the same build into one cache at once, and each must end up with a
// usable dest:
//
//   - The rename comes first. It fails while dest exists, so the first
//     installer wins and every later one finds dest in place.
//   - A dest that keep accepts is kept, and src is discarded: the same build,
//     no less trusted, is already installed.
//   - Any other dest (a foreign, torn or older-format one, or one less trusted
//     than src) is moved aside, and only into a fresh ".stale-*" directory
//     beside it. If keep accepts what was moved (another installer's rename
//     landed between the read and the move), it is put back.
//   - What was moved aside is dropped only once its stored revocation is in
//     src (carryRevocation), so the rename that puts src in place puts the
//     revocation there with it. If src is then discarded after all, because
//     another installer's entry took dest meanwhile, that entry gets it.
//
// It returns kept true when another process's install is the one
// in place. src is consumed either way.
func installDir(src, dest string, keep func(*verifiedRecord) bool) (kept bool, err error) {
	defer func() { _ = os.RemoveAll(src) }()
	var lastErr, moveErr error
	for range installDirAttempts {
		observeInstallStep("rename", dest)
		if lastErr = os.Rename(src, dest); lastErr == nil {
			observeInstallStep("renamed", dest)
			return false, nil
		}
		if keptRecord(dest, keep) {
			return true, carryRevocation(src, dest)
		}
		if _, serr := os.Lstat(dest); serr != nil {
			continue // whatever stood there went away: try the rename again
		}
		stale, terr := os.MkdirTemp(filepath.Dir(dest), ".stale-*")
		if terr != nil {
			return false, terr
		}
		observeInstallStep("move-aside", dest)
		aside := filepath.Join(stale, "old")
		if moveErr = os.Rename(dest, aside); moveErr != nil {
			_ = os.RemoveAll(stale)
			if errors.Is(moveErr, fs.ErrNotExist) {
				moveErr = nil // another process moved it
			}
			continue // look again
		}
		if keptRecord(aside, keep) {
			observeInstallStep("put-back", dest)
			if os.Rename(aside, dest) == nil {
				_ = os.RemoveAll(stale)
				return true, carryRevocation(src, dest)
			}
		}
		if cerr := carryRevocation(aside, src); cerr != nil {
			// The build stays as it was rather than lose what is known of it.
			_ = os.Rename(aside, dest)
			_ = os.RemoveAll(stale)
			return false, cerr
		}
		_ = os.RemoveAll(stale)
	}
	if moveErr != nil { // the entry is there and cannot be moved
		return false, newCacheError(dest, ReasonUnwritable, errnoName(moveErr), moveErr)
	}
	if errors.Is(lastErr, syscall.ENOTEMPTY) || errors.Is(lastErr, syscall.EEXIST) {
		return false, newCacheError(dest, ReasonContended, "", lastErr)
	}
	return false, lastErr
}

// carryRevocation moves the stored revocation in the entry directory from, its
// bytes untouched and unread, into the entry directory to. One to already
// holds is its own, and stays. Both are entries of one manifest, and readers
// verify the record themselves.
func carryRevocation(from, to string) error {
	target := filepath.Join(to, CacheRevocationRecord)
	if _, err := os.Lstat(target); err == nil {
		return nil
	}
	err := os.Rename(filepath.Join(from, CacheRevocationRecord), target)
	if errors.Is(err, fs.ErrNotExist) || errors.Is(err, syscall.ENOTDIR) {
		return nil // nothing stored there, or from is no directory at all
	}
	return err
}

// readVerifiedRecord reads one unpacked directory's verified.json. Any
// error means "no acceptable record here".
func readVerifiedRecord(dir string) (*verifiedRecord, error) {
	b, err := os.ReadFile(filepath.Join(dir, CacheVerifiedRecord))
	if err != nil {
		return nil, err
	}
	return decodeRecord(b)
}

// installedEntry pairs one unpacked directory with its verified.json record.
type installedEntry struct {
	dir string
	rec verifiedRecord
}

// listUnpacked walks dir's unpacked/sha256/* directories and returns every
// one that carries a verified.json record (an unfinished or pre-seeded
// directory with none is skipped here — resolving it is resolve_installed's
// job, which unpacks it on demand per §1/§6).
func listUnpacked(dir string) ([]installedEntry, error) {
	root := filepath.Join(dir, UnpackedDirName())
	entries, err := os.ReadDir(root)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var out []installedEntry
	for _, e := range entries {
		// Only <manifest-hex> names are entries: an installer's temporary
		// directory beside them (unpack-*, .staging-*, .tmp-*, .stale-*) may
		// already carry a record, and is renamed away a moment later.
		if !e.IsDir() || !recordHexPattern.MatchString(e.Name()) {
			continue
		}
		sub := filepath.Join(root, e.Name())
		rec, err := readVerifiedRecord(sub)
		if err != nil {
			continue // a pre-seeded or partially written directory: not yet a verified install
		}
		out = append(out, installedEntry{dir: sub, rec: *rec})
	}
	return out, nil
}

// holdsOwnBuild reports whether e's record names the manifest its directory is
// named by. The record of another build says nothing of the library beside it.
func (e installedEntry) holdsOwnBuild() bool {
	return e.rec.Digests.Manifest.Hex() == filepath.Base(e.dir)
}

// matching is the entries that hold their own build, whose platform equals
// platform, whose version satisfies versionWithin(request, version) and which ch
// can see.
func matching(entries []installedEntry, platform, request string, ch *channel) []installedEntry {
	var out []installedEntry
	for _, e := range entries {
		if e.rec.Platform != platform || !e.holdsOwnBuild() {
			continue
		}
		if !ch.visible(e.rec.Predicate) {
			continue // another fingerprint's build (channel.go): never the answer
		}
		if !versionWithin(request, e.rec.Version) {
			continue
		}
		out = append(out, e)
	}
	return out
}

// newestMatching picks the newest of the matching entries by (version, build)
// — build compared as the fixed-width string it is (docs/guides/fetch-v1.md
// §6's offline-newest-build case).
func newestMatching(entries []installedEntry, platform, request string, ch *channel) (*installedEntry, bool) {
	candidates := matching(entries, platform, request, ch)
	if len(candidates) == 0 {
		return nil, false
	}
	sort.Slice(candidates, func(i, j int) bool {
		if candidates[i].rec.Version != candidates[j].rec.Version {
			return versionLess(candidates[i].rec.Version, candidates[j].rec.Version)
		}
		return candidates[i].rec.Build < candidates[j].rec.Build
	})
	best := candidates[len(candidates)-1]
	return &best, true
}

// sortPlatformKeys orders keys by their position in the canonical Platforms
// list (constants_gen.go), not alphabetically — the fixtures lane's own
// expected-lock fixtures use this order (linux-amd64, linux-arm64,
// darwin-arm64), and a lock file is for a reader to compare, not a sorted
// index. A key not in Platforms, a lock's for a platform this SDK does not know,
// sorts after every known one, by its text.
func sortPlatformKeys(keys []string) {
	rank := func(key string) int {
		for i, p := range Platforms {
			if p.Key == key {
				return i
			}
		}
		return len(Platforms)
	}
	sort.SliceStable(keys, func(i, j int) bool {
		a, b := rank(keys[i]), rank(keys[j])
		return a < b || a == b && keys[i] < keys[j]
	})
}

// versionLess compares two four-part version strings numerically, component
// by component.
func versionLess(a, b string) bool {
	as := strings.Split(a, ".")
	bs := strings.Split(b, ".")
	for i := 0; i < len(as) && i < len(bs); i++ {
		if as[i] != bs[i] {
			an, aok := parseUint(as[i])
			bn, bok := parseUint(bs[i])
			if aok && bok {
				return an < bn
			}
			return as[i] < bs[i]
		}
	}
	return len(as) < len(bs)
}

func parseUint(s string) (uint64, bool) {
	var n uint64
	if s == "" {
		return 0, false
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return 0, false
		}
		n = n*10 + uint64(r-'0')
	}
	return n, true
}
