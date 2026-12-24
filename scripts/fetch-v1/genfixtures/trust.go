package main

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"strconv"
	"strings"
)

// trust.go — §4's trust case group: one tree, "trust", with one tag per
// scenario (docs/guides/fetch-v1.md §4). Each scenario builds its own
// platform manifest so referrer sets never collide between cases. A second
// tree, "trust-referrers", holds the cases about referrers beside the valid
// signature bundle (buildTrustReferrerCases), and a third,
// "trust-referrers-refused", the cases about referrers that expect a refusal
// (buildTrustReferrerRefusedCases). "trust-signature-cap" holds the case of an
// envelope over dsse.max_signatures (buildTrustSignatureCapCases), and
// "trust-referrers-layer-type" the case of a bundle under another layer media
// type (buildTrustLayerTypeCases). "trust-repeated-key" holds the cases of a
// bundle whose JSON carries one key twice (buildTrustRepeatedKeyCases).

// The warnings an allow-unsigned call returns, exactly as every binding words
// them. The runners match an expected warning by substring, so a case also
// pins the count with warnings_max.
const (
	// warnUnsignedReferrer: a platform manifest with no verified signature
	// (ensure, and one per platform for resolve).
	warnUnsignedReferrer = "chtypes: no referrer signature verified under a trusted key; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
	// warnUnsignedLocked: the bundle a lock pins does not verify (--frozen,
	// or an ensure that follows a lock).
	warnUnsignedLocked = "chtypes: the locked bundle is unsigned or untrusted; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
	// warnUnsignedSigned: a signed fetch (goldens, fixtures) with no verified
	// signature.
	warnUnsignedSigned = "chtypes: no signature found; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
)

func buildTrustCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("trust")

	mk := func(seed string) (PlatformArtifact, string) {
		// A manifest with NO referrer yet — callers attach exactly the
		// referrer(s) their scenario needs.
		art := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.1."+seed, "20260801.0000"+seed+"0", "lts",
			ArtifactOptions{SkipSigning: true, LibraryContentSeed: "trust-" + seed})
		return art, art.ManifestDesc.Digest
	}
	statementFor := func(art PlatformArtifact, predicateType string, predicate any) []byte {
		subjectName := libraryNameFor(art.PlatformKey) + "-" + art.PlatformKey + ".tar.zst"
		return buildStatement(subjectName, digestHexPart(art.LayerDesc.Digest), predicateType, predicate)
	}

	addCase := func(id string, art PlatformArtifact, tag string, ok bool, code string, warn ...string) Case {
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase(id, "trust", "file", "http")
		c.Request.Spelling = tag
		c.Expect.OK = ok
		if ok {
			c.Expect.Version = strp(art.Predicate.ClickHouseVersion)
			c.Expect.Build = strp(art.Predicate.Build)
			c.Expect.Manifest = strp(art.ManifestDesc.Digest)
			c.Expect.LibrarySHA256 = strp(art.Predicate.LibrarySHA256)
			c.Expect.SignedBy = signedBy(testKey)
		} else {
			c.Expect.Code = strp(code)
		}
		if len(warn) > 0 {
			c.Expect.Warnings = warn
		}
		return c
	}

	// untrusted-key: valid signature, wrong (untrusted) key.
	art1, _ := mk("1")
	st1 := statementFor(art1, C.PredicateTypes.Artifact, art1.Predicate)
	attachSignatureReferrer(tree, art1.ManifestDesc, signBundle(otherKey.KeyID, otherKey.Private, st1))
	cases = append(cases, addCase("untrusted-key", art1, "t-untrusted-key", false, "CHTYPES_ARTIFACT_UNTRUSTED"))

	// bad-signature: correct hint, corrupted signature bytes.
	art2, _ := mk("2")
	st2 := statementFor(art2, C.PredicateTypes.Artifact, art2.Predicate)
	attachSignatureReferrer(tree, art2.ManifestDesc, signBundleCorruptSignature(testKey.KeyID, testKey.Private, st2))
	cases = append(cases, addCase("bad-signature", art2, "t-bad-signature", false, "CHTYPES_ARTIFACT_UNTRUSTED"))

	// subject-not-layer: statement subject is the CONFIG digest, not the layer's.
	art3, _ := mk("3")
	subjectName3 := libraryNameFor(art3.PlatformKey) + "-" + art3.PlatformKey + ".tar.zst"
	st3 := buildStatement(subjectName3, digestHexPart(art3.ConfigDesc.Digest), C.PredicateTypes.Artifact, art3.Predicate)
	attachSignatureReferrer(tree, art3.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st3))
	cases = append(cases, addCase("subject-not-layer", art3, "t-subject-not-layer", false, "CHTYPES_ARTIFACT_CORRUPT"))

	// predicate-wrong-platform: predicate says linux/amd64, request is linux-arm64.
	art4, _ := mk("4")
	pred4 := art4.Predicate
	pred4.OS, pred4.Arch = "linux", "amd64"
	st4 := statementFor(art4, C.PredicateTypes.Artifact, pred4)
	attachSignatureReferrer(tree, art4.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st4))
	cases = append(cases, addCase("predicate-wrong-platform", art4, "t-wrong-platform", false, "CHTYPES_ARTIFACT_CORRUPT"))

	// predicate-wrong-version: requested under the artifact's OWN real
	// version tag ("26.8.1.5"), while the signed predicate claims a
	// different version ("26.7.1.1") — outside the request entirely, so
	// §4's "lies within (or equals) the request" check has two real
	// version numbers to compare and genuinely fires CORRUPT.
	//
	// Originally requested under the symbolic tag "t-wrong-version", which
	// is not a version spelling at all: §4's check had nothing to compare
	// the predicate against, so a correct client returned ok (measured by
	// the Go and Python fetch lanes against cases.json on v1, 2026-10-02).
	// PM ruling: fix the fixture, not the spec — do not add a
	// config-vs-predicate cross-check that §4 does not call for.
	art5, _ := mk("5")
	realVersion5 := art5.Predicate.ClickHouseVersion // "26.8.1.5", before the override below
	pred5 := art5.Predicate
	pred5.ClickHouseVersion = "26.7.1.1"
	pred5.ClickHouseMinor = "26.7"
	st5 := statementFor(art5, C.PredicateTypes.Artifact, pred5)
	attachSignatureReferrer(tree, art5.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st5))
	wrongVersionCase := addCase("predicate-wrong-version", art5, realVersion5, false, "CHTYPES_ARTIFACT_CORRUPT")
	mustCompareTwoRealVersions("predicate-wrong-version", wrongVersionCase.Request.Spelling, pred5.ClickHouseVersion)
	cases = append(cases, wrongVersionCase)

	// predicate-abi-revision-not-abi: the statement carries "abi_revision"
	// (v0's key) instead of "abi" — built as a raw map, not the Predicate
	// struct, specifically so the "abi" key is genuinely absent.
	art6, _ := mk("6")
	pred6 := predicateAsMap(art6.Predicate)
	delete(pred6, "abi")
	pred6["abi_revision"] = 1
	st6 := statementFor(art6, C.PredicateTypes.Artifact, pred6)
	attachSignatureReferrer(tree, art6.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st6))
	cases = append(cases, addCase("predicate-abi-revision-not-abi", art6, "t-abi-revision", false, "CHTYPES_ARTIFACT_CORRUPT"))

	// predicate-type-wrong: predicateType names the GOLDENS type, not artifact's.
	art7, _ := mk("7")
	st7 := statementFor(art7, C.PredicateTypes.Goldens, art7.Predicate)
	attachSignatureReferrer(tree, art7.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st7))
	cases = append(cases, addCase("predicate-type-wrong", art7, "t-predicate-type", false, "CHTYPES_ARTIFACT_CORRUPT"))

	// statement-duplicate-key: a duplicate "_type" member in the raw JSON.
	art8, _ := mk("8")
	st8 := injectDuplicateTopLevelKey(statementFor(art8, C.PredicateTypes.Artifact, art8.Predicate))
	attachSignatureReferrer(tree, art8.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st8))
	cases = append(cases, addCase("statement-duplicate-key", art8, "t-dup-key", false, "CHTYPES_ARTIFACT_CORRUPT"))

	// multiple-referrers-one-valid: one bundle with a corrupted signature,
	// one normal valid bundle — the client accepts as soon as ANY referrer
	// of the signature artifactType verifies.
	art9, _ := mk("9")
	st9 := statementFor(art9, C.PredicateTypes.Artifact, art9.Predicate)
	attachSignatureReferrer(tree, art9.ManifestDesc, signBundleCorruptSignature(testKey.KeyID, testKey.Private, st9))
	attachSignatureReferrer(tree, art9.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st9))
	cases = append(cases, addCase("multiple-referrers-one-valid", art9, "t-multi-referrer", true, ""))

	// hint-names-unknown-key-but-valid: the hint is garbage, the signature
	// itself verifies under a trusted key the client checks regardless.
	art10, _ := mk("10")
	st10 := statementFor(art10, C.PredicateTypes.Artifact, art10.Predicate)
	attachSignatureReferrer(tree, art10.ManifestDesc, signBundle("0000000000000000", testKey.Private, st10))
	cases = append(cases, addCase("hint-names-unknown-key-but-valid", art10, "t-hint-unknown", true, ""))

	// no-bundle / no-bundle-allow-unsigned: zero referrers at all.
	art11, _ := mk("11")
	tree.PutManifest("t-no-bundle", ociManifestMediaType, artifactIndexBytes(tree, art11))
	noBundle := newCase("no-bundle", "trust", "file", "http")
	noBundle.Request.Spelling = "t-no-bundle"
	noBundle.Expect.OK = false
	noBundle.Expect.Code = strp("CHTYPES_ARTIFACT_UNTRUSTED")
	cases = append(cases, noBundle)

	art12, _ := mk("12")
	tree.PutManifest("t-no-bundle-allow-unsigned", ociManifestMediaType, artifactIndexBytes(tree, art12))
	noBundleAllow := newCase("no-bundle-allow-unsigned", "trust", "file", "http")
	noBundleAllow.Request.Spelling = "t-no-bundle-allow-unsigned"
	noBundleAllow.Request.AllowUnsigned = true
	noBundleAllow.Expect.OK = true
	noBundleAllow.Expect.Version = strp(art12.Predicate.ClickHouseVersion)
	noBundleAllow.Expect.Build = strp(art12.Predicate.Build)
	noBundleAllow.Expect.Manifest = strp(art12.ManifestDesc.Digest)
	noBundleAllow.Expect.LibrarySHA256 = strp(art12.Predicate.LibrarySHA256)
	noBundleAllow.Expect.SignedBy = noSigner()
	noBundleAllow.Expect.Warnings = []string{warnUnsignedReferrer}
	noBundleAllow.Expect.WarningsMax = intp(1)
	cases = append(cases, noBundleAllow)

	// no-referrers-api-uses-fallback-tag: referrers/<digest> 404s; the
	// fallback tag carries the same (valid) referrer list.
	art13, _ := mk("13")
	st13 := statementFor(art13, C.PredicateTypes.Artifact, art13.Predicate)
	attachSignatureReferrer(tree, art13.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st13))
	tree.SetReferrerServing(art13.ManifestDesc.Digest, referrersAbsent, fallbackNormal)
	noReferrersAPICase := addCase("no-referrers-api-uses-fallback-tag", art13, "t-fallback-only", true, "")
	// Plan §3.2's registry-transport list names this case explicitly: which
	// referrers path registry:2 actually takes is recorded `measured` by
	// the v1-network job (docs/guides/fetch-v1.md §10).
	noReferrersAPICase.Transports = append(noReferrersAPICase.Transports, "registry")
	cases = append(cases, noReferrersAPICase)

	// referrers-empty-fallback-tag-ok / referrers-empty-no-fallback: the
	// referrers API returns 200 with an empty index (R2/Workers Cache can
	// serve this for up to five minutes right after a push; coordinator's
	// addition, 2026-10-01). "empty" must not be read as "unsupported" —
	// only an outright 404 (referrersAbsent, above) licenses the fallback
	// WITHOUT also finding the real content there.
	art14, _ := mk("14")
	st14 := statementFor(art14, C.PredicateTypes.Artifact, art14.Predicate)
	attachSignatureReferrer(tree, art14.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st14))
	tree.SetReferrerServing(art14.ManifestDesc.Digest, referrersEmpty, fallbackNormal)
	cases = append(cases, addCase("referrers-empty-fallback-tag-ok", art14, "t-referrers-empty-ok", true, ""))

	art15, _ := mk("15")
	st15 := statementFor(art15, C.PredicateTypes.Artifact, art15.Predicate)
	attachSignatureReferrer(tree, art15.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st15))
	tree.SetReferrerServing(art15.ManifestDesc.Digest, referrersEmpty, fallbackAbsent)
	cases = append(cases, addCase("referrers-empty-no-fallback", art15, "t-referrers-empty-no-fallback", false, "CHTYPES_ARTIFACT_UNTRUSTED"))

	// key-rotation-two-bundles-one-valid: TWO bundles signed by DIFFERENT
	// keys — one by the key that rotated out (otherKey, here standing in
	// for a retired release key), one by the current trusted key. Distinct
	// from multiple-referrers-one-valid above (one bad signature, one
	// good, same key): this is specifically "a rotation leaves both old
	// and new bundles attached, and one of them is simply not ours to
	// trust any more", lane 0B's brief.
	art16, _ := mk("16")
	st16 := statementFor(art16, C.PredicateTypes.Artifact, art16.Predicate)
	attachSignatureReferrer(tree, art16.ManifestDesc, signBundle(otherKey.KeyID, otherKey.Private, st16))
	attachSignatureReferrer(tree, art16.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st16))
	cases = append(cases, addCase("key-rotation-two-bundles-one-valid", art16, "t-rotation-two-bundles", true, ""))

	// referrers-goldens-alongside-signature: the manifest carries BOTH its
	// signature referrer and a goldens referrer (D7: one goldens referrer
	// per platform manifest) — the client must filter by artifactType and
	// verify the signature exactly as if the goldens referrer were not
	// there. The goldens artifact itself is also signed, like any artifact
	// (docs/guides/fetch-v1.md §4/§10; see also genericcases.go's
	// goldens-artifact-ok, which exercises `fetch_signed` on an otherwise
	// identical setup without the signature referrer alongside it).
	art17, _ := mk("17")
	st17 := statementFor(art17, C.PredicateTypes.Artifact, art17.Predicate)
	attachSignatureReferrer(tree, art17.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, st17))
	attachGoldens(tree, art17.ManifestDesc, "trust-goldens-17", C.PredicateTypes.Goldens)
	cases = append(cases, addCase("referrers-goldens-alongside-signature", art17, "t-goldens-alongside", true, ""))

	// predicate-unknown-member-tolerated / config-unknown-member-allow-unsigned:
	// the predicate carries a member no binding names, in the signed
	// statement and in the config blob (manifest.json) alike. A reader
	// ignores a member it does not know (§4.1), so the signed fetch is ok,
	// and so is the allow-unsigned one, the one path that reads the config
	// blob itself.
	unknownMember := map[string]any{unknownPredicateMember: fakeHex("unknown-future-member", 64)}
	art18 := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.1.18", "20260801.0000180", "lts",
		ArtifactOptions{LibraryContentSeed: "trust-18", ExtraPredicateMembers: unknownMember})
	cases = append(cases, addCase("predicate-unknown-member-tolerated", art18, "t-predicate-unknown-member", true, ""))

	art19 := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.1.19", "20260801.0000190", "lts",
		ArtifactOptions{SkipSigning: true, LibraryContentSeed: "trust-19", ExtraPredicateMembers: unknownMember})
	tree.PutManifest("t-config-unknown-member", ociManifestMediaType, artifactIndexBytes(tree, art19))
	configUnknown := newCase("config-unknown-member-allow-unsigned", "trust", "file", "http")
	configUnknown.Request.Spelling = "t-config-unknown-member"
	configUnknown.Request.AllowUnsigned = true
	configUnknown.Expect.OK = true
	configUnknown.Expect.Version = strp(art19.Predicate.ClickHouseVersion)
	configUnknown.Expect.Build = strp(art19.Predicate.Build)
	configUnknown.Expect.Manifest = strp(art19.ManifestDesc.Digest)
	configUnknown.Expect.LibrarySHA256 = strp(art19.Predicate.LibrarySHA256)
	configUnknown.Expect.SignedBy = noSigner()
	configUnknown.Expect.Warnings = []string{warnUnsignedReferrer}
	configUnknown.Expect.WarningsMax = intp(1)
	cases = append(cases, configUnknown)

	flushTrees(fs, tree)
	return cases
}

