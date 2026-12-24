// Command gencases writes tests/fixtures/signature-v2/cases.json: composite
// MLDSA65-Ed25519-SHA512 signatures (RFC 10073), good and bad, that the four
// bindings' unit tests read.
//
//	go run . -out ../../../tests/fixtures/signature-v2/cases.json     write the table
//	go run . -check ../../../tests/fixtures/signature-v2/cases.json   fail when it differs
//
// It is standard library only and shares no code with the Go binding, so the
// binding is checked against a second reading of the RFC. Signing is
// deterministic, so the output is the same bytes every time.
//
// THE KEYS ARE THROWAWAY. Each seed is the sha256 of a sentence in this file,
// so anyone can derive them. They sign this table and nothing else, and no
// trust list may ever hold one.
package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/mldsa"
	"crypto/sha256"
	"crypto/sha512"
	"encoding/base64"
	"encoding/json"
	"flag"
	"fmt"
	"math/big"
	"os"
	"slices"
)

const (
	algorithm = "MLDSA65-Ed25519-SHA512"
	prefix    = "CompositeAlgorithmSignatures2025"
	label     = "COMPSIG-MLDSA65-Ed25519-SHA512"

	mldsaPublicKeyBytes = 1952
	mldsaSignatureBytes = 3309
)

type key struct {
	mldsa *mldsa.PrivateKey
	ed    ed25519.PrivateKey
}

func newKey(name string) key {
	seed := func(half string) []byte {
		s := sha256.Sum256([]byte("chtypes composite signature test table, never a trusted key: " + name + ", " + half))
		return s[:]
	}
	m, err := mldsa.NewPrivateKey(mldsa.MLDSA65(), seed("ML-DSA-65"))
	must(err)
	return key{mldsa: m, ed: ed25519.NewKeyFromSeed(seed("Ed25519"))}
}

func (k key) public() []byte {
	return slices.Concat(k.mldsa.PublicKey().Bytes(), []byte(k.ed.Public().(ed25519.PublicKey)))
}

func (k key) signMLDSA(message []byte, context string) []byte {
	sig, err := k.mldsa.SignDeterministic(message, &mldsa.Options{Context: context})
	must(err)
	return sig
}

func (k key) signEd25519(message []byte) []byte { return ed25519.Sign(k.ed, message) }

// framed is RFC 10073's M' around an already pre-hashed (or not) message.
func framed(prefix, label, context string, hashed []byte) []byte {
	return slices.Concat([]byte(prefix), []byte(label), []byte{byte(len(context))}, []byte(context), hashed)
}

func prehash(message []byte) []byte {
	h := sha512.Sum512(message)
	return h[:]
}

func (k key) sign(message []byte) []byte {
	m := framed(prefix, label, "", prehash(message))
	return slices.Concat(k.signMLDSA(m, label), k.signEd25519(m))
}

// The curve of Ed25519, -x^2 + y^2 = 1 + d x^2 y^2 over the integers mod p.
var (
	p = new(big.Int).Sub(new(big.Int).Lsh(big.NewInt(1), 255), big.NewInt(19))
	d = mod(new(big.Int).Mul(big.NewInt(-121665), new(big.Int).ModInverse(big.NewInt(121666), p)))
)

func mod(n *big.Int) *big.Int { return n.Mod(n, p) }

// xSquared is x^2 = (y^2 - 1) / (d y^2 + 1) for a point with this y. A y whose
// x^2 is no square belongs to no point.
func xSquared(y *big.Int) *big.Int {
	yy := mod(new(big.Int).Mul(y, y))
	over := mod(new(big.Int).Add(new(big.Int).Mul(d, yy), big.NewInt(1)))
	return mod(new(big.Int).Mul(new(big.Int).Sub(yy, big.NewInt(1)), over.ModInverse(over, p)))
}

// encode is RFC 8032's 32 bytes for y, reduced or not, and the sign of x.
func encode(y *big.Int, sign byte) []byte {
	b := y.FillBytes(make([]byte, 32))
	slices.Reverse(b)
	b[31] |= sign << 7
	return b
}

// smallOrder is every 32 bytes that name a point of small order: y is 1, -1 or 0
// for the points of order 1, 2 and 4, and for one of order 8 its double has
// y = 0, which is x^2 = -y^2. Each y is written reduced and, where it fits, with
// p added, under both signs of x.
func smallOrder() [][]byte {
	ys := []*big.Int{big.NewInt(1), new(big.Int).Sub(p, big.NewInt(1)), big.NewInt(0)}
	// x^2 = -y^2 on the curve is d y^4 + 2 y^2 = 1, so y^2 = (r - 1) / d where r^2 = 1 + d.
	r := new(big.Int).ModSqrt(mod(new(big.Int).Add(d, big.NewInt(1))), p)
	for _, root := range []*big.Int{r, new(big.Int).Sub(p, r)} {
		yy := mod(new(big.Int).Mul(new(big.Int).Sub(root, big.NewInt(1)), new(big.Int).ModInverse(d, p)))
		if y := new(big.Int).ModSqrt(yy, p); y != nil {
			ys = append(ys, y, new(big.Int).Sub(p, y))
		}
	}
	var out [][]byte
	for _, reduced := range ys {
		for _, y := range []*big.Int{reduced, new(big.Int).Add(reduced, p)} {
			if y.BitLen() <= 255 {
				out = append(out, encode(y, 0), encode(y, 1))
			}
		}
	}
	slices.SortFunc(out, bytes.Compare)
	if len(out) != 14 {
		panic(fmt.Sprintf("%d encodings of a point of small order, not 14", len(out)))
	}
	return out
}

