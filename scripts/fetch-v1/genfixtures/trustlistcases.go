package main

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"slices"
	"strconv"
	"strings"
)

// trustlistcases.go — a call that is handed a trust list of its own, entry by
// entry (docs/guides/fetch-v1.md §4), on the production generation-2 channel:
// what an entry may be, what is refused before any request, what is printed
// when the list is not the channel's default one, and a call with no list at
// all. And a channel that verifies Ed25519 where a composite signature is
// served, for every kind of statement.

// filled is a shared text with its slots filled: name, value, name, value...
func filled(text string, slots ...string) string {
	for i := 0; i < len(slots); i += 2 {
		text = strings.ReplaceAll(text, "{"+slots[i]+"}", slots[i+1])
	}
	if strings.ContainsAny(text, "{}") {
		panic("genfixtures: a slot is left in " + text)
	}
	return text
}

// trusts hands the call the trust list entries, word for word, and expects the
// line that says which keys it trusts instead of the default ones.
func (c *Case) trusts(keys []SigningKey, entries ...string) {
	c.Request.Trust, c.Request.TrustedKeys = "listed", entries
	var ids []string
	for _, k := range keys {
		ids = append(ids, k.KeyID)
	}
	if fixtureABI == 1 {
		return // the v1 contract prints no such line
	}
	c.Expect.Notices = append(c.Expect.Notices, filled(C.Texts.WarningTrustReplaced,
		"n", strconv.Itoa(len(entries)), "source", C.Texts.TrustListOption, "keyids", strings.Join(ids, ", ")))
}

// misconfigured expects the call to fail with text, a usage error, before any
// request and before anything is written or printed.
func (c *Case) misconfigured(text string) {
	c.beforeAnything("")
	c.Expect.MessageContains = strp(text)
	c.Expect.Notices = nil
	c.Expect.MessageExcludes = []string{"CHTYPES_ARTIFACT_", "CHTYPES_SOURCE_"}
	// No error prints an entry.
	for _, e := range c.Request.TrustedKeys {
		if _, key, tagged := strings.Cut(e, ":"); tagged {
			e = key
		}
		if e = strings.TrimSpace(e); len(e) >= 32 {
			c.Expect.MessageExcludes = append(c.Expect.MessageExcludes, e[:16])
		}
	}
}

func publicHex(k SigningKey) string { return hex.EncodeToString(k.Public) }

// otherAlgorithm is the one this corpus's channel does not verify.
func otherAlgorithm() string {
	if corpusAlgorithm() == algorithmComposite {
		return algorithmEd25519
	}
	return algorithmComposite
}

