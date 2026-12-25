package ocifetch

import (
	"crypto"
	"crypto/ed25519"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"os"
	"testing"
)

// testKeyFixture is this repository's own fixture test key
// (tests/fixtures/fetch-v1/test-key/, written by lane 0A). It is test-only
// and never in the default trust list — see that directory's README.md.
const testKeyFixtureDir = "../../../tests/fixtures/fetch-v1/test-key"

func loadTestKey(t *testing.T) (ed25519.PrivateKey, ed25519.PublicKey) {
	t.Helper()
	pemBytes, err := os.ReadFile(testKeyFixtureDir + "/private.pem")
	if err != nil {
		t.Skipf("test-key fixture not available: %v", err)
	}
	block, _ := pem.Decode(pemBytes)
	if block == nil {
		t.Fatalf("test-key private.pem has no PEM block")
	}
	key, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		t.Fatalf("parsing test-key PKCS#8: %v", err)
	}
	priv, ok := key.(ed25519.PrivateKey)
	if !ok {
		t.Fatalf("test-key is not ed25519: %T", key)
	}
	hexBytes, err := os.ReadFile(testKeyFixtureDir + "/public.hex")
	if err != nil {
		t.Fatalf("reading public.hex: %v", err)
	}
	pubHex := string(trimNewline(hexBytes))
	pubBytes, err := hex.DecodeString(pubHex)
	if err != nil {
		t.Fatalf("public.hex is not hex: %v", err)
	}
	pub := priv.Public().(ed25519.PublicKey)
	if hex.EncodeToString(pub) != hex.EncodeToString(pubBytes) {
		t.Fatalf("private.pem's public half does not match public.hex")
	}
	return priv, pub
}

// testSigner is a key a test signs with: an ed25519.PrivateKey, or a type that
// has SignMessage.
type testSigner interface{ Public() crypto.PublicKey }

// severalSigners put one signature each into one bundle, in their order.
type severalSigners []testSigner

func (s severalSigners) Public() crypto.PublicKey { return nil }

func signWith(key testSigner, message []byte) []byte {
	if s, ok := key.(interface{ SignMessage([]byte) []byte }); ok {
		return s.SignMessage(message)
	}
	return ed25519.Sign(key.(ed25519.PrivateKey), message)
}

// testSignerOf is the key pair of algorithm called name. It skips where this build
// cannot sign with it.
func testSignerOf(t *testing.T, algorithm, name string) *SignerForTest {
	t.Helper()
	s, err := NewSignerForTest(algorithm, name)
	if err != nil {
		t.Skipf("SKIPPED: this build has no crypto/mldsa (%v)", err)
	}
	return s
}

// trusting is the trust list of the raw public keys given, each of the algorithm
// its length says.
func trusting(t *testing.T, publicKeys ...[]byte) []trustedKey {
	t.Helper()
	var keys []trustedKey
	for _, raw := range publicKeys {
		algorithm := SignatureAlgorithmEd25519
		if len(raw) != Ed25519PublicKeyBytes {
			algorithm = SignatureAlgorithmMLDSA65Ed25519SHA512
		}
		keys = append(keys, trustingHex(t, algorithm, hex.EncodeToString(raw))...)
	}
	return keys
}

// trustingHex is the trust list the option's entries give on a channel of
// algorithm.
func trustingHex(t *testing.T, algorithm string, entries ...string) []trustedKey {
	t.Helper()
	keys, err := optionKeys(entries, algorithm)
	if err != nil {
		t.Fatal(err)
	}
	return keys
}

// parseHexKeys is the trust list of raw public keys of the active channel's
// algorithm.
func parseHexKeys(hexes []string) ([]trustedKey, error) {
	return optionKeys(hexes, active().algorithm)
}

func trimNewline(b []byte) []byte {
	for len(b) > 0 && (b[len(b)-1] == '\n' || b[len(b)-1] == '\r' || b[len(b)-1] == ' ') {
		b = b[:len(b)-1]
	}
	return b
}

func TestPAEKnownVector(t *testing.T) {
	// DSSE's PAE, applied to a fixed, hand-countable type and body:
	// len("http://example.com/HelloWorld")==29, len("hello world")==11.
	got := pae("http://example.com/HelloWorld", []byte("hello world"))
	want := "DSSEv1 29 http://example.com/HelloWorld 11 hello world"
	if string(got) != want {
		t.Fatalf("pae() = %q, want %q", got, want)
	}
}

