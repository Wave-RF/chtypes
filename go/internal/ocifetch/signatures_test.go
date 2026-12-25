package ocifetch

// signatures_test.go: which signatures count, wherever this package reads one. A
// channel verifies one algorithm, and every other signature, half of one or change
// to one is as good as none, for a build, a revocation, a goldens document and any
// other document alike. Each table runs over both algorithms, whichever the
// production channel names today.

import (
	"context"
	"crypto"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// forger signs as the function says, in the place of a key.
type forger func(message []byte) []byte

func (f forger) Public() crypto.PublicKey          { return nil }
func (f forger) SignMessage(message []byte) []byte { return f(message) }

// signatureCase is one envelope and whether it counts under the trusted key.
type signatureCase struct {
	name   string
	signer testSigner
	counts bool
}

// signatureCases are the envelopes a channel of algorithm is asked about, where it
// trusts the "test key".
func signatureCases(t *testing.T, algorithm string) []signatureCase {
	t.Helper()
	const pq = MLDSA65Ed25519SHA512MLDSASignatureBytes
	hybrid, stranger := testSignerOf(t, SignatureAlgorithmMLDSA65Ed25519SHA512, "test key"), testSignerOf(t, SignatureAlgorithmMLDSA65Ed25519SHA512, "other key")
	// The same Ed25519 key as the trusted hybrid key's second half.
	classic, classicStranger := testSignerOf(t, SignatureAlgorithmEd25519, "test key"), testSignerOf(t, SignatureAlgorithmEd25519, "other key")
	flip := func(sig []byte, at int) []byte { sig = slices.Clone(sig); sig[at] ^= 1; return sig }
	halves := func(s *SignerForTest, m []byte) (mldsaHalf, edHalf []byte) {
		sig := s.SignMessage(m)
		return sig[:pq], sig[pq:]
	}
	zeros := func(n int) []byte { return make([]byte, n) }
	cut := func(s *SignerForTest, by int) forger {
		return func(m []byte) []byte { sig := s.SignMessage(m); return sig[:len(sig)-by] }
	}
	padded := func(s *SignerForTest) forger { return func(m []byte) []byte { return append(s.SignMessage(m), 0) } }

	var out []signatureCase
	no := func(name string, f forger) { out = append(out, signatureCase{name: name, signer: f}) }
	good, bad := testSigner(hybrid), testSigner(stranger)
	if algorithm == SignatureAlgorithmEd25519 {
		good, bad = classic, classicStranger
		no("a changed signature", func(m []byte) []byte { return flip(classic.SignMessage(m), 0) })
		no("a byte short", cut(classic, 1))
		no("a byte long", padded(classic))
		no("a hybrid signature by the same Ed25519 key", hybrid.SignMessage)
		no("a hybrid signature's Ed25519 half alone", func(m []byte) []byte { _, ed := halves(hybrid, m); return ed })
		no("the signature behind an ML-DSA half", func(m []byte) []byte { a, _ := halves(hybrid, m); return slices.Concat(a, classic.SignMessage(m)) })
		no("the signature before an ML-DSA half", func(m []byte) []byte { a, _ := halves(hybrid, m); return slices.Concat(classic.SignMessage(m), a) })
	} else {
		no("the ML-DSA half changed", func(m []byte) []byte { return flip(hybrid.SignMessage(m), 0) })
		no("the Ed25519 half changed", func(m []byte) []byte { return flip(hybrid.SignMessage(m), pq) })
		no("the ML-DSA half another key's", func(m []byte) []byte {
			a, _ := halves(stranger, m)
			_, b := halves(hybrid, m)
			return slices.Concat(a, b)
		})
		no("the Ed25519 half another key's", func(m []byte) []byte {
			a, _ := halves(hybrid, m)
			_, b := halves(stranger, m)
			return slices.Concat(a, b)
		})
		no("the ML-DSA half zeros", func(m []byte) []byte { _, b := halves(hybrid, m); return slices.Concat(zeros(pq), b) })
		no("the Ed25519 half zeros", func(m []byte) []byte {
			a, _ := halves(hybrid, m)
			return slices.Concat(a, zeros(Ed25519SignatureBytes))
		})
		no("the ML-DSA half missing", func(m []byte) []byte { _, b := halves(hybrid, m); return b })
		no("the Ed25519 half missing", func(m []byte) []byte { a, _ := halves(hybrid, m); return a })
		no("the halves swapped", func(m []byte) []byte { a, b := halves(hybrid, m); return slices.Concat(b, a) })
		no("a byte short", cut(hybrid, 1))
		no("a byte long", padded(hybrid))
		no("an Ed25519 signature by the same Ed25519 key", classic.SignMessage)
		no("an Ed25519 half over the message itself", func(m []byte) []byte { a, _ := halves(hybrid, m); return slices.Concat(a, classic.SignMessage(m)) })
	}
	forged := slices.Clone(out)
	no("no bytes", func([]byte) []byte { return nil })
	out = append(out,
		signatureCase{"the trusted key's", good, true},
		signatureCase{"another key's", bad, false},
		signatureCase{"one that counts after one that does not", severalSigners{forged[0].signer, good}, true},
		signatureCase{"one that counts before one that does not", severalSigners{good, forged[0].signer}, true},
	)
	if algorithm != SignatureAlgorithmEd25519 {
		// Two signatures of one envelope are never added up to one.
		out = append(out,
			signatureCase{"each half in a signature of its own", severalSigners{forged[6].signer, forged[7].signer}, false},
			signatureCase{"each half good in another signature", severalSigners{forged[0].signer, forged[1].signer}, false},
		)
	}
	return out
}

// overBothAlgorithms runs test with the production channel verifying each.
func overBothAlgorithms(t *testing.T, test func(t *testing.T, algorithm string)) {
	t.Helper()
	for _, algorithm := range []string{SignatureAlgorithmEd25519, SignatureAlgorithmMLDSA65Ed25519SHA512} {
		t.Run(algorithm, func(t *testing.T) {
			testSignerOf(t, algorithm, "test key") // skips where there is no ML-DSA
			prev := prodV2Channel
			prodV2Channel.algorithm = algorithm
			t.Cleanup(func() { prodV2Channel = prev })
			test(t, algorithm)
		})
	}
}

// goldensDocument serves a goldens document of p with one signature by signer.
func (r *entryRig) goldensDocument(p published, signer testSigner) {
	r.t.Helper()
	doc := r.referrer(p.desc, GoldensArtifactType, "application/json", []byte("goldens"))
	r.list(doc.Digest, []Descriptor{r.referrer(doc, MediaTypeBundle, MediaTypeBundle, signBundle(r.t, signer, map[string]any{
		"_type": StatementType, "predicateType": PredicateTypeGoldens, "predicate": map[string]any{"revision": 1},
		"subject": []map[string]any{{"name": "goldens.json", "digest": map[string]string{"sha256": digestOf([]byte("goldens")).Hex()}}},
	}))})
	r.list(p.manifest, []Descriptor{doc})
}

// signaturePlaces are the places a signature is read, each a call that says
// whether signer's counted.
var signaturePlaces = map[string]func(r *entryRig, signer testSigner) (counted bool, err error){
	"fetch": func(r *entryRig, signer testSigner) (bool, error) {
		return r.takesBuild(signer, func(p published) error { _, err := r.ensure("26.8"); return err })
	},
	"fetch that writes a lock": func(r *entryRig, signer testSigner) (bool, error) {
		return r.takesBuild(signer, func(p published) error {
			_, err := r.ensure("26.8", func(o *Options) { o.LockWrite, o.LockPath = true, filepath.Join(r.t.TempDir(), "chtypes.lock") })
			return err
		})
	},
	"fetch that updates a lock": func(r *entryRig, signer testSigner) (bool, error) {
		return r.takesBuild(signer, func(p published) error {
			_, err := r.ensure("26.8", func(o *Options) { o.Update, o.LockPath = true, r.lock("26.8", p) })
			return err
		})
	},
	"frozen fetch": func(r *entryRig, signer testSigner) (bool, error) {
		return r.takesBuild(signer, func(p published) error { _, err := r.ensure("26.8", frozen(r.lock("26.8", p))); return err })
	},
	"resolve": func(r *entryRig, signer testSigner) (bool, error) {
		return r.takesBuild(signer, func(published) error { _, _, err := Resolve(context.Background(), "26.8", r.opts()); return err })
	},
	"packed build, offline fetch": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.publish("26.8", rigBuild{version: "26.8.1.1", build: "20260801.000001", signer: signer})
		r.preseed(r.sys, p)
		_, err := r.ensure("26.8", offline)
		return err == nil, ignoring(err, CodeArtifactMissing)
	},
	"packed build, installed lookup": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.publish("26.8", rigBuild{version: "26.8.1.1", build: "20260801.000001", signer: signer})
		r.preseed(r.sys, p)
		res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts())
		return res != nil, err
	},
	"document": func(r *entryRig, signer testSigner) (bool, error) {
		_, err := FetchSigned(context.Background(), "", string(r.document(signer).Digest), PredicateTypeFixtures, r.opts())
		return err == nil, ignoring(err, CodeArtifactUntrusted)
	},
	"goldens": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.publish("26.8", olderBuild.signedBy(r))
		r.goldensDocument(p, signer)
		_, err := FetchSigned(context.Background(), "", string(p.manifest), PredicateTypeGoldens, r.opts())
		return err == nil, ignoring(err, CodeArtifactUntrusted)
	},
	"listed revocation, fetch": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.publish("26.8", olderBuild.signedBy(r))
		r.revoke(p, r.namedRevocation(p, signer))
		_, err := r.ensure("26.8")
		return fetchErrorOf(err) == CodeArtifactRevoked, ignoring(err, CodeArtifactRevoked)
	},
	"listed revocation, installed check": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.publish("26.8", olderBuild.signedBy(r))
		r.plant(r.cache, p, r.trustedID)
		res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts())
		if err != nil || res == nil {
			r.t.Fatalf("the installed build: %v, %v", res, err)
		}
		r.revoke(p, r.namedRevocation(p, signer))
		_, err = CheckInstalled(context.Background(), res, r.opts())
		return fetchErrorOf(err) == CodeArtifactRevoked, ignoring(err, CodeArtifactRevoked)
	},
	"listed revocation of an unsigned build": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.strangers("26.8", olderBuild)
		r.revoke(p, r.namedRevocation(p, signer))
		_, err := r.ensure("26.8", allowUnsigned)
		return fetchErrorOf(err) == CodeArtifactRevoked, ignoring(err, CodeArtifactRevoked)
	},
	"listed revocation of a refused build": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.strangers("26.8", olderBuild)
		r.revoke(p, r.namedRevocation(p, signer))
		_, err := r.ensure("26.8")
		return fetchErrorOf(err) == CodeArtifactRevoked, ignoring(err, CodeArtifactRevoked, CodeArtifactUntrusted)
	},
	"stored revocation of a refused build": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.publish("26.8", olderBuild)
		r.list(p.manifest, []Descriptor{})
		r.write(filepath.Join(r.plant(r.cache, p, ""), CacheRevocationRecord), r.namedRevocation(p, signer))
		_, err := r.ensure("26.8")
		return fetchErrorOf(err) == CodeArtifactRevoked, ignoring(err, CodeArtifactRevoked, CodeArtifactUntrusted)
	},
	"stored revocation, offline fetch": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.publish("26.8", olderBuild.signedBy(r))
		r.write(filepath.Join(r.plant(r.cache, p, r.trustedID), CacheRevocationRecord), r.namedRevocation(p, signer))
		_, err := r.ensure("26.8", offline)
		return fetchErrorOf(err) == CodeArtifactRevoked, ignoring(err, CodeArtifactRevoked)
	},
	"stored revocation, verify": func(r *entryRig, signer testSigner) (bool, error) {
		p := r.publish("26.8", olderBuild.signedBy(r))
		r.write(filepath.Join(r.plant(r.cache, p, r.trustedID), CacheRevocationRecord), r.namedRevocation(p, signer))
		got, err := VerifyInstalled(r.opts())
		return err == nil && len(got) == 1 && got[0].Revocation != nil, err
	},
}