// The media types the trust-referrers tree uses for a referrer that is not
// the valid signature bundle. None of them is in
// spec/fetch-v1/constants.json.
const (
	unknownArtifactType  = "application/vnd.example.unknown+json"
	otherLayerMediaType  = "application/vnd.example.layer+json"
	otherPayloadType     = "application/vnd.example.payload+json"
	otherBundleMediaType = "application/vnd.example.bundle+json"
)

// buildTrustReferrerCases builds the "trust-referrers" tree: one tag per
// scenario, each over its own platform manifest, each expecting ok. A
// subject's referrers are listed in the order they are attached: tree.go's
// Flush writes the referrers API response and the fallback tag's index from
// the same slice, in AddReferrer order.
func buildTrustReferrerCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("trust-referrers")

	// mk builds scenario n's platform manifest with no referrer, and the
	// statement a valid bundle for it signs. n names the scenario's version,
	// build and library content; each scenario's n is written where the
	// scenario is built.
	mk := func(n int) (PlatformArtifact, []byte) {
		seed := strconv.Itoa(n)
		art := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.2."+seed, fmt.Sprintf("20260802.%06d", n), "lts",
			ArtifactOptions{SkipSigning: true, LibraryContentSeed: "trust-referrers-" + seed})
		subjectName := libraryNameFor(art.PlatformKey) + "-" + art.PlatformKey + ".tar.zst"
		return art, buildStatement(subjectName, digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.Predicate)
	}
	// attach adds a one-layer referrer manifest of artifactType over content,
	// stored as a blob of layerMediaType.
	attach := func(subject Descriptor, artifactType, layerMediaType string, content []byte) {
		layerDesc := tree.PutBlob(layerMediaType, content)
		tree.AddReferrer(subject.Digest, buildReferrerManifest(tree, subject, artifactType, layerDesc))
	}
	addCase := func(id, tag string, art PlatformArtifact) {
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = tag
		c.Expect.Version = strp(art.Predicate.ClickHouseVersion)
		c.Expect.Build = strp(art.Predicate.Build)
		c.Expect.Manifest = strp(art.ManifestDesc.Digest)
		c.Expect.LibrarySHA256 = strp(art.Predicate.LibrarySHA256)
		c.Expect.SignedBy = signedBy(testKey)
		cases = append(cases, c)
	}

	// referrers-unknown-artifact-type-ignored: two referrers, in this order:
	// a one-layer manifest of artifactType unknownArtifactType over a blob of
	// bytes, then the valid signature bundle. The referrers API and the
	// fallback tag both list them.
	//
	// referrers-unknown-artifact-type-fallback-tag: the same two referrers in
	// the same order, with no referrers/<digest> route: only the fallback tag
	// lists them.
	unknownContent := []byte("bytes of an artifact type no constant names\n")
	for n, v := range []struct {
		id, tag      string
		fallbackOnly bool
	}{
		{"referrers-unknown-artifact-type-ignored", "t-unknown-artifact-type", false},
		{"referrers-unknown-artifact-type-fallback-tag", "t-unknown-artifact-type-fallback", true},
	} {
		art, statement := mk(n + 1)
		attach(art.ManifestDesc, unknownArtifactType, "application/octet-stream", unknownContent)
		attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statement))
		if v.fallbackOnly {
			tree.SetReferrerServing(art.ManifestDesc.Digest, referrersAbsent, fallbackNormal)
		}
		addCase(v.id, v.tag, art)
	}

	// multiple-referrers-one-<kind>-first / -last: two referrers of the
	// signature artifactType. One is the valid bundle; the other is <kind>.
	// -first lists the other one before the valid bundle, as scenario n;
	// -last lists it after the valid bundle, as scenario n+1.
	//
	//   not-json            its layer's bytes are not JSON
	//   other-shape         its layer is a JSON object with no dsseEnvelope
	//   other-payload-type  its layer is a bundle whose envelope's payloadType
	//                       is otherPayloadType, signed by the test key over
	//                       that payloadType and the same statement
	//   other-layer-type    its layer's mediaType is otherLayerMediaType; the
	//                       layer is a bundle of the same statement signed by
	//                       the other key
	//   json-array          its layer's bytes are the JSON array []
	otherShape := otherShapeBundle()
	both := []string{"first", "last"}
	for _, v := range []struct {
		n         int
		kind      string
		positions []string
		attach    func(subject Descriptor, statement []byte)
	}{
		{3, "not-json", both, func(subject Descriptor, _ []byte) {
			attach(subject, C.MediaTypes.Bundle, C.MediaTypes.Bundle, []byte("not json\n"))
		}},
		{5, "other-shape", both, func(subject Descriptor, _ []byte) {
			attach(subject, C.MediaTypes.Bundle, C.MediaTypes.Bundle, otherShape)
		}},
		{7, "other-payload-type", both, func(subject Descriptor, statement []byte) {
			attachSignatureReferrer(tree, subject, signBundleAs(testKey.KeyID, testKey.Private, otherPayloadType, statement))
		}},
		{9, "other-layer-type", both, func(subject Descriptor, statement []byte) {
			attach(subject, C.MediaTypes.Bundle, otherLayerMediaType, signBundle(otherKey.KeyID, otherKey.Private, statement))
		}},
		{11, "json-array", []string{"first"}, func(subject Descriptor, _ []byte) {
			attach(subject, C.MediaTypes.Bundle, C.MediaTypes.Bundle, []byte("[]\n"))
		}},
	} {
		for i, position := range v.positions {
			art, statement := mk(v.n + i)
			valid := signBundle(testKey.KeyID, testKey.Private, statement)
			if position == "first" {
				v.attach(art.ManifestDesc, statement)
				attachSignatureReferrer(tree, art.ManifestDesc, valid)
			} else {
				attachSignatureReferrer(tree, art.ManifestDesc, valid)
				v.attach(art.ManifestDesc, statement)
			}
			addCase("multiple-referrers-one-"+v.kind+"-"+position, "t-"+v.kind+"-"+position, art)
		}
	}

	// bundle-second-signature-other-size: one referrer, one bundle. Its
	// envelope carries two signatures, in this order: a 100-byte value under
	// another keyid, then the test key's ed25519 signature under its own.
	art, statement := mk(12)
	otherSize, err := hex.DecodeString(fakeHex("bundle-second-signature-other-size", 200))
	if err != nil {
		panic(err)
	}
	valid := ed25519Sign(testKey, statement)
	attachSignatureReferrer(tree, art.ManifestDesc, bundleOf(testKey.KeyID, dssePayloadType, statement, []dsseSignature{
		{KeyID: fakeHex("bundle-second-signature-other-size-keyid", 16), Sig: base64.StdEncoding.EncodeToString(otherSize)},
		{KeyID: testKey.KeyID, Sig: base64.StdEncoding.EncodeToString(valid)},
	}))
	addCase("bundle-second-signature-other-size", "t-second-signature-other-size", art)

	flushTrees(fs, tree)
	return cases
}

