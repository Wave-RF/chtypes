package ocifetch

// composite.go: verification of the composite signature
// MLDSA65-Ed25519-SHA512 (RFC 10073, id-MLDSA65-Ed25519-SHA512). Both parts
// come from the standard library; what is here is only the combining: split
// the key and the signature, frame the message, and require both parts.
//
// Nothing calls it yet: every channel still verifies Ed25519 (dsse.go).

import (
	"crypto/ed25519"
	"crypto/mldsa"
	"crypto/sha512"
	"encoding/hex"
	"errors"
	"fmt"
	"slices"
	"sync"
)

// compositeUnavailableError says this build cannot verify composite signatures
// at all. It is a configuration error, never "this signature does not verify".
type compositeUnavailableError struct{ missing string }

func (e *compositeUnavailableError) Error() string {
	return fmt.Sprintf("chtypes: cannot verify %s signatures: %s; build with a Go toolchain and FIPS 140-3 module "+
		"that have crypto/mldsa (GOFIPS140=v1.0.0 does not, v1.26.0 and later do)",
		SignatureAlgorithmMLDSA65Ed25519SHA512, e.missing)
}

// verifyComposite reports whether signature is a composite signature of message
// by publicKey. A key or signature of the wrong length, and a key whose Ed25519
// half has small order, do not verify. The error is only ever a
// *compositeUnavailableError.
func verifyComposite(publicKey, message, signature []byte) (bool, error) {
	if err := compositeChecked.require(verifyCompositeParts); err != nil {
		return false, err
	}
	return verifyCompositeParts(publicKey, message, signature)
}

// requireComposite is the capability check: the known answer in the constants
// must verify through the code that verifies artifacts. A caller runs it before
// any request.
func requireComposite() error { return compositeChecked.require(verifyCompositeParts) }

var compositeChecked compositeCheck

// compositeCheck remembers a known answer that verified. A failure is not
// remembered, so every call reports it.
type compositeCheck struct {
	mu     sync.Mutex
	passed bool
}

func (c *compositeCheck) require(verify func(publicKey, message, signature []byte) (bool, error)) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.passed {
		return nil
	}
	publicKey, err1 := hex.DecodeString(MLDSA65Ed25519SHA512KnownAnswerPublicKeyHex)
	message, err2 := hex.DecodeString(MLDSA65Ed25519SHA512KnownAnswerMessageHex)
	signature, err3 := hex.DecodeString(MLDSA65Ed25519SHA512KnownAnswerSignatureHex)
	if err := errors.Join(err1, err2, err3); err != nil {
		return &compositeUnavailableError{missing: "its known answer is unreadable: " + err.Error()}
	}
	ok, err := verify(publicKey, message, signature)
	if err != nil {
		return err
	}
	if !ok {
		return &compositeUnavailableError{missing: "its known answer does not verify"}
	}
	c.passed = true
	return nil
}

func verifyCompositeParts(publicKey, message, signature []byte) (bool, error) {
	if len(publicKey) != MLDSA65Ed25519SHA512PublicKeyBytes || len(signature) != MLDSA65Ed25519SHA512SignatureBytes {
		return false, nil
	}
	if smallOrderKey(publicKey) {
		return false, nil
	}
	mldsaKey, edKey := publicKey[:MLDSA65Ed25519SHA512MLDSAPublicKeyBytes], publicKey[MLDSA65Ed25519SHA512MLDSAPublicKeyBytes:]
	mldsaSig, edSig := signature[:MLDSA65Ed25519SHA512MLDSASignatureBytes], signature[MLDSA65Ed25519SHA512MLDSASignatureBytes:]
	framed := compositeMessage(message)
	ok, err := verifyMLDSA65(mldsaKey, framed, mldsaSig, MLDSA65Ed25519SHA512Label)
	if err != nil || !ok {
		return false, err
	}
	return ed25519.Verify(edKey, framed, edSig), nil
}

// compositeMessage is RFC 10073's M', what both parts sign: Prefix || Label ||
// len(ctx) || ctx || SHA-512(message), with the empty context every channel uses.
func compositeMessage(message []byte) []byte {
	digest := sha512.Sum512(message)
	return slices.Concat([]byte(MLDSA65Ed25519SHA512Prefix), []byte(MLDSA65Ed25519SHA512Label), []byte{0}, digest[:])
}

// verifyMLDSA65 is one ML-DSA-65 verification. NewPublicKey fails only for a
// key of the wrong length or a build without ML-DSA. mldsa.Verify answers both a
// bad signature and a build without ML-DSA with an error, so the known answer
// (requireComposite) is what tells those two apart.
func verifyMLDSA65(publicKey, message, signature []byte, context string) (bool, error) {
	if len(publicKey) != MLDSA65Ed25519SHA512MLDSAPublicKeyBytes {
		return false, nil
	}
	key, err := mldsa.NewPublicKey(mldsa.MLDSA65(), publicKey)
	if err != nil {
		return false, &compositeUnavailableError{missing: err.Error()}
	}
	return mldsa.Verify(key, message, signature, &mldsa.Options{Context: context}) == nil, nil
}
