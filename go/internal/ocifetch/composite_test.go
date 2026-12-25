package ocifetch

// composite_test.go: the composite signature check against RFC 10073's own
// vector, the shared case table (tests/fixtures/signature-v2/cases.json) and
// Wycheproof's ML-DSA-65 file. Each reader counts what it ran: a run that
// accepts nothing proves nothing about its refusals.

import (
	"bytes"
	"crypto/ed25519"
	"crypto/mldsa"
	"crypto/sha512"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func readSignatureFixture(t *testing.T, name string, into any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "fixtures", "signature-v2", filepath.FromSlash(name)))
	if err != nil {
		if os.Getenv("CHTYPES_REQUIRE_FIXTURES") == "1" {
			t.Fatalf("CHTYPES_REQUIRE_FIXTURES=1: %v", err)
		}
		t.Skipf("SKIPPED: the signature fixtures are not beside this checkout (%v)", err)
	}
	if err := json.Unmarshal(raw, into); err != nil {
		t.Fatal(err)
	}
}

// needMLDSA skips where this build has no ML-DSA; there,
// TestCompositeWithoutMLDSA is the test that runs.
func needMLDSA(t *testing.T) {
	t.Helper()
	if _, err := mldsa.GenerateKey(mldsa.MLDSA65()); err != nil {
		t.Skipf("SKIPPED: this build has no crypto/mldsa (%v)", err)
	}
}

func TestCompositeRFCVector(t *testing.T) {
	needMLDSA(t)
	var doc struct {
		M     []byte `json:"m"`
		Ctx   []byte `json:"ctx"`
		Tests []struct {
			ID           string `json:"tcId"`
			PK           []byte `json:"pk"`
			S            []byte `json:"s"`
			SWithContext []byte `json:"sWithContext"`
		} `json:"tests"`
	}
	readSignatureFixture(t, "vectors/rfc10073-mldsa65-ed25519.json", &doc)
	if len(doc.Tests) != 1 {
		t.Fatalf("the RFC file holds %d tests, want 1", len(doc.Tests))
	}
	v := doc.Tests[0]
	if ok, err := verifyComposite(v.PK, doc.M, v.S); !ok || err != nil {
		t.Fatalf("the RFC's signature: verified=%v err=%v, want true", ok, err)
	}
	if ok, err := verifyComposite(v.PK, doc.M, v.SWithContext); ok || err != nil {
		t.Fatalf("the RFC's signature under another context: verified=%v err=%v, want false", ok, err)
	}
	// The control: that second signature is a real one, under its own context.
	digest := sha512.Sum512(doc.M)
	framed := slices.Concat([]byte(MLDSA65Ed25519SHA512Prefix+MLDSA65Ed25519SHA512Label), []byte{byte(len(doc.Ctx))}, doc.Ctx, digest[:])
	pq, err := verifyMLDSA65(v.PK[:1952], framed, v.SWithContext[:3309], MLDSA65Ed25519SHA512Label)
	if !pq || err != nil || !ed25519.Verify(v.PK[1952:], framed, v.SWithContext[3309:]) {
		t.Fatalf("the with-context signature does not verify under its own context (ml-dsa=%v, %v)", pq, err)
	}
}

func TestCompositeCases(t *testing.T) {
	needMLDSA(t)
	var doc struct {
		Algorithm string `json:"algorithm"`
		Cases     []struct {
			Name      string `json:"name"`
			PublicKey []byte `json:"public_key"`
			Message   []byte `json:"message"`
			Signature []byte `json:"signature"`
			Verifies  bool   `json:"verifies"`
		} `json:"cases"`
	}
	readSignatureFixture(t, "cases.json", &doc)
	if doc.Algorithm != SignatureAlgorithmMLDSA65Ed25519SHA512 {
		t.Fatalf("the table is for %q", doc.Algorithm)
	}
	accepted, refused := 0, 0
	for _, c := range doc.Cases {
		ok, err := verifyComposite(c.PublicKey, c.Message, c.Signature)
		if err != nil || ok != c.Verifies {
			t.Errorf("%s: verified=%v err=%v, want %v", c.Name, ok, err, c.Verifies)
		}
		if ok {
			accepted++
		} else {
			refused++
		}
	}
	t.Logf("composite cases: ran %d, accepted %d, refused %d", len(doc.Cases), accepted, refused)
	if accepted != 4 || refused != 43 {
		t.Errorf("accepted %d and refused %d, want 4 and 43", accepted, refused)
	}
}

