package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strings"
)

// signercases.go: an installed build under the trust policy of the call that
// wants it (docs/guides/fetch-v1.md §1 "Whose signature an installed build
// needs", §4, §6, §9). A build in the cache is trusted for a call when its
// record names a signer in that call's own trust list, and untrusted when it
// names none or one the call does not trust: the two are the same case. These
// cases hold every path that answers with an installed build to that rule, and
// hold an install to it as well.
//
// The tree "installed-signer" serves three lines:
//
//	26.16  a signed build, 26.16.4.1
//	26.17  an unsigned build, 26.17.4.1
//	26.18  exact tags only: an unsigned build (26.18.1.1), one the fixture
//	       other key signed (26.18.2.1), one the fixture test key signed
//	       (26.18.3.1), an unsigned one whose config descriptor names too many
//	       bytes (26.18.4.1), two whose signature or stored revocation the
//	       registry does not show (26.18.5.1, also as 26.18.5, and 26.18.6.1),
//	       one that both keys signed, the other key's bundle listed first
//	       (26.18.7.1), and a signed one for two platforms (26.18.8.1)
//
// Every other build a layout holds is never offered. Those are built in a tree
// that is never written, and so are the signatures and the revocations the
// registry must not show.
//
// An entry the test key did not sign is written out file by file, its record
// and its library (installedEntry): the runner's own pre-install verifies, and
// would refuse it.

// notUsedMessage is the whole refusal for a request nothing trusted answers;
// entry is one of the three texts that say which kind of entry was not used.
func notUsedMessage(entry, spelling string) string {
	return strings.NewReplacer("{entry}", entry, "{request}", spelling, "{platform}", "linux-arm64").Replace(C.Texts.EntryNotUsed)
}

// newerBuildWarning names the warning a kept newer install carries. Each
// binding words the rest of it in its own way.
const newerBuildWarning = "monotonic"

// noSignerRecord is the record of an install that verified no signature: the
// canonical members, with signed_by and both bundle digests null. With a
// library, the record describes those bytes instead of the build's own.
func noSignerRecord(art PlatformArtifact, library []byte) recordDoc {
	channel := art.Predicate.Channel
	doc := recordDoc{
		Schema:        fixtureRecordSchema,
		Platform:      art.PlatformKey,
		Version:       art.Predicate.ClickHouseVersion,
		Channel:       &channel,
		Build:         art.Predicate.Build,
		Library:       art.Predicate.Library,
		LibrarySHA256: art.Predicate.LibrarySHA256,
		LibraryBytes:  art.Predicate.LibraryBytes,
		Digests:       recordDigestsDoc{Manifest: art.ManifestDesc.Digest, Layer: art.LayerDesc.Digest},
		Predicate:     art.Predicate,
	}
	if library != nil {
		sum := sha256.Sum256(library)
		doc.LibrarySHA256 = hex.EncodeToString(sum[:])
		doc.LibraryBytes = int64(len(library))
	}
	return doc
}

// signedRecord is the record of an install of art that key's signature, its
// first referrer in tree, verified.
func signedRecord(tree *Tree, art PlatformArtifact, key SigningKey) recordDoc {
	doc := canonicalRecordFor(tree, art)
	signer := key.KeyID
	doc.SignedBy = &signer
	return doc
}

// installedEntry writes one installed build into l: its library and its record.
func installedEntry(l *Layout, art PlatformArtifact, library, record []byte) {
	l.AddFile(unpackedPath(art, art.Predicate.Library), library)
	l.AddFile(unpackedPath(art, "verified.json"), record)
}

// otherWriterRecord is the record another writer of the same cache leaves for
// an install that verified no signature: one line of JSON with no final
// newline, the members in the canonical order, the predicate's in name order,
// and the index digest of the tag it resolved. Every member a reader requires
// is there.
func otherWriterRecord(art PlatformArtifact, indexDigest string) []byte {
	record, err := json.Marshal(struct {
		Schema        int              `json:"schema"`
		Platform      string           `json:"platform"`
		Version       string           `json:"version"`
		Channel       string           `json:"channel"`
		Build         string           `json:"build"`
		Library       string           `json:"library"`
		LibrarySHA256 string           `json:"library_sha256"`
		LibraryBytes  int64            `json:"library_bytes"`
		Digests       recordDigestsDoc `json:"digests"`
		SignedBy      *string          `json:"signed_by"`
		Predicate     map[string]any   `json:"predicate"`
	}{
		Schema:        fixtureRecordSchema,
		Platform:      art.PlatformKey,
		Version:       art.Predicate.ClickHouseVersion,
		Channel:       art.Predicate.Channel,
		Build:         art.Predicate.Build,
		Library:       art.Predicate.Library,
		LibrarySHA256: art.Predicate.LibrarySHA256,
		LibraryBytes:  art.Predicate.LibraryBytes,
		Digests:       recordDigestsDoc{Index: &indexDigest, Manifest: art.ManifestDesc.Digest, Layer: art.LayerDesc.Digest},
		Predicate:     predicateAsMap(art.Predicate),
	})
	if err != nil {
		panic(err)
	}
	return record
}

// signerCases builds the cases of this file.
type signerCases struct {
	fs *FileSet
	// tree is what the registry serves; unwritten is never written.
	tree, unwritten *Tree
	// What the registry offers, and more than one function below asks for:
	// offered is 26.16.4.1, which the test key signed, unsigned 26.18.1.1, with
	// no signature, otherSigned 26.18.2.1, which the other key signed, and
	// signed 26.18.3.1, which the test key signed.
	offered, unsigned, otherSigned, signed PlatformArtifact
	layouts                                []*Layout
	cases                                  []Case
}

func buildSignerCases(fs *FileSet) []Case {
	s := &signerCases{fs: fs, tree: NewTree("installed-signer"), unwritten: NewTree("installed-signer-unwritten")}
	s.offered = s.build(s.tree, "26.16.4.1", "offered", testKey, signedOnly)
	s.tag("26.16", s.offered)
	s.unsigned = s.build(s.tree, "26.18.1.1", "no-signer", testKey, unsignedOnly)
	s.tag("26.18.1.1", s.unsigned)
	s.otherSigned = s.build(s.tree, "26.18.2.1", "other-signer", otherKey, signedOnly)
	s.tag("26.18.2.1", s.otherSigned)
	s.signed = s.build(s.tree, "26.18.3.1", "signed", testKey, signedOnly)
	s.tag("26.18.3.1", s.signed)
	s.signedOffer()
	s.unsignedOffer()
	s.untrustedEntries()
	s.replacedEntries()
	s.unlistedSignature()
	s.unreadSources()
	s.secondBase()
	s.unreadResolve()
	s.untrustedLocks()
	s.configSize()
	s.variable()
	s.pinnedNeverUnsigned()
	if revocationCorpus() {
		s.storedRevocations()
		s.unsignedRevocations()
	}
	flushTrees(fs, s.tree)
	for _, l := range s.layouts {
		l.Flush(fs)
	}
	return s.cases
}

