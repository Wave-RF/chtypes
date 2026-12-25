//go:build chtypes_testseams

package ocifetch

// testsigner.go — signing, for this module's own tests alone: compiled only with
// the tag seams.go needs. This package signs nothing itself.

import (
	"crypto"
	"crypto/ed25519"
	"crypto/mldsa"
	"crypto/sha256"
	"slices"
)

// SignerForTest is a throwaway key pair of one signature algorithm. Anyone can
// derive it from this file, so no trust list may hold one.
type SignerForTest struct {
	algorithm string
	pq        *mldsa.PrivateKey // nil for an Ed25519 key
	ed        ed25519.PrivateKey
}

// NewSignerForTest is the key pair of algorithm called name. The error is that
// this build has no ML-DSA. It panics outside a test binary.
func NewSignerForTest(algorithm, name string) (*SignerForTest, error) {
	testOnly("NewSignerForTest")
	seed := func(half string) []byte {
		sum := sha256.Sum256([]byte("chtypes Go tests, never a trusted key: " + name + ", " + half))
		return sum[:]
	}
	s := &SignerForTest{algorithm: algorithm, ed: ed25519.NewKeyFromSeed(seed("Ed25519"))}
	if algorithm == SignatureAlgorithmEd25519 {
		return s, nil
	}
	var err error
	s.pq, err = mldsa.NewPrivateKey(mldsa.MLDSA65(), seed("ML-DSA-65"))
	return s, err
}

// PublicKey is the raw public key.
func (s *SignerForTest) PublicKey() []byte {
	ed := s.ed.Public().(ed25519.PublicKey)
	if s.pq == nil {
		return ed
	}
	return slices.Concat(s.pq.PublicKey().Bytes(), ed)
}

// Public is PublicKey, as a crypto.PublicKey.
func (s *SignerForTest) Public() crypto.PublicKey { return s.PublicKey() }

// KeyID is the id a record names this key by.
func (s *SignerForTest) KeyID() string { return keyIDFor(s.PublicKey()) }

// SignMessage is the signature of message, whole.
func (s *SignerForTest) SignMessage(message []byte) []byte {
	if s.pq == nil {
		return ed25519.Sign(s.ed, message)
	}
	framed := compositeMessage(message)
	half, err := s.pq.SignDeterministic(framed, &mldsa.Options{Context: MLDSA65Ed25519SHA512Label})
	if err != nil {
		panic("ocifetch: signing for a test: " + err.Error())
	}
	return slices.Concat(half, ed25519.Sign(s.ed, framed))
}