func TestCompositeWycheproofMLDSA65(t *testing.T) {
	needMLDSA(t)
	var doc struct {
		NumberOfTests int `json:"numberOfTests"`
		TestGroups    []struct {
			PublicKey string `json:"publicKey"`
			Tests     []struct {
				ID      int    `json:"tcId"`
				Comment string `json:"comment"`
				Msg     string `json:"msg"`
				Ctx     string `json:"ctx"`
				Sig     string `json:"sig"`
				Result  string `json:"result"`
			} `json:"tests"`
		} `json:"testGroups"`
	}
	readSignatureFixture(t, "vectors/wycheproof-mldsa-65-verify.json", &doc)
	unhex := func(s string) []byte {
		b, err := hex.DecodeString(s)
		if err != nil {
			t.Fatal(err)
		}
		return b
	}
	accepted, refused := 0, 0
	for _, g := range doc.TestGroups {
		for _, c := range g.Tests {
			ok, err := verifyMLDSA65(unhex(g.PublicKey), unhex(c.Msg), unhex(c.Sig), string(unhex(c.Ctx)))
			if err != nil || ok != (c.Result == "valid") {
				t.Errorf("tcId %d (%s): verified=%v err=%v, want %s", c.ID, c.Comment, ok, err, c.Result)
			}
			if ok {
				accepted++
			} else {
				refused++
			}
		}
	}
	t.Logf("Wycheproof ML-DSA-65: ran %d of %d, accepted %d, refused %d", accepted+refused, doc.NumberOfTests, accepted, refused)
	if accepted != 79 || refused != 131 || doc.NumberOfTests != 210 {
		t.Errorf("accepted %d and refused %d of %d, want 79 and 131 of 210", accepted, refused, doc.NumberOfTests)
	}
}

// TestCompositeTrustEntries: no trust list takes a table key whose Ed25519 half has
// small order, nor that half alone, and it takes the others.
func TestCompositeTrustEntries(t *testing.T) {
	var doc struct {
		Cases []struct {
			Name      string `json:"name"`
			PublicKey []byte `json:"public_key"`
			RefusedBy string `json:"refused_by"`
		} `json:"cases"`
	}
	readSignatureFixture(t, "cases.json", &doc)
	taken, refused := 0, 0
	for _, c := range doc.Cases {
		if len(c.PublicKey) != MLDSA65Ed25519SHA512PublicKeyBytes {
			continue
		}
		// Whole on a composite channel, and its Ed25519 half on an Ed25519 one.
		_, err := optionKeys([]string{hex.EncodeToString(c.PublicKey)}, SignatureAlgorithmMLDSA65Ed25519SHA512)
		_, half := optionKeys([]string{hex.EncodeToString(c.PublicKey[MLDSA65Ed25519SHA512MLDSAPublicKeyBytes:])}, SignatureAlgorithmEd25519)
		for _, err := range []error{err, half} {
			if want := c.RefusedBy == "key"; (err != nil) != want || (want && !strings.Contains(err.Error(), "small order")) {
				t.Errorf("%s: %v, want refused=%v", c.Name, err, want)
			}
		}
		if err == nil {
			taken++
		} else {
			refused++
		}
	}
	t.Logf("trust entries: %d taken, %d refused", taken, refused)
	if taken == 0 || refused != 14 {
		t.Errorf("%d taken and %d refused, want some and 14", taken, refused)
	}
}

// knownAnswer is what the capability check verifies, by the check's own order:
// the known signature, then its two changed copies.
func knownAnswer(t *testing.T) (publicKey []byte, signatures [3][]byte) {
	t.Helper()
	unhex := func(s string) []byte {
		b, err := hex.DecodeString(s)
		if err != nil {
			t.Fatal(err)
		}
		return b
	}
	signature := unhex(MLDSA65Ed25519SHA512KnownAnswerSignatureHex)
	oneBit := slices.Clone(signature)
	oneBit[0] ^= 1
	highS := slices.Concat(signature[:3341], unhex(MLDSA65Ed25519SHA512KnownAnswerHighSHex))
	return unhex(MLDSA65Ed25519SHA512KnownAnswerPublicKeyHex), [3][]byte{signature, oneBit, highS}
}

