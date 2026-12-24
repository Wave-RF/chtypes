package main

import (
	"bytes"
	"crypto/ed25519"
	"encoding/base64"
	"fmt"
	"slices"
	"strconv"
)

// compositecases.go — the cases only a corpus with composite signatures has
// (corpusAlgorithm): a channel that verifies MLDSA65-Ed25519-SHA512 accepts
// nothing less than both halves, and skips an entry of another algorithm.

// buildCompositeSignatureCases builds the "trust-composite" tree: one tag per
// scenario, each over its own platform manifest whose only referrer is one
// bundle. It adds nothing to an Ed25519 corpus.
func buildCompositeSignatureCases(fs *FileSet) []Case {
	composite, ok := testKey.Private.(compositeSigner)
	if !ok {
		return nil
	}
	var cases []Case
	tree := NewTree("trust-composite")

	entry := func(keyID string, sig []byte) dsseSignature {
		return dsseSignature{KeyID: keyID, Sig: base64.StdEncoding.EncodeToString(sig)}
	}
	add := func(id string, accepted bool, signatures func(message []byte) []dsseSignature) {
		n := len(cases) + 1
		art := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.8.5."+strconv.Itoa(n), fmt.Sprintf("20260805.%06d", n), "lts",
			ArtifactOptions{SkipSigning: true, LibraryContentSeed: tree.Name + "-" + strconv.Itoa(n)})
		subjectName := libraryNameFor(art.PlatformKey) + "-" + art.PlatformKey + ".tar.zst"
		statement := buildStatement(subjectName, digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.Predicate)
		attachSignatureReferrer(tree, art.ManifestDesc,
			bundleOf(testKey.KeyID, dssePayloadType, statement, signatures(pae(dssePayloadType, statement))))

		tag := "t-" + id
		tree.PutManifest(tag, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = tag
		if accepted {
			c.serves(art, signedBy(testKey))
		} else {
			c.Expect.OK = false
			c.Expect.Code = strp("CHTYPES_ARTIFACT_UNTRUSTED")
		}
		cases = append(cases, c)
	}

	// An entry of another algorithm beside the composite one, in either order:
	// the signature that decides is the composite one.
	add("composite-after-ed25519-entry", true, func(m []byte) []dsseSignature {
		return []dsseSignature{entry(ed25519TestKey.KeyID, ed25519TestKey.Private.sign(m)), entry(testKey.KeyID, composite.sign(m))}
	})
	add("composite-before-ed25519-entry", true, func(m []byte) []dsseSignature {
		return []dsseSignature{entry(testKey.KeyID, composite.sign(m)), entry(ed25519TestKey.KeyID, ed25519TestKey.Private.sign(m))}
	})

	// One half alone, under the composite key's id. Each half is genuine.
	add("composite-ed25519-half-only", false, func(m []byte) []dsseSignature {
		_, half := composite.halves(m)
		return []dsseSignature{entry(testKey.KeyID, half)}
	})
	add("composite-mldsa-half-only", false, func(m []byte) []dsseSignature {
		half, _ := composite.halves(m)
		return []dsseSignature{entry(testKey.KeyID, half)}
	})

	// A plain Ed25519 signature by the Ed25519 half of the trusted key: what a
	// check that took either algorithm would accept.
	add("composite-key-signs-plain-ed25519", false, func(m []byte) []dsseSignature {
		return []dsseSignature{entry(testKey.KeyID, ed25519.Sign(composite.ed, m))}
	})

	// The right length with one half broken. `bad-signature` breaks the ML-DSA
	// half alone; this one breaks the Ed25519 half alone.
	add("composite-ed25519-half-corrupt", false, func(m []byte) []dsseSignature {
		sig := bytes.Clone(composite.sign(m))
		sig[len(sig)-1] ^= 0xFF
		return []dsseSignature{entry(testKey.KeyID, sig)}
	})

	// Both halves genuine, joined the wrong way round.
	add("composite-halves-swapped", false, func(m []byte) []dsseSignature {
		mldsaHalf, ed25519Half := composite.halves(m)
		return []dsseSignature{entry(testKey.KeyID, slices.Concat(ed25519Half, mldsaHalf))}
	})

	flushTrees(fs, tree)
	return cases
}