// buildTrustReferrerRefusedCases builds the "trust-referrers-refused" tree:
// one tag per scenario, each over its own platform manifest, each expecting a
// refusal. A subject's referrers are listed in the order they are attached.
func buildTrustReferrerRefusedCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("trust-referrers-refused")

	// mk builds scenario n's platform manifest with no referrer, and the
	// statement a valid bundle for it signs.
	mk := func(n int) (PlatformArtifact, []byte) {
		seed := strconv.Itoa(n)
		art := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.3."+seed, fmt.Sprintf("20260803.%06d", n), "lts",
			ArtifactOptions{SkipSigning: true, LibraryContentSeed: tree.Name + "-" + seed})
		subjectName := libraryNameFor(art.PlatformKey) + "-" + art.PlatformKey + ".tar.zst"
		return art, buildStatement(subjectName, digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.Predicate)
	}
	addCase := func(id, tag string, art PlatformArtifact, code string) {
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = tag
		c.Expect.OK = false
		c.Expect.Code = strp(code)
		cases = append(cases, c)
	}

	// multiple-referrers-none-valid-one-unreadable: two referrers of the
	// signature artifactType, in this order: one whose layer is a JSON object
	// with no dsseEnvelope, then a bundle of the statement signed by the other
	// key. The message counts the first and not the second.
	art, statement := mk(1)
	layerDesc := tree.PutBlob(C.MediaTypes.Bundle, otherShapeBundle())
	tree.AddReferrer(art.ManifestDesc.Digest, buildReferrerManifest(tree, art.ManifestDesc, C.MediaTypes.Bundle, layerDesc))
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(otherKey.KeyID, otherKey.Private, statement))
	addCase("multiple-referrers-none-valid-one-unreadable", "t-none-valid-one-unreadable", art, "CHTYPES_ARTIFACT_UNTRUSTED")
	cases[len(cases)-1].Expect.MessageContains = strp(skippedOne)

	// bundle-statement-invalid-after-valid-signature-first: two referrers of
	// the signature artifactType, in this order: a bundle the test key signed
	// whose payload is a JSON object with none of a statement's members, then
	// the valid bundle.
	art, statement = mk(2)
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, []byte(`{"note":"not a statement"}`)))
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statement))
	addCase("bundle-statement-invalid-after-valid-signature-first", "t-statement-invalid-first", art, "CHTYPES_ARTIFACT_CORRUPT")

	// frozen-locked-bundle-unreadable: a lock whose pin names, as the bundle,
	// a blob that is a JSON object with no dsseEnvelope. The manifest has no
	// tag: --frozen fetches it, and that blob, by digest.
	art, _ = mk(3)
	lockedBundle := tree.PutBlob(C.MediaTypes.Bundle, otherShapeBundle())
	const frozenID = "frozen-locked-bundle-unreadable"
	putInputLock(fs, frozenID, Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{art.PlatformKey},
		Requests: map[string]map[string]LockPin{
			art.Predicate.ClickHouseVersion: {art.PlatformKey: pinFor(art, lockedBundle.Digest, "")},
		}})
	frozen := newCase(frozenID, tree.Name, "file", "http")
	frozen.Request.Spelling = art.Predicate.ClickHouseVersion
	frozen.Request.Frozen = true
	frozen.Setup.Lock = strp(frozenID)
	frozen.Expect.OK = false
	frozen.Expect.Code = strp("CHTYPES_ARTIFACT_UNTRUSTED")
	cases = append(cases, frozen)

	// frozen-locked-bundle-unreadable-allow-unsigned: the same lock and
	// manifest with allow_unsigned. The pinned bundle verifies under no key,
	// so the install goes on from the manifest's own config blob and says so.
	frozenAllow := newCase(frozenID+"-allow-unsigned", tree.Name, "file", "http")
	frozenAllow.Request.Spelling = art.Predicate.ClickHouseVersion
	frozenAllow.Request.Frozen = true
	frozenAllow.Request.AllowUnsigned = true
	frozenAllow.Setup.Lock = strp(frozenID)
	frozenAllow.Expect.OK = true
	frozenAllow.Expect.Version = strp(art.Predicate.ClickHouseVersion)
	frozenAllow.Expect.Build = strp(art.Predicate.Build)
	frozenAllow.Expect.Manifest = strp(art.ManifestDesc.Digest)
	frozenAllow.Expect.LibrarySHA256 = strp(art.Predicate.LibrarySHA256)
	frozenAllow.Expect.SignedBy = noSigner()
	frozenAllow.Expect.Warnings = []string{warnUnsignedLocked}
	frozenAllow.Expect.WarningsMax = intp(1)
	cases = append(cases, frozenAllow)

	flushTrees(fs, tree)
	return cases
}

// buildTrustSignatureCapCases builds the "trust-signature-cap" tree: one
// platform manifest whose only referrer is one bundle. Its envelope carries
// one signature more than dsse.max_signatures, in this order: the test key's
// ed25519 signature under its own keyid, then 64-byte values under other
// keyids.
func buildTrustSignatureCapCases(fs *FileSet) []Case {
	tree := NewTree("trust-signature-cap")
	art := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.4.1", "20260804.000001", "lts",
		ArtifactOptions{SkipSigning: true, LibraryContentSeed: tree.Name + "-1"})
	subjectName := libraryNameFor(art.PlatformKey) + "-" + art.PlatformKey + ".tar.zst"
	statement := buildStatement(subjectName, digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.Predicate)

	signatures := []dsseSignature{
		{KeyID: testKey.KeyID, Sig: base64.StdEncoding.EncodeToString(ed25519Sign(testKey, statement))},
	}
	for i := 1; i <= C.DSSE.MaxSignatures; i++ {
		seed := "bundle-over-signature-cap-only-" + strconv.Itoa(i)
		other, err := hex.DecodeString(fakeHex(seed, 2*ed25519.SignatureSize))
		if err != nil {
			panic(err)
		}
		signatures = append(signatures, dsseSignature{KeyID: fakeHex(seed+"-keyid", 16), Sig: base64.StdEncoding.EncodeToString(other)})
	}
	attachSignatureReferrer(tree, art.ManifestDesc, bundleOf(testKey.KeyID, dssePayloadType, statement, signatures))

	const tag = "t-over-signature-cap"
	tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
	c := newCase("bundle-over-signature-cap-only", tree.Name, "file", "http")
	c.Request.Spelling = tag
	c.Expect.OK = false
	c.Expect.Code = strp("CHTYPES_ARTIFACT_UNTRUSTED")
	c.Expect.MessageContains = strp(skippedOne)

	flushTrees(fs, tree)
	return []Case{c}
}

