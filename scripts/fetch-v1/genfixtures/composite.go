package main

import (
	"crypto/ed25519"
	"crypto/mldsa"
	"crypto/sha256"
	"crypto/sha512"
	"encoding/hex"
	"slices"
)

// composite.go — which signature algorithm a corpus is signed with, and the
// composite one, MLDSA65-Ed25519-SHA512 (RFC 10073). Signing is deterministic,
// like Ed25519's, so the same source always gives the same bytes.

const (
	algorithmEd25519   = "Ed25519"
	algorithmComposite = "MLDSA65-Ed25519-SHA512"
)

// corpusAlgorithm is the algorithm of this corpus's test-key and other-key.
// The v1 corpus is Ed25519 for good. The generation-2 corpus follows the
// channel it runs on: constants.json's prod_v2.signature_algorithm, and Ed25519
// while the constants do not name one. There is no other switch, so the corpus
// and the channel cannot disagree once the corpus is regenerated.
func corpusAlgorithm() string {
	if fixtureABI == 1 || C.ProdV2.SignatureAlgorithm == "" {
		return algorithmEd25519
	}
	return C.ProdV2.SignatureAlgorithm
}

// signer signs one message. A bundle's message is the PAE.
type signer interface {
	sign(message []byte) []byte
}

type ed25519Signer struct{ key ed25519.PrivateKey }

func (s ed25519Signer) sign(message []byte) []byte { return ed25519.Sign(s.key, message) }

// compositeSigner holds the two halves of a composite key.
type compositeSigner struct {
	mldsa *mldsa.PrivateKey
	ed    ed25519.PrivateKey
}

// compositeKeySentence starts the sentence each half's seed is the sha256 of.
// THESE KEYS ARE THROWAWAY: anyone can derive them from this file. They sign
// the generation-2 corpus and nothing else, and no trust list may hold one by
// default.
const compositeKeySentence = "chtypes fetch conformance corpus, generation 2, never a trusted key: "

func compositeKey(name string) SigningKey {
	seed := func(half string) []byte {
		sum := sha256.Sum256([]byte(compositeKeySentence + name + ", " + half))
		return sum[:]
	}
	m, err := mldsa.NewPrivateKey(mldsa.MLDSA65(), seed("ML-DSA-65"))
	if err != nil {
		panic("genfixtures: " + err.Error())
	}
	s := compositeSigner{mldsa: m, ed: ed25519.NewKeyFromSeed(seed("Ed25519"))}
	return newSigningKey(s, slices.Concat(m.PublicKey().Bytes(), []byte(s.ed.Public().(ed25519.PublicKey))))
}

// framed is what both halves sign: prefix, label, the context's length and the
// context, and the message's SHA-512.
func framed(message []byte) []byte {
	a := C.SignatureAlgorithms[algorithmComposite]
	context, err := hex.DecodeString(a.ContextHex)
	if err != nil || len(context) > 255 || a.Prehash != "sha512" {
		fatalf("constants.json's %s has context_hex %q and prehash %q, which this generator cannot sign with",
			algorithmComposite, a.ContextHex, a.Prehash)
	}
	digest := sha512.Sum512(message)
	return slices.Concat([]byte(a.Prefix), []byte(a.Label), []byte{byte(len(context))}, context, digest[:])
}

// signMLDSA is s's ML-DSA-65 signature of message under context.
func (s compositeSigner) signMLDSA(message []byte, context string) []byte {
	sig, err := s.mldsa.SignDeterministic(message, &mldsa.Options{Context: context})
	if err != nil {
		panic("genfixtures: " + err.Error())
	}
	return sig
}

// halves returns the ML-DSA half and the Ed25519 half of s's signature.
func (s compositeSigner) halves(message []byte) (mldsaHalf, ed25519Half []byte) {
	f := framed(message)
	return s.signMLDSA(f, C.SignatureAlgorithms[algorithmComposite].Label), ed25519.Sign(s.ed, f)
}

func (s compositeSigner) sign(message []byte) []byte {
	m, e := s.halves(message)
	return slices.Concat(m, e)
}

// compositeKeyFiles are a composite key's directory in the generation-2 corpus.
// There is no private.pem: the README says how to derive the key.
func compositeKeyFiles(dir, name, use string, key SigningKey) map[string][]byte {
	readme := "# The generation-2 fixture " + name + "\n\n" +
		"**Test-only. Never trusted by default.**\n\n" +
		"A composite " + algorithmComposite + " key pair (RFC 10073), key id `" + key.KeyID + "`. " + use + "\n\n" +
		"- `public.hex`: the raw public key, the ML-DSA-65 half and then the Ed25519 half, lowercase hex, one line.\n" +
		"- There is no private key file, because the key is no secret. Each half's 32-byte seed is the sha256 of a sentence:\n" +
		"  `" + compositeKeySentence + name + ", ML-DSA-65`, and the same ending in `Ed25519`.\n\n" +
		"Some signed statements end in one or more spaces. They are no case of their own: where a signature's base64 text\n" +
		"holds what `scripts/lint-public.sh` refuses, the generator signs the statement again with a space more.\n\n" +
		"`scripts/fetch-v1/genfixtures/` derives the key and writes this directory. The v1 corpus has Ed25519 keys of its own.\n"
	return map[string][]byte{
		dir + "/public.hex": []byte(hex.EncodeToString(key.Public) + "\n"),
		dir + "/README.md":  []byte(readme),
	}
}