// notAPoint is the smallest y that belongs to no point.
func notAPoint() []byte {
	for y := big.NewInt(2); ; y.Add(y, big.NewInt(1)) {
		if big.Jacobi(xSquared(y), p) == -1 {
			return encode(y, 0)
		}
	}
}

// signWithoutKey finds a message and an Ed25519 signature of its M' that
// verifies under a key of small order, with no private key: S is 0 and R is a
// point of small order, which one in eight messages accepts.
func signWithoutKey(edKey []byte) (message, signature []byte) {
	for i := 0; ; i++ {
		message = fmt.Appendf(nil, "a message anyone can sign, %d", i)
		m := framed(prefix, label, "", prehash(message))
		for _, r := range smallOrder() {
			signature = slices.Concat(r, make([]byte, 32))
			if ed25519.Verify(edKey, m, signature) {
				return message, signature
			}
		}
	}
}

// Case is one row. RefusedBy says which check refuses it: "length", "key" (the
// key's Ed25519 half has small order, and nothing else refuses the row),
// "mldsa", "ed25519" or "both" (each half refuses on its own), and is empty for
// a signature that verifies.
type Case struct {
	Name      string `json:"name"`
	PublicKey string `json:"public_key"`
	Message   string `json:"message"`
	Signature string `json:"signature"`
	Verifies  bool   `json:"verifies"`
	RefusedBy string `json:"refused_by"`
}

type table struct {
	Comment   string `json:"comment"`
	Algorithm string `json:"algorithm"`
	Cases     []Case `json:"cases"`
}

func flip(b []byte, i int) []byte {
	c := bytes.Clone(b)
	c[i] ^= 1
	return c
}

