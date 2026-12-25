package main

import (
	"encoding/base64"
	"strings"
)

// genericcases.go — the generic signed-artifact fetch (`fetch_signed`),
// which goldens and the SDK's own fetch fixtures reuse (plan §1.3/§7.7;
// docs/guides/fetch-v1.md §9, §10).
//
// Convention (decided here, lane 0B, recorded in docs/guides/fetch-v1.md
// §10): a case whose id starts with "goldens-" or "fixtures-" exercises
// `fetch_signed(repository, ref, predicate_type)` instead of `ensure()`.
// `request.spelling` carries the exact ref to resolve — always a bare
// `sha256:<hex>` digest, since neither goldens nor the fixtures repository
// is ever discovered by tag — and `expect.manifest`/`expect.library_sha256`
// name the GOLDENS or FIXTURES artifact's own manifest digest and content
// hash, not a platform manifest's. For goldens, the ref is the SUBJECT
// platform manifest and fetch_signed itself discovers, verifies and selects
// among its goldens referrers (highest `revision`; §9). cases.schema.json has no separate case
// shape for this because the request/expect fields it already defines are
// sufficient; inventing a second shape would be a change to the frozen
// contract (lane 0A's, not this lane's to make).
func buildGenericCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("generic")

	// --- goldens-artifact-ok: fetch_signed finds and verifies the one
	// goldens referrer of a platform manifest. ------------------------------
	subjectOK := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.13.1.1", "20261301.000001", "lts", ArtifactOptions{LibraryContentSeed: "generic-goldens-ok"})
	goldensOK := attachGoldens(tree, subjectOK.ManifestDesc, "generic-ok", C.PredicateTypes.Goldens)
	goldensOKContent := mustGetBlob(tree, goldensOnlyLayerDigest(tree, goldensOK))
	goldensOKCase := newCase("goldens-artifact-ok", "generic", "file", "http")
	goldensOKCase.Request.Spelling = subjectOK.ManifestDesc.Digest
	goldensOKCase.Expect.OK = true
	goldensOKCase.Expect.Manifest = strp(goldensOK.Digest)
	goldensOKCase.Expect.LibrarySHA256 = strp(sha256Hex(goldensOKContent))
	goldensOKCase.Expect.WarningsMax = intp(0)
	cases = append(cases, goldensOKCase)

	// --- goldens-predicate-type-wrong: the goldens referrer's OWN
	// signature statement carries the ARTIFACT predicate type, not
	// goldens's — CORRUPT, the same "predicateType must match" rule §4
	// applies to every signed object, not only platform manifests. ---------
	subjectWrong := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.13.1.2", "20261301.000002", "lts", ArtifactOptions{LibraryContentSeed: "generic-goldens-wrong"})
	goldensWrong := attachGoldens(tree, subjectWrong.ManifestDesc, "generic-wrong", C.PredicateTypes.Artifact)
	goldensWrongCase := newCase("goldens-predicate-type-wrong", "generic", "file", "http")
	goldensWrongCase.Request.Spelling = subjectWrong.ManifestDesc.Digest
	goldensWrongCase.Expect.OK = false
	goldensWrongCase.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
	_ = goldensWrong
	cases = append(cases, goldensWrongCase)

	// --- goldens-predicate-type-wrong-allow-unsigned: the same document, in a
	// call that allows an unsigned one. Its signature verifies, so it is not an
	// unsigned document: the statement is still the wrong one, and CORRUPT. --
	goldensWrongAllow := newCase("goldens-predicate-type-wrong-allow-unsigned", "generic", "file", "http")
	goldensWrongAllow.Request.Spelling = subjectWrong.ManifestDesc.Digest
	goldensWrongAllow.Request.AllowUnsigned = true
	goldensWrongAllow.Expect.OK = false
	goldensWrongAllow.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
	goldensWrongAllow.Expect.WarningsMax = intp(0)
	cases = append(cases, goldensWrongAllow)

	// --- goldens revision selection (docs/guides/fetch-v1.md §9): the
	// registry is append-only, so a corrected goldens set is a SECOND goldens
	// referrer of the same platform manifest; fetch_signed verifies every
	// candidate, reads each verified predicate's integer `revision`, and picks
	// the highest. `request.spelling` is the platform manifest; `expect.manifest`
	// and `expect.library_sha256` name the CHOSEN document. ------------------
	revCase := func(id string, subject PlatformArtifact) Case {
		c := newCase(id, "generic", "file", "http")
		c.Request.Spelling = subject.ManifestDesc.Digest
		return c
	}
	revExpectDoc := func(c *Case, g Descriptor) {
		c.Expect.OK = true
		c.Expect.Manifest = strp(g.Digest)
		c.Expect.LibrarySHA256 = strp(sha256Hex(mustGetBlob(tree, goldensOnlyLayerDigest(tree, g))))
		c.Expect.WarningsMax = intp(0)
	}
	revExpectCorrupt := func(c *Case) {
		c.Expect.OK = false
		c.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
	}
	newSubject := func(n, seed string) PlatformArtifact {
		return buildPlatformArtifact(tree, testKey, "linux-arm64", "26.13.2."+n, "20261302.00000"+n, "lts", ArtifactOptions{LibraryContentSeed: seed})
	}

	// goldens-revision-highest: revisions 1 and 2, the lower listed first.
	subjHigh := newSubject("1", "generic-rev-highest")
	gHigh1 := attachGoldensSpec(tree, subjHigh.ManifestDesc, GoldensSpec{Seed: "rev-highest-1", PredicateType: C.PredicateTypes.Goldens, Revision: 1})
	gHigh2 := attachGoldensSpec(tree, subjHigh.ManifestDesc, GoldensSpec{Seed: "rev-highest-2", PredicateType: C.PredicateTypes.Goldens, Revision: 2})
	_ = gHigh1
	highCase := revCase("goldens-revision-highest", subjHigh)
	revExpectDoc(&highCase, gHigh2)
	cases = append(cases, highCase)

	// goldens-revision-tie: two different documents, both revision 3.
	subjTie := newSubject("2", "generic-rev-tie")
	attachGoldensSpec(tree, subjTie.ManifestDesc, GoldensSpec{Seed: "rev-tie-a", PredicateType: C.PredicateTypes.Goldens, Revision: 3})
	attachGoldensSpec(tree, subjTie.ManifestDesc, GoldensSpec{Seed: "rev-tie-b", PredicateType: C.PredicateTypes.Goldens, Revision: 3})
	tieCase := revCase("goldens-revision-tie", subjTie)
	revExpectCorrupt(&tieCase)
	cases = append(cases, tieCase)

	// goldens-revision-missing: one candidate whose verified predicate has no
	// `revision`.
	subjMissing := newSubject("3", "generic-rev-missing")
	attachGoldensSpec(tree, subjMissing.ManifestDesc, GoldensSpec{Seed: "rev-missing", PredicateType: C.PredicateTypes.Goldens, OmitRevision: true})
	missingCase := revCase("goldens-revision-missing", subjMissing)
	revExpectCorrupt(&missingCase)
	cases = append(cases, missingCase)

	// goldens-revision-unverified-higher: revision 5 with a bad signature is
	// skipped, never chosen; revision 4 (valid) wins.
	subjUnv := newSubject("4", "generic-rev-unverified")
	attachGoldensSpec(tree, subjUnv.ManifestDesc, GoldensSpec{Seed: "rev-unverified-5", PredicateType: C.PredicateTypes.Goldens, Revision: 5, CorruptSignature: true})
	gUnv4 := attachGoldensSpec(tree, subjUnv.ManifestDesc, GoldensSpec{Seed: "rev-unverified-4", PredicateType: C.PredicateTypes.Goldens, Revision: 4})
	unvCase := revCase("goldens-revision-unverified-higher", subjUnv)
	revExpectDoc(&unvCase, gUnv4)
	cases = append(cases, unvCase)

	// goldens-revision-same-doc: the same blob under revision 2 with two
	// bundles is one document, not a tie.
	subjSame := newSubject("5", "generic-rev-same")
	gSame := attachGoldensSpec(tree, subjSame.ManifestDesc, GoldensSpec{Seed: "rev-same", PredicateType: C.PredicateTypes.Goldens, Revision: 2, SecondBundle: true})
	sameCase := revCase("goldens-revision-same-doc", subjSame)
	revExpectDoc(&sameCase, gSame)
	cases = append(cases, sameCase)

	// A boolean is not an integer, and neither is a float such as 1.0: each is
	// a verified candidate with an unusable revision, so CORRUPT.
	subjBool := newSubject("6", "generic-rev-bool")
	attachGoldensSpec(tree, subjBool.ManifestDesc, GoldensSpec{Seed: "rev-bool", PredicateType: C.PredicateTypes.Goldens, Revision: true})
	boolCase := revCase("goldens-revision-not-integer-bool", subjBool)
	revExpectCorrupt(&boolCase)
	cases = append(cases, boolCase)

	subjFloat := newSubject("7", "generic-rev-float")
	attachGoldensSpec(tree, subjFloat.ManifestDesc, GoldensSpec{Seed: "rev-float", PredicateType: C.PredicateTypes.Goldens, Revision: rawJSON("1.0")})
	floatCase := revCase("goldens-revision-not-integer-float", subjFloat)
	revExpectCorrupt(&floatCase)
	cases = append(cases, floatCase)

	// --- goldens-allow-unsigned: the one goldens document carries no signature
	// and the call allows unsigned, so it is returned with one warning. The
	// subject platform manifest is signed as usual. ---------------------------
	subjAllow := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.13.3.1", "20261303.000001", "lts", ArtifactOptions{LibraryContentSeed: "generic-goldens-unsigned"})
	gAllow := attachGoldensSpec(tree, subjAllow.ManifestDesc, GoldensSpec{Seed: "allow-unsigned", PredicateType: C.PredicateTypes.Goldens, Revision: 1, Unsigned: true})
	allowCase := newCase("goldens-allow-unsigned", "generic", "file", "http")
	allowCase.Request.Spelling = subjAllow.ManifestDesc.Digest
	allowCase.Request.AllowUnsigned = true
	allowCase.Expect.OK = true
	allowCase.Expect.Manifest = strp(gAllow.Digest)
	allowCase.Expect.LibrarySHA256 = strp(sha256Hex(mustGetBlob(tree, goldensOnlyLayerDigest(tree, gAllow))))
	allowCase.Expect.Warnings = []string{C.Texts.WarningUnsigned}
	allowCase.Expect.WarningsMax = intp(1)
	cases = append(cases, allowCase)

	// --- goldens-allow-unsigned-variable-only: the same document in a call
	// where only the variable is set. It allows nothing: refused, and the call
	// says that the variable is ignored. --------------------------------------
	variableOnly := func(id, treeName, subject string) {
		c := newCase(id, treeName, "file", "http")
		c.Request.Spelling = subject
		c.Env[C.Env.AllowUnsigned] = "1"
		c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", "")
		c.Expect.MessageExcludes = []string{C.Env.AllowUnsigned}
		c.Expect.Notices = []string{variableNotRead()}
		cases = append(cases, c)
	}
	variableOnly("goldens-allow-unsigned-variable-only", "generic", subjAllow.ManifestDesc.Digest)

	// --- goldens-allow-unsigned-two-documents: two unsigned documents have no
	// revision to choose by, so none can be chosen: CORRUPT, not a guess. ----
	subjTwo := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.13.3.2", "20261303.000002", "lts", ArtifactOptions{LibraryContentSeed: "generic-goldens-unsigned-two"})
	attachGoldensSpec(tree, subjTwo.ManifestDesc, GoldensSpec{Seed: "allow-unsigned-a", PredicateType: C.PredicateTypes.Goldens, Revision: 1, Unsigned: true})
	attachGoldensSpec(tree, subjTwo.ManifestDesc, GoldensSpec{Seed: "allow-unsigned-b", PredicateType: C.PredicateTypes.Goldens, Revision: 1, Unsigned: true})
	twoCase := newCase("goldens-allow-unsigned-two-documents", "generic", "file", "http")
	twoCase.Request.Spelling = subjTwo.ManifestDesc.Digest
	twoCase.Request.AllowUnsigned = true
	revExpectCorrupt(&twoCase)
	twoCase.Expect.MessageContains = strp("unsigned goldens documents of")
	twoCase.Expect.WarningsMax = intp(0)
	cases = append(cases, twoCase)

	flushTrees(fs, tree)

	// --- fixtures-digest-pin-no-tag-fallback: the SDK's own fetch-fixtures
	// repository, pinned by digest, with NO tag anywhere — proving a tag
	// fallback is never tried for it (lane 0B's brief, 2026-10-01). ---------
	fixturesTree := NewFixturesRepoTree("fixtures-digest-pin")
	fixturesContent := []byte(`{"schema":1,"note":"a stand-in sdk-fetch-fixtures artifact; see tests/fixtures/fetch-v1/README or docs/guides/fetch-v1.md §10"}` + "\n")
	fixturesContentDesc := fixturesTree.PutBlob(C.MediaTypes.Layer, fixturesContent)
	fixturesManifest := buildReferrerManifestStandalone(fixturesTree, C.MediaTypes.FixturesArtifactType, fixturesContentDesc)
	fixturesStatement := buildStatement("sdk-fetch-fixtures.tar.zst", digestHexPart(fixturesContentDesc.Digest), C.PredicateTypes.Fixtures,
		map[string]any{"schema": 1})
	fixturesBundle := attachSignatureReferrer(fixturesTree, fixturesManifest, signBundle(testKey.KeyID, testKey.Private, fixturesStatement))
	flushTrees(fs, fixturesTree)

	fixturesCase := newCase("fixtures-digest-pin-no-tag-fallback", "fixtures-digest-pin", "file", "http")
	fixturesCase.Request.Spelling = fixturesManifest.Digest
	fixturesCase.Expect.OK = true
	fixturesCase.Expect.Manifest = strp(fixturesManifest.Digest)
	fixturesCase.Expect.LibrarySHA256 = strp(sha256Hex(fixturesContent))
	fixturesCase.Expect.Requests.NoneMatching = []string{"GET .*/manifests/(?!sha256:)"} // no tag-shaped manifest GET
	fixturesCase.Expect.WarningsMax = intp(0)
	cases = append(cases, fixturesCase)

	// --- the same artifact from a source that answers some routes its own way.
	inFixtures := strings.TrimPrefix(C.Registry.FixturesRepositorySuffix, "/") + "/"
	fixturesAPI := inFixtures + "referrers/" + fixturesManifest.Digest
	fixturesTag := inFixtures + "manifests/sha256-" + digestHexPart(fixturesManifest.Digest)
	scriptedFixtures := func(id string, primary, second []httpRoute) Case {
		c := newCase(id, fixturesTree.Name, "http")
		c.HTTPScript = strp(id)
		c.Request.Spelling = fixturesManifest.Digest
		c.Expect.Sleeps = retries(0)
		fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: fixturesTree.Name, Routes: primary, SecondOriginRoutes: second}))
		return c
	}

	// --- fixtures-second-base-signed-listing-empty: two bases. The first one's
	// listing names nothing, and only the second one's referrers API names the
	// signature: neither has a fallback tag. ----------------------------------
	fixturesSecond := scriptedFixtures("fixtures-second-base-signed-listing-empty",
		[]httpRoute{namesNothing(fixturesAPI), answers(fixturesTag, 404)},
		[]httpRoute{
			{Method: "GET", Path: repositoryRoute + fixturesAPI, Responses: []httpResponse{{FromTree: true}}},
			answers(fixturesTag, 404),
		})
	fixturesSecond.Request.Bases = []string{"{base}", "{base2}"}
	fixturesSecond.Expect.OK = true
	fixturesSecond.Expect.Manifest = strp(fixturesManifest.Digest)
	fixturesSecond.Expect.LibrarySHA256 = strp(sha256Hex(fixturesContent))
	fixturesSecond.Expect.WarningsMax = intp(0)
	cases = append(cases, fixturesSecond)

	// --- fixtures-unread-*: a call that allows an unsigned artifact, where the
	// signature is one it could not read (guide §4). An empty listing is an
	// answer and a fallback tag that answers 403 is not; a bundle with the wrong
	// bytes is never read. A client may ask for the layer before the signature,
	// so neither case says anything about layer requests. ----------------------
	for _, u := range []struct {
		id     string
		routes []httpRoute
		code   string
	}{
		{"fixtures-unread-listing-fallback-tag-forbidden", []httpRoute{namesNothing(fixturesAPI), answers(fixturesTag, 403)}, "CHTYPES_SOURCE_FORBIDDEN"},
		{"fixtures-unread-signature-bundle-wrong-bytes", []httpRoute{answers(inFixtures+"blobs/"+fixturesBundle, 200, respelledBundle(fixturesTree, fixturesBundle))}, "CHTYPES_ARTIFACT_CORRUPT"},
	} {
		c := scriptedFixtures(allowID(u.id, true), u.routes, []httpRoute{})
		c.Request.AllowUnsigned = true
		c.refuses(u.code, "")
		cases = append(cases, c)
	}

	// --- fixtures-allow-unsigned / fixtures-allow-unsigned-signed: the same
	// artifact with no signature referrer returns with one warning when the
	// call allows unsigned; the signed artifact with the same option returns
	// none (the option is not a warning by itself). The unsigned case carries no
	// tag-fallback request pattern: with no signature in the referrers list a
	// client also reads the referrers fallback tag, a manifests/sha256-<hex> GET. ---------------------------
	unsignedTree := NewFixturesRepoTree("fixtures-allow-unsigned")
	unsignedContent := []byte(`{"schema":1,"note":"a stand-in sdk-fetch-fixtures artifact with no signature"}` + "\n")
	unsignedContentDesc := unsignedTree.PutBlob(C.MediaTypes.Layer, unsignedContent)
	unsignedManifest := buildReferrerManifestStandalone(unsignedTree, C.MediaTypes.FixturesArtifactType, unsignedContentDesc)
	signedContent := []byte(`{"schema":1,"note":"a stand-in sdk-fetch-fixtures artifact, signed, fetched with allow_unsigned"}` + "\n")
	signedContentDesc := unsignedTree.PutBlob(C.MediaTypes.Layer, signedContent)
	signedManifest := buildReferrerManifestStandalone(unsignedTree, C.MediaTypes.FixturesArtifactType, signedContentDesc)
	signedStatement := buildStatement("sdk-fetch-fixtures.tar.zst", digestHexPart(signedContentDesc.Digest), C.PredicateTypes.Fixtures,
		map[string]any{"schema": 1})
	attachSignatureReferrer(unsignedTree, signedManifest, signBundle(testKey.KeyID, testKey.Private, signedStatement))
	flushTrees(fs, unsignedTree)

	fixturesAllow := newCase("fixtures-allow-unsigned", "fixtures-allow-unsigned", "file", "http")
	fixturesAllow.Request.Spelling = unsignedManifest.Digest
	fixturesAllow.Request.AllowUnsigned = true
	fixturesAllow.Expect.OK = true
	fixturesAllow.Expect.Manifest = strp(unsignedManifest.Digest)
	fixturesAllow.Expect.LibrarySHA256 = strp(sha256Hex(unsignedContent))
	fixturesAllow.Expect.Warnings = []string{C.Texts.WarningUnsigned}
	fixturesAllow.Expect.WarningsMax = intp(1)
	cases = append(cases, fixturesAllow)
	variableOnly("fixtures-allow-unsigned-variable-only", "fixtures-allow-unsigned", unsignedManifest.Digest)

	fixturesAllowSigned := newCase("fixtures-allow-unsigned-signed", "fixtures-allow-unsigned", "file", "http")
	fixturesAllowSigned.Request.Spelling = signedManifest.Digest
	fixturesAllowSigned.Request.AllowUnsigned = true
	fixturesAllowSigned.Expect.OK = true
	fixturesAllowSigned.Expect.Manifest = strp(signedManifest.Digest)
	fixturesAllowSigned.Expect.LibrarySHA256 = strp(sha256Hex(signedContent))
	fixturesAllowSigned.Expect.WarningsMax = intp(0)
	fixturesAllowSigned.Expect.Requests.NoneMatching = []string{patternTagManifest}
	cases = append(cases, fixturesAllowSigned)

	return cases
}

