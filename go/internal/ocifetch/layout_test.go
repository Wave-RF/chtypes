package ocifetch

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
)

func TestLayoutBlobRoundTrip(t *testing.T) {
	dir := t.TempDir()
	l := newLayout(dir, false)
	if err := l.ensureSkeleton(); err != nil {
		t.Fatalf("ensureSkeleton: %v", err)
	}
	if _, ok := os.Stat(filepath.Join(dir, "oci-layout")); ok != nil {
		t.Fatalf("oci-layout file was not created")
	}
	content := []byte(`{"schemaVersion":2}`)
	d := digestOf(content)
	if err := l.writeBlob(d, content); err != nil {
		t.Fatalf("writeBlob: %v", err)
	}
	got, ok := l.readBlob(d)
	if !ok {
		t.Fatalf("readBlob: not found")
	}
	if string(got) != string(content) {
		t.Fatalf("readBlob content mismatch")
	}
	if _, ok := l.readBlob(Digest("sha256:" + hex64('0'))); ok {
		t.Fatalf("readBlob found content for a digest that was never written")
	}
}

func TestAddIndexEntryMerges(t *testing.T) {
	dir := t.TempDir()
	l := newLayout(dir, false)
	if err := l.ensureSkeleton(); err != nil {
		t.Fatalf("ensureSkeleton: %v", err)
	}
	d1 := Descriptor{Digest: Digest("sha256:" + hex64('a')), Size: 1}
	d2 := Descriptor{Digest: Digest("sha256:" + hex64('b')), Size: 2}
	if err := l.addIndexEntry(d1, nil); err != nil {
		t.Fatalf("addIndexEntry(d1): %v", err)
	}
	if err := l.addIndexEntry(d2, nil); err != nil {
		t.Fatalf("addIndexEntry(d2): %v", err)
	}
	// Re-adding d1 must not duplicate it.
	if err := l.addIndexEntry(d1, nil); err != nil {
		t.Fatalf("re-adding d1: %v", err)
	}
	entries := l.readIndexEntries()
	if len(entries) != 2 {
		t.Fatalf("index.json has %d entries, want 2 (deduplicated): %+v", len(entries), entries)
	}
}

func TestAddIndexEntrySurvivesConcurrentWriterRace(t *testing.T) {
	// index-race-reapply (plan §3.2): a hook writes a competing index.json
	// between our temp-write and our rename, and both entries must survive.
	dir := t.TempDir()
	l := newLayout(dir, false)
	if err := l.ensureSkeleton(); err != nil {
		t.Fatalf("ensureSkeleton: %v", err)
	}
	ours := Descriptor{Digest: Digest("sha256:" + hex64('a')), Size: 1}
	theirs := Descriptor{Digest: Digest("sha256:" + hex64('b')), Size: 2}

	fired := false
	hook := func() {
		if fired {
			return
		}
		fired = true
		// Simulate a fully completed concurrent writer: read-modify-write
		// its own entry via the same primitive, before our rename lands.
		other := newLayout(dir, false)
		if err := other.addIndexEntry(theirs, nil); err != nil {
			t.Fatalf("simulated concurrent writer failed: %v", err)
		}
	}
	if err := l.addIndexEntry(ours, hook); err != nil {
		t.Fatalf("addIndexEntry with a racing writer: %v", err)
	}

	entries := l.readIndexEntries()
	foundOurs, foundTheirs := false, false
	for _, e := range entries {
		if e.Digest == ours.Digest {
			foundOurs = true
		}
		if e.Digest == theirs.Digest {
			foundTheirs = true
		}
	}
	if !foundOurs || !foundTheirs {
		t.Fatalf("both entries must survive the race; got %+v", entries)
	}
}

