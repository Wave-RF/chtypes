package main

import (
	"crypto/ed25519"
	"encoding/base64"
	"fmt"
	"slices"
	"strconv"
)

// compositecases.go — the cases only a corpus with composite signatures has
// (corpusAlgorithm). A channel that verifies MLDSA65-Ed25519-SHA512 accepts
// nothing less than both halves, by one key, over the RFC's framing, for every
// kind of statement it reads.

// compositeFault is one way a signature under the composite test key is not its
// composite signature, though its parts are genuine.
type compositeFault struct {
	name string
	sign func(k compositeSigner, message []byte) []byte
}

// compositeFaults are refused under every kind of statement: an artifact, a
// goldens document, a revocation and the fetch fixtures. A client may check one
// kind in code of its own, so each kind gets every fault.
var compositeFaults = []compositeFault{
	// The right length with one half broken.
	{"mldsa-half-corrupt", func(k compositeSigner, m []byte) []byte {
		sig := k.sign(m)
		sig[0] ^= 0xFF
		return sig
	}},
	{"ed25519-half-corrupt", func(k compositeSigner, m []byte) []byte {
		sig := k.sign(m)
		sig[len(sig)-1] ^= 0xFF
		return sig
	}},
	// One half alone.
	{"mldsa-half-only", func(k compositeSigner, m []byte) []byte {
		half, _ := k.halves(m)
		return half
	}},
	{"ed25519-half-only", func(k compositeSigner, m []byte) []byte {
		_, half := k.halves(m)
		return half
	}},
	// Both halves, the wrong way round, and with one byte after them.
	{"halves-swapped", func(k compositeSigner, m []byte) []byte {
		mldsaHalf, ed25519Half := k.halves(m)
		return slices.Concat(ed25519Half, mldsaHalf)
	}},
	{"trailing-byte", func(k compositeSigner, m []byte) []byte {
		return append(k.sign(m), 0)
	}},
	// One byte before them, and one between them.
	{"leading-byte", func(k compositeSigner, m []byte) []byte {
		return append([]byte{0}, k.sign(m)...)
	}},
	{"byte-between-halves", func(k compositeSigner, m []byte) []byte {
		mldsaHalf, ed25519Half := k.halves(m)
		return slices.Concat(mldsaHalf, []byte{0}, ed25519Half)
	}},
	// An Ed25519 signature by a key that is no part of the composite one: the v1
	// corpus's test key.
	{"signed-by-an-ed25519-key", func(_ compositeSigner, m []byte) []byte {
		return ed25519TestKey.Private.sign(m)
	}},
	// One algorithm's own signature of the message, by that half of the key: the
	// Ed25519 one is what a channel's signatures were before composite ones.
	{"key-signs-plain-ed25519", func(k compositeSigner, m []byte) []byte {
		return ed25519.Sign(k.ed, m)
	}},
	{"key-signs-plain-mldsa", func(k compositeSigner, m []byte) []byte {
		return k.signMLDSA(m, "")
	}},
	// Two such signatures joined, at the composite length: no framing.
	{"standalone-halves", func(k compositeSigner, m []byte) []byte {
		return slices.Concat(k.signMLDSA(m, ""), ed25519.Sign(k.ed, m))
	}},
	// The RFC's framing, with the ML-DSA half signed without its context string.
	{"mldsa-context-empty", func(k compositeSigner, m []byte) []byte {
		f := framed(m)
		return slices.Concat(k.signMLDSA(f, ""), ed25519.Sign(k.ed, f))
	}},
}

