//go:build chtypes_testseams

package ocifetch

// seams.go — test-only channel selectors. This file is compiled only with
// `-tags chtypes_testseams`, which this module's own tests pass. A build
// without the tag has no selector and speaks the dev channel
// (active_default.go). Even with the tag, every selector panics outside a test
// binary (testing.Testing).
//
// The fetch-v1 conformance cases (tests/fixtures/fetch-v1) specify the v1
// contract the dev channel narrows, and each one names its own fixture
// registry and the test key; the selectors below let this module's tests speak
// that contract, the production generation-2 channel, or the dev channel with
// its overrides honored. None of them is an override a user can reach.

import (
	"io"
	"regexp"
	"strconv"
	"sync/atomic"
	"testing"
)

// fetchV1Channel is the v1 contract the conformance cases specify, from the
// generated constants. Only UseFetchV1ForTests selects it.
var fetchV1Channel = channel{
	name:         "v1",
	abi:          ABIGeneration,
	recordSchema: SchemaVersion,
	rootLeaf:     "v1",
	subroot:      "",
	systemDirs:   SystemCacheDirs,
	bases:        DefaultBases,
	algorithm:    TrustSignatureAlgorithm,
	keys:         releaseEntries(),
	overridable:  true,
	pinnable:     true,

	readsTrustVariable: true,
}

// releaseEntries is the v1 contract's default trust list as entries.
func releaseEntries() []TrustEntry {
	var out []TrustEntry
	for _, k := range ReleaseKeys {
		out = append(out, TrustEntry{KeyID: k.KeyID, Algorithm: TrustSignatureAlgorithm, PublicKeyHex: k.Ed25519Hex})
	}
	return out
}

var current atomic.Pointer[channel]

// active is the contract this process fetches under: the dev channel, unless
// a test binary selected another.
func active() *channel {
	if c := current.Load(); c != nil {
		return c
	}
	return &devChannel
}

func testOnly(what string) {
	if !testing.Testing() {
		panic("ocifetch: " + what + " is test-only; a 2.0.0-dev SDK has no override (spec/abi-v2/docs.md, rule r6)")
	}
}

func use(c *channel) func() {
	prev := current.Swap(c)
	return func() { current.Store(prev) }
}

// UseFetchV1ForTests makes this TEST binary speak the v1 fetch contract
// (docs/guides/fetch-v1.md): overrides, locks, schema-1 records and abi-1
// predicates. The fetch-v1 conformance cases and the v1-protocol tests run
// under it; every case names its own fixture registry and the test key. It
// returns the function that restores the previous contract, and panics outside
// a test binary.
func UseFetchV1ForTests() (restore func()) {
	testOnly("UseFetchV1ForTests")
	c := fetchV1Channel
	return use(&c)
}

// UseProdV2ForTests makes this TEST binary speak the production generation-2
// channel (prodV2Channel): the v1 contract with abi 2, schema-2 records and
// the v2 subroot. It returns the restore function, and panics outside a test
// binary.
func UseProdV2ForTests() (restore func()) {
	testOnly("UseProdV2ForTests")
	c := prodV2Channel
	return use(&c)
}

// AllowOverridesForTests makes this TEST binary's dev channel honor the base,
// trust and unsigned overrides, so a test can reach a fixture registry signed
// with the test key; everything else stays the dev channel's (abi 2, schema-2
// records, the v2-dev cache, no pinning). It returns the restore function, and
// panics outside a test binary.
func AllowOverridesForTests() (restore func()) {
	testOnly("AllowOverridesForTests")
	c := devChannel
	c.overridable, c.readsTrustVariable = true, true
	return use(&c)
}

// UseOwnFingerprintForTests makes this TEST binary's active contract speak
// fingerprint (64 lowercase hex) as the dev channel speaks its own: a version
// request resolves that fingerprint's alias tag first, and the cache lookups
// see only records signed with it. The fetch-v1 conformance cases that carry
// request.own_fingerprint run under it, against fixtures that name a fixture
// fingerprint. Everything else stays the active contract's. It returns the
// restore function, and panics outside a test binary or on a fingerprint that
// is not 64 lowercase hex.
func UseOwnFingerprintForTests(fingerprint string) (restore func()) {
	testOnly("UseOwnFingerprintForTests")
	if !fingerprintHex.MatchString(fingerprint) {
		panic("ocifetch: UseOwnFingerprintForTests: " + strconv.Quote(fingerprint) + " is not 64 lowercase hex")
	}
	c := *active()
	c.ownFingerprint = fingerprint
	return use(&c)
}

// UseSignatureAlgorithmForTests makes this TEST binary's active contract verify
// signatures of the named algorithm, as a channel of that algorithm does.
// Everything else stays the active contract's. It returns the restore function,
// and panics outside a test binary or on an algorithm no channel can have.
func UseSignatureAlgorithmForTests(algorithm string) (restore func()) {
	testOnly("UseSignatureAlgorithmForTests")
	if publicKeyBytes(algorithm) == 0 {
		panic("ocifetch: UseSignatureAlgorithmForTests: no channel verifies " + strconv.Quote(algorithm))
	}
	c := *active()
	c.algorithm = algorithm
	return use(&c)
}

var fingerprintHex = regexp.MustCompile(`^[0-9a-f]{64}$`)

// UseDevChannelForTests makes this TEST binary speak the dev channel exactly
// as a non-test binary does (undoing any selector above, for a test that
// checks the dev channel itself). It returns the restore function.
func UseDevChannelForTests() (restore func()) {
	testOnly("UseDevChannelForTests")
	c := devChannel
	return use(&c)
}

// CaptureIgnoredForTests sends what this channel prints about settings it
// ignores or does not read to w, as from the start of a process: nothing has
// been printed yet. It returns the function that puts back what was there, and
// panics outside a test binary.
func CaptureIgnoredForTests(w io.Writer) (restore func()) {
	testOnly("CaptureIgnoredForTests")
	swap := func(out io.Writer, warned map[string]bool) (io.Writer, map[string]bool) {
		ignoredMu.Lock()
		defer ignoredMu.Unlock()
		prevOut, prevWarned := ignoredOut, ignoredWarned
		ignoredOut, ignoredWarned = out, warned
		return prevOut, prevWarned
	}
	prevOut, prevWarned := swap(w, map[string]bool{})
	return func() { swap(prevOut, prevWarned) }
}

// ResetRevocationMemoForTests forgets all that the process keeps of a check, as a
// new process would: the answers, and the servers that let one run into its
// deadline. A check that still runs keeps nothing. A conformance runner calls it
// before every case, because the cases reuse manifests across cache directories,
// which one process never sees in use. It panics outside a test binary.
func ResetRevocationMemoForTests() {
	testOnly("ResetRevocationMemoForTests")
	revocationMemo.Lock()
	clear(revocationMemo.answers)
	clear(revocationMemo.running)
	clear(revocationMemo.late)
	revocationMemo.Unlock()
}