// takesBuild publishes a build with signer's signature and reports whether call
// took it.
func (r *entryRig) takesBuild(signer testSigner, call func(p published) error) (bool, error) {
	err := call(r.publish("26.8", rigBuild{version: "26.8.1.1", build: "20260801.000001", signer: signer}))
	return err == nil, ignoring(err, CodeArtifactUntrusted)
}

// namedRevocation is a revocation of p, by its own name, signed by signer.
func (r *entryRig) namedRevocation(p published, signer testSigner) []byte {
	return r.revocationWith(p, signer, func(pred map[string]any) {
		pred["clickhouse_version"], pred["build"] = p.version, p.build
	})
}

// ignoring is err, or nil when its code is one of codes.
func ignoring(err error, codes ...ErrorCode) error {
	if slices.Contains(codes, fetchErrorOf(err)) {
		return nil
	}
	return err
}

func TestWhichSignaturesCount(t *testing.T) {
	overBothAlgorithms(t, func(t *testing.T, algorithm string) {
		for place, counted := range signaturePlaces {
			t.Run(place, func(t *testing.T) {
				for _, c := range signatureCases(t, algorithm) {
					r := newEntryRig(t)
					if got, err := counted(r, c.signer); got != c.counts || err != nil {
						t.Errorf("%s: counts %v, %v; want %v", c.name, got, err, c.counts)
					}
				}
			})
		}
	})
}