func TestWriteVerifiedRecordAndReuse(t *testing.T) {
	dir := t.TempDir()
	l := newLayout(dir, false)
	if err := l.ensureSkeleton(); err != nil {
		t.Fatalf("ensureSkeleton: %v", err)
	}
	manifestDigest := Digest("sha256:" + hex64('a'))
	unpackDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(unpackDir, "lib.so"), []byte("x"), 0o644); err != nil {
		t.Fatalf("seed unpack dir: %v", err)
	}
	rec := testRecord(manifestDigest)

	got, already, err := l.writeVerifiedRecord(manifestDigest, unpackDir, rec, trustingReleaseKey)
	if err != nil {
		t.Fatalf("writeVerifiedRecord: %v", err)
	}
	gotDir := got.dir
	if already {
		t.Fatalf("first install reported already=true")
	}
	read, err := readVerifiedRecord(gotDir)
	if err != nil {
		t.Fatalf("readVerifiedRecord: %v", err)
	}
	if read.Version != "26.8.15.10" {
		t.Fatalf("read back version = %q", read.Version)
	}

	// A second "install" at the same manifest digest must reuse the
	// existing directory and discard the new one, never re-verify.
	unpackDir2 := t.TempDir()
	if err := os.WriteFile(filepath.Join(unpackDir2, "lib.so"), []byte("y"), 0o644); err != nil {
		t.Fatalf("seed second unpack dir: %v", err)
	}
	got2, already2, err := l.writeVerifiedRecord(manifestDigest, unpackDir2, rec, trustingReleaseKey)
	if err != nil {
		t.Fatalf("writeVerifiedRecord (second): %v", err)
	}
	if !already2 {
		t.Fatalf("second install at the same manifest digest should report already=true")
	}
	if got2.dir != gotDir {
		t.Fatalf("second install dir = %q, want the same as the first %q", got2.dir, gotDir)
	}
	if _, err := os.Stat(unpackDir2); !os.IsNotExist(err) {
		t.Fatalf("the redundant second unpack dir should have been removed")
	}
}

// entryNamed is an entry that holds the build its directory is named by, a
// manifest of one repeated digit.
func entryNamed(digit string, rec verifiedRecord) installedEntry {
	name := strings.Repeat(digit, 64)
	rec.Digests.Manifest = Digest("sha256:" + name)
	return installedEntry{dir: name, rec: rec}
}

func TestNewestMatchingPicksHighestVersionThenBuild(t *testing.T) {
	entries := []installedEntry{
		entryNamed("a", verifiedRecord{Platform: "linux-arm64", Version: "26.8.15.9", Build: "20260101.000000"}),
		entryNamed("b", verifiedRecord{Platform: "linux-arm64", Version: "26.8.15.10", Build: "20260101.000000"}),
		entryNamed("c", verifiedRecord{Platform: "linux-arm64", Version: "26.8.15.10", Build: "20270101.000000"}),
		entryNamed("d", verifiedRecord{Platform: "darwin-arm64", Version: "99.99.99.99", Build: "20280101.000000"}),
	}
	best, ok := newestMatching(entries, "linux-arm64", "26.8", active())
	if !ok {
		t.Fatalf("newestMatching found nothing")
	}
	if best.dir != entryNamed("c", verifiedRecord{}).dir {
		t.Fatalf("newestMatching picked %q, want c (highest version, then highest build)", best.dir)
	}
}

func TestNewestMatchingFiltersByRequestAndPlatform(t *testing.T) {
	entries := []installedEntry{
		entryNamed("a", verifiedRecord{Platform: "linux-arm64", Version: "25.3.1.1", Build: "1"}),
		entryNamed("b", verifiedRecord{Platform: "linux-arm64", Version: "26.8.15.10", Build: "1"}),
	}
	best, ok := newestMatching(entries, "linux-arm64", "26.8", active())
	if !ok || best.dir != entryNamed("b", verifiedRecord{}).dir {
		t.Fatalf("newestMatching should only match the 26.8 family: got %+v, ok=%v", best, ok)
	}
	if _, ok := newestMatching(entries, "darwin-arm64", "26.8", active()); ok {
		t.Fatalf("newestMatching matched the wrong platform")
	}
}