// signedOnly and unsignedOnly are how build signs, or does not.
var (
	signedOnly   = ArtifactOptions{}
	unsignedOnly = ArtifactOptions{SkipSigning: true}
)

func signerSeed(version, variant string) string {
	return "installed-signer-" + version + "-" + variant
}

// build builds one linux-arm64 build of version in t, signed by key unless opts
// says otherwise. Two builds of one version differ by their variant.
func (s *signerCases) build(t *Tree, version, variant string, key SigningKey, opts ArtifactOptions) PlatformArtifact {
	opts.LibraryContentSeed = signerSeed(version, variant)
	var year, line, patch, n int
	if _, err := fmt.Sscanf(version, "%d.%d.%d.%d", &year, &line, &patch, &n); err != nil {
		panic(err)
	}
	return buildPlatformArtifact(t, key, "linux-arm64", version, fmt.Sprintf("2026%02d%02d.%06d", line, patch, n), "lts", opts)
}

// library is the library of a build, as build made it.
func (s *signerCases) library(art PlatformArtifact, variant string) []byte {
	return fakeLibraryContent(signerSeed(art.Predicate.ClickHouseVersion, variant))
}

func (s *signerCases) tag(spelling string, art PlatformArtifact) {
	s.tree.PutManifest(spelling, ociIndexMediaType, artifactIndexBytes(s.tree, art))
}

func (s *signerCases) layout(name string) *Layout {
	l := NewLayout("signer-" + name)
	s.layouts = append(s.layouts, l)
	return l
}

func (s *signerCases) lock(name string, art PlatformArtifact, bundle string) {
	putInputLock(s.fs, name, Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{"linux-arm64"},
		Requests: map[string]map[string]LockPin{art.Predicate.ClickHouseVersion: {"linux-arm64": pinFor(art, bundle, "")}}})
}

// newCase is one call against the tree, over file and http unless transports
// says otherwise, with the named layout in the cache ("" is an empty cache).
func (s *signerCases) newCase(id, cache, spelling string, allow bool, transports ...string) Case {
	if len(transports) == 0 {
		transports = []string{"file", "http"}
	}
	c := newCase(id, s.tree.Name, transports...)
	c.Request.Spelling = spelling
	c.Request.AllowUnsigned = allow
	if cache != "" {
		c.Setup.Cache = "signer-" + cache
	}
	return c
}

func (s *signerCases) add(c Case) { s.cases = append(s.cases, c) }

// allowID is id, or id of the call that allows an unsigned build.
func allowID(id string, allow bool) string {
	if allow {
		return id + "-allow-unsigned"
	}
	return id
}

// serves is what a call that returns art must answer, with exactly the
// warnings given.
func (c *Case) serves(art PlatformArtifact, signer **string, warnings ...string) {
	c.Expect.OK = true
	c.Expect.Version = strp(art.Predicate.ClickHouseVersion)
	c.Expect.Build = strp(art.Predicate.Build)
	c.Expect.Manifest = strp(art.ManifestDesc.Digest)
	c.Expect.LibrarySHA256 = strp(art.Predicate.LibrarySHA256)
	c.Expect.SignedBy = signer
	c.Expect.Warnings = append([]string{}, warnings...)
	c.Expect.WarningsMax = intp(len(warnings))
}

func (c *Case) refuses(code, message string) {
	c.Expect.OK = false
	c.Expect.Code = strp(code)
	if message != "" {
		c.Expect.MessageContains = strp(message)
	}
}

// offline makes the call an offline one, which makes no request.
func (c *Case) offline() {
	c.Request.Offline = true
	c.Expect.Requests.Max = intp(0)
}

func (c *Case) noLayer(art PlatformArtifact) {
	c.Expect.Requests.NoneMatching = append(c.Expect.Requests.NoneMatching, "GET .*/blobs/"+art.LayerDesc.Digest)
}

// intact says the entries of arts are the same files after the call.
func (c *Case) intact(arts ...PlatformArtifact) {
	for _, a := range arts {
		c.Expect.RecordsIntact = append(c.Expect.RecordsIntact, a.ManifestDesc.Digest)
	}
}

// statusUnread adds to warnings what generation 2's revocation check says of
// a build whose listing names no signature, whether it is installed already or
// about to be. The v1 contract has no such check.
func statusUnread(art PlatformArtifact, warnings ...string) []string {
	if revocationCorpus() {
		warnings = append(warnings, notCheckedWarning(art.ManifestDesc.Digest))
	}
	return warnings
}

// signedOffer: a signed candidate, and a newer install no trusted signature
// covers (§9). The install is never kept over the candidate, whether the
// candidate is fetched or already installed, and whether or not the call
// allows an unsigned build.
func (s *signerCases) signedOffer() {
	offered := s.offered
	noSigner := s.build(s.unwritten, "26.16.9.1", "no-signer", testKey, unsignedOnly)
	otherSigner := s.build(s.unwritten, "26.16.9.1", "other-signer", otherKey, signedOnly)
	for _, v := range []struct {
		id, variant string
		newer       PlatformArtifact
		record      recordDoc
		beside      bool // the candidate is installed beside it
	}{
		{"newer-no-signer", "no-signer", noSigner, noSignerRecord(noSigner, nil), false},
		{"newer-no-signer-beside-offered", "no-signer", noSigner, noSignerRecord(noSigner, nil), true},
		{"newer-other-signer", "other-signer", otherSigner, signedRecord(s.unwritten, otherSigner, otherKey), false},
	} {
		l := s.layout(v.id)
		installedEntry(l, v.newer, s.library(v.newer, v.variant), canonicalJSON(v.record))
		if v.beside {
			installedEntry(l, offered, s.library(offered, "offered"), canonicalJSON(signedRecord(s.tree, offered, testKey)))
		}
		for _, allow := range []bool{false, true} {
			c := s.newCase(allowID("signed-offer-"+v.id, allow), v.id, "26.16", allow)
			c.serves(offered, signedBy(testKey))
			c.intact(v.newer)
			s.add(c)
		}
	}
}