// With two trusted keys, one signature is one key's: the halves of two keys the call
// trusts are never put together, in one signature or over two.
func TestBothHalvesAreOneKeys(t *testing.T) {
	prev := prodV2Channel
	prodV2Channel.algorithm = SignatureAlgorithmMLDSA65Ed25519SHA512
	t.Cleanup(func() { prodV2Channel = prev })
	const pq = MLDSA65Ed25519SHA512MLDSASignatureBytes
	a, b := testSignerOf(t, SignatureAlgorithmMLDSA65Ed25519SHA512, "test key"), testSignerOf(t, SignatureAlgorithmMLDSA65Ed25519SHA512, "other key")
	mixed := func(first, second *SignerForTest) forger {
		return func(m []byte) []byte { return slices.Concat(first.SignMessage(m)[:pq], second.SignMessage(m)[pq:]) }
	}
	for place, counted := range signaturePlaces {
		t.Run(place, func(t *testing.T) {
			for _, c := range []signatureCase{
				{"the first key's", a, true},
				{"the second key's", b, true},
				{"the first key's ML-DSA half, the second's Ed25519 half", mixed(a, b), false},
				{"the second key's ML-DSA half, the first's Ed25519 half", mixed(b, a), false},
				{"both ways round, in two signatures", severalSigners{mixed(a, b), mixed(b, a)}, false},
			} {
				r := newEntryRig(t)
				r.alsoTrusted = []string{r.strangerHex}
				if got, err := counted(r, c.signer); got != c.counts || err != nil {
					t.Errorf("%s: counts %v, %v; want %v", c.name, got, err, c.counts)
				}
			}
		})
	}
}

