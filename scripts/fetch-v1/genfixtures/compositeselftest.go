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
	"strings"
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
	f := framed(message)
	return verifiesMLDSA(publicKey, f, sig[:a.MLDSASignatureBytes], a.Label) && verifiesEd25519(publicKey, f, sig[a.MLDSASignatureBytes:])
}

// verifiesMLDSA and verifiesEd25519 check one half of a composite key alone.
func verifiesMLDSA(publicKey, message, sig []byte, context string) bool {
	k, err := mldsa.NewPublicKey(mldsa.MLDSA65(), publicKey[:C.SignatureAlgorithms[algorithmComposite].MLDSAPublicKeyBytes])
	if err != nil {
		fatalf("selftest: %v", err)
	}
	return mldsa.Verify(k, message, sig, &mldsa.Options{Context: context}) == nil
}

func verifiesEd25519(publicKey, message, sig []byte) bool {
	return len(sig) == ed25519.SignatureSize && ed25519.Verify(publicKey[C.SignatureAlgorithms[algorithmComposite].MLDSAPublicKeyBytes:], message, sig)
}

// wrongChecks are signature checks a client could make that accept more than
// verifies does. The corpus must hold, for every kind of statement, a signature
// by the test key that each of them accepts and verifies refuses: otherwise a
// client with that check, for that kind, would pass every case.
var wrongChecks = map[string]func(key, message, sig []byte) bool{
	"the ML-DSA half alone decides": func(key, message, sig []byte) bool {
		a := C.SignatureAlgorithms[algorithmComposite]
		return len(sig) == a.SignatureBytes && verifiesMLDSA(key, framed(message), sig[:a.MLDSASignatureBytes], a.Label)
	},
	"the Ed25519 half alone decides": func(key, message, sig []byte) bool {
		a := C.SignatureAlgorithms[algorithmComposite]
		return len(sig) == a.SignatureBytes && verifiesEd25519(key, framed(message), sig[a.MLDSASignatureBytes:])
	},
	"a lone ML-DSA half is enough": func(key, message, sig []byte) bool {
		a := C.SignatureAlgorithms[algorithmComposite]
		return len(sig) == a.MLDSASignatureBytes && verifiesMLDSA(key, framed(message), sig, a.Label)
	},
	"a lone Ed25519 half is enough": func(key, message, sig []byte) bool {
		return verifiesEd25519(key, framed(message), sig)
	},
	"the halves may be swapped": func(key, message, sig []byte) bool {
		return len(sig) == C.SignatureAlgorithms[algorithmComposite].SignatureBytes &&
			verifies(key, message, slices.Concat(sig[ed25519.SignatureSize:], sig[:ed25519.SignatureSize]))
	},
	"bytes after the signature are ignored": func(key, message, sig []byte) bool {
		n := C.SignatureAlgorithms[algorithmComposite].SignatureBytes
		return len(sig) > n && verifies(key, message, sig[:n])
	},
	"bytes before the signature are ignored": func(key, message, sig []byte) bool {
		n := C.SignatureAlgorithms[algorithmComposite].SignatureBytes
		return len(sig) > n && verifies(key, message, sig[len(sig)-n:])
	},
	"bytes between the halves are ignored": func(key, message, sig []byte) bool {
		a := C.SignatureAlgorithms[algorithmComposite]
		return len(sig) > a.SignatureBytes &&
			verifies(key, message, slices.Concat(sig[:a.MLDSASignatureBytes], sig[len(sig)-ed25519.SignatureSize:]))
	},
	"an Ed25519 key is trusted beside the composite one": func(_, message, sig []byte) bool {
		return len(sig) == ed25519.SignatureSize && ed25519.Verify(ed25519TestKey.Public, message, sig)
	},
	"an Ed25519 signature is enough": verifiesEd25519,
	"an ML-DSA signature is enough": func(key, message, sig []byte) bool {
		return len(sig) == C.SignatureAlgorithms[algorithmComposite].MLDSASignatureBytes && verifiesMLDSA(key, message, sig, "")
	},
	"the framing is optional": func(key, message, sig []byte) bool {
		a := C.SignatureAlgorithms[algorithmComposite]
		return len(sig) == a.SignatureBytes && verifiesMLDSA(key, message, sig[:a.MLDSASignatureBytes], "") &&
			verifiesEd25519(key, message, sig[a.MLDSASignatureBytes:])
	},
	"the ML-DSA context is optional": func(key, message, sig []byte) bool {
		a := C.SignatureAlgorithms[algorithmComposite]
		return len(sig) == a.SignatureBytes && verifiesMLDSA(key, framed(message), sig[:a.MLDSASignatureBytes], "") &&
			verifiesEd25519(key, framed(message), sig[a.MLDSASignatureBytes:])
	},
}

// uncaughtChecks returns each kind of statement and wrong check that no
// signature in caught tells from the right one.
func uncaughtChecks(caught map[string]map[string]bool) []string {
	var out []string
	for _, kind := range []string{C.PredicateTypes.Artifact, C.PredicateTypes.Goldens, C.PredicateTypes.Revocation, C.PredicateTypes.Fixtures} {
		for check := range wrongChecks {
			if !caught[kind][check] {
				out = append(out, kind+": "+check)
			}
		}
	}
	slices.Sort(out)
	return out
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
	otherID, otherHex, trusted := listed, listed, listed
	trusted.TrustedByDefault = true
	otherID.KeyID = "0000000000000000"
	otherHex.PublicKeyHex = hex.EncodeToString(compositeKey("other key").Public)
	for name, plant := range map[string][]testKeyEntry{
		"no composite test key": {}, "two of them": {listed, listed}, "another key id": {otherID}, "another key": {otherHex},
		"a key trusted by default": {trusted},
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
	caught := map[string]map[string]bool{}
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
			default:
				if ed25519.Verify(ed25519TestKey.Public, message, sig) {
					plain++
				} else {
					refused++
				}
				var st Statement
				if json.Unmarshal(payload, &st) != nil {
					continue
				}
				if caught[st.PredicateType] == nil {
					caught[st.PredicateType] = map[string]bool{}
				}
				for check, accepts := range wrongChecks {
					if accepts(testKey.Public, message, sig) {
						caught[st.PredicateType][check] = true
					}
				}
			}
		}
	}
	if missing := uncaughtChecks(caught); len(missing) > 0 {
		fatalf("selftest: no signature in the composite corpus catches these wrong checks:\n  %s", strings.Join(missing, "\n  "))
	}
	for kind := range caught {
		for check := range caught[kind] {
			caught[kind][check] = false
			if len(uncaughtChecks(caught)) != 1 {
				fatalf("selftest: %s, %q uncaught, was not reported", kind, check)
			}
			caught[kind][check] = true
		}
	}
	if byTest == 0 || byOther == 0 || refused == 0 || plain == 0 {
		fatalf("selftest: the composite corpus holds %d signatures by the test key, %d by the other key, %d that verify "+
			"under neither and %d by the Ed25519 test key", byTest, byOther, refused, plain)
	}
	fmt.Printf("genfixtures --selftest: the composite corpus built twice, %d files byte for byte; signatures: %d by the "+
		"test key, %d by the other key, %d by neither, %d by the Ed25519 test key; %d wrong checks caught for each kind of statement\n",
		len(first.Paths()), byTest, byOther, refused, plain, len(wrongChecks))
}
