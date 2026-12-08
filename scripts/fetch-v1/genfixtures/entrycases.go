package main

import (
	"crypto/sha256"
	"encoding/hex"
)

// entrycases.go — an installed entry under the trust policy of the call that
// wants it (docs/guides/fetch-v1.md §1, "The cache"). A cached entry is served
// to a call only if that call's own trust list holds the signer its record
// names, or the call allows unsigned artifacts, with the unsigned warning
// every time. A record that names no signer and a record that names a signer
// the call does not trust are the same case. Online such an entry counts as
// not installed; offline and in the installed lookup it is skipped, and when
// nothing else answers the call is CHTYPES_ARTIFACT_UNTRUSTED, saying which
// kind of entry was not used.
//
// The tree "entry-policy" holds three linux-arm64 builds, each under its own
// exact version tag: one with no signature referrer, one signed by the
// fixture test key, one signed by the fixture other key. The layouts preseed
// a cache with an installed entry of one of them:
//
//   - entry-no-signer: the unsigned build, its record naming no signer
//     (signed_by and both bundle digests null);
//   - entry-other-signer: the build the other key signed, its record naming
//     the other key;
//   - entry-no-signer-other-bytes: the build the test key signed, its record
//     naming no signer and its library holding other bytes, which the record
//     describes. A call under which the signature verifies installs the build
//     again from the layer the signature covers.
//
// It also carries the untrusted message's hint, asserted once per corpus;
// a lock pinning the build the other key signed, under a call that trusts the
// test key and allows unsigned artifacts: a lock pins a signed bundle, so the
// allowance does not apply and the pin is refused, online and offline; and
// under ABI 2 the production generation-2 channel's handling of
// CHTYPES_ALLOW_UNSIGNED: not read, so an artifact no trusted signature covers
// is refused whatever the variable says.

const (
	entryTree          = "entry-policy"
	entryUnsignedTag   = "26.8.21.1"
	entryTestSignedTag = "26.8.22.1"
	entryOtherTag      = "26.8.23.1"

	entryNoSignatureDetail = "an entry installed without a signature was not used"
	entryNotTrustedDetail  = "an entry whose signer this call does not trust was not used"
	// The hint an untrusted message ends with on a channel that honors the
	// unsigned allowance (spec/fetch-v1/constants.json, hints.allow_unsigned).
	entryAllowUnsignedHint = "to use it unsigned anyway, pass --allow-unsigned or set the call's allow-unsigned option"
	entryAllowUnsignedVar  = "CHTYPES_ALLOW_UNSIGNED"
)