// unavailable makes every composite check after the known answer fail the way a
// build without ML-DSA does, or, with first true, the known answer as well.
func unavailable(t *testing.T, first bool) {
	t.Helper()
	prev := composite
	t.Cleanup(func() { composite = prev })
	composite = &compositeVerifier{passed: !first, verify: func([]byte, []byte, []byte) (bool, error) {
		return false, &compositeUnavailableError{missing: "a test's reason"}
	}}
}

// A signature check that cannot be made is a configuration error in every place a
// signature is read. It is never "does not verify", so it is no untrusted build,
// no miss, no revocation left out, and no unsigned use where that is allowed.
func TestACheckThatCannotBeMadeIsNoVerdict(t *testing.T) {
	prev := prodV2Channel
	prodV2Channel.algorithm = SignatureAlgorithmMLDSA65Ed25519SHA512
	t.Cleanup(func() { prodV2Channel = prev })
	want := (&compositeUnavailableError{missing: "a test's reason"}).Error()
	for place, counted := range signaturePlaces {
		t.Run(place, func(t *testing.T) {
			r := newEntryRig(t)
			signer := r.trusted
			failed := false
			// The place's own set-up and its earlier calls may need the check, so it
			// fails from the first signature that is not the trusted build's own.
			verify := composite.verify
			prev := composite
			t.Cleanup(func() { composite = prev })
			last := signWithMark(signer)
			composite = &compositeVerifier{passed: true, verify: func(k, m, s []byte) (bool, error) {
				if last.made(s) {
					failed = true
					return false, &compositeUnavailableError{missing: "a test's reason"}
				}
				return verify(k, m, s)
			}}
			_, err := counted(r, last)
			var is *compositeUnavailableError
			if !failed || !errors.As(err, &is) || err.Error() != want || fetchErrorOf(err) != "" {
				t.Errorf("asked %v: %v; want %s", failed, err, want)
			}
		})
	}
}