// unsignedOffer: an unsigned candidate, in a call that allows one (§9). A newer
// install is kept over it: the newest trusted one if there is one, else the
// newest of the rest. An older install is not. The lookup of a line that holds
// both answers with the trusted one. The offered build's revocation status is
// asked before the newer install is kept, as a signed one's is.
func (s *signerCases) unsignedOffer() {
	offered := s.build(s.tree, "26.17.4.1", "offered", testKey, unsignedOnly)
	s.tag("26.17", offered)
	older := s.build(s.unwritten, "26.17.2.1", "signed", testKey, signedOnly)
	newer := s.build(s.unwritten, "26.17.9.1", "signed", testKey, signedOnly)
	newerUnsigned := s.build(s.unwritten, "26.17.9.1", "no-signer", testKey, unsignedOnly)
	newestUnsigned := s.build(s.unwritten, "26.17.12.1", "no-signer", testKey, unsignedOnly)

	signed := func(l *Layout, art PlatformArtifact) {
		installedEntry(l, art, s.library(art, "signed"), canonicalJSON(signedRecord(s.unwritten, art, testKey)))
	}
	unsigned := func(l *Layout, art PlatformArtifact, variant string) {
		installedEntry(l, art, s.library(art, variant), canonicalJSON(noSignerRecord(art, nil)))
	}

	signed(s.layout("newer-signed"), newer)
	c := s.newCase("unsigned-offer-newer-signed", "newer-signed", "26.17", true)
	c.serves(newer, signedBy(testKey), statusUnread(newer, statusUnread(offered, newerBuildWarning)...)...)
	c.noLayer(offered)
	s.add(c)

	unsigned(s.layout("newer-unsigned"), newerUnsigned, "no-signer")
	c = s.newCase("unsigned-offer-newer-no-signer", "newer-unsigned", "26.17", true)
	c.serves(newerUnsigned, noSigner(), statusUnread(newerUnsigned, statusUnread(offered, newerBuildWarning, C.Texts.WarningUnsigned)...)...)
	c.noLayer(offered)
	s.add(c)

	l := s.layout("newer-signed-newest-unsigned")
	signed(l, newer)
	unsigned(l, newestUnsigned, "no-signer")
	c = s.newCase("unsigned-offer-newer-signed-newest-no-signer", "newer-signed-newest-unsigned", "26.17", true)
	c.serves(newer, signedBy(testKey), statusUnread(newer, statusUnread(offered, newerBuildWarning)...)...)
	c.noLayer(offered)
	s.add(c)

	signed(s.layout("older-signed"), older)
	c = s.newCase("unsigned-offer-older-signed", "older-signed", "26.17", true)
	c.serves(offered, noSigner(), statusUnread(offered, C.Texts.WarningUnsigned)...)
	c.intact(older)
	s.add(c)

	l = s.layout("older-signed-newer-unsigned")
	signed(l, older)
	unsigned(l, offered, "offered")
	for _, allow := range []bool{false, true} {
		c = s.newCase(allowID("resolve-installed-older-signed-newer-no-signer", allow), "older-signed-newer-unsigned", "26.17", allow)
		c.offline()
		c.serves(older, signedBy(testKey))
		s.add(c)
	}

	// The same with the signed build pre-seeded, its blobs in the layout and
	// nothing unpacked.
	l = s.layout("older-preseeded-newer-unsigned")
	copyArtifactIntoLayout(l, s.unwritten, older, "26.17.2.1")
	unsigned(l, offered, "offered")
	for _, allow := range []bool{false, true} {
		c = s.newCase(allowID("older-preseeded-newer-no-signer-offline", allow), "older-preseeded-newer-unsigned", "26.17", allow)
		c.offline()
		c.serves(older, signedBy(testKey))
		c.intact(offered)
		s.add(c)
	}
}

// untrustedEntries: one entry no trusted signature covers, and nothing else
// that answers (§1). It is refused, or, where the call allows an unsigned
// build, served with the one warning and with no signer, whatever its record
// names.
func (s *signerCases) untrustedEntries() {
	none := s.unsigned
	other := s.otherSigned
	noneEntry := func(l *Layout) {
		installedEntry(l, none, s.library(none, "no-signer"), canonicalJSON(noSignerRecord(none, nil)))
	}
	otherEntry := func(l *Layout) {
		installedEntry(l, other, s.library(other, "other-signer"), canonicalJSON(signedRecord(s.tree, other, otherKey)))
	}
	noneEntry(s.layout("no-signer"))
	otherEntry(s.layout("other-signer"))

	for _, e := range []struct {
		name, detail string
		art          PlatformArtifact
		record       **string // the record's signer, where the call reports another
		online       []string // the warnings of the online call that serves it
	}{
		// The registry's listing of the unsigned build names no signature.
		{"no-signer", C.Texts.EntryNoSigner, none, nil, statusUnread(none, C.Texts.WarningUnsigned)},
		{"other-signer", C.Texts.EntryUnknownSigner, other, signedBy(otherKey), []string{C.Texts.WarningUnsigned}},
	} {
		spelling := e.art.Predicate.ClickHouseVersion
		for _, allow := range []bool{false, true} {
			for _, mode := range []string{"online", "offline", "resolve"} {
				id := "entry-" + e.name + "-" + mode
				if mode == "resolve" {
					id = "resolve-installed-entry-" + e.name
				}
				c := s.newCase(allowID(id, allow), e.name, spelling, allow)
				warnings, message := e.online, ""
				if mode != "online" {
					c.offline()
					warnings, message = []string{C.Texts.WarningUnsigned}, notUsedMessage(e.detail, spelling)
				}
				if allow {
					c.serves(e.art, noSigner(), warnings...)
					c.Expect.RecordSignedBy = e.record
				} else {
					c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", message)
				}
				c.noLayer(e.art)
				c.intact(e.art)
				s.add(c)
			}
		}
	}

	// Both kinds in one line: the refusal names both.
	l := s.layout("both")
	noneEntry(l)
	otherEntry(l)
	c := s.newCase("entries-no-signer-and-other-signer-offline", "both", "26.18", false)
	c.offline()
	c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(C.Texts.EntryBothSigners, "26.18"))
	c.intact(none, other)
	s.add(c)

	// The controls: the other key's entry, in a call whose trust list is that
	// key alone, is an entry like any other.
	for _, id := range []string{"entry-other-signer-offline-trusted", "resolve-installed-entry-other-signer-trusted"} {
		c = s.newCase(id, "other-signer", "26.18.2.1", false)
		if fixtureABI == 1 {
			c.Request.Trust = "release"
			c.Env[C.Env.TrustedKeys] = publicHex(otherKey)
		} else {
			c.trusts([]SigningKey{otherKey}, publicHex(otherKey))
		}
		c.offline()
		c.serves(other, signedBy(otherKey))
		c.intact(other)
		s.add(c)
	}

	// A record another writer left is read as any record of its schema is.
	installedEntry(s.layout("other-writer"), none, s.library(none, "no-signer"), otherWriterRecord(none, digestOf(artifactIndexBytes(s.tree, none))))
	c = s.newCase("entry-other-writer-offline", "other-writer", "26.18.1.1", false)
	c.offline()
	c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(C.Texts.EntryNoSigner, "26.18.1.1"))
	c.intact(none)
	s.add(c)

	// A system directory's entry.
	for _, allow := range []bool{false, true} {
		c = s.newCase(allowID("entry-no-signer-system-dir-offline", allow), "", "26.18.1.1", allow)
		c.Setup.SystemDirs = []string{"signer-no-signer"}
		c.offline()
		if allow {
			c.serves(none, noSigner(), C.Texts.WarningUnsigned)
		} else {
			c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(C.Texts.EntryNoSigner, "26.18.1.1"))
		}
		s.add(c)
	}

	// A registry's open, which the generation-2 corpus alone drives.
	if revocationCorpus() {
		for _, allow := range []bool{false, true} {
			c = s.newCase(allowID("open-entry-no-signer-offline", allow), "no-signer", "26.18.1.1", allow)
			c.Request.Opens = intp(1)
			c.offline()
			if allow {
				c.serves(none, noSigner(), C.Texts.WarningUnsigned)
			} else {
				c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(C.Texts.EntryNoSigner, "26.18.1.1"))
			}
			c.intact(none)
			s.add(c)
		}
	}

	// The lookup a lock's pin makes offline (§6), the pin naming the other
	// key's bundle, which is the entry's own.
	s.lock("signer-other-signer", other, other.BundleDigest)
	c = s.newCase("frozen-offline-entry-other-signer", "other-signer", "26.18.2.1", false)
	c.Request.Frozen = true
	c.Setup.Lock = strp("signer-other-signer")
	c.offline()
	c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(C.Texts.EntryUnknownSigner, "26.18.2.1"))
	c.intact(other)
	s.add(c)
}