// buildTrustLayerTypeCases builds the "trust-referrers-layer-type" tree: one
// platform manifest whose only referrer of the signature artifactType holds
// the valid bundle, signed by the test key, as a layer of another media type.
func buildTrustLayerTypeCases(fs *FileSet) []Case {
	tree := NewTree("trust-referrers-layer-type")
	art := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.5.1", "20260805.000001", "lts",
		ArtifactOptions{SkipSigning: true, LibraryContentSeed: tree.Name + "-1"})
	subjectName := libraryNameFor(art.PlatformKey) + "-" + art.PlatformKey + ".tar.zst"
	statement := buildStatement(subjectName, digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.Predicate)

	layerDesc := tree.PutBlob(otherLayerMediaType, signBundle(testKey.KeyID, testKey.Private, statement))
	tree.AddReferrer(art.ManifestDesc.Digest, buildReferrerManifest(tree, art.ManifestDesc, C.MediaTypes.Bundle, layerDesc))

	const tag = "t-other-layer-type-only"
	tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
	c := newCase("bundle-under-other-layer-type-only", tree.Name, "file", "http")
	c.Request.Spelling = tag
	c.Expect.OK = false
	c.Expect.Code = strp("CHTYPES_ARTIFACT_UNTRUSTED")
	c.Expect.MessageContains = strp(skippedOne)

	flushTrees(fs, tree)
	return []Case{c}
}

// buildTrustRepeatedKeyCases builds the "trust-repeated-key" tree: one tag per
// scenario, each over its own platform manifest. Each scenario's first
// referrer is a bundle whose bytes carry one key twice in one JSON object:
// in the bundle document, in its DSSE envelope, in an entry of the envelope's
// signatures, or in the signed statement. A "-first" scenario lists the valid
// bundle after it.
func buildTrustRepeatedKeyCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("trust-repeated-key")

	mk := func(n int) (PlatformArtifact, []byte) {
		seed := strconv.Itoa(n)
		art := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.6."+seed, fmt.Sprintf("20260806.%06d", n), "lts",
			ArtifactOptions{SkipSigning: true, LibraryContentSeed: tree.Name + "-" + seed})
		subjectName := libraryNameFor(art.PlatformKey) + "-" + art.PlatformKey + ".tar.zst"
		return art, buildStatement(subjectName, digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.Predicate)
	}
	valid := func(statement []byte) []byte { return signBundle(testKey.KeyID, testKey.Private, statement) }
	okCase := func(id, tag string, art PlatformArtifact) {
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = tag
		c.Expect.Version = strp(art.Predicate.ClickHouseVersion)
		c.Expect.Build = strp(art.Predicate.Build)
		c.Expect.Manifest = strp(art.ManifestDesc.Digest)
		c.Expect.LibrarySHA256 = strp(art.Predicate.LibrarySHA256)
		c.Expect.SignedBy = signedBy(testKey)
		cases = append(cases, c)
	}
	refusedCase := func(id, tag string, art PlatformArtifact, code string, message *string) {
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = tag
		c.Expect.OK = false
		c.Expect.Code = strp(code)
		c.Expect.MessageContains = message
		cases = append(cases, c)
	}

	// The three places outside the signed bytes. Each bundle is the valid one,
	// signed by the test key, with one member spliced in before the member of
	// the same name: in the bundle document, in its dsseEnvelope, and in the
	// one entry of the envelope's signatures.
	n := 0
	for _, place := range []struct {
		name, before, member string
		first                bool
	}{
		{"bundle", `"mediaType": `, `"mediaType":"application/vnd.example.repeated+json",`, true},
		{"envelope", `"payloadType": `, `"payloadType":"application/vnd.example.repeated+json",`, true},
		{"signature", `"sig": `, `"sig":"AAAA",`, false},
	} {
		if place.first {
			n++
			art, statement := mk(n)
			attachSignatureReferrer(tree, art.ManifestDesc, spliceBefore(valid(statement), place.before, place.member))
			attachSignatureReferrer(tree, art.ManifestDesc, valid(statement))
			okCase("multiple-referrers-one-"+place.name+"-repeated-key-first", "t-"+place.name+"-repeated-key-first", art)
		}
		n++
		art, statement := mk(n)
		attachSignatureReferrer(tree, art.ManifestDesc, spliceBefore(valid(statement), place.before, place.member))
		refusedCase(place.name+"-repeated-key-only", "t-"+place.name+"-repeated-key-only", art, "CHTYPES_ARTIFACT_UNTRUSTED", strp(skippedOne))
	}

	// The signed statement, with one predicate member twice.
	repeated := func(statement []byte) []byte {
		return spliceBefore(statement, `"os":`, `"os":"repeated",`)
	}

	// Signed by the other key: no trusted key's signature verifies.
	n++
	art, statement := mk(n)
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(otherKey.KeyID, otherKey.Private, repeated(statement)))
	attachSignatureReferrer(tree, art.ManifestDesc, valid(statement))
	okCase("multiple-referrers-one-statement-repeated-key-unverified-first", "t-statement-repeated-key-unverified-first", art)

	n++
	art, statement = mk(n)
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(otherKey.KeyID, otherKey.Private, repeated(statement)))
	refusedCase("statement-repeated-key-unverified-only", "t-statement-repeated-key-unverified-only", art, "CHTYPES_ARTIFACT_UNTRUSTED", nil)

	// Signed by the test key, and listed before the valid bundle.
	n++
	art, statement = mk(n)
	attachSignatureReferrer(tree, art.ManifestDesc, valid(repeated(statement)))
	attachSignatureReferrer(tree, art.ManifestDesc, valid(statement))
	refusedCase("statement-repeated-key-after-valid-signature-first", "t-statement-repeated-key-first", art, "CHTYPES_ARTIFACT_CORRUPT", nil)

	flushTrees(fs, tree)
	return cases
}

// spliceBefore returns doc with member inserted right before the one
// occurrence of before, the start of a member with the same key, so the
// bytes, not any Go value, carry that key twice in one object.
func spliceBefore(doc []byte, before, member string) []byte {
	s := string(doc)
	if strings.Count(s, before) != 1 {
		panic(fmt.Sprintf("genfixtures: %q is in the document %d times, want 1", before, strings.Count(s, before)))
	}
	i := strings.Index(s, before)
	return []byte(s[:i] + member + s[i:])
}

// skippedOne is what a CHTYPES_ARTIFACT_UNTRUSTED message says after one
// referrer of the signature artifactType was skipped as unreadable.
const skippedOne = "unreadable referrers skipped: 1"

// otherShapeBundle is a JSON object with a mediaType and no dsseEnvelope.
func otherShapeBundle() []byte {
	return canonicalJSON(struct {
		MediaType        string   `json:"mediaType"`
		MessageSignature struct{} `json:"messageSignature"`
	}{MediaType: otherBundleMediaType})
}

// ed25519Sign is key's signature over the PAE of the in-toto payloadType and
// statementJSON: the signature signBundle puts in a bundle.
func ed25519Sign(key SigningKey, statementJSON []byte) []byte {
	return ed25519.Sign(key.Private, pae(dssePayloadType, statementJSON))
}

// unknownPredicateMember is a predicate member no binding names: the
// generator's selftest and the case ids above depend on no binding source
// ever spelling it.
const unknownPredicateMember = "unknown_future_member"

// mustCompareTwoRealVersions is genfixtures' own self-check for the exact
// defect predicate-wrong-version shipped with (measured, the Go and Python
// fetch lanes against cases.json on v1, 2026-10-02): requested and
// predicateVersion must BOTH be real, parseable four-part versions, and
// must differ — otherwise §4's "the predicate's version lies within (or
// equals) the request" check has nothing comparable to evaluate (a
// symbolic tag such as the original "t-wrong-version" is not a version at
// all), and a correct client accepts a case that is supposed to refuse.
func mustCompareTwoRealVersions(caseID, requested, predicateVersion string) {
	if !fullVersionSpellingRe.MatchString(requested) {
		panic(fmt.Sprintf(
			"genfixtures: %s requests %q, which is not a real four-part version — the §4 wrong-version "+
				"check has nothing to compare the predicate's claimed version against",
			caseID, requested))
	}
	if !fullVersionSpellingRe.MatchString(predicateVersion) {
		panic(fmt.Sprintf(
			"genfixtures: %s's predicate claims version %q, which is not a real four-part version",
			caseID, predicateVersion))
	}
	if requested == predicateVersion {
		panic(fmt.Sprintf(
			"genfixtures: %s requests %q and the predicate also claims %q — they must differ, or this "+
				"case never actually exercises a version mismatch",
			caseID, requested, predicateVersion))
	}
}