// markedSigner remembers the signatures it made.
type markedSigner struct {
	testSigner
	sigs map[string]bool
}

func signWithMark(s testSigner) *markedSigner { return &markedSigner{s, map[string]bool{}} }

func (m *markedSigner) SignMessage(message []byte) []byte {
	sig := signWith(m.testSigner, message)
	m.sigs[string(sig)] = true
	return sig
}

func (m *markedSigner) made(sig []byte) bool { return m.sigs[string(sig)] }

// judgingCalls are the calls that judge a signature or a stored record, each over
// an installed build.
var judgingCalls = map[string]func(r *entryRig, p published, o *Options) error{
	"Ensure": func(r *entryRig, _ published, o *Options) error {
		_, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: rigPlatform}, o)
		return err
	},
	"Ensure, frozen": func(r *entryRig, p published, o *Options) error {
		frozen(r.lock("26.8", p))(o)
		_, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: rigPlatform}, o)
		return err
	},
	"Ensure, a lock": func(r *entryRig, p published, o *Options) error {
		o.LockWrite, o.LockPath = true, filepath.Join(r.t.TempDir(), "l")
		_, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: rigPlatform}, o)
		return err
	},
	"Ensure, an update": func(r *entryRig, p published, o *Options) error {
		o.Update, o.LockPath = true, r.lock("26.8", p)
		_, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: rigPlatform}, o)
		return err
	},
	"Resolve": func(_ *entryRig, _ published, o *Options) error {
		_, _, err := Resolve(context.Background(), "26.8", o)
		return err
	},
	"FetchSigned": func(r *entryRig, _ published, o *Options) error {
		_, err := FetchSigned(context.Background(), "", string(r.document(r.trusted).Digest), PredicateTypeFixtures, o)
		return err
	},
	"FetchSigned, goldens": func(_ *entryRig, p published, o *Options) error {
		_, err := FetchSigned(context.Background(), "", string(p.manifest), PredicateTypeGoldens, o)
		return err
	},
	"ResolveInstalled": func(_ *entryRig, _ published, o *Options) error {
		_, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, o)
		return err
	},
	"CheckInstalled": func(_ *entryRig, p published, o *Options) error {
		_, err := CheckInstalled(context.Background(), &Resolved{Platform: rigPlatform, Version: p.version, Digests: Digests{Manifest: p.manifest, Layer: p.layer}}, o)
		return err
	},
	"VerifyInstalled": func(_ *entryRig, _ published, o *Options) error { _, err := VerifyInstalled(o); return err },
	"Prune": func(_ *entryRig, _ published, o *Options) error {
		_, err := Prune(o, PruneOptions{Keep: 1})
		return err
	},
	"CheckTrust": func(_ *entryRig, _ published, o *Options) error { return CheckTrust(o) },
}