func TestVersionLess(t *testing.T) {
	cases := []struct{ a, b string }{
		{"26.8.15.9", "26.8.15.10"},
		{"26.7.1.1", "26.8.0.0"},
		{"9.9.9.9", "10.0.0.0"},
	}
	for _, c := range cases {
		if !versionLess(c.a, c.b) {
			t.Errorf("versionLess(%q, %q) = false, want true", c.a, c.b)
		}
		if versionLess(c.b, c.a) {
			t.Errorf("versionLess(%q, %q) = true, want false", c.b, c.a)
		}
	}
}

// trustingReleaseKey is the install step's trust comparison for a call with
// the default trust list, which testRecord's signer is on.
var trustingReleaseKey = func(existing, incoming string) bool {
	keys, err := optionKeys([]string{ReleaseKeys[0].Ed25519Hex}, SignatureAlgorithmEd25519)
	return err == nil && resolvedOptions{trustedKeys: keys}.atLeastAsTrusted(existing, incoming)
}

// testRecord is an installed build's record, signed by the release key.
func testRecord(manifestDigest Digest) verifiedRecord {
	return verifiedRecord{
		Schema: 1, Platform: "linux-arm64", Version: "26.8.15.10", Build: "20261001.183455",
		LibraryPath: "lib.so", LibrarySHA256: hex64('b'), LibraryBytes: 1,
		Digests:   Digests{Manifest: manifestDigest, Layer: Digest("sha256:" + hex64('c'))},
		Predicate: map[string]any{"clickhouse_version": "26.8.15.10"}, SignedBy: ReleaseKeys[0].KeyID,
	}
}

func TestRecordRoundTripAndNulls(t *testing.T) {
	rec := testRecord(Digest("sha256:" + hex64('a')))
	rec.SignedBy = "" // an unsigned install's record
	b, err := encodeRecord(rec)
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		t.Fatal(err)
	}
	for _, k := range recordRequiredMembers {
		if _, ok := m[k]; !ok {
			t.Errorf("canonical record lacks member %q", k)
		}
	}
	if m["channel"] != nil || m["signed_by"] != nil {
		t.Errorf("channel and signed_by must be null when empty: %v %v", m["channel"], m["signed_by"])
	}
	d := m["digests"].(map[string]any)
	for _, k := range recordRequiredDigests {
		if _, ok := d[k]; !ok {
			t.Errorf("canonical digests lack member %q", k)
		}
	}
	back, err := decodeRecord(b)
	if err != nil {
		t.Fatal(err)
	}
	if back.Build != rec.Build || back.LibrarySHA256 != rec.LibrarySHA256 {
		t.Fatalf("round trip lost fields: %+v", back)
	}
}

func TestDecodeRecordRefusesForeignShapes(t *testing.T) {
	good, _ := encodeRecord(testRecord(Digest("sha256:" + hex64('a'))))
	for name, doc := range map[string]string{
		"unparsable":   "not json",
		"empty":        "",
		"old flat":     `{"platform":"linux-arm64","version":"26.8.15.10","build":"1","manifest_digest":"x"}`,
		"schema 2":     strings.Replace(string(good), `"schema":1`, `"schema":2`, 1),
		"abs library":  strings.Replace(string(good), `"library":"lib.so"`, `"library":"/etc/passwd"`, 1),
		"dotdot":       strings.Replace(string(good), `"library":"lib.so"`, `"library":"../lib.so"`, 1),
		"short sha":    strings.Replace(string(good), hex64('b'), "abc", 1),
		"missing sign": strings.Replace(string(good), `"signed_by":"`+ReleaseKeys[0].KeyID+`",`, ``, 1),
	} {
		if _, err := decodeRecord([]byte(doc)); err == nil {
			t.Errorf("%s: decodeRecord accepted it", name)
		}
	}
	if _, err := decodeRecord(good); err != nil {
		t.Fatalf("good record refused: %v", err)
	}
}