func buildTrustListCases(fs *FileSet) []Case {
	if fixtureABI != 2 {
		return nil
	}
	var cases []Case
	tree := NewTree("trust-list")
	const version, tag = "26.8.6.1", "t-trust-list"
	signed := buildPlatformArtifact(tree, testKey, "linux-arm64", version, "20260806.000001", "lts", ArtifactOptions{LibraryContentSeed: tree.Name})
	unsigned := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.6.2", "20260806.000002", "lts",
		ArtifactOptions{SkipSigning: true, LibraryContentSeed: tree.Name + "-unsigned"})
	tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, signed))
	tree.PutManifest(tag+"-unsigned", ociManifestMediaType, artifactIndexBytes(tree, unsigned))
	layout := NewLayout("trust-list-installed")
	copyArtifactIntoLayout(layout, tree, signed, version)
	layout.SetInstalled(signed.ManifestDesc.Digest)

	add := func(id string, edit func(c *Case)) {
		c := newCase("trust-list-"+id, tree.Name, "file", "http")
		c.Request.Spelling = tag
		edit(&c)
		cases = append(cases, c)
	}
	own, other := corpusAlgorithm(), otherAlgorithm()
	good, foreign := publicHex(testKey), publicHex(ed25519TestKey)
	ownBytes, otherBytes := C.SignatureAlgorithms[own].PublicKeyBytes, C.SignatureAlgorithms[other].PublicKeyBytes
	if own == algorithmEd25519 {
		foreign = publicHex(compositeKey("test key"))
	}
	where := C.Texts.TrustListOption
	// served: the build, signed by the listed test key.
	served := func(id string, entries ...string) {
		add(id, func(c *Case) { c.serves(signed, signedBy(testKey)); c.trusts([]SigningKey{testKey}, entries...) })
	}
	refused := func(id, text string, n int, slots []string, entries ...string) {
		add(id, func(c *Case) {
			c.Request.Trust, c.Request.TrustedKeys = "listed", entries
			c.misconfigured(filled(text, append([]string{"where", where, "n", strconv.Itoa(n)}, slots...)...))
		})
	}

	// An entry is [<algorithm>:]<hex>, in either case; without a tag it is of
	// the channel's algorithm.
	served("untagged", good)
	served("tagged", own+":"+good)
	served("upper-case-hex", strings.ToUpper(good))
	add("another-key", func(c *Case) {
		c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", "")
		c.trusts([]SigningKey{otherKey}, publicHex(otherKey))
	})
	add("two-keys", func(c *Case) {
		c.serves(signed, signedBy(testKey))
		c.trusts([]SigningKey{otherKey, testKey}, publicHex(otherKey), own+":"+good)
	})
	// Printed by every call, not once in a process.
	add("two-calls", func(c *Case) {
		c.serves(signed, signedBy(testKey))
		c.trusts([]SigningKey{testKey}, good)
		c.Request.Calls = intp(2)
		c.Expect.Notices = append(c.Expect.Notices, c.Expect.Notices[0])
	})

	// Refused, each before any request. The tag is read first, then the hex,
	// then the length.
	unknown, notHex := C.Texts.TrustUnknownAlgorithm, C.Texts.TrustNotHex
	refused("other-algorithm", C.Texts.TrustWrongAlgorithm, 1, []string{"got", other, "want", own}, other+":"+foreign)
	refused("other-algorithm-not-hex", C.Texts.TrustWrongAlgorithm, 1, []string{"got", other, "want", own}, other+":zz")
	refused("other-algorithm-second", C.Texts.TrustWrongAlgorithm, 2, []string{"got", other, "want", own}, good, other+":"+foreign)
	refused("unknown-algorithm", unknown, 1, nil, "ML-DSA-65:"+good)
	refused("algorithm-in-lower-case", unknown, 1, nil, strings.ToLower(own)+":"+good)
	refused("algorithm-empty", unknown, 1, nil, ":"+good)
	refused("two-tags", notHex, 1, nil, own+":"+own+":"+good)
	length := func(id string, entry string) {
		refused(id, C.Texts.TrustWrongLength, 1, []string{"got", strconv.Itoa(len(entry) / 2), "algorithm", own, "want", strconv.Itoa(ownBytes)}, entry)
	}
	length("other-length", foreign)
	length("one-byte-short", good[2:])
	length("one-byte-long", good+"00")
	length("empty-entry", "")
	if len(foreign)/2 != otherBytes {
		panic("genfixtures: the foreign key is not of its algorithm's length")
	}
	refused("not-hex", notHex, 1, nil, "zz"+good[2:])
	refused("odd-digits", notHex, 1, nil, good[1:])
	refused("space-before", notHex, 1, nil, " "+good)
	refused("line-break-after", notHex, 1, nil, good+"\n")
	refused("not-ascii", notHex, 1, nil, good[:3]+"\u00e9"+good[5:])
	refused("not-hex-second", notHex, 2, nil, good, "zz"+good[2:])
	small := slices.Clone(testKey.Public)
	copy(small[len(small)-ed25519.PublicKeySize:], append([]byte{1}, make([]byte, ed25519.PublicKeySize-1)...))
	refused("small-order", C.Texts.TrustSmallOrder, 1, nil, hex.EncodeToString(small))

	// A build that is installed already goes through the same checks, and so
	// does an offline call.
	installed := func(id string, edit func(c *Case)) {
		add(id, func(c *Case) {
			c.Request.Spelling = version
			c.Setup.Cache = layout.Name
			c.offline()
			edit(c)
		})
	}
	installed("installed-offline", func(c *Case) { c.serves(signed, signedBy(testKey)); c.trusts([]SigningKey{testKey}, good) })
	installed("installed-offline-other-algorithm", func(c *Case) {
		c.Request.Trust, c.Request.TrustedKeys = "listed", []string{other + ":" + foreign}
		c.misconfigured(filled(C.Texts.TrustWrongAlgorithm, "where", where, "n", "1", "got", other, "want", own))
	})

	// The variable is not read, whether or not the call has a list. It is said
	// once in a process; the list's line belongs to each call.
	notRead := filled(C.Texts.WarningVariableNotRead, "name", C.Env.TrustedKeys)
	add("variable-beside-the-option", func(c *Case) {
		c.Env[C.Env.TrustedKeys] = publicHex(otherKey)
		c.Expect.Notices = []string{notRead}
		c.serves(signed, signedBy(testKey))
		c.trusts([]SigningKey{testKey}, good)
	})

	add("variable-two-calls", func(c *Case) {
		c.Env[C.Env.TrustedKeys] = publicHex(otherKey)
		c.Expect.Notices = []string{notRead}
		c.serves(signed, signedBy(testKey))
		c.trusts([]SigningKey{testKey}, good)
		c.Request.Calls = intp(2)
		c.Expect.Notices = append(c.Expect.Notices, c.Expect.Notices[1])
	})

	// While the channel's default list is empty, a call with none of its own
	// says so, unless it allows an unsigned build. Listing the published
	// versions judges no signature, so it needs no list.
	if len(C.ProdV2.Keys) == 0 {
		none := func(c *Case) { c.Request.Trust = "release"; c.misconfigured(C.Texts.TrustNoDefault) }
		add("none-given", none)
		add("none-given-variable-set", func(c *Case) {
			c.Env[C.Env.TrustedKeys] = good
			none(c)
			c.Expect.Notices = []string{notRead}
		})
		installed("none-given-installed-offline", none)
		add("none-given-unsigned-allowed", func(c *Case) {
			c.Request.Trust, c.Request.AllowUnsigned = "release", true
			c.Request.Spelling = tag + "-unsigned"
			c.serves(unsigned, noSigner(), statusUnread(unsigned, C.Texts.WarningUnsigned)...)
		})
		other := func(id, spelling string, edit func(c *Case)) {
			c := newCase(id, tree.Name, "file", "http")
			c.Request.Spelling = spelling
			edit(&c)
			cases = append(cases, c)
		}
		other("list-tags-no-default-trust-list", "", func(c *Case) {
			c.Tree, c.Request.Trust = "dev-alias-list", "release"
			c.Expect.Tags = []string{"26.8", "26.9"}
		})
		other("resolve-build-no-default-trust-list", tag, none)
		other("goldens-no-default-trust-list", signed.ManifestDesc.Digest, none)
		other("fixtures-no-default-trust-list", signed.ManifestDesc.Digest, none)
		other("lock-write-no-default-trust-list", version, func(c *Case) { none(c); c.Request.LockWrite = true })
		cached := func(c *Case) { c.Setup.Cache = layout.Name; none(c) }
		other("resolve-installed-no-default-trust-list", version, func(c *Case) { cached(c); c.offline() })
		other("open-offline-no-default-trust-list", version, func(c *Case) { cached(c); c.offline(); c.Request.Opens = intp(1) })
		other("prune-no-default-trust-list", "", func(c *Case) { cached(c); c.Request.Prune = &PruneRequest{Keep: 1} })
	}

	flushTrees(fs, tree)
	layout.Flush(fs)
	return cases
}