// signBundle builds a minimal but complete Sigstore bundle, DSSE-signing
// statement with key, for tests to feed to verifyBundle.
func signBundle(t *testing.T, key testSigner, statement any) []byte {
	t.Helper()
	payload, err := json.Marshal(statement)
	if err != nil {
		t.Fatalf("marshal statement: %v", err)
	}
	keys, several := key.(severalSigners)
	if !several {
		keys = severalSigners{key}
	}
	var signatures []map[string]any
	for _, k := range keys {
		signatures = append(signatures, map[string]any{"sig": base64.StdEncoding.EncodeToString(signWith(k, pae(DSSEPayloadType, payload)))})
	}
	bundle := map[string]any{
		"mediaType": MediaTypeBundle,
		"verificationMaterial": map[string]any{
			"publicKey": map[string]any{"hint": "unrelated-untrusted-hint"},
		},
		"dsseEnvelope": map[string]any{
			"payload":     base64.StdEncoding.EncodeToString(payload),
			"payloadType": DSSEPayloadType,
			"signatures":  signatures,
		},
	}
	b, err := json.Marshal(bundle)
	if err != nil {
		t.Fatalf("marshal bundle: %v", err)
	}
	return b
}

func sampleArtifactStatement(layerDigestHex string) map[string]any {
	return map[string]any{
		"_type": StatementType,
		"subject": []map[string]any{
			{"name": "chtypes-26.8.15.10-linux-arm64.tar.zst", "digest": map[string]string{"sha256": layerDigestHex}},
		},
		"predicateType": PredicateTypeArtifact,
		"predicate": map[string]any{
			// JSON numbers decode to float64, which is the shape every real
			// predicate arrives in through strictUnmarshal; these are
			// written as float64 literals here too, rather than through an
			// actual JSON round trip, so this fixture matches that shape.
			"abi":                1.0,
			"clickhouse_version": "26.8.15.10",
			"channel":            "lts",
			"os":                 "linux",
			"arch":               "arm64",
			"build":              "20261001.183455",
			"library":            "libchtypes.so",
			"library_sha256":     hex64('d'),
			"library_bytes":      241000000.0,
		},
	}
}

func TestVerifyBundleAcceptsTrustedKey(t *testing.T) {
	priv, pub := loadTestKey(t)
	layerDigest := Digest("sha256:" + hex64('a'))
	bundle := signBundle(t, priv, sampleArtifactStatement(layerDigest.Hex()))

	vr, err := verifyBundle(bundle, trusting(t, pub))
	if err != nil {
		t.Fatalf("verifyBundle: %v", err)
	}
	if !vr.verified {
		t.Fatalf("verifyBundle did not verify a correctly signed bundle under its own key")
	}
	if vr.keyID != keyIDFor(pub) {
		t.Fatalf("verifyBundle keyID = %q, want %q", vr.keyID, keyIDFor(pub))
	}

	platform := Platform{Key: "linux-arm64", OS: "linux", Architecture: "arm64"}
	if err := validateStatement(vr.statement, PredicateTypeArtifact, layerDigest, &platform, "26.8"); err != nil {
		t.Fatalf("validateStatement on a matching statement: %v", err)
	}
}

func TestVerifyBundleRejectsUntrustedKey(t *testing.T) {
	priv, _ := loadTestKey(t)
	// A different key than the one in the trust list: the "other-key"
	// fixture plays this role in the real conformance suite; here any
	// freshly generated key does the same job.
	_, otherPub, err := ed25519GenerateForTest(t)
	if err != nil {
		t.Fatalf("generating a key: %v", err)
	}
	bundle := signBundle(t, priv, sampleArtifactStatement(hex64('a')))
	vr, err := verifyBundle(bundle, trusting(t, otherPub))
	if err != nil {
		t.Fatalf("verifyBundle returned an error for a bundle that simply does not verify: %v", err)
	}
	if vr.verified {
		t.Fatalf("verifyBundle verified a bundle under a key that did not sign it")
	}
}

func TestVerifyBundleReportsAnUnreadableBundle(t *testing.T) {
	priv, pub := loadTestKey(t)
	good := signBundle(t, priv, sampleArtifactStatement(hex64('a')))
	edit := func(change func(envelope map[string]any)) []byte {
		var doc map[string]any
		if err := json.Unmarshal(good, &doc); err != nil {
			t.Fatalf("unmarshal bundle: %v", err)
		}
		change(doc["dsseEnvelope"].(map[string]any))
		b, err := json.Marshal(doc)
		if err != nil {
			t.Fatalf("marshal bundle: %v", err)
		}
		return b
	}
	unreadable := map[string][]byte{
		"not JSON":        []byte("not json\n"),
		"empty":           nil,
		"a JSON array":    []byte("[]\n"),
		"a JSON string":   []byte(`"text"`),
		"no envelope":     []byte(`{"mediaType":"application/vnd.example.bundle+json"}`),
		"a duplicate key": append([]byte(`{"mediaType":"application/vnd.example+json",`), good[1:]...),
		"another payloadType": edit(func(e map[string]any) {
			e["payloadType"] = "application/vnd.example.payload+json"
		}),
		"a payload that is not base64": edit(func(e map[string]any) { e["payload"] = "not base64 !" }),
		"no signatures":                edit(func(e map[string]any) { e["signatures"] = []any{} }),
	}
	for name, body := range unreadable {
		vr, err := verifyBundle(body, trusting(t, pub))
		if err != nil || vr.verified || !vr.unreadable {
			t.Errorf("%s: verified=%v unreadable=%v err=%v, want an unreadable bundle and no error", name, vr.verified, vr.unreadable, err)
		}
	}

	// A bundle this fetcher reads is never reported as unreadable, whether a
	// trusted key signed it or not.
	if vr, err := verifyBundle(good, trusting(t, pub)); err != nil || !vr.verified || vr.unreadable {
		t.Errorf("signed by a trusted key: verified=%v unreadable=%v err=%v", vr.verified, vr.unreadable, err)
	}
	_, otherPub, err := ed25519GenerateForTest(t)
	if err != nil {
		t.Fatalf("generating a key: %v", err)
	}
	if vr, err := verifyBundle(good, trusting(t, otherPub)); err != nil || vr.verified || vr.unreadable {
		t.Errorf("signed by another key: verified=%v unreadable=%v err=%v", vr.verified, vr.unreadable, err)
	}
}

