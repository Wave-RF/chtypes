package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/mldsa"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"slices"
)

// compositeselftest.go — builds the generation-2 corpus with composite
// signatures, in memory and on every selftest, whatever the committed corpus is
// signed with, so the day the channel changes is not the first day this runs.

// verifies reports whether sig is key's composite signature of message.
func verifies(publicKey, message, sig []byte) bool {
	a := C.SignatureAlgorithms[algorithmComposite]
	if len(publicKey) != a.PublicKeyBytes || len(sig) != a.SignatureBytes {
		return false
	}
	k, err := mldsa.NewPublicKey(mldsa.MLDSA65(), publicKey[:a.MLDSAPublicKeyBytes])
	if err != nil {
		fatalf("selftest: %v", err)
	}
	framed := compositeSigner{}.framed(message)
	return mldsa.Verify(k, framed, sig[:a.MLDSASignatureBytes], &mldsa.Options{Context: a.Label}) == nil &&
		ed25519.Verify(publicKey[a.MLDSAPublicKeyBytes:], framed, sig[a.MLDSASignatureBytes:])
}

func selftestComposite(root string) {
	savedConstants, savedABI, savedWrong, savedRecord, savedForeign := C, fixtureABI, wrongABI, fixtureRecordSchema, foreignRecordSchema
	defer func() {
		C, fixtureABI, wrongABI, fixtureRecordSchema, foreignRecordSchema = savedConstants, savedABI, savedWrong, savedRecord, savedForeign
		allTrees = map[string]*Tree{}
		loadKeys(root)
	}()

	// The framing is the RFC's: the constants' known answer verifies.
	known := C.SignatureAlgorithms[algorithmComposite].KnownAnswer
	unhex := func(s string) []byte {
		b, err := hex.DecodeString(s)
		if err != nil {
			fatalf("selftest: the known answer: %v", err)
		}
		return b
	}
	answerKey, answerMessage, answerSig := unhex(known.PublicKeyHex), unhex(known.MessageHex), unhex(known.SignatureHex)
	if !verifies(answerKey, answerMessage, answerSig) {
		fatalf("selftest: the known answer does not verify")
	}
	if verifies(answerKey, append(bytes.Clone(answerMessage), 0), answerSig) {
		fatalf("selftest: the known answer verifies for another message")
	}

	// The switch moves the generation-2 corpus and never the v1 corpus.
	C.ProdV2.SignatureAlgorithm = algorithmComposite
	fixtureABI, wrongABI, fixtureRecordSchema, foreignRecordSchema = 1, 2, 1, 2
	if got := corpusAlgorithm(); got != algorithmEd25519 {
		fatalf("selftest: the v1 corpus would be signed with %s", got)
	}
	fixtureABI, wrongABI, fixtureRecordSchema, foreignRecordSchema = 2, 1, 2, 1

	// The constants must list the key the corpus is signed with.
	key := compositeKey("test key")
	listed := testKeyEntry{KeyID: key.KeyID, Algorithm: algorithmComposite, PublicKeyHex: hex.EncodeToString(key.Public)}
	others := slices.DeleteFunc(slices.Clone(C.TestKeys), func(k testKeyEntry) bool { return k.algorithm() == algorithmComposite })
	otherID, otherHex := listed, listed
	otherID.KeyID = "0000000000000000"
	otherHex.PublicKeyHex = hex.EncodeToString(compositeKey("other key").Public)
	for name, plant := range map[string][]testKeyEntry{
		"no composite test key": {}, "two of them": {listed, listed}, "another key id": {otherID}, "another key": {otherHex},
	} {
		C.TestKeys = append(slices.Clone(others), plant...)
		if listedTestKeyProblem(algorithmComposite, key) == "" {
			fatalf("selftest: %s in test_keys was not refused", name)
		}
	}
	C.TestKeys = append(slices.Clone(others), listed)
	loadKeys(root)

	build := func() *FileSet {
		allTrees = map[string]*Tree{}
		fs := buildAll()
		copyStaticKeys(fs, root)
		return fs
	}
	first, second := build(), build()
	if !slices.Equal(first.Paths(), second.Paths()) {
		fatalf("selftest: two builds of the composite corpus have different files")
	}
	for _, p := range first.Paths() {
		if !bytes.Equal(first.files[p], second.files[p]) {
			fatalf("selftest: two builds of the composite corpus differ in %s", p)
		}
	}

	byTest, byOther, refused, plain := 0, 0, 0, 0
	for _, p := range first.Paths() {
		var b SigstoreBundle
		if json.Unmarshal(first.files[p], &b) != nil || b.MediaType != bundleMediaType {
			continue
		}
		payload, err := base64.StdEncoding.DecodeString(b.DsseEnvelope.Payload)
		if err != nil {
			continue
		}
		message := pae(b.DsseEnvelope.PayloadType, payload)
		for _, s := range b.DsseEnvelope.Signatures {
			sig, err := base64.StdEncoding.DecodeString(s.Sig)
			switch {
			case err != nil:
				refused++
			case verifies(testKey.Public, message, sig):
				byTest++
			case verifies(otherKey.Public, message, sig):
				byOther++
			case len(sig) == ed25519.SignatureSize && ed25519.Verify(ed25519TestKey.Public, message, sig):
				plain++
			default:
				refused++
			}
		}
	}
	// Only the two mixed envelopes hold a signature by the Ed25519 test key.
	if byTest == 0 || byOther == 0 || refused == 0 || plain != 2 {
		fatalf("selftest: the composite corpus holds %d signatures by the test key, %d by the other key, %d that verify "+
			"under neither and %d by the Ed25519 test key", byTest, byOther, refused, plain)
	}
	fmt.Printf("genfixtures --selftest: the composite corpus built twice, %d files byte for byte; signatures: %d by the "+
		"test key, %d by the other key, %d by neither, %d by the Ed25519 test key\n", len(first.Paths()), byTest, byOther, refused, plain)
}