// ed25519ChannelFaults are composite signatures, or a half of one, whose
// Ed25519 half is by the key an Ed25519 channel trusts.
var ed25519ChannelFaults = []compositeFault{
	{"composite-signature", func(k compositeSigner, m []byte) []byte { return k.sign(m) }},
	{"composite-ed25519-half", func(k compositeSigner, m []byte) []byte {
		_, half := k.halves(m)
		return half
	}},
	{"ed25519-signature-then-more", func(k compositeSigner, m []byte) []byte { return append(ed25519.Sign(k.ed, m), 0) }},
}

// buildEd25519ChannelCases builds the "trust-ed25519" and "fixtures-ed25519"
// trees: a channel that verifies Ed25519 and is handed composite signatures. In
// a corpus with composite signatures the cases say which algorithm they run with.
func buildEd25519ChannelCases(fs *FileSet) []Case {
	key := ed25519TestKey
	composite := compositeSigner{mldsa: compositeKey("test key").Private.(compositeSigner).mldsa, ed: key.Private.(ed25519Signer).key}
	var cases []Case
	tree := NewTree("trust-ed25519")
	add := func(id, treeName, spelling string, edit func(c *Case)) {
		c := newCase(id, treeName, "file", "http")
		c.Request.Spelling = spelling
		edit(&c)
		if corpusAlgorithm() != algorithmEd25519 {
			c.Request.SignatureAlgorithm = algorithmEd25519
			c.trusts([]SigningKey{key}, publicHex(key))
		}
		cases = append(cases, c)
	}
	builds := 0
	build := func(id string) (PlatformArtifact, []byte, string) {
		builds++
		art := buildPlatformArtifact(tree, key, "linux-arm64", "26.8.7."+strconv.Itoa(builds), fmt.Sprintf("20260807.%06d", builds), "lts",
			ArtifactOptions{SkipSigning: true, LibraryContentSeed: tree.Name + "-" + strconv.Itoa(builds)})
		tag := "t-" + id
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		return art, buildStatement(libraryNameFor(art.PlatformKey)+"-"+art.PlatformKey+".tar.zst", digestHexPart(art.LayerDesc.Digest),
			C.PredicateTypes.Artifact, art.Predicate), tag
	}

	// A build. The control has a composite signature beside the Ed25519 one.
	entry := func(sig []byte) dsseSignature {
		return dsseSignature{KeyID: key.KeyID, Sig: base64.StdEncoding.EncodeToString(sig)}
	}
	const both = "ed25519-channel-composite-beside-ed25519"
	art, statement, tag := build(both)
	message := pae(dssePayloadType, statement)
	attachSignatureReferrer(tree, art.ManifestDesc, bundleOf(key.KeyID, dssePayloadType, statement,
		[]dsseSignature{entry(composite.sign(message)), entry(key.Private.sign(message))}))
	add(both, tree.Name, tag, func(c *Case) { c.serves(art, signedBy(key)) })
	for _, f := range ed25519ChannelFaults {
		id := "ed25519-channel-" + f.name
		art, statement, tag := build(id)
		attachSignatureReferrer(tree, art.ManifestDesc, bundleSignedBy(func(m []byte) []byte { return f.sign(composite, m) }, statement))
		add(id, tree.Name, tag, func(c *Case) { c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", ""); c.noLayer(art) })
	}

	// A revocation, and the control an Ed25519 signature makes of it.
	if revocationCorpus() {
		const id = "revocation-ed25519-channel-composite-ignored"
		art, statement, tag := build(id)
		attachSignatureReferrer(tree, art.ManifestDesc, signBundle(key.KeyID, key.Private, statement))
		add(id, tree.Name, tag, func(c *Case) {
			c.serves(art, signedBy(key))
			for i, f := range ed25519ChannelFaults {
				adv := advisoryN(50+i, "other", "")
				adv.Summary = "fixture revocation signed with the fault " + f.name
				referrer, _ := attachRevocation(tree, art, adv, revocationVariant{sign: func(m []byte) []byte { return f.sign(composite, m) }})
				c.Expect.Warnings = append(c.Expect.Warnings, ignoredWarning(referrer, art.ManifestDesc.Digest))
			}
			c.Expect.WarningsMax = intp(len(ed25519ChannelFaults))
		})
		const control = "revocation-ed25519-channel-ed25519-counts"
		revoked, statement, tag := build(control)
		attachSignatureReferrer(tree, revoked.ManifestDesc, signBundle(key.KeyID, key.Private, statement))
		adv := advisoryN(60, "other", "")
		attachRevocation(tree, revoked, adv, revocationVariant{key: &key})
		add(control, tree.Name, tag, func(c *Case) { c.refuses("CHTYPES_ARTIFACT_REVOKED", revokedMessage(revoked, adv)) })
	}

	// Goldens: the signed document has the lowest revision.
	const goldens = "goldens-ed25519-channel-composite-skipped"
	subject, statement, _ := build(goldens)
	attachSignatureReferrer(tree, subject.ManifestDesc, signBundle(key.KeyID, key.Private, statement))
	doc := attachGoldensSpec(tree, subject.ManifestDesc, GoldensSpec{Seed: "ed25519-channel-signed", PredicateType: C.PredicateTypes.Goldens,
		Revision: 1, Sign: key.Private.sign})
	for i, f := range ed25519ChannelFaults {
		attachGoldensSpec(tree, subject.ManifestDesc, GoldensSpec{Seed: "ed25519-channel-" + f.name, PredicateType: C.PredicateTypes.Goldens,
			Revision: 2 + i, Sign: func(m []byte) []byte { return f.sign(composite, m) }})
	}
	add(goldens, tree.Name, subject.ManifestDesc.Digest, func(c *Case) {
		c.Expect.Manifest = strp(doc.Digest)
		c.Expect.LibrarySHA256 = strp(sha256Hex(mustGetBlob(tree, goldensOnlyLayerDigest(tree, doc))))
		c.Expect.WarningsMax = intp(0)
	})

	// The fetch fixtures: no bundle of the document is an Ed25519 one.
	fixtures := NewFixturesRepoTree("fixtures-ed25519")
	contentDesc := fixtures.PutBlob(C.MediaTypes.Layer,
		[]byte(`{"schema":1,"note":"a stand-in sdk-fetch-fixtures artifact that no Ed25519 signature covers"}`+"\n"))
	manifest := buildReferrerManifestStandalone(fixtures, C.MediaTypes.FixturesArtifactType, contentDesc)
	fixturesStatement := buildStatement("sdk-fetch-fixtures.tar.zst", digestHexPart(contentDesc.Digest), C.PredicateTypes.Fixtures, map[string]any{"schema": 1})
	for _, f := range ed25519ChannelFaults {
		attachSignatureReferrer(fixtures, manifest, bundleSignedBy(func(m []byte) []byte { return f.sign(composite, m) }, fixturesStatement))
	}
	add("fixtures-ed25519-channel-composite-refused", fixtures.Name, manifest.Digest, func(c *Case) { c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", "") })

	flushTrees(fs, tree, fixtures)
	return cases
}