// replacedEntries: an entry with no signer whose build the registry signs,
// holding other bytes (§6). The signature verifies, so the call answers with
// the bytes it covers, on disk and in what it returns: an entry is replaced
// when the build being installed is trusted and the entry is not.
func (s *signerCases) replacedEntries() {
	art := s.signed
	otherBytes := fakeLibraryContent("installed-signer-other-bytes")
	entry := func(l *Layout) {
		installedEntry(l, art, otherBytes, canonicalJSON(noSignerRecord(art, otherBytes)))
	}
	entry(s.layout("no-signer-other-bytes"))
	installedEntry(s.layout("signed"), art, s.library(art, "signed"), canonicalJSON(signedRecord(s.tree, art, testKey)))
	for _, allow := range []bool{false, true} {
		c := s.newCase(allowID("entry-no-signer-signature-verifies", allow), "no-signer-other-bytes", "26.18.3.1", allow)
		c.serves(art, signedBy(testKey))
		s.add(c)
	}

	// From a lock's pin, and offline from blobs already in the layout: the
	// pre-seed scan reads past the entry.
	s.lock("signer-signed", art, art.BundleDigest)
	c := s.newCase("frozen-entry-no-signer-signature-verifies", "no-signer-other-bytes", "26.18.3.1", false)
	c.Request.Frozen = true
	c.Setup.Lock = strp("signer-signed")
	c.serves(art, signedBy(testKey))
	s.add(c)
	l := s.layout("no-signer-other-bytes-preseeded")
	copyArtifactIntoLayout(l, s.tree, art, "26.18.3.1")
	entry(l)
	c = s.newCase("entry-no-signer-preseeded-offline", "no-signer-other-bytes-preseeded", "26.18.3.1", false)
	c.offline()
	c.serves(art, signedBy(testKey))
	s.add(c)

	// A trusted install in a system directory answers before the cache's entry.
	for _, allow := range []bool{false, true} {
		c = s.newCase(allowID("entry-no-signer-signed-in-system-dir-offline", allow), "no-signer-other-bytes", "26.18.3.1", allow)
		c.Setup.SystemDirs = []string{"signer-signed"}
		c.offline()
		c.serves(art, signedBy(testKey))
		c.intact(art)
		s.add(c)
	}

	// The lookup a lock's pin makes offline (§6): trust first, then the pin,
	// over every root searched. A trusted entry that disagrees with the pin,
	// alone, is frozen-offline-lock-mismatch (lockcases.go).
	s.lock("signer-signed-other-bundle", art, digestOf([]byte("installed-signer another bundle\n")))
	for _, f := range []struct{ id, lock, system, code, message string }{
		{"frozen-offline-entry-no-signer", "signer-signed", "", "CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(C.Texts.EntryNoSigner, "26.18.3.1")},
		{"frozen-offline-entry-no-signer-signed-in-system-dir", "signer-signed", "signer-signed", "", ""},
		{"frozen-offline-entry-no-signer-mismatch-in-system-dir", "signer-signed-other-bundle", "signer-signed", "CHTYPES_ARTIFACT_PINNED", ""},
	} {
		c = s.newCase(f.id, "no-signer-other-bytes", "26.18.3.1", false)
		c.Request.Frozen = true
		c.Setup.Lock = strp(f.lock)
		if f.system != "" {
			c.Setup.SystemDirs = []string{f.system}
		}
		c.offline()
		if f.code == "" {
			c.serves(art, signedBy(testKey))
		} else {
			c.refuses(f.code, f.message)
		}
		c.intact(art)
		s.add(c)
	}
}

// unlistedSignature: a trusted install whose signature the registry no longer
// lists (§4). It is served as it was installed, with no second look for the
// signature, whether or not the call allows an unsigned build. Generation 2
// cannot read its revocation status there: it says so once, or refuses where
// the call requires the check. It makes the offered build a trusted one, so a
// newer install without a signature is not kept over it (§9).
func (s *signerCases) unlistedSignature() {
	art := s.build(s.unwritten, "26.18.5.1", "signed", testKey, signedOnly)
	unlisted := s.build(s.tree, "26.18.5.1", "signed", testKey, unsignedOnly)
	s.tag("26.18.5.1", unlisted)
	s.tag("26.18.5", unlisted)
	newer := s.build(s.unwritten, "26.18.5.2", "no-signer", testKey, unsignedOnly)
	installedEntry(s.layout("signed-unlisted"), art, s.library(art, "signed"), canonicalJSON(signedRecord(s.unwritten, art, testKey)))
	l := s.layout("signed-unlisted-newer-unsigned")
	installedEntry(l, art, s.library(art, "signed"), canonicalJSON(signedRecord(s.unwritten, art, testKey)))
	installedEntry(l, newer, s.library(newer, "no-signer"), canonicalJSON(noSignerRecord(newer, nil)))
	for _, allow := range []bool{false, true} {
		c := s.newCase(allowID("entry-signed-signature-unlisted", allow), "signed-unlisted", "26.18.5.1", allow)
		c.serves(art, signedBy(testKey), statusUnread(art)...)
		c.noLayer(art)
		c.intact(art)
		s.add(c)

		c = s.newCase(allowID("entry-signed-signature-unlisted-newer-no-signer", allow), "signed-unlisted-newer-unsigned", "26.18.5", allow)
		c.serves(art, signedBy(testKey), statusUnread(art)...)
		c.noLayer(art)
		c.intact(art, newer)
		s.add(c)
	}
	if revocationCorpus() {
		c := s.newCase("entry-signed-signature-unlisted-check-required", "signed-unlisted", "26.18.5.1", false)
		c.Request.RequireRevocationCheck = true
		c.refuses("CHTYPES_SOURCE_UNREACHABLE", notCheckedWarning(art.ManifestDesc.Digest))
		c.noLayer(art)
		c.intact(art)
		s.add(c)
	}
}

// repositoryRoute is where a script's routes name this tree's repository.
const repositoryRoute = "/v2/chtypes/v1/"

// answers is a route that gives one answer every time: a status, with a body
// where one is given.
func answers(path string, status int, body ...string) httpRoute {
	r := httpResponse{Status: intp(status)}
	if len(body) > 0 {
		r.Body = strp(body[0])
	}
	return httpRoute{Method: "GET", Path: repositoryRoute + path, Responses: []httpResponse{r}}
}

// retries are the waits of n lookups that each fail at every attempt (§7).
func retries(n int) []float64 {
	waits := []float64{}
	for range n {
		waits = append(waits, 4, 8, 16, 32)
	}
	return waits
}

// listingRefused begins what is said of a base that refuses a listing.
const listingRefused = "the signature listing at http://127.0.0.1:"

// listingAPI and listingTag are the two steps of art's signature listing: the
// referrers API, then the fallback tag.
func listingAPI(art PlatformArtifact) string { return "referrers/" + art.ManifestDesc.Digest }
func listingTag(art PlatformArtifact) string {
	return "manifests/sha256-" + digestHexPart(art.ManifestDesc.Digest)
}

// emptyListing is a base that answers the referrers API with a listing that
// names nothing, and has no fallback tag.
func emptyListing(art PlatformArtifact) []httpRoute {
	return []httpRoute{namesNothing(listingAPI(art)), answers(listingTag(art), 404)}
}

// namesNothing is a route that answers with a listing that names nothing.
func namesNothing(path string) httpRoute {
	r := answers(path, 200, string(canonicalJSON(Referrers{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: []Descriptor{}})))
	r.Responses[0].Headers = map[string]string{"Content-Type": ociIndexMediaType}
	return r
}

// respelledBundle is one of tree's signature bundles spelled another way: one
// space is a tab, so the signature in it is good and its digest is not.
func respelledBundle(tree *Tree, digest string) string {
	right := mustGetBlob(tree, digest)
	wrong := bytes.Replace(right, []byte(" "), []byte("\t"), 1)
	if bytes.Equal(wrong, right) {
		panic("genfixtures: the bundle has no space to change")
	}
	return string(wrong)
}

// scripted is a fetch of art over http, from a base that answers the primary
// routes its own way and, where second is not nil, from a second base too,
// which serves the same build.
func (s *signerCases) scripted(id, cache string, art PlatformArtifact, allow bool, primary, second []httpRoute) Case {
	id = allowID(id, allow)
	c := s.newCase(id, cache, art.Predicate.ClickHouseVersion, allow, "http")
	c.HTTPScript = strp(id)
	script := HTTPScript{Schema: 1, ID: id, Tree: s.tree.Name, Routes: primary, SecondOriginRoutes: []httpRoute{}}
	if second != nil {
		c.Request.Bases = []string{"{base}", "{base2}"}
		build := httpRoute{Method: "GET", Path: repositoryRoute + "manifests/" + art.ManifestDesc.Digest, Responses: []httpResponse{{FromTree: true}}}
		script.SecondOriginRoutes = append([]httpRoute{build}, second...)
	}
	s.fs.Put("http/"+id+".json", canonicalJSON(script))
	return c
}

// unreadSources: calls that allow an unsigned build, where a signature may be
// one the call could not read (§4). A source that does not answer is never "no
// signature": the call fails with that source's own code and requests no layer.
// Each step of the listing (the referrers API, then the fallback tag) and each
// listed signature's manifest and bundle is one lookup, and it is unread only
// when no base answered it. A 404 is an answer.
func (s *signerCases) unreadSources() {
	both := s.build(s.tree, "26.18.7.1", "both-keys", testKey, unsignedOnly)
	s.tag("26.18.7.1", both)
	statement := buildStatement(libraryNameFor(both.PlatformKey)+"-"+both.PlatformKey+".tar.zst", digestHexPart(both.LayerDesc.Digest), C.PredicateTypes.Artifact, both.Predicate)
	attachSignatureReferrer(s.tree, both.ManifestDesc, signBundle(otherKey.KeyID, otherKey.Private, statement))
	attachSignatureReferrer(s.tree, both.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statement))

	api, tag := listingAPI, listingTag
	listing := func(a PlatformArtifact, apiStatus, tagStatus int) []httpRoute {
		return []httpRoute{answers(api(a), apiStatus), answers(tag(a), tagStatus)}
	}
	signature := func(a PlatformArtifact) string {
		return "manifests/" + s.tree.referrersOf[a.ManifestDesc.Digest][0].Digest
	}
	bundle := "blobs/" + s.signed.BundleDigest
	const unreachable, forbidden, corrupt = "CHTYPES_SOURCE_UNREACHABLE", "CHTYPES_SOURCE_FORBIDDEN", "CHTYPES_ARTIFACT_CORRUPT"
	wrongBytes := []httpRoute{answers(bundle, 200, respelledBundle(s.tree, s.signed.BundleDigest))}

	// A server whose referrers API gave no listing may have a revocation it did
	// not list, whichever listing names the signature, so generation 2's check
	// was not made ("A server that was skipped").
	notChecked := map[string]string{
		"unread-listing-fallback-tag-signed": " (bases: {base}): ",
		"unread-listing-second-base-signed":  skippedText("{base}", "{base2}"),
	}

	for _, u := range []struct {
		id, cache       string
		art             PlatformArtifact
		primary, second []httpRoute // second set: a second base, which serves the build too
		code            string      // set: the call fails with it
		signer          **string    // else the build is served, under this signer
		sleeps          []float64
	}{
		// No base answers one of the lookups.
		{"unread-listing", "", s.signed, listing(s.signed, 503, 503), nil, unreachable, nil, retries(2)},
		{"unread-listing-entry-no-signer", "no-signer", s.unsigned, listing(s.unsigned, 503, 503), nil, unreachable, nil, retries(2)},
		// The fallback tag's 404 says only that there is no such tag.
		{"unread-listing-no-fallback-tag", "", s.signed, listing(s.signed, 503, 404), nil, unreachable, nil, retries(1)},
		// Nor does a signature it lists, when that one does not verify.
		{"unread-listing-fallback-tag-other-signer", "", s.otherSigned, []httpRoute{answers(api(s.otherSigned), 503)}, nil, unreachable, nil, retries(1)},
		// Two lookups unread, each in its own way: the first one's code.
		{"unread-listing-first-code", "", s.signed, listing(s.signed, 403, 503), nil, forbidden, nil, retries(1)},
		// A 200 that is no listing is a failure: not JSON, and JSON that is no
		// index, null included.
		{"unread-listing-not-json", "", s.signed, []httpRoute{answers(api(s.signed), 200, "not a listing\n"), answers(tag(s.signed), 404)}, nil, unreachable, nil, retries(0)},
		{"unread-listing-not-an-index", "", s.signed, []httpRoute{answers(api(s.signed), 200, "[]\n"), answers(tag(s.signed), 404)}, nil, unreachable, nil, retries(0)},
		{"unread-listing-null", "", s.signed, []httpRoute{answers(api(s.signed), 200, "null\n"), answers(tag(s.signed), 404)}, nil, unreachable, nil, retries(0)},
		{"unread-signature-manifest", "", s.signed, []httpRoute{answers(signature(s.signed), 403)}, nil, forbidden, nil, retries(0)},
		{"unread-signature-bundle", "", s.signed, []httpRoute{answers(bundle, 403)}, nil, forbidden, nil, retries(0)},
		// Two bases fail one lookup, each in its own way: the code is the failure's
		// that is not temporary, in either order.
		{"unread-signature-bundle-forbidden-then-unreachable", "", s.signed, []httpRoute{answers(bundle, 403)}, []httpRoute{answers(bundle, 503)}, forbidden, nil, retries(1)},
		{"unread-signature-bundle-unreachable-then-forbidden", "", s.signed, []httpRoute{answers(bundle, 503)}, []httpRoute{answers(bundle, 403)}, forbidden, nil, retries(1)},
		// The second base's bytes are wrong: that is the code, whatever the first
		// base answered.
		{"unread-signature-bundle-absent-then-wrong-bytes", "", s.signed, []httpRoute{answers(bundle, 404)}, wrongBytes, corrupt, nil, retries(0)},
		{"unread-signature-bundle-forbidden-then-wrong-bytes", "", s.signed, []httpRoute{answers(bundle, 403)}, wrongBytes, corrupt, nil, retries(0)},

		// Every lookup was answered by some base, and none names a signature
		// that verifies: the build is taken unsigned.
		{"unread-listing-after-an-answer", "", s.unsigned, []httpRoute{}, listing(s.unsigned, 503, 503), "", noSigner(), retries(2)},
		{"unread-listing-before-an-answer", "", s.unsigned, listing(s.unsigned, 503, 503), []httpRoute{}, "", noSigner(), retries(2)},
		{"absent-signature-bundle", "", s.signed, []httpRoute{answers(bundle, 404)}, nil, "", noSigner(), retries(1)},
		{"absent-signature-bundle-then-unread", "", s.signed, []httpRoute{answers(bundle, 404)}, []httpRoute{answers(bundle, 503)}, "", noSigner(), retries(1)},
		{"unread-signature-bundle-then-absent", "", s.signed, []httpRoute{answers(bundle, 503)}, []httpRoute{answers(bundle, 404)}, "", noSigner(), retries(2)},

		// A signature verifies, whatever else was unread: the build is signed.
		{"unread-listing-fallback-tag-signed", "", s.signed, []httpRoute{answers(api(s.signed), 503)}, nil, "", signedBy(testKey), retries(1)},
		{"unread-listing-second-base-signed", "", s.signed, listing(s.signed, 503, 503), []httpRoute{}, "", signedBy(testKey), retries(1)},
		{"unread-signature-beside-a-valid-one", "", both, []httpRoute{answers(signature(both), 403)}, nil, "", signedBy(testKey), retries(0)},
	} {
		c := s.scripted(u.id, u.cache, u.art, true, u.primary, u.second)
		c.Expect.Sleeps = u.sleeps
		switch {
		case u.code != "":
			c.refuses(u.code, "")
			c.noLayer(u.art)
			if u.cache != "" {
				c.intact(u.art)
			}
		case *u.signer == nil:
			warnings := []string{C.Texts.WarningUnsigned}
			if len(s.tree.referrersOf[u.art.ManifestDesc.Digest]) == 0 {
				warnings = statusUnread(u.art, warnings...)
			}
			c.serves(u.art, u.signer, warnings...)
		case notChecked[u.id] != "" && revocationCorpus():
			c.serves(u.art, u.signer, notCheckedWarning(u.art.ManifestDesc.Digest)+notChecked[u.id])
		default:
			c.serves(u.art, u.signer)
		}
		s.add(c)
	}
}