// predicateAsMap round-trips a Predicate through JSON into a
// map[string]any, so a case can delete/rename a key the typed struct would
// never allow (predicate-abi-revision-not-abi's whole point).
func predicateAsMap(p Predicate) map[string]any {
	b := canonicalJSON(p)
	m := map[string]any{}
	if err := unmarshalJSON(b, &m); err != nil {
		panic(err)
	}
	return m
}

// artifactIndexBytes wraps a single platform's manifest in a one-platform
// image index, for the trust cases, which test signature verification --
// resolve's own platform-selection logic is resolve.go's job, so every
// trust-case index here carries exactly the one platform it requests.
func artifactIndexBytes(tree *Tree, art PlatformArtifact) []byte {
	idx := ImageIndex{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: []Descriptor{
		platformDescriptor(art.ManifestDesc, art.PlatformKey),
	}}
	return canonicalJSON(idx)
}

// The refusals an allow-unsigned install makes about the config blob that
// stands in for the signed predicate, exactly as every binding words them.
// The corpus matches by message_contains; each case carries the part of the
// text that names what it plants.
const (
	msgConfigMissing = "no trusted signature and no config blob to identify the library"
	msgConfigNotJSON = "config blob is not valid JSON"
	msgConfigNotObj  = "config blob is not a JSON object"
	msgConfigBuild   = "config blob missing string field build"
	msgConfigBytes   = "config blob missing integer field library_bytes"
	msgConfigABIType = "config blob abi is not an integer"
)

// printedServerValue is how a refusal prints a value a server sent: bare when
// it is at most 64 characters, all from [A-Za-z0-9._+-]; otherwise its UTF-8
// byte length and the first 16 hex of its sha256, so a hostile value never
// reaches a terminal.
func printedServerValue(v string) string {
	if len(v) <= 64 {
		bare := true
		for _, r := range v {
			if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '.' || r == '_' || r == '+' || r == '-') {
				bare = false
			}
		}
		if bare {
			return v
		}
	}
	return fmt.Sprintf("(%d bytes, sha256 %s)", len(v), sha256Hex([]byte(v))[:16])
}

// replaceOnce returns doc with the one occurrence of old replaced by new.
func replaceOnce(doc []byte, old, new string) []byte {
	s := string(doc)
	if strings.Count(s, old) != 1 {
		panic(fmt.Sprintf("genfixtures: %q is in the document %d times, want 1", old, strings.Count(s, old)))
	}
	return []byte(strings.Replace(s, old, new, 1))
}

// unsignedConfigVariant is one way a config blob is wrong. message is the
// text the refusal must contain, from the artifact the variant built.
type unsignedConfigVariant struct {
	name    string
	n       int
	opts    ArtifactOptions
	message func(art PlatformArtifact) string
	// layerFetched is true for a refusal that is made after the layer is
	// downloaded (the library is checked against the config): every other
	// refusal is made from the config alone, so the layer is never requested.
	layerFetched bool
}

func unsignedConfigVariants() []unsignedConfigVariant {
	editMember := func(name string, value any) ArtifactOptions {
		return ArtifactOptions{ConfigEdit: func(d map[string]any) { d[name] = value }}
	}
	text := func(s string) func(PlatformArtifact) string { return func(PlatformArtifact) string { return s } }
	abiWant := func(got string) func(PlatformArtifact) string {
		return func(PlatformArtifact) string { return fmt.Sprintf("config blob abi=%s, want %d", got, fixtureABI) }
	}
	otherSHA := sha256Hex(fakeLibraryContent("unsigned-config-other"))
	return []unsignedConfigVariant{
		{name: "missing", n: 1, opts: ArtifactOptions{EmptyConfig: true}, message: text(msgConfigMissing)},
		{name: "not-json", n: 2, opts: ArtifactOptions{ConfigBytes: []byte("not json\n")}, message: text(msgConfigNotJSON)},
		{name: "array", n: 3, opts: ArtifactOptions{ConfigRewrite: func(c []byte) []byte {
			return []byte("[" + string(c) + "]\n")
		}}, message: text(msgConfigNotObj)},
		{name: "library-sha256-mismatch", n: 4, opts: editMember("library_sha256", otherSHA), layerFetched: true,
			message: func(a PlatformArtifact) string {
				return fmt.Sprintf("library sha256 %s disagreed with the config blob's %s", a.Predicate.LibrarySHA256, otherSHA)
			}},
		{name: "library-bytes-mismatch", n: 5, layerFetched: true, opts: ArtifactOptions{ConfigEdit: func(d map[string]any) {
			d["library_bytes"] = d["library_bytes"].(float64) + 1
		}}, message: func(a PlatformArtifact) string {
			return fmt.Sprintf("library size %d disagreed with the config blob's %d", a.Predicate.LibraryBytes, a.Predicate.LibraryBytes+1)
		}},
		{name: "wrong-abi", n: 6, opts: editMember("abi", wrongABI), message: abiWant(strconv.Itoa(wrongABI))},
		{name: "wrong-os", n: 7, opts: editMember("os", "darwin"),
			message: text("config blob platform darwin-arm64 disagreed with requested linux-arm64")},
		{name: "wrong-version", n: 8, opts: editMember("clickhouse_version", "26.7.1.1"),
			message: func(a PlatformArtifact) string {
				mustCompareTwoRealVersions("unsigned-config-wrong-version", a.Predicate.ClickHouseVersion, "26.7.1.1")
				return "config blob version 26.7.1.1 does not lie within requested " + a.Predicate.ClickHouseVersion
			}},
		{name: "no-build", n: 9, opts: ArtifactOptions{ConfigEdit: func(d map[string]any) { delete(d, "build") }}, message: text(msgConfigBuild)},
		{name: "duplicate-key", n: 10, opts: ArtifactOptions{ConfigRewrite: func(c []byte) []byte {
			return spliceBefore(c, `"build":`, `"build": "20260901.999999",`+"\n  ")
		}}, message: text(msgConfigNotJSON)},
		{name: "tampered", n: 11, opts: ArtifactOptions{TamperConfig: true}},
		{name: "abi-bool", n: 12, opts: editMember("abi", true), message: text(msgConfigABIType)},
		{name: "abi-float", n: 13, opts: ArtifactOptions{ConfigRewrite: func(c []byte) []byte {
			return replaceOnce(c, fmt.Sprintf(`"abi": %d,`, fixtureABI), fmt.Sprintf(`"abi": %d.0,`, fixtureABI))
		}}, message: text(msgConfigABIType)},
		{name: "library-bytes-negative", n: 14, opts: editMember("library_bytes", -1), message: text(msgConfigBytes)},
		{name: "library-bytes-bool", n: 15, opts: editMember("library_bytes", true), message: text(msgConfigBytes)},
		{name: "library-sha256-and-bytes-mismatch", n: 16, layerFetched: true, opts: ArtifactOptions{ConfigEdit: func(d map[string]any) {
			d["library_sha256"] = otherSHA
			d["library_bytes"] = d["library_bytes"].(float64) + 1
		}}, message: func(a PlatformArtifact) string {
			return fmt.Sprintf("library sha256 %s disagreed with the config blob's %s", a.Predicate.LibrarySHA256, otherSHA)
		}},
		{name: "empty-library-sha256", n: 17, opts: editMember("library_sha256", ""),
			message: text("config blob missing string field library_sha256")},
		{name: "empty-library", n: 18, opts: editMember("library", ""),
			message: text("config blob missing string field library")},
	}
}