// TestCompositeCapabilityCheck: the known answer and its two changed copies are
// really verified, a verifier that gets one wrong is a configuration error every
// time, and only a pass is remembered.
func TestCompositeCapabilityCheck(t *testing.T) {
	publicKey, signatures := knownAnswer(t)
	unsupported := errors.New("not supported here")
	calls := 0
	v := &compositeVerifier{}
	accepting := func(accepted ...[]byte) func(_, _, _ []byte) (bool, error) {
		return func(pk, _, signature []byte) (bool, error) {
			calls++
			return bytes.Equal(pk, publicKey) && slices.ContainsFunc(accepted, func(a []byte) bool { return bytes.Equal(a, signature) }), nil
		}
	}
	for range 2 {
		v.verify = func(_, _, _ []byte) (bool, error) { calls++; return false, unsupported }
		if err := v.require(); !errors.Is(err, unsupported) {
			t.Fatalf("a library that reports no support: %v, want its own error", err)
		}
		for _, c := range []struct {
			name, want string
			verify     func(_, _, _ []byte) (bool, error)
		}{
			{"nothing verifies", "its known answer does not verify", accepting()},
			{"one bit of the ML-DSA half is let through", "a changed copy", accepting(signatures[0], signatures[1])},
			{"an S past the group order is let through", "a changed copy", accepting(signatures[0], signatures[2])},
		} {
			v.verify = c.verify
			err := v.require()
			var unavailable *compositeUnavailableError
			if !errors.As(err, &unavailable) || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("%s: %v, want a *compositeUnavailableError with %q", c.name, err, c.want)
			}
		}
	}
	if calls != 14 {
		t.Fatalf("the verifier ran %d times over eight failing checks, want 14", calls)
	}
	v.verify = accepting(signatures[0])
	if err := errors.Join(v.require(), v.require()); err != nil || calls != 17 {
		t.Fatalf("a pass: err=%v after %d calls, want nil after 17 (it is remembered)", err, calls)
	}
}

// TestCompositeVerifyRunsTheCheck: with a verifier that fails the capability
// check, no signature gets an answer, only the check's error.
func TestCompositeVerifyRunsTheCheck(t *testing.T) {
	shipped := composite
	t.Cleanup(func() { composite = shipped })
	publicKey, signatures := knownAnswer(t)
	for _, answer := range []bool{false, true} {
		composite = &compositeVerifier{verify: func(_, _, _ []byte) (bool, error) { return answer, nil }}
		for _, signature := range [][]byte{nil, signatures[0]} {
			ok, err := verifyComposite(publicKey, nil, signature)
			var unavailable *compositeUnavailableError
			if ok || !errors.As(err, &unavailable) {
				t.Errorf("a verifier that always answers %v: verified=%v err=%v, want a *compositeUnavailableError", answer, ok, err)
			}
		}
		if err := requireComposite(); err == nil {
			t.Errorf("a verifier that always answers %v passes requireComposite", answer)
		}
	}
}

// TestCompositeWithoutMLDSA runs only in a build whose FIPS 140-3 module has no
// ML-DSA (GOFIPS140=v1.0.0): the check reports a configuration error there, and
// a good signature is never "does not verify".
func TestCompositeWithoutMLDSA(t *testing.T) {
	if _, err := mldsa.GenerateKey(mldsa.MLDSA65()); err == nil {
		t.Skip("SKIPPED: this build has crypto/mldsa; GOFIPS140=v1.0.0 selects one without")
	}
	var unavailable *compositeUnavailableError
	if err := requireComposite(); !errors.As(err, &unavailable) {
		t.Fatalf("requireComposite: %v, want a *compositeUnavailableError", err)
	}
	// The second one has a length no signature has, so only the check can refuse it.
	for _, signature := range [][]byte{make([]byte, MLDSA65Ed25519SHA512SignatureBytes), nil} {
		ok, err := verifyComposite(make([]byte, MLDSA65Ed25519SHA512PublicKeyBytes), nil, signature)
		if ok || !errors.As(err, &unavailable) || strings.Contains(err.Error(), "known answer") {
			t.Fatalf("verifyComposite: verified=%v err=%v, want a *compositeUnavailableError with the library's reason", ok, err)
		}
		t.Log(err)
	}
}