// secondBase: both bases serve the build, and only the second gives what the
// signature lookup asks for (§4). An answer that cannot be used sends the
// lookup on to the next base, whether or not the call allows an unsigned build,
// so the build is signed. Wrong bytes do not: that signature is passed over,
// and under allow-unsigned it was never read. Wherever a case is about the
// listing, the second base has no fallback tag, so its referrers API is what
// answers.
func (s *signerCases) secondBase() {
	art := s.signed
	noTag := []httpRoute{answers(listingTag(art), 404)}
	bundle := func(status int, body ...string) []httpRoute {
		return []httpRoute{answers("blobs/"+art.BundleDigest, status, body...)}
	}
	for _, b := range []struct {
		id              string
		primary, second []httpRoute
	}{
		{"listing-absent", []httpRoute{answers(listingAPI(art), 404), answers(listingTag(art), 404)}, noTag},
		{"listing-empty", emptyListing(art), noTag},
		{"bundle-forbidden", bundle(403), []httpRoute{}},
		{"bundle-absent", bundle(404), []httpRoute{}},
		{"bundle-unauthorized", bundle(401), []httpRoute{}},
	} {
		for _, allow := range []bool{false, true} {
			c := s.scripted("second-base-signed-"+b.id, "", art, allow, b.primary, b.second)
			c.Expect.Sleeps = retries(0)
			c.serves(art, signedBy(testKey))
			s.add(c)
		}
	}

	// The bundle a lock pins is asked for the same way.
	c := s.scripted("second-base-signed-frozen-bundle-forbidden", "", art, false, bundle(403), []httpRoute{})
	c.Request.Frozen = true
	c.Setup.Lock = strp("signer-signed")
	c.Expect.Sleeps = retries(0)
	c.serves(art, signedBy(testKey))
	s.add(c)

	// The first base's bytes are the same bundle spelled another way.
	for _, allow := range []bool{false, true} {
		c := s.scripted("second-base-signed-bundle-wrong-bytes", "", art, allow, bundle(200, respelledBundle(s.tree, art.BundleDigest)), []httpRoute{})
		c.Expect.Sleeps = retries(0)
		if allow {
			c.refuses("CHTYPES_ARTIFACT_CORRUPT", "")
		} else {
			c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", "")
		}
		c.noLayer(art)
		s.add(c)
	}

	// A base that refuses the listing (401, 403) is named, whether the call fails
	// for want of a signature or goes on unsigned because another base said that
	// there is none: the first refused request, as its scheme, host and path.
	refused := func(id string, a PlatformArtifact, allow bool, path string, code int, primary, second []httpRoute) {
		c := s.scripted(id, "", a, allow, primary, second)
		said := "/v2/s-" + c.ID + strings.TrimPrefix(repositoryRoute, "/v2") + path + " answered " + itoa(code)
		c.Expect.Sleeps = retries(0)
		if allow {
			c.serves(a, noSigner(), statusUnread(a, C.Texts.WarningUnsigned)...)
			c.Expect.Warnings = append(c.Expect.Warnings, listingRefused, said)
		} else {
			c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", said)
			c.noLayer(a)
		}
		s.add(c)
	}
	for _, code := range []int{401, 403} {
		id := "listing-refused-" + itoa(code)
		refused(id, art, false, listingAPI(art), code, []httpRoute{answers(listingAPI(art), code), answers(listingTag(art), code)}, nil)
		refused(id+"-before-an-answer", s.unsigned, true, listingAPI(s.unsigned), code,
			[]httpRoute{answers(listingAPI(s.unsigned), code), answers(listingTag(s.unsigned), code)}, []httpRoute{})
	}
	refused("listing-refused-fallback-tag", art, false, listingTag(art), 403,
		[]httpRoute{namesNothing(listingAPI(art)), answers(listingTag(art), 403)}, nil)
	// It is named once a call: the first refused request, not the next one of the
	// same base, nor one of another base that refuses too.
	once := func(id string, a PlatformArtifact, allow bool, primary, second []httpRoute) {
		refused(id, a, allow, listingAPI(a), 401, primary, second)
		s.cases[len(s.cases)-1].Expect.ContentExcludes = []string{" answered 403"}
		if allow {
			// The sentence ends the warning, which is the same in every binding.
			c := &s.cases[len(s.cases)-1]
			c.Expect.ContentExcludes = append(c.Expect.ContentExcludes, "answered 401 ", "answered 401.", "answered 401;", "answered 401:", "answered 401,")
		}
	}
	once("listing-refused-by-both-bases", art, false,
		[]httpRoute{answers(listingAPI(art), 401), answers(listingTag(art), 401)}, []httpRoute{answers(listingAPI(art), 403), answers(listingTag(art), 403)})
	once("listing-refused-twice-before-an-answer", s.unsigned, true,
		[]httpRoute{answers(listingAPI(s.unsigned), 401), answers(listingTag(s.unsigned), 403)}, []httpRoute{})

	// chtypes resolve asks the same question.
	c = s.scripted("resolve-build-second-base-signed-listing-empty", "", art, false, emptyListing(art), noTag)
	c.Expect.Sleeps = retries(0)
	c.Expect.Resolutions = []Resolution{resolutionOf(art)}
	c.Expect.WarningsMax = intp(0)
	c.noLayer(art)
	s.add(c)
}