// otherCalls judge nothing: they work with no trust list and no ML-DSA.
var otherCalls = map[string]func(o *Options) error{
	"ListInstalled": func(o *Options) error { _, err := ListInstalled(o); return err },
	"ProbeCache":    func(o *Options) error { _, err := ProbeCache(o); return err },
	"CacheRoot":     func(o *Options) error { _, err := CacheRoot(o); return err },
	"SearchDirs":    func(o *Options) error { _, err := SearchDirs(o); return err },
	"ListTags": func(o *Options) error {
		_, err := ListTags(context.Background(), o)
		return ignoring(err, CodeSourceUnreachable, CodeArtifactUnpublished)
	},
}

// judgedRig is a registry with one build, installed too, with a stored
// revocation, an older build beside it and a clean log.
func judgedRig(t *testing.T) (*entryRig, published) {
	t.Helper()
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	r.write(filepath.Join(r.plant(r.cache, p, r.trustedID), CacheRevocationRecord), p.revocation)
	r.plant(r.cache, r.publish("26.8.2", newerBuild.signedBy(r)), r.trustedID)
	return r, p
}

// wantRefusedFirst runs every judging call online and offline, and wants want,
// no request and no change to the cache; then the others, which know nothing of it.
func wantRefusedFirst(t *testing.T, r *entryRig, p published, want string, edit func(o *Options)) {
	t.Helper()
	before := r.files(r.cache)
	for _, off := range []bool{false, true} {
		for name, call := range judgingCalls {
			r.log = nil
			o := r.opts(edit, func(o *Options) { o.Offline = off })
			if err := call(r, p, o); err == nil || err.Error() != want || fetchErrorOf(err) != "" {
				t.Errorf("%s, offline %v: %v; want %s", name, off, err, want)
			}
			if len(r.log) != 0 {
				t.Errorf("%s, offline %v: asked for %q", name, off, r.log)
			}
		}
		for name, call := range otherCalls {
			if err := call(r.opts(edit, func(o *Options) { o.Offline = off })); err != nil {
				t.Errorf("%s, offline %v: %v; it judges no signature", name, off, err)
			}
		}
	}
	if after := r.files(r.cache); len(after) != len(before) {
		t.Errorf("the cache held %d files and holds %d", len(before), len(after))
	}
}

// The known answer comes before the first request, and before an answer from the
// cache. The control is the same calls with the verifier as it is.
func TestTheKnownAnswerComesBeforeAnythingElse(t *testing.T) {
	prev := prodV2Channel
	prodV2Channel.algorithm = SignatureAlgorithmMLDSA65Ed25519SHA512
	t.Cleanup(func() { prodV2Channel = prev })
	r, p := judgedRig(t)
	for name, call := range judgingCalls {
		if err := call(r, p, r.opts()); err != nil && fetchErrorOf(err) == "" {
			t.Errorf("the control: %s: %v", name, err)
		}
	}
	r, p = judgedRig(t)
	unavailable(t, true)
	want := (&compositeUnavailableError{missing: "a test's reason"}).Error()
	wantRefusedFirst(t, r, p, want, func(*Options) {})
	// Unsigned artifacts allowed, and keys given: the keys still have to be usable.
	wantRefusedFirst(t, r, p, want, allowUnsigned)
	// A verifier that says yes to everything is no verifier either.
	composite = &compositeVerifier{verify: func([]byte, []byte, []byte) (bool, error) { return true, nil }}
	wantRefusedFirst(t, r, p, (&compositeUnavailableError{missing: "a changed copy of its known answer verifies"}).Error(), func(*Options) {})
}

// An Ed25519 channel needs no ML-DSA.
func TestAnEd25519ChannelNeedsNoCompositeCheck(t *testing.T) {
	prev := prodV2Channel
	prodV2Channel.algorithm = SignatureAlgorithmEd25519
	t.Cleanup(func() { prodV2Channel = prev })
	r := newEntryRig(t)
	unavailable(t, true)
	r.publish("26.8", olderBuild.signedBy(r))
	if _, err := r.ensure("26.8"); err != nil {
		t.Error(err)
	}
}