func TestWriteVerifiedRecordReplacesAnUnreadableRecord(t *testing.T) {
	l := newLayout(t.TempDir(), false)
	if err := l.ensureSkeleton(); err != nil {
		t.Fatal(err)
	}
	manifestDigest := Digest("sha256:" + hex64('a'))
	stale := l.unpackedDir(manifestDigest)
	if err := os.MkdirAll(stale, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stale, "manifest.json"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stale, "verified.json"), []byte(`{"platform":"x"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	fresh := t.TempDir()
	if err := os.WriteFile(filepath.Join(fresh, "lib.so"), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	got, already, err := l.writeVerifiedRecord(manifestDigest, fresh, testRecord(manifestDigest), trustingReleaseKey)
	if err != nil || already {
		t.Fatalf("replace: %+v already=%v err=%v", got, already, err)
	}
	dir := got.dir
	if _, err := readVerifiedRecord(dir); err != nil {
		t.Fatalf("replaced record unreadable: %v", err)
	}
	if _, err := os.Stat(filepath.Join(dir, "manifest.json")); !os.IsNotExist(err) {
		t.Fatalf("the stale directory's files should be gone")
	}
}

// TestWriteVerifiedRecordConcurrentInstallsKeepTheFirst races many installers
// of one build into one cache (public issue #482). Every one must succeed and
// name the same directory, exactly one must be the install in place, and that
// install must never be moved aside or replaced by a later racer: a process
// may already be using it.
func TestWriteVerifiedRecordConcurrentInstallsKeepTheFirst(t *testing.T) {
	const racers = 16
	for round := 0; round < 25; round++ {
		l := newLayout(t.TempDir(), false)
		if err := l.ensureSkeleton(); err != nil {
			t.Fatal(err)
		}
		manifestDigest := Digest("sha256:" + hex64('a'))
		parent := filepath.Dir(l.unpackedDir(manifestDigest))
		if err := os.MkdirAll(parent, 0o755); err != nil {
			t.Fatal(err)
		}
		inodes := make(map[uint64]bool, racers)
		dirs := make([]string, racers)
		for i := range dirs {
			d := filepath.Join(parent, "unpack-"+strconv.Itoa(i))
			if err := os.Mkdir(d, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(d, "lib.so"), []byte("x"), 0o644); err != nil {
				t.Fatal(err)
			}
			dirs[i] = d
			inodes[inodeOf(t, d)] = true
		}
		var wg sync.WaitGroup
		start := make(chan struct{})
		type result struct {
			dir     string
			already bool
			err     error
		}
		results := make([]result, racers)
		for i := range dirs {
			wg.Add(1)
			go func(i int) {
				defer wg.Done()
				<-start
				got, already, err := l.writeVerifiedRecord(manifestDigest, dirs[i], testRecord(manifestDigest), trustingReleaseKey)
				if err != nil {
					got = &installedEntry{}
				}
				results[i] = result{got.dir, already, err}
			}(i)
		}
		close(start)
		wg.Wait()
		installed := 0
		for i, r := range results {
			if r.err != nil {
				t.Fatalf("round %d racer %d: %v", round, i, r.err)
			}
			if r.dir != l.unpackedDir(manifestDigest) {
				t.Fatalf("round %d racer %d named %s", round, i, r.dir)
			}
			if !r.already {
				installed++
			}
		}
		if installed != 1 {
			t.Fatalf("round %d: %d racers report their own install in place, want exactly 1", round, installed)
		}
		final := l.unpackedDir(manifestDigest)
		if !inodes[inodeOf(t, final)] {
			t.Fatalf("round %d: the final entry is none of the racers' directories", round)
		}
		if _, err := readVerifiedRecord(final); err != nil {
			t.Fatalf("round %d: final record: %v", round, err)
		}
		left, err := os.ReadDir(parent)
		if err != nil {
			t.Fatal(err)
		}
		if len(left) != 1 {
			names := []string{}
			for _, e := range left {
				names = append(names, e.Name())
			}
			t.Fatalf("round %d: %v left under unpacked/sha256, want only the entry", round, names)
		}
	}
}

func inodeOf(t *testing.T, path string) uint64 {
	t.Helper()
	fi, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	st, ok := fi.Sys().(*syscall.Stat_t)
	if !ok {
		t.Skip("no inode on this platform")
	}
	return uint64(st.Ino)
}