// buildUnsignedConfigCases builds the "unsigned-config" tree: allow_unsigned
// installs whose config blob, which stands in for the signed predicate, is
// missing, unreadable or does not match the library or the request. Every
// case is refused CORRUPT, with the layer never requested unless the library
// itself is what is compared; the last case of each group is the one that
// installs.
func buildUnsignedConfigCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("unsigned-config")

	// artifact n of a group: version 26.9.<group>.n, build 2026090<group>.n.
	mk := func(group, n int, opts ArtifactOptions) PlatformArtifact {
		opts.SkipSigning = true
		opts.LibraryContentSeed = fmt.Sprintf("unsigned-config-%d-%d", group, n)
		return buildPlatformArtifact(tree, testKey, "linux-arm64", fmt.Sprintf("26.9.%d.%d", group, n),
			fmt.Sprintf("2026090%d.%06d", group, n), "lts", opts)
	}
	refused := func(c *Case, code, message string, v unsignedConfigVariant, art PlatformArtifact) {
		c.Request.AllowUnsigned = true
		c.Expect.OK = false
		c.Expect.Code = strp(code)
		if message != "" {
			c.Expect.MessageContains = strp(message)
		}
		if !v.layerFetched {
			c.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + art.LayerDesc.Digest}
		}
	}
	ok := func(c *Case, art PlatformArtifact, warning string) {
		c.Request.AllowUnsigned = true
		c.Expect.OK = true
		c.Expect.Version = strp(art.Predicate.ClickHouseVersion)
		c.Expect.Build = strp(art.Predicate.Build)
		c.Expect.Manifest = strp(art.ManifestDesc.Digest)
		c.Expect.LibrarySHA256 = strp(art.Predicate.LibrarySHA256)
		c.Expect.SignedBy = noSigner()
		c.Expect.Warnings = []string{warning}
		c.Expect.WarningsMax = intp(1)
	}

	// Floating: tagged under its version and requested by it.
	for _, v := range unsignedConfigVariants() {
		art := mk(1, v.n, v.opts)
		tag := art.Predicate.ClickHouseVersion
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase("unsigned-config-"+v.name, tree.Name, "file", "http")
		c.Request.Spelling = tag
		message := ""
		if v.message != nil {
			message = v.message(art)
		}
		refused(&c, "CHTYPES_ARTIFACT_CORRUPT", message, v, art)
		cases = append(cases, c)
	}
	// The same build with a config that agrees: installs, from the config.
	art := mk(1, 20, ArtifactOptions{})
	tree.PutManifest("26.9.1", ociManifestMediaType, artifactIndexBytes(tree, art))
	okCase := newCase("unsigned-config-ok", tree.Name, "file", "http")
	okCase.Request.Spelling = "26.9.1"
	ok(&okCase, art, warnUnsignedReferrer)
	cases = append(cases, okCase)

	// Frozen: each case has its own input lock, whose pin is the artifact's
	// own version and build, and whose bundle is a blob no key signed.
	lockedBundle := tree.PutBlob(C.MediaTypes.Bundle, otherShapeBundle())
	frozen := func(id string, art PlatformArtifact, spelling string, pin LockPin) Case {
		putInputLock(fs, id, Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{art.PlatformKey},
			Requests: map[string]map[string]LockPin{spelling: {art.PlatformKey: pin}}})
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = spelling
		c.Request.Frozen = true
		c.Setup.Lock = strp(id)
		return c
	}
	for _, v := range unsignedConfigVariants() {
		switch v.name {
		case "missing", "not-json", "array", "library-sha256-mismatch", "library-bytes-mismatch",
			"wrong-abi", "wrong-os", "wrong-version", "no-build":
		default:
			continue
		}
		art := mk(2, v.n, v.opts)
		c := frozen("frozen-unsigned-config-"+v.name, art, art.Predicate.ClickHouseVersion, pinFor(art, lockedBundle.Digest, ""))
		refused(&c, "CHTYPES_ARTIFACT_CORRUPT", v.message(art), v, art)
		cases = append(cases, c)
	}

	// A config that agrees with the request but not with the lock's pin: the
	// version and build are the config's, never the pin's, and the pin that
	// disagrees is refused as pinned.
	art = mk(2, 20, ArtifactOptions{})
	pin := pinFor(art, lockedBundle.Digest, "")
	pin.Version, pin.Build = "26.9.2.19", "20260902.000019"
	pinned := frozen("frozen-unsigned-config-version-not-the-pins", art, "26.9.2", pin)
	pinned.Request.AllowUnsigned = true
	pinned.Expect.OK = false
	pinned.Expect.Code = strp("CHTYPES_ARTIFACT_PINNED")
	pinned.Expect.MessageContains = strp("the config blob's version/build 26.9.2.20/20260902.000020 disagreed with the lock's 26.9.2.19/20260902.000019")
	pinned.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + art.LayerDesc.Digest}
	cases = append(cases, pinned)

	// A build carrying a terminal escape is printed as its length and
	// checksum, never as itself.
	hostileBuild := "20260902.000021\x1b[31m"
	art = mk(2, 21, ArtifactOptions{ConfigEdit: func(d map[string]any) { d["build"] = hostileBuild }})
	pin = pinFor(art, lockedBundle.Digest, "")
	pin.Build = "20260902.000099"
	escape := frozen("frozen-unsigned-config-build-escape", art, art.Predicate.ClickHouseVersion, pin)
	escape.Request.AllowUnsigned = true
	escape.Expect.OK = false
	escape.Expect.Code = strp("CHTYPES_ARTIFACT_PINNED")
	escape.Expect.MessageContains = strp(fmt.Sprintf("the config blob's version/build %s/%s disagreed with the lock's %s/%s",
		art.Predicate.ClickHouseVersion, printedServerValue(hostileBuild), pin.Version, pin.Build))
	escape.Expect.MessageExcludes = []string{"\x1b"}
	escape.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + art.LayerDesc.Digest}
	cases = append(cases, escape)

	// Resolve: the same refusals, before any layer.
	for _, v := range unsignedConfigVariants() {
		switch v.name {
		case "missing", "not-json", "wrong-version":
		default:
			continue
		}
		art := mk(3, v.n, v.opts)
		tag := art.Predicate.ClickHouseVersion
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase("resolve-build-allow-unsigned-config-"+v.name, tree.Name, "file", "http")
		c.Request.Spelling = tag
		refused(&c, "CHTYPES_ARTIFACT_CORRUPT", v.message(art), v, art)
		cases = append(cases, c)
	}

	flushTrees(fs, tree)
	return cases
}