func TestSkippedDetail(t *testing.T) {
	for n, want := range map[int]string{
		0: "",
		1: "; unreadable referrers skipped: 1",
		3: "; unreadable referrers skipped: 3",
	} {
		if got := skippedDetail(n); got != want {
			t.Errorf("skippedDetail(%d) = %q, want %q", n, got, want)
		}
	}
}

func TestVerifyBundleIgnoresHint(t *testing.T) {
	// The bundle's own publicKey.hint names an unrelated, untrusted id
	// (signBundle always sets one); verification must succeed anyway,
	// because the hint is never used to select which key to try.
	priv, pub := loadTestKey(t)
	bundle := signBundle(t, priv, sampleArtifactStatement(hex64('a')))
	vr, err := verifyBundle(bundle, trusting(t, pub))
	if err != nil || !vr.verified {
		t.Fatalf("verifyBundle should ignore the bundle's hint and still verify: ok=%v err=%v", vr.verified, err)
	}
}

func TestValidateStatementRejectsWrongPredicateType(t *testing.T) {
	priv, pub := loadTestKey(t)
	layerDigest := Digest("sha256:" + hex64('a'))
	bundle := signBundle(t, priv, sampleArtifactStatement(layerDigest.Hex()))
	vr, _ := verifyBundle(bundle, trusting(t, pub))
	if err := validateStatement(vr.statement, PredicateTypeGoldens, layerDigest, nil, ""); err == nil {
		t.Fatalf("validateStatement accepted the wrong predicateType")
	}
}

func TestValidateStatementRejectsSubjectMismatch(t *testing.T) {
	priv, pub := loadTestKey(t)
	bundle := signBundle(t, priv, sampleArtifactStatement(hex64('a')))
	vr, _ := verifyBundle(bundle, trusting(t, pub))
	wrongLayer := Digest("sha256:" + hex64('b'))
	platform := Platform{Key: "linux-arm64", OS: "linux", Architecture: "arm64"}
	if err := validateStatement(vr.statement, PredicateTypeArtifact, wrongLayer, &platform, "26.8"); err == nil {
		t.Fatalf("validateStatement accepted a subject digest that does not match the layer")
	}
}

func TestValidateArtifactPredicateChecksABIOSArchVersion(t *testing.T) {
	platform := Platform{Key: "linux-arm64", OS: "linux", Architecture: "arm64"}
	good := sampleArtifactStatement(hex64('a'))["predicate"].(map[string]any)

	if err := validateArtifactPredicate(good, platform, "26.8"); err != nil {
		t.Fatalf("validateArtifactPredicate on a matching predicate: %v", err)
	}
	if err := validateArtifactPredicate(good, platform, "26.7"); err == nil {
		t.Fatalf("validateArtifactPredicate accepted a version outside the request")
	}
	if err := validateArtifactPredicate(good, Platform{Key: "darwin-arm64", OS: "darwin", Architecture: "arm64"}, "26.8"); err == nil {
		t.Fatalf("validateArtifactPredicate accepted a mismatched platform")
	}

	noAbi := map[string]any{"os": "linux", "arch": "arm64", "clickhouse_version": "26.8.15.10"}
	if err := validateArtifactPredicate(noAbi, platform, "26.8"); err == nil {
		t.Fatalf("validateArtifactPredicate accepted a predicate with no \"abi\" field")
	}

	abiRevisionOnly := map[string]any{"abi_revision": 1.0, "os": "linux", "arch": "arm64", "clickhouse_version": "26.8.15.10"}
	if err := validateArtifactPredicate(abiRevisionOnly, platform, "26.8"); err == nil {
		t.Fatalf(`validateArtifactPredicate must not read "abi_revision" as "abi"`)
	}
}

func ed25519GenerateForTest(t *testing.T) (ed25519.PrivateKey, ed25519.PublicKey, error) {
	t.Helper()
	pub, priv, err := ed25519.GenerateKey(nil)
	return priv, pub, err
}