func build() []byte {
	a, b := newKey("key A"), newKey("key B")
	pkA, pkB := a.public(), b.public()
	msg := []byte("the bytes a signature covers")
	good, goodB := a.sign(msg), b.sign(msg)
	pq, ed := good[:mldsaSignatureBytes], good[mldsaSignatureBytes:]
	pqB, edB := goodB[:mldsaSignatureBytes], goodB[mldsaSignatureBytes:]
	m := framed(prefix, label, "", prehash(msg))
	// both signs one framed message with both halves of key A.
	both := func(framedMessage []byte, context string) []byte {
		return slices.Concat(a.signMLDSA(framedMessage, context), a.signEd25519(framedMessage))
	}
	const otherLabel = "COMPSIG-MLDSA65-Ed25519-SHA513"
	const otherPrefix = "CompositeAlgorithmSignatures2024"

	t := table{
		Comment: "Generated by scripts/signature-v2/gencases; do not edit. Binary values are base64. " +
			"The keys are throwaway test keys and are never trusted.",
		Algorithm: algorithm,
	}
	add := func(name string, pk, message, sig []byte, refusedBy string) {
		if got := refuses(pk, message, sig); got != refusedBy {
			panic(fmt.Sprintf("%s: refused by %q, the table says %q", name, got, refusedBy))
		}
		e := base64.StdEncoding.EncodeToString
		t.Cases = append(t.Cases, Case{name, e(pk), e(message), e(sig), refusedBy == "", refusedBy})
	}

	add("good-key-a", pkA, msg, good, "")
	add("good-key-b", pkB, msg, goodB, "")
	add("good-empty-message", pkA, nil, a.sign(nil), "")

	// Longer than a SHA-512 block, as a real signed message is.
	long := make([]byte, 5000)
	for i := range long {
		long[i] = byte(i % 251)
	}
	goodLong := a.sign(long)
	add("good-long-message", pkA, long, goodLong, "")
	add("long-message-last-byte-changed", pkA, flip(long, len(long)-1), goodLong, "both")

	add("mldsa-half-alone", pkA, msg, pq, "length")
	add("ed25519-half-alone", pkA, msg, ed, "length")
	add("halves-swapped", pkA, msg, slices.Concat(ed, pq), "both")
	add("one-byte-short", pkA, msg, good[:len(good)-1], "length")
	add("one-byte-long", pkA, msg, append(bytes.Clone(good), 0), "length")
	add("empty-signature", pkA, msg, nil, "length")

	add("mldsa-half-one-bit-changed", pkA, msg, flip(good, 100), "mldsa")
	add("ed25519-half-one-bit-changed", pkA, msg, flip(good, mldsaSignatureBytes+10), "ed25519")
	add("other-message", pkA, append(bytes.Clone(msg), '.'), good, "both")

	add("other-key", pkA, msg, goodB, "both")
	add("mldsa-half-by-other-key", pkA, msg, slices.Concat(pqB, ed), "mldsa")
	add("ed25519-half-by-other-key", pkA, msg, slices.Concat(pq, edB), "ed25519")

	// Each half as a correct signature of its own over the message itself,
	// which is what a signer that knows nothing of the composite makes.
	add("standalone-mldsa-half", pkA, msg, slices.Concat(a.signMLDSA(msg, ""), ed), "mldsa")
	add("standalone-ed25519-half", pkA, msg, slices.Concat(pq, a.signEd25519(msg)), "ed25519")
	add("standalone-halves", pkA, msg, slices.Concat(a.signMLDSA(msg, ""), a.signEd25519(msg)), "both")

	// Correct signatures by the right key under one changed constant.
	add("mldsa-context-empty", pkA, msg, slices.Concat(a.signMLDSA(m, ""), ed), "mldsa")
	add("mldsa-context-other-label", pkA, msg, slices.Concat(a.signMLDSA(m, otherLabel), ed), "mldsa")
	add("other-label", pkA, msg, both(framed(prefix, otherLabel, "", prehash(msg)), otherLabel), "both")
	add("other-label-in-message-only", pkA, msg, both(framed(prefix, otherLabel, "", prehash(msg)), label), "both")
	add("other-prefix", pkA, msg, both(framed(otherPrefix, label, "", prehash(msg)), label), "both")
	add("application-context", pkA, msg, both(framed(prefix, label, "app", prehash(msg)), label), "both")
	add("no-context-length", pkA, msg, both(slices.Concat([]byte(prefix+label), prehash(msg)), label), "both")
	add("message-not-prehashed", pkA, msg, both(framed(prefix, label, "", msg), label), "both")

	add("key-one-byte-short", pkA[:len(pkA)-1], msg, good, "length")
	add("key-one-byte-long", append(bytes.Clone(pkA), 0), msg, good, "length")
	add("key-ed25519-half-alone", pkA[mldsaPublicKeyBytes:], msg, good, "length")
	add("key-halves-swapped", slices.Concat(pkA[mldsaPublicKeyBytes:], pkA[:mldsaPublicKeyBytes]), msg, good, "both")

	// Key A's own signature under a key whose Ed25519 half belongs to no point.
	add("key-ed25519-half-no-point", slices.Concat(pkA[:mldsaPublicKeyBytes], notAPoint()), msg, good, "ed25519")
	// An honest ML-DSA half, and an Ed25519 half made without a private key.
	for _, edKey := range smallOrder() {
		message, edSig := signWithoutKey(edKey)
		framedMessage := framed(prefix, label, "", prehash(message))
		add(fmt.Sprintf("key-ed25519-half-small-order-%02x-%02x", edKey[0], edKey[31]), slices.Concat(pkA[:mldsaPublicKeyBytes], edKey),
			message, slices.Concat(a.signMLDSA(framedMessage, label), edSig), "key")
	}

	var out bytes.Buffer
	enc := json.NewEncoder(&out)
	enc.SetIndent("", "  ")
	must(enc.Encode(t))
	return out.Bytes()
}

// refuses verifies one row with the standard library and says what refuses it.
func refuses(pk, message, sig []byte) string {
	if len(pk) != mldsaPublicKeyBytes+ed25519.PublicKeySize || len(sig) != mldsaSignatureBytes+ed25519.SignatureSize {
		return "length"
	}
	m := framed(prefix, label, "", prehash(message))
	mpk, err := mldsa.NewPublicKey(mldsa.MLDSA65(), pk[:mldsaPublicKeyBytes])
	must(err)
	pq := mldsa.Verify(mpk, m, sig[:mldsaSignatureBytes], &mldsa.Options{Context: label}) == nil
	ed := ed25519.Verify(pk[mldsaPublicKeyBytes:], m, sig[mldsaSignatureBytes:])
	small := slices.ContainsFunc(smallOrder(), func(k []byte) bool { return bytes.Equal(k, pk[mldsaPublicKeyBytes:]) })
	switch {
	case pq && ed && small:
		return "key"
	case pq && ed:
		return ""
	case pq:
		return "ed25519"
	case ed:
		return "mldsa"
	}
	return "both"
}

func must(err error) {
	if err != nil {
		panic(err)
	}
}

func main() {
	out := flag.String("out", "", "write the table to this file")
	check := flag.String("check", "", "fail unless this file is the table")
	flag.Parse()
	if (*out == "") == (*check == "") {
		fmt.Fprintln(os.Stderr, "gencases: give -out <file> or -check <file>")
		os.Exit(2)
	}
	want := build()
	if *out != "" {
		must(os.WriteFile(*out, want, 0o644))
		fmt.Printf("gencases: wrote %s (%d bytes)\n", *out, len(want))
		return
	}
	got, err := os.ReadFile(*check)
	must(err)
	if !bytes.Equal(got, want) {
		fmt.Fprintf(os.Stderr, "gencases: %s is not what this generator writes; run it with -out\n", *check)
		os.Exit(1)
	}
	fmt.Printf("gencases: %s is what this generator writes\n", *check)
}