// unreadResolve: the same question when chtypes resolve asks it.
func (s *signerCases) unreadResolve() {
	c := s.scripted("resolve-build-unread-listing", "", s.signed, true, []httpRoute{answers(listingAPI(s.signed), 503), answers(listingTag(s.signed), 503)}, nil)
	c.refuses("CHTYPES_SOURCE_UNREACHABLE", "")
	c.Expect.Sleeps = retries(2)
	c.noLayer(s.signed)
	s.add(c)
}

// untrustedLocks: a lock never pins an unsigned build for the platform it is
// written on (§6), whether the build is fetched or already installed, and a
// platform whose signature cannot be read is not one without (§4). Each case
// starts with a lock of another request, which the refused call leaves as it
// was.
func (s *signerCases) untrustedLocks() {
	const before = "signer-lock-before"
	lock := Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{"linux-arm64"},
		Requests: map[string]map[string]LockPin{"26.16": {"linux-arm64": pinFor(s.offered, s.offered.BundleDigest, "")}}}
	putInputLock(s.fs, before, lock)
	putExpectedLock(s.fs, before, lock)
	newCase := func(id, cache, spelling string, transports ...string) Case {
		c := s.newCase(id, cache, spelling, true, transports...)
		c.Request.LockWrite = true
		c.Setup.Lock = strp(before)
		c.Expect.LockAfter = strp(before)
		return c
	}
	const message = "--lock: no trusted signature covers the build for linux-arm64, and a lock never pins an unsigned build"
	for _, l := range []struct {
		id, cache string
		art       PlatformArtifact
	}{
		{"lock-no-signer-allow-unsigned", "", s.unsigned},
		{"lock-entry-no-signer-allow-unsigned", "no-signer", s.unsigned},
		{"lock-other-signer-allow-unsigned", "", s.otherSigned},
	} {
		c := newCase(l.id, l.cache, l.art.Predicate.ClickHouseVersion)
		c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", message)
		c.noLayer(l.art)
		if l.cache != "" {
			c.intact(l.art)
		}
		s.add(c)
	}

	// Two platforms, both signed, and the other one's listing unread.
	arts := buildIndexForPlatforms(s.tree, "26.18.8.1", "20261808.000001", "lts", "26.18.8.1", []string{"linux-amd64", "linux-arm64"})
	other := arts["linux-amd64"].ManifestDesc.Digest
	const id = "lock-unread-listing-other-platform-allow-unsigned"
	s.fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: s.tree.Name, SecondOriginRoutes: []httpRoute{},
		Routes: []httpRoute{answers("referrers/"+other, 503), answers("manifests/sha256-"+digestHexPart(other), 503)}}))
	c := newCase(id, "", "26.18.8.1", "http")
	c.HTTPScript = strp(id)
	c.refuses("CHTYPES_SOURCE_UNREACHABLE", "")
	c.Expect.Sleeps = retries(2)
	s.add(c)
}