// goldensOnlyLayerDigest reads back the one layer digest a goldens
// referrer manifest carries, so the case can assert its content hash
// without the caller having to thread an extra return value through
// attachGoldens.
func goldensOnlyLayerDigest(tree *Tree, goldensManifestDesc Descriptor) string {
	var m ImageManifest
	if err := unmarshalJSON(mustGetManifest(tree, goldensManifestDesc.Digest), &m); err != nil {
		panic(err)
	}
	return m.Layers[0].Digest
}

// buildReferrerManifestStandalone is buildReferrerManifest without a
// subject — the fixtures-repo artifact is not itself a referrer of
// anything (it is a top-level artifact in its own repository), but it
// shares the same empty-config, one-layer manifest shape every referrer
// here uses.
func buildReferrerManifestStandalone(tree *Tree, artifactType string, layerDesc Descriptor) Descriptor {
	// The empty config must exist as a real blob, not only as an embedded
	// `data` convenience — see buildReferrerManifest's comment (measured
	// against a real registry host, 2026-10-02: BLOB_UNKNOWN otherwise).
	tree.PutBlob(C.MediaTypes.EmptyConfig, emptyConfigBlob)
	manifest := ImageManifest{
		SchemaVersion: 2,
		MediaType:     ociManifestMediaType,
		ArtifactType:  artifactType,
		Config: Descriptor{
			MediaType: C.MediaTypes.EmptyConfig,
			Digest:    digestOf(emptyConfigBlob),
			Size:      int64(len(emptyConfigBlob)),
			Data:      base64.StdEncoding.EncodeToString(emptyConfigBlob),
		},
		Layers: []Descriptor{layerDesc},
	}
	desc := tree.PutManifest("", ociManifestMediaType, canonicalJSON(manifest))
	desc.ArtifactType = artifactType
	return desc
}