// With no trust list there is nothing to judge by: every call that would judge
// something ends first. The list is the channel's own, which is empty.
func TestNoTrustListEndsACallFirst(t *testing.T) {
	overBothAlgorithms(t, func(t *testing.T, _ string) {
		r, p := judgedRig(t)
		c := *active()
		c.keys = nil
		t.Cleanup(use(&c))
		none := func(o *Options) { o.TrustedKeys = nil }
		wantRefusedFirst(t, r, p, TextTrustNoDefault, none)

		// A call that allows unsigned artifacts itself needs none, nor ML-DSA.
		unavailable(t, true)
		q := r.publish("26.9", rigBuild{version: "26.9.1.1", build: "20260901.000001", signer: r.trusted})
		res, err := Ensure(context.Background(), Request{Spelling: "26.9", Platform: rigPlatform}, r.opts(none, allowUnsigned))
		if err != nil || res.SignedBy != "" || !slices.Equal(res.Warnings, []string{TextWarningUnsigned}) {
			t.Fatalf("with unsigned artifacts allowed: %+v, %v", res, err)
		}
		r.wantLibrary(res, q.lib)
	})
}

// Prune with no trust list removes nothing, though builds are superseded.
func TestPruneWithNoTrustListRemovesNothing(t *testing.T) {
	r, _ := judgedRig(t)
	before := r.files(r.cache)
	c := *active()
	c.keys = nil
	restore := use(&c)
	if got, err := Prune(r.opts(func(o *Options) { o.TrustedKeys = nil }), PruneOptions{Keep: 1}); err == nil || err.Error() != TextTrustNoDefault || got != nil {
		t.Errorf("Prune = %+v, %v; want %s", got, err, TextTrustNoDefault)
	}
	if after := r.files(r.cache); len(after) != len(before) {
		t.Errorf("%d files of %d are left", len(after), len(before))
	}
	restore()
	if got, err := Prune(r.opts(), PruneOptions{Keep: 1}); err != nil || len(got) != 1 {
		t.Errorf("the control: Prune = %+v, %v; want one build removed", got, err)
	}
}

// An installed record counts by the id of a key in the call's list, so one that a
// key of the other algorithm signed is untrusted, the same Ed25519 key included.
func TestARecordOfAnotherAlgorithmsKeyIsUntrusted(t *testing.T) {
	overBothAlgorithms(t, func(t *testing.T, algorithm string) {
		other := SignatureAlgorithmEd25519
		if algorithm == other {
			other = SignatureAlgorithmMLDSA65Ed25519SHA512
		}
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		r.plant(r.cache, p, testSignerOf(t, other, "test key").KeyID())
		if res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts()); fetchErrorOf(err) != CodeArtifactUntrusted || res != nil {
			t.Errorf("another algorithm's: %+v, %v; want CHTYPES_ARTIFACT_UNTRUSTED", res, err)
		}
		r.plant(r.cache, p, r.trustedID)
		if res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts()); err != nil || res == nil {
			t.Errorf("the control: %+v, %v", res, err)
		}
	})
}

// The signer this package's tests use is in no default list, and it is compiled
// only with the tests' tag.
func TestNoDefaultListHoldsATestSigner(t *testing.T) {
	for _, algorithm := range []string{SignatureAlgorithmEd25519, SignatureAlgorithmMLDSA65Ed25519SHA512} {
		for _, name := range []string{"test key", "other key"} {
			id := testSignerOf(t, algorithm, name).KeyID()
			for _, k := range slices.Concat(DevV2Keys, ProdV2Keys, releaseEntries()) {
				if k.KeyID == id {
					t.Errorf("%s %s is trusted by default", algorithm, name)
				}
			}
		}
	}
	src, err := os.ReadFile("testsigner.go")
	if err != nil || !strings.HasPrefix(string(src), "//go:build chtypes_testseams\n") {
		t.Errorf("testsigner.go has no build tag (%v)", err)
	}
}