func buildEntryPolicyCases(fs *FileSet) []Case {
	tree := NewTree(entryTree)
	tag := func(art PlatformArtifact) {
		tree.PutManifest(art.Predicate.ClickHouseVersion, ociIndexMediaType, artifactIndexBytes(tree, art))
	}
	unsigned := buildPlatformArtifact(tree, testKey, "linux-arm64", entryUnsignedTag, "20260821.000001", "lts",
		ArtifactOptions{SkipSigning: true, LibraryContentSeed: "entry-policy-unsigned"})
	testSigned := buildPlatformArtifact(tree, testKey, "linux-arm64", entryTestSignedTag, "20260822.000001", "lts",
		ArtifactOptions{LibraryContentSeed: "entry-policy-test-signed"})
	otherSigned := buildPlatformArtifact(tree, otherKey, "linux-arm64", entryOtherTag, "20260823.000001", "lts",
		ArtifactOptions{LibraryContentSeed: "entry-policy-other-signed"})
	tag(unsigned)
	tag(testSigned)
	tag(otherSigned)

	// The layouts.
	noSigner := NewLayout("entry-no-signer")
	noSigner.AddFile(unpackedPath(unsigned, unsigned.Predicate.Library), fakeLibraryContent("entry-policy-unsigned"))
	noSigner.AddFile(unpackedPath(unsigned, "verified.json"), canonicalJSON(entryNoSignerRecord(unsigned, nil)))

	otherRecord := canonicalRecordFor(tree, otherSigned)
	otherID := otherKey.KeyID
	otherRecord.SignedBy = &otherID
	otherSigner := NewLayout("entry-other-signer")
	otherSigner.AddFile(unpackedPath(otherSigned, otherSigned.Predicate.Library), fakeLibraryContent("entry-policy-other-signed"))
	otherSigner.AddFile(unpackedPath(otherSigned, "verified.json"), canonicalJSON(otherRecord))

	otherBytes := fakeLibraryContent("entry-policy-other-bytes")
	noSignerOtherBytes := NewLayout("entry-no-signer-other-bytes")
	noSignerOtherBytes.AddFile(unpackedPath(testSigned, testSigned.Predicate.Library), otherBytes)
	noSignerOtherBytes.AddFile(unpackedPath(testSigned, "verified.json"), canonicalJSON(entryNoSignerRecord(testSigned, otherBytes)))

	putInputLock(fs, "entry-other-signer", Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{"linux-arm64"},
		Requests: map[string]map[string]LockPin{entryOtherTag: {"linux-arm64": pinFor(otherSigned, otherSigned.BundleDigest, "")}}})

	flushTrees(fs, tree)
	noSigner.Flush(fs)
	otherSigner.Flush(fs)
	noSignerOtherBytes.Flush(fs)

	served := func(c *Case, art PlatformArtifact) {
		c.Expect.OK = true
		c.Expect.Version = strp(art.Predicate.ClickHouseVersion)
		c.Expect.Build = strp(art.Predicate.Build)
		c.Expect.Manifest = strp(art.ManifestDesc.Digest)
		c.Expect.LibrarySHA256 = strp(art.Predicate.LibrarySHA256)
	}
	refused := func(c *Case, detail string) {
		c.Expect.OK = false
		c.Expect.Code = strp("CHTYPES_ARTIFACT_UNTRUSTED")
		if detail != "" {
			c.Expect.MessageContains = strp(detail)
		}
	}
	offline := func(c *Case) {
		c.Request.Offline = true
		c.Expect.Requests.Max = intp(0)
	}
	var cases []Case

	// --- an installed entry with no signer -----------------------------------
	c := newCase("entry-no-signer-online-refused", entryTree, "file", "http")
	c.Request.Spelling = entryUnsignedTag
	c.Setup.Cache = "entry-no-signer"
	refused(&c, "")
	c.Expect.RecordsIntact = []string{unsigned.ManifestDesc.Digest}
	cases = append(cases, c)

	c = newCase("entry-no-signer-offline-refused", entryTree, "file", "http")
	c.Request.Spelling = entryUnsignedTag
	c.Setup.Cache = "entry-no-signer"
	offline(&c)
	refused(&c, entryNoSignatureDetail)
	c.Expect.RecordsIntact = []string{unsigned.ManifestDesc.Digest}
	cases = append(cases, c)

	c = newCase("resolve-installed-entry-no-signer-refused", entryTree, "file", "http")
	c.Request.Spelling = entryUnsignedTag
	c.Setup.Cache = "entry-no-signer"
	offline(&c)
	refused(&c, entryNoSignatureDetail)
	c.Expect.RecordsIntact = []string{unsigned.ManifestDesc.Digest}
	cases = append(cases, c)

	c = newCase("entry-no-signer-online-allow-unsigned", entryTree, "file", "http")
	c.Request.Spelling = entryUnsignedTag
	c.Request.AllowUnsigned = true
	c.Setup.Cache = "entry-no-signer"
	served(&c, unsigned)
	c.Expect.Warnings = []string{"unsigned"}
	c.Expect.RecordsIntact = []string{unsigned.ManifestDesc.Digest}
	cases = append(cases, c)

	c = newCase("entry-no-signer-offline-allow-unsigned", entryTree, "file", "http")
	c.Request.Spelling = entryUnsignedTag
	c.Request.AllowUnsigned = true
	c.Setup.Cache = "entry-no-signer"
	offline(&c)
	served(&c, unsigned)
	c.Expect.Warnings = []string{"unsigned"}
	c.Expect.RecordsIntact = []string{unsigned.ManifestDesc.Digest}
	cases = append(cases, c)

	c = newCase("resolve-installed-entry-no-signer-allow-unsigned", entryTree, "file", "http")
	c.Request.Spelling = entryUnsignedTag
	c.Request.AllowUnsigned = true
	c.Setup.Cache = "entry-no-signer"
	offline(&c)
	served(&c, unsigned)
	c.Expect.Warnings = []string{"unsigned"}
	c.Expect.RecordsIntact = []string{unsigned.ManifestDesc.Digest}
	cases = append(cases, c)

	// --- an installed entry whose record names the other key, under a call
	// that trusts the test key -------------------------------------------------
	c = newCase("entry-other-signer-online-refused", entryTree, "file", "http")
	c.Request.Spelling = entryOtherTag
	c.Setup.Cache = "entry-other-signer"
	refused(&c, "")
	c.Expect.RecordsIntact = []string{otherSigned.ManifestDesc.Digest}
	cases = append(cases, c)

	c = newCase("entry-other-signer-offline-refused", entryTree, "file", "http")
	c.Request.Spelling = entryOtherTag
	c.Setup.Cache = "entry-other-signer"
	offline(&c)
	refused(&c, entryNotTrustedDetail)
	c.Expect.RecordsIntact = []string{otherSigned.ManifestDesc.Digest}
	cases = append(cases, c)

	c = newCase("resolve-installed-entry-other-signer-refused", entryTree, "file", "http")
	c.Request.Spelling = entryOtherTag
	c.Setup.Cache = "entry-other-signer"
	offline(&c)
	refused(&c, entryNotTrustedDetail)
	c.Expect.RecordsIntact = []string{otherSigned.ManifestDesc.Digest}
	cases = append(cases, c)

	// The controls: the same entry, under a call whose trust list is the other
	// key alone (the release list replaced by CHTYPES_TRUSTED_KEYS), is served
	// with no warning.
	otherHex := hex.EncodeToString(otherKey.Public)
	c = newCase("entry-other-signer-offline-trusted", entryTree, "file", "http")
	c.Request.Spelling = entryOtherTag
	c.Request.Trust = "release"
	c.Env["CHTYPES_TRUSTED_KEYS"] = otherHex
	c.Setup.Cache = "entry-other-signer"
	offline(&c)
	served(&c, otherSigned)
	c.Expect.WarningsMax = intp(0)
	c.Expect.RecordsIntact = []string{otherSigned.ManifestDesc.Digest}
	cases = append(cases, c)

	c = newCase("resolve-installed-entry-other-signer-trusted", entryTree, "file", "http")
	c.Request.Spelling = entryOtherTag
	c.Request.Trust = "release"
	c.Env["CHTYPES_TRUSTED_KEYS"] = otherHex
	c.Setup.Cache = "entry-other-signer"
	offline(&c)
	served(&c, otherSigned)
	c.Expect.WarningsMax = intp(0)
	c.Expect.RecordsIntact = []string{otherSigned.ManifestDesc.Digest}
	cases = append(cases, c)

	// --- online, an entry with no signer whose signature now verifies: the
	// call succeeds, with the library the signature covers ---------------------
	c = newCase("entry-no-signer-signature-verifies-online", entryTree, "file", "http")
	c.Request.Spelling = entryTestSignedTag
	c.Setup.Cache = "entry-no-signer-other-bytes"
	served(&c, testSigned)
	cases = append(cases, c)

	// --- the untrusted message names the flag and the option, never the
	// variable --------------------------------------------------------------
	c = newCase("untrusted-message-names-the-flag", entryTree, "file", "http")
	c.Request.Spelling = entryUnsignedTag
	refused(&c, entryAllowUnsignedHint)
	c.Expect.MessageExcludes = []string{entryAllowUnsignedVar}
	cases = append(cases, c)

	// --- a lock pins a signed bundle: the unsigned allowance never applies to
	// it --------------------------------------------------------------------
	c = newCase("frozen-pin-not-verifying-allow-unsigned", entryTree, "file", "http")
	c.Request.Spelling = entryOtherTag
	c.Request.Frozen = true
	c.Request.AllowUnsigned = true
	c.Setup.Lock = strp("entry-other-signer")
	refused(&c, "")
	c.Expect.MessageExcludes = []string{entryAllowUnsignedVar, "--allow-unsigned"}
	cases = append(cases, c)

	c = newCase("frozen-offline-pin-other-signer-allow-unsigned", entryTree, "file", "http")
	c.Request.Spelling = entryOtherTag
	c.Request.Frozen = true
	c.Request.AllowUnsigned = true
	c.Setup.Lock = strp("entry-other-signer")
	c.Setup.Cache = "entry-other-signer"
	offline(&c)
	refused(&c, entryNotTrustedDetail)
	c.Expect.RecordsIntact = []string{otherSigned.ManifestDesc.Digest}
	cases = append(cases, c)

	// --- ABI 2: the production generation-2 channel does not read
	// CHTYPES_ALLOW_UNSIGNED -------------------------------------------------
	if fixtureABI == 2 {
		c = newCase("env-allow-unsigned-not-read", entryTree, "file", "http")
		c.Request.Spelling = entryUnsignedTag
		c.Env[entryAllowUnsignedVar] = "1"
		refused(&c, entryAllowUnsignedHint)
		c.Expect.MessageExcludes = []string{entryAllowUnsignedVar}
		cases = append(cases, c)
	}
	return cases
}

// entryNoSignerRecord is the record of an install that verified no
// signature: the canonical members, with signed_by and both bundle digests
// null. With library, the record describes those bytes instead of the
// artifact's own library.
func entryNoSignerRecord(art PlatformArtifact, library []byte) recordDoc {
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
		Digests: recordDigestsDoc{
			Manifest: art.ManifestDesc.Digest,
			Layer:    art.LayerDesc.Digest,
		},
		Predicate: art.Predicate,
	}
	if library != nil {
		sum := sha256.Sum256(library)
		doc.LibrarySHA256 = hex.EncodeToString(sum[:])
		doc.LibraryBytes = int64(len(library))
	}
	return doc
}