// buildCompositeSignatureCases builds the "trust-composite" and
// "fixtures-composite" trees. It adds nothing to an Ed25519 corpus.
func buildCompositeSignatureCases(fs *FileSet) []Case {
	composite, ok := testKey.Private.(compositeSigner)
	if !ok {
		return nil
	}
	other := otherKey.Private.(compositeSigner)
	var cases []Case
	tree := NewTree("trust-composite")

	entry := func(keyID string, sig []byte) dsseSignature {
		return dsseSignature{KeyID: keyID, Sig: base64.StdEncoding.EncodeToString(sig)}
	}
	builds := 0
	unsigned := func() PlatformArtifact {
		builds++
		return buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.5."+strconv.Itoa(builds), fmt.Sprintf("20260805.%06d", builds), "lts",
			ArtifactOptions{SkipSigning: true, LibraryContentSeed: tree.Name + "-" + strconv.Itoa(builds)})
	}
	statementOf := func(art PlatformArtifact) []byte {
		return buildStatement(libraryNameFor(art.PlatformKey)+"-"+art.PlatformKey+".tar.zst", digestHexPart(art.LayerDesc.Digest),
			C.PredicateTypes.Artifact, art.Predicate)
	}
	// add makes one case: a tag of its own, whose build's only referrer is one
	// bundle with the given signatures.
	add := func(id string, signatures func(message []byte) []dsseSignature, expect func(c *Case, art PlatformArtifact)) {
		art := unsigned()
		statement := statementOf(art)
		attachSignatureReferrer(tree, art.ManifestDesc,
			bundleOf(testKey.KeyID, dssePayloadType, statement, signatures(pae(dssePayloadType, statement))))
		tag := "t-" + id
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = tag
		expect(&c, art)
		cases = append(cases, c)
	}
	served := func(c *Case, art PlatformArtifact) { c.serves(art, signedBy(testKey)) }
	untrusted := func(c *Case, _ PlatformArtifact) { c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", "") }

	// An entry of another algorithm beside the composite one, in either order:
	// the signature that decides is the composite one.
	add("composite-after-ed25519-entry", func(m []byte) []dsseSignature {
		return []dsseSignature{entry(ed25519TestKey.KeyID, ed25519TestKey.Private.sign(m)), entry(testKey.KeyID, composite.sign(m))}
	}, served)
	add("composite-before-ed25519-entry", func(m []byte) []dsseSignature {
		return []dsseSignature{entry(testKey.KeyID, composite.sign(m)), entry(ed25519TestKey.KeyID, ed25519TestKey.Private.sign(m))}
	}, served)

	// An artifact under each fault, one case each.
	for _, f := range compositeFaults {
		add("composite-"+f.name, func(m []byte) []dsseSignature {
			return []dsseSignature{entry(testKey.KeyID, f.sign(composite, m))}
		}, untrusted)
	}

	// Two trusted keys. The control is signed by the second; then each half is
	// genuine and by a trusted key, but not both by the same one.
	trusting := func(keys []SigningKey, expect func(*Case, PlatformArtifact)) func(*Case, PlatformArtifact) {
		return func(c *Case, art PlatformArtifact) {
			var list []string
			for _, k := range keys {
				list = append(list, publicHex(k))
			}
			c.trusts(keys, list...)
			expect(c, art)
		}
	}
	both := []SigningKey{testKey, otherKey}
	add("composite-second-of-two-trusted-keys", func(m []byte) []dsseSignature {
		return []dsseSignature{entry(otherKey.KeyID, other.sign(m))}
	}, trusting(both, func(c *Case, art PlatformArtifact) { c.serves(art, signedBy(otherKey)) }))
	add("composite-halves-of-two-trusted-keys", func(m []byte) []dsseSignature {
		mldsaHalf, _ := composite.halves(m)
		_, ed25519Half := other.halves(m)
		return []dsseSignature{entry(testKey.KeyID, slices.Concat(mldsaHalf, ed25519Half))}
	}, trusting(both, untrusted))
	add("composite-halves-of-two-trusted-keys-reversed", func(m []byte) []dsseSignature {
		mldsaHalf, _ := other.halves(m)
		_, ed25519Half := composite.halves(m)
		return []dsseSignature{entry(testKey.KeyID, slices.Concat(mldsaHalf, ed25519Half))}
	}, trusting(both, untrusted))

	// An Ed25519 key in the channel's trust list is a mistake in the call's own
	// configuration, alone or beside a composite key that signed the build: an
	// error before any request, and none of the codes a fetch fails with.
	misconfigured := func(n int) func(*Case, PlatformArtifact) {
		return func(c *Case, _ PlatformArtifact) {
			c.misconfigured(filled(C.Texts.TrustWrongLength, "where", C.Texts.TrustListOption, "n", strconv.Itoa(n),
				"got", strconv.Itoa(len(ed25519TestKey.Public)), "algorithm", algorithmComposite, "want", strconv.Itoa(len(testKey.Public))))
		}
	}
	add("composite-trust-list-ed25519-key", func(m []byte) []dsseSignature {
		return []dsseSignature{entry(ed25519TestKey.KeyID, ed25519TestKey.Private.sign(m))}
	}, trusting([]SigningKey{ed25519TestKey}, misconfigured(1)))
	genuine := func(m []byte) []dsseSignature { return []dsseSignature{entry(testKey.KeyID, composite.sign(m))} }
	add("composite-trust-list-ed25519-key-first", genuine, trusting([]SigningKey{ed25519TestKey, testKey}, misconfigured(1)))
	add("composite-trust-list-ed25519-key-last", genuine, trusting([]SigningKey{testKey, ed25519TestKey}, misconfigured(2)))

	// Revocations: one build, and one revocation of it under each fault. Each is
	// ignored with its warning, and the build is served.
	art := unsigned()
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statementOf(art)))
	tree.PutManifest("t-composite-revocations", ociManifestMediaType, artifactIndexBytes(tree, art))
	c := newCase("revocation-composite-faults-ignored", tree.Name, "file", "http")
	c.Request.Spelling = "t-composite-revocations"
	c.serves(art, signedBy(testKey))
	for i, f := range compositeFaults {
		adv := advisoryN(20+i, "other", "")
		adv.Summary = "fixture revocation signed with the fault " + f.name
		referrer, _ := attachRevocation(tree, art, adv, revocationVariant{
			sign: func(m []byte) []byte { return f.sign(composite, m) }})
		c.Expect.Warnings = append(c.Expect.Warnings, ignoredWarning(referrer, art.ManifestDesc.Digest))
	}
	c.Expect.WarningsMax = intp(len(compositeFaults))
	cases = append(cases, c)

	// Goldens: one document under each fault, each of a higher revision than the
	// one that is signed. A client that took any of them would answer with it.
	art = unsigned()
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statementOf(art)))
	signed := attachGoldensSpec(tree, art.ManifestDesc, GoldensSpec{Seed: "composite-signed", PredicateType: C.PredicateTypes.Goldens, Revision: 1})
	for i, f := range compositeFaults {
		attachGoldensSpec(tree, art.ManifestDesc, GoldensSpec{Seed: "composite-" + f.name, PredicateType: C.PredicateTypes.Goldens, Revision: 2 + i,
			Sign: func(m []byte) []byte { return f.sign(composite, m) }})
	}
	c = newCase("goldens-composite-faults-skipped", tree.Name, "file", "http")
	c.Request.Spelling = art.ManifestDesc.Digest
	c.Expect.OK = true
	c.Expect.Manifest = strp(signed.Digest)
	c.Expect.LibrarySHA256 = strp(sha256Hex(mustGetBlob(tree, goldensOnlyLayerDigest(tree, signed))))
	c.Expect.WarningsMax = intp(0)
	cases = append(cases, c)

	// The fetch fixtures: one document whose only bundles are the faulty ones.
	fixtures := NewFixturesRepoTree("fixtures-composite")
	content := []byte(`{"schema":1,"note":"a stand-in sdk-fetch-fixtures artifact that no genuine signature covers"}` + "\n")
	contentDesc := fixtures.PutBlob(C.MediaTypes.Layer, content)
	manifest := buildReferrerManifestStandalone(fixtures, C.MediaTypes.FixturesArtifactType, contentDesc)
	statement := buildStatement("sdk-fetch-fixtures.tar.zst", digestHexPart(contentDesc.Digest), C.PredicateTypes.Fixtures, map[string]any{"schema": 1})
	for _, f := range compositeFaults {
		attachSignatureReferrer(fixtures, manifest, bundleSignedBy(func(m []byte) []byte { return f.sign(composite, m) }, statement))
	}
	c = newCase("fixtures-composite-faults-refused", fixtures.Name, "file", "http")
	c.Request.Spelling = manifest.Digest
	c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", "")
	cases = append(cases, c)

	// Every kind of statement needs both halves by one key, though the call
	// trusts two: halves by different ones are no signature.
	halves := func(m []byte) []byte {
		mldsaHalf, _ := composite.halves(m)
		_, ed25519Half := other.halves(m)
		return slices.Concat(mldsaHalf, ed25519Half)
	}
	reversed := func(m []byte) []byte {
		mldsaHalf, _ := other.halves(m)
		_, ed25519Half := composite.halves(m)
		return slices.Concat(mldsaHalf, ed25519Half)
	}
	crossed := []func([]byte) []byte{halves, reversed}
	twoKeys := func(c *Case) { c.trusts(both, publicHex(testKey), publicHex(otherKey)) }

	art = unsigned()
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statementOf(art)))
	tree.PutManifest("t-composite-crossed-revocations", ociManifestMediaType, artifactIndexBytes(tree, art))
	c = newCase("revocation-composite-halves-of-two-trusted-keys", tree.Name, "file", "http")
	c.Request.Spelling = "t-composite-crossed-revocations"
	c.serves(art, signedBy(testKey))
	twoKeys(&c)
	for i, sign := range crossed {
		referrer, _ := attachRevocation(tree, art, advisoryN(40+i, "other", ""), revocationVariant{sign: sign})
		c.Expect.Warnings = append(c.Expect.Warnings, ignoredWarning(referrer, art.ManifestDesc.Digest))
	}
	c.Expect.WarningsMax = intp(len(crossed))
	cases = append(cases, c)

	art = unsigned()
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statementOf(art)))
	signed = attachGoldensSpec(tree, art.ManifestDesc, GoldensSpec{Seed: "composite-crossed-signed", PredicateType: C.PredicateTypes.Goldens, Revision: 1})
	for i, sign := range crossed {
		attachGoldensSpec(tree, art.ManifestDesc, GoldensSpec{Seed: "composite-crossed-" + strconv.Itoa(i), PredicateType: C.PredicateTypes.Goldens,
			Revision: 2 + i, Sign: sign})
	}
	c = newCase("goldens-composite-halves-of-two-trusted-keys", tree.Name, "file", "http")
	c.Request.Spelling = art.ManifestDesc.Digest
	c.Expect.Manifest = strp(signed.Digest)
	c.Expect.LibrarySHA256 = strp(sha256Hex(mustGetBlob(tree, goldensOnlyLayerDigest(tree, signed))))
	c.Expect.WarningsMax = intp(0)
	twoKeys(&c)
	cases = append(cases, c)

	crossedFixtures := NewFixturesRepoTree("fixtures-composite-crossed")
	contentDesc = crossedFixtures.PutBlob(C.MediaTypes.Layer, content)
	manifest = buildReferrerManifestStandalone(crossedFixtures, C.MediaTypes.FixturesArtifactType, contentDesc)
	for _, sign := range crossed {
		attachSignatureReferrer(crossedFixtures, manifest, bundleSignedBy(sign, statement))
	}
	c = newCase("fixtures-composite-halves-of-two-trusted-keys", crossedFixtures.Name, "file", "http")
	c.Request.Spelling = manifest.Digest
	c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", "")
	twoKeys(&c)
	cases = append(cases, c)

	flushTrees(fs, tree, fixtures, crossedFixtures)
	return cases
}