// configSize: the config blob that stands in for the signed predicate (§4) is
// refused by the size its descriptor names, before it is requested.
func (s *signerCases) configSize() {
	size := C.Limits.ManifestBytes + 1
	art := s.build(s.tree, "26.18.4.1", "large-config", testKey, ArtifactOptions{SkipSigning: true, ConfigDeclaredSize: size})
	s.tag("26.18.4.1", art)
	c := s.newCase("unsigned-config-declared-size-over-cap", "", "26.18.4.1", true)
	c.refuses("CHTYPES_ARTIFACT_CORRUPT", fmt.Sprintf("config blob %s's descriptor names %d bytes, over the %d-byte cap", art.ConfigDesc.Digest, size, C.Limits.ManifestBytes))
	c.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + art.ConfigDesc.Digest}
	c.noLayer(art)
	s.add(c)
}

// storedRevocations: the stored revocation of a build whose entries differ in
// who signed them ("Build-level revocation", "The stored record"). Whichever
// root holds it, and whatever the record beside it says, it is checked against
// the build that would answer, and refuses that build. The registry lists none
// of these revocations.
func (s *signerCases) storedRevocations() {
	const spelling = "26.18.6.1"
	art := s.build(s.tree, spelling, "signed", testKey, signedOnly)
	s.tag(spelling, art)
	s.build(s.unwritten, spelling, "signed", testKey, signedOnly)
	adv := advisoryN(20, "over-accept", "20261019.000020")
	revocation, verifies := attachRevocation(s.unwritten, art, adv, revocationVariant{})
	_, doesNot := attachRevocation(s.unwritten, art, adv, revocationVariant{key: &otherKey})

	entry := func(l *Layout, record recordDoc, revocation string) {
		installedEntry(l, art, s.library(art, "signed"), canonicalJSON(record))
		if revocation != "" {
			l.AddFile(unpackedPath(art, C.Cache.RevocationRecord), mustGetBlob(s.unwritten, revocation))
		}
	}
	anotherBuild := noSignerRecord(art, nil)
	anotherBuild.Build = "20261806.999999"
	anotherBuild.Predicate.Build = anotherBuild.Build

	l := s.layout("revoked-no-signer-preseeded")
	copyArtifactIntoLayout(l, s.tree, art, spelling)
	entry(l, noSignerRecord(art, nil), verifies)
	copyArtifactIntoLayout(s.layout("revocable-preseeded"), s.tree, art, spelling)
	entry(s.layout("revoked-no-signer"), noSignerRecord(art, nil), verifies)
	entry(s.layout("revocation-unverifiable"), noSignerRecord(art, nil), doesNot)
	entry(s.layout("revocable-signed"), signedRecord(s.tree, art, testKey), "")
	entry(s.layout("revoked-another-build"), anotherBuild, verifies)

	s.lock("signer-revocable", art, art.BundleDigest)
	entryIntact := func(c *Case) { c.intact(art) }
	kept := []StoredRevocation{{Manifest: art.ManifestDesc.Digest, Bundle: verifies}}
	for _, r := range []struct {
		id, cache, system string
		online            bool
		warning           string // set: the build is served, with this warning
		stored            []StoredRevocation
		edit              func(c *Case) // nil, or what else the case asks for
	}{
		// The untrusted entry holds it, and the layout holds the signed build's
		// blobs; then the same with the entry in a system directory.
		{"revoked-entry-no-signer-preseeded-offline", "revoked-no-signer-preseeded", "", false, "", kept, nil},
		{"revoked-system-dir-preseeded-offline", "revocable-preseeded", "revoked-no-signer", false, "", nil, nil},
		// The control: a stored revocation that does not verify refuses nothing.
		{"revocation-unverifiable-system-dir-preseeded-offline", "revocable-preseeded", "revocation-unverifiable", false,
			"for manifest " + art.ManifestDesc.Digest + " does not verify and is ignored", nil, nil},
		// A trusted install, and the revocation in a system directory alone,
		// beside a record of the same build, then beside a record of another.
		// It refuses the install and is never copied into its entry.
		{"revoked-system-dir-entry-signed-offline", "revocable-signed", "revoked-no-signer", false, "", nil, entryIntact},
		{"revoked-system-dir-another-build-entry-signed-offline", "revocable-signed", "revoked-another-build", false, "", nil, entryIntact},
		{"revoked-system-dir-entry-signed-allow-revoked-offline", "revocable-signed", "revoked-no-signer", false,
			"chtypes: allowing a revoked build: " + revokedMessage(art, adv), nil, func(c *Case) {
				c.Request.AllowRevoked = true
				entryIntact(c)
			}},
		// Online: the signature verifies, the registry lists no revocation, and
		// the stored one refuses the build before its layer is requested.
		{"revoked-entry-no-signer-online", "revoked-no-signer", "", true, "", kept, nil},
		// The same from a lock's pin, nothing in the cache.
		{"frozen-revoked-system-dir", "", "revoked-no-signer", true, "", nil, func(c *Case) {
			c.Request.Frozen = true
			c.Setup.Lock = strp("signer-revocable")
		}},
	} {
		c := s.newCase(r.id, r.cache, spelling, false)
		if r.system != "" {
			c.Setup.SystemDirs = []string{"signer-" + r.system}
		}
		if r.online {
			c.noLayer(art)
		} else {
			c.offline()
		}
		if r.warning != "" {
			c.serves(art, signedBy(testKey), r.warning)
		} else {
			c.refuses("CHTYPES_ARTIFACT_REVOKED", revokedMessage(art, adv))
		}
		if r.stored != nil {
			c.Expect.StoredRevocations = r.stored
		}
		if r.edit != nil {
			r.edit(&c)
		}
		s.add(c)
	}

	// A trusted install, online, whose revocation only the second base lists:
	// the first answers with a listing that names nothing. The check finds it,
	// refuses the install and stores it.
	listed := s.unwritten.referrersOf[art.ManifestDesc.Digest]
	if listed[1].Digest != revocation {
		panic("genfixtures: the revocation is not the second referrer")
	}
	c := s.scripted("second-base-revocation-listing-empty", "revocable-signed", art, false, emptyListing(art), []httpRoute{
		answers(listingAPI(art), 200, string(canonicalJSON(Referrers{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: listed[:2]}))),
		answers(listingTag(art), 404),
		answers("manifests/"+revocation, 200, string(mustGetManifest(s.unwritten, revocation))),
		answers("blobs/"+verifies, 200, string(mustGetBlob(s.unwritten, verifies))),
	})
	c.Expect.Sleeps = retries(0)
	c.refuses("CHTYPES_ARTIFACT_REVOKED", revokedMessage(art, adv))
	c.Expect.StoredRevocations = kept
	c.noLayer(art)
	s.add(c)

	// A stored revocation decides before the listed ones are read: one of those
	// that cannot be read, where the call requires the check, changes nothing.
	for _, r := range []struct{ id, cache, system string }{
		{"revoked-entry-no-signer-listed-unread-check-required", "revoked-no-signer", ""},
		{"frozen-revoked-system-dir-listed-unread-check-required", "", "revoked-no-signer"},
	} {
		c := s.scripted(r.id, r.cache, art, false, []httpRoute{
			answers(listingAPI(art), 200, string(canonicalJSON(Referrers{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: listed[:2]}))),
			answers("manifests/"+revocation, 403),
		}, nil)
		c.Request.RequireRevocationCheck = true
		c.Expect.Sleeps = retries(0)
		c.refuses("CHTYPES_ARTIFACT_REVOKED", revokedMessage(art, adv))
		c.noLayer(art)
		if r.system == "" {
			c.Expect.StoredRevocations = kept
		} else {
			c.Request.Frozen = true
			c.Setup.Lock = strp("signer-revocable")
			c.Setup.SystemDirs = []string{"signer-" + r.system}
		}
		s.add(c)
	}
}