// buildPinPredicateCases builds the "trust-pin-predicate" tree: signed
// builds whose predicate or lock pin is wrong in a way the signature does not
// cover.
func buildPinPredicateCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("trust-pin-predicate")

	// frozen-pin-version-disagrees-with-predicate: a signed build whose lock
	// pins another version and build for it.
	art := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.9.4.1", "20260904.000001", "lts",
		ArtifactOptions{LibraryContentSeed: "pin-predicate-1"})
	pin := pinFor(art, art.BundleDigest, "")
	pin.Version, pin.Build = "26.9.4.0", "20260904.000000"
	const frozenID = "frozen-pin-version-disagrees-with-predicate"
	putInputLock(fs, frozenID, Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{art.PlatformKey},
		Requests: map[string]map[string]LockPin{art.Predicate.ClickHouseVersion: {art.PlatformKey: pin}}})
	frozen := newCase(frozenID, tree.Name, "file", "http")
	frozen.Request.Spelling = art.Predicate.ClickHouseVersion
	frozen.Request.Frozen = true
	frozen.Setup.Lock = strp(frozenID)
	frozen.Expect.OK = false
	frozen.Expect.Code = strp("CHTYPES_ARTIFACT_PINNED")
	frozen.Expect.MessageContains = strp("the signed predicate's version/build 26.9.4.1/20260904.000001 disagreed with the lock's 26.9.4.0/20260904.000000")
	frozen.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + art.LayerDesc.Digest, "GET .*/referrers/"}
	cases = append(cases, frozen)

	// frozen-cached-install-pin-disagrees: the cache holds this build
	// installed under its first signature bundle, X. The build carries a
	// second valid bundle, Y (same statement, same key, another hint), and
	// the lock pins the build's manifest and layer with Y and another version
	// and build. The warm path misses on the bundle, so --frozen takes the
	// cold path, verifies Y and refuses the pin; it never reuses the cached
	// install.
	cachedArt := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.9.4.3", "20260904.000003", "lts",
		ArtifactOptions{LibraryContentSeed: "pin-predicate-cached"})
	cachedStatement := buildStatement(libraryNameFor(cachedArt.PlatformKey)+"-"+cachedArt.PlatformKey+".tar.zst",
		digestHexPart(cachedArt.LayerDesc.Digest), C.PredicateTypes.Artifact, cachedArt.PredicateDoc)
	// The cache's layout is copied while the tree holds only X, so the
	// pre-installed record names X; Y is attached afterwards and is served by
	// the registry tree alone.
	cachedLayout := NewLayout("frozen-cached-install-pin-disagrees")
	copyArtifactIntoLayout(cachedLayout, tree, cachedArt, cachedArt.Predicate.ClickHouseVersion)
	cachedLayout.SetInstalled(cachedArt.ManifestDesc.Digest)
	bundleY := attachSignatureReferrer(tree, cachedArt.ManifestDesc,
		signBundle("second-bundle-hint", testKey.Private, cachedStatement))
	if bundleY == cachedArt.BundleDigest {
		panic("genfixtures: the second bundle is the first")
	}
	if _, held := cachedLayout.blobs[bundleY]; held {
		panic("genfixtures: the cache layout holds the pinned bundle, so its pre-install would record it")
	}
	if _, held := cachedLayout.blobs[cachedArt.BundleDigest]; !held {
		panic("genfixtures: the cache layout does not hold the first bundle")
	}
	cachedLayout.Flush(fs)
	cachedPin := pinFor(cachedArt, bundleY, "")
	cachedPin.Version, cachedPin.Build = "26.9.4.2", "20260904.000002"
	const cachedID = "frozen-cached-install-pin-disagrees"
	putInputLock(fs, cachedID, Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{cachedArt.PlatformKey},
		Requests: map[string]map[string]LockPin{cachedArt.Predicate.ClickHouseVersion: {cachedArt.PlatformKey: cachedPin}}})
	cached := newCase(cachedID, tree.Name, "file", "http")
	cached.Request.Spelling = cachedArt.Predicate.ClickHouseVersion
	cached.Request.Frozen = true
	cached.Setup.Cache = cachedID
	cached.Setup.Lock = strp(cachedID)
	cached.Expect.OK = false
	cached.Expect.Code = strp("CHTYPES_ARTIFACT_PINNED")
	cached.Expect.MessageContains = strp("the signed predicate's version/build 26.9.4.3/20260904.000003 disagreed with the lock's 26.9.4.2/20260904.000002")
	cached.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + cachedArt.LayerDesc.Digest}
	cases = append(cases, cached)

	// signed-predicate-missing-library-sha256: the statement the key signed,
	// and the config blob, omit library_sha256.
	dropSHA := func(d map[string]any) { delete(d, "library_sha256") }
	art = buildPlatformArtifact(tree, testKey, "linux-arm64", "26.9.4.2", "20260904.000002", "lts",
		ArtifactOptions{SkipSigning: true, LibraryContentSeed: "pin-predicate-2", ConfigEdit: dropSHA})
	doc := predicateAsMap(art.Predicate)
	dropSHA(doc)
	subjectName := libraryNameFor(art.PlatformKey) + "-" + art.PlatformKey + ".tar.zst"
	statement := buildStatement(subjectName, digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, doc)
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statement))
	tree.PutManifest(art.Predicate.ClickHouseVersion, ociManifestMediaType, artifactIndexBytes(tree, art))
	missing := newCase("signed-predicate-missing-library-sha256", tree.Name, "file", "http")
	missing.Request.Spelling = art.Predicate.ClickHouseVersion
	missing.Expect.OK = false
	missing.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
	missing.Expect.MessageContains = strp("signed predicate missing string field library_sha256")
	missing.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + art.LayerDesc.Digest}
	cases = append(cases, missing)

	// signed-predicate-missing-build: the same, for the build.
	dropBuild := func(d map[string]any) { delete(d, "build") }
	artB := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.9.4.4", "20260904.000004", "lts",
		ArtifactOptions{SkipSigning: true, LibraryContentSeed: "pin-predicate-4", ConfigEdit: dropBuild})
	docB := predicateAsMap(artB.Predicate)
	dropBuild(docB)
	subjectB := libraryNameFor(artB.PlatformKey) + "-" + artB.PlatformKey + ".tar.zst"
	statementB := buildStatement(subjectB, digestHexPart(artB.LayerDesc.Digest), C.PredicateTypes.Artifact, docB)
	bundleB := attachSignatureReferrer(tree, artB.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statementB))
	tree.PutManifest(artB.Predicate.ClickHouseVersion, ociManifestMediaType, artifactIndexBytes(tree, artB))
	missingBuild := newCase("signed-predicate-missing-build", tree.Name, "file", "http")
	missingBuild.Request.Spelling = artB.Predicate.ClickHouseVersion
	missingBuild.Expect.OK = false
	missingBuild.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
	missingBuild.Expect.MessageContains = strp("signed predicate missing string field build")
	missingBuild.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + artB.LayerDesc.Digest}
	cases = append(cases, missingBuild)

	// frozen-signed-predicate-missing-build: --frozen refuses the same
	// predicate before the revocation listing and the layer, though the lock's
	// pin agrees with the version.
	const frozenBuildID = "frozen-signed-predicate-missing-build"
	putInputLock(fs, frozenBuildID, Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{artB.PlatformKey},
		Requests: map[string]map[string]LockPin{artB.Predicate.ClickHouseVersion: {artB.PlatformKey: pinFor(artB, bundleB, "")}}})
	frozenBuild := newCase(frozenBuildID, tree.Name, "file", "http")
	frozenBuild.Request.Spelling = artB.Predicate.ClickHouseVersion
	frozenBuild.Request.Frozen = true
	frozenBuild.Setup.Lock = strp(frozenBuildID)
	frozenBuild.Expect.OK = false
	frozenBuild.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
	frozenBuild.Expect.MessageContains = strp("signed predicate missing string field build")
	frozenBuild.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + artB.LayerDesc.Digest, "GET .*/referrers/"}
	cases = append(cases, frozenBuild)

	// resolve-build-signed-predicate-missing-library-sha256: resolve refuses
	// the same predicate, with the same text.
	resolveMissing := newCase("resolve-build-signed-predicate-missing-library-sha256", tree.Name, "file", "http")
	resolveMissing.Request.Spelling = art.Predicate.ClickHouseVersion
	resolveMissing.Expect.OK = false
	resolveMissing.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
	resolveMissing.Expect.MessageContains = strp("signed predicate missing string field library_sha256")
	resolveMissing.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + art.LayerDesc.Digest}
	cases = append(cases, resolveMissing)

	flushTrees(fs, tree)
	return cases
}
