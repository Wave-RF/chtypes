package main

// model.go — the cases.json shape (spec/fetch-v1/schema/cases.schema.json),
// mirrored as Go structs. Field order here is the field order emitted by
// encoding/json for structs, which is what keeps --check's output stable
// across runs: nothing here is produced from map iteration order.

// CasesFile is the top-level tests/fixtures/fetch-v1/cases.json document.
type CasesFile struct {
	Schema int    `json:"schema"`
	Source Source `json:"source"`
	Cases  []Case `json:"cases"`
}

// Source is cases.json's own provenance block: the generator commit this
// file was produced at, and the sha256 of genfixtures' own go.sum, so a
// stale checkout (generator code changed, fixtures not regenerated) is
// detectable without re-running the generator.
type Source struct {
	GeneratorCommit string `json:"generator_commit"`
	GoSumSHA256     string `json:"go_sum_sha256"`
}

// Case is one row of cases.json: spec/fetch-v1/schema/cases.schema.json#/$defs/case.
type Case struct {
	ID         string            `json:"id"`
	Tree       string            `json:"tree"`
	Transports []string          `json:"transports"`
	HTTPScript *string           `json:"http_script"`
	Setup      Setup             `json:"setup"`
	Request    Request           `json:"request"`
	Env        map[string]string `json:"env"`
	Expect     Expect            `json:"expect"`
	// ExpectIn holds the exceptions that were decided, by binding (checks.go,
	// decidedExceptions); absent in every other case.
	ExpectIn map[string]Exception `json:"expect_in,omitempty"`
}

type Setup struct {
	Cache                 string   `json:"cache"`
	SystemDirs            []string `json:"system_dirs"`
	Lock                  *string  `json:"lock"`
	BeforeIndexRenameHook *string  `json:"before_index_rename_hook"`
	// Held names installed manifests the runner holds before the call,
	// through its binding's own hold (the shared lock a registry takes on a
	// build before it loads it): another process using that build
	// (prunecases.go). Empty for every other case.
	Held []string `json:"held"`
}

type Request struct {
	Spelling      string `json:"spelling"`
	Platform      string `json:"platform"`
	Offline       bool   `json:"offline"`
	Frozen        bool   `json:"frozen"`
	LockWrite     bool   `json:"lock_write"`
	Update        bool   `json:"update"`
	AllowUnsigned bool   `json:"allow_unsigned"`
	Trust         string `json:"trust"`
	// TrustedKeys is the trust list the call is handed, entry by entry and word
	// for word, when Trust is "listed" (trustlistcases.go); absent otherwise.
	TrustedKeys []string `json:"trusted_keys,omitempty"`
	// SignatureAlgorithm, when set, is the algorithm the runner has the channel
	// verify for this case, in place of its own.
	SignatureAlgorithm string   `json:"signature_algorithm,omitempty"`
	Bases              []string `json:"bases"`
	// OwnFingerprint, when set, is the 64-hex fingerprint the runner hands
	// its binding's alias seam: the case runs with the dev channel's alias
	// step (docs/guides/fetch-v1.md §3) under a fixture fingerprint. nil runs
	// it with none, as the v1 contract and every production channel do.
	OwnFingerprint *string `json:"own_fingerprint"`
	// Prune is a `prune-` case's prune (prunecases.go); nil for every other
	// case.
	Prune *PruneRequest `json:"prune"`
	// AllowRevoked and RequireRevocationCheck are the revocation check's
	// per-call override and strict mode (revocationcases.go); false in every
	// other case.
	AllowRevoked           bool `json:"allow_revoked"`
	RequireRevocationCheck bool `json:"require_revocation_check"`
	// Opens, when set, drives the registry open path that many times in one
	// process (revocationcases.go, the `open-` cases); nil for every other
	// case.
	Opens *int `json:"opens"`
	// Calls, when set, makes an ensure case's call that many times in one
	// process; nil leaves the member out, and the case makes one call.
	Calls *int `json:"calls,omitempty"`
	// Steps, when set, gives each of the opens its own request and its own
	// expected outcome (keptcases.go); absent, every open makes the case's
	// request and the last one alone is judged.
	Steps []OpenStep `json:"steps,omitempty"`
	// RevocationCheckS, when set, is the deadline the runner gives the
	// installed-build revocation check for this case, in seconds, in place of
	// timeouts.revocation_check_s.
	RevocationCheckS *float64 `json:"revocation_check_s,omitempty"`
	// RevocationRetryS, when set, is how long the runner has a check that ran into
	// its deadline remembered for this case, in seconds, in place of
	// timeouts.revocation_retry_s.
	RevocationRetryS *float64 `json:"revocation_retry_s,omitempty"`
}

// OpenStep is one open of a case that opens several times in one process: its
// request, in the case's own terms, and what it must do. Every member is always
// written, so that a runner has no default to choose.
type OpenStep struct {
	Spelling               string     `json:"spelling"`
	Cache                  string     `json:"cache"`
	Bases                  []string   `json:"bases"`
	Trust                  string     `json:"trust"`
	AllowUnsigned          bool       `json:"allow_unsigned"`
	AllowRevoked           bool       `json:"allow_revoked"`
	RequireRevocationCheck bool       `json:"require_revocation_check"`
	Token                  string     `json:"token,omitempty"`
	WaitS                  float64    `json:"wait_s,omitempty"`
	CacheAtCheck           *string    `json:"cache_at_check,omitempty"`
	Expect                 StepExpect `json:"expect"`
}

// StepExpect is one open's outcome. Warnings and Requests are exact: as many
// as are listed, in that order, and that number of requests.
type StepExpect struct {
	OK              bool     `json:"ok"`
	Manifest        *string  `json:"manifest"`
	Code            *string  `json:"code"`
	MessageContains *string  `json:"message_contains"`
	Warnings        []string `json:"warnings"`
	Requests        int      `json:"requests"`
	SecondsMax      *float64 `json:"seconds_max"`
}

// PruneRequest is what a `prune-` case prunes: one line or every line (nil),
// how many of each line's newest builds stay, and whether it is a dry run.
type PruneRequest struct {
	Line   *string `json:"line"`
	Keep   int     `json:"keep"`
	DryRun bool    `json:"dry_run"`
}

// RedirectTarget is one place a redirect must lead: the origin that serves
// the next hop ("primary", "second" or "secure") and the path as that server logs it,
// including its "/v2/s-<case id>/" prefix.
type RedirectTarget struct {
	Origin string `json:"origin"`
	Path   string `json:"path"`
}

type ExpectRequests struct {
	Max                *int     `json:"max"`
	NoneMatching       []string `json:"none_matching"`
	AuthOnSecondOrigin bool     `json:"auth_on_second_origin"`
	// RedirectsFollowed lists at least one place the case's scripted redirects
	// lead; a runner fails the case when its server log shows no request for
	// an entry. Empty for every case whose script answers no 3xx.
	RedirectsFollowed []RedirectTarget `json:"redirects_followed"`
	// Authorization names requests the case must make and the Authorization
	// header each must carry (redirectcases.go). Absent in every case that
	// does not say.
	Authorization []AuthorizationExpect `json:"authorization,omitempty"`
}

// AuthorizationExpect is one place a case's requests go, as the fixture server
// logs it, and the whole Authorization header every request there must carry:
// nil is a request with no such header. At least one request must be there.
type AuthorizationExpect struct {
	Origin string  `json:"origin"`
	Path   string  `json:"path"`
	Value  *string `json:"value"`
}

type Expect struct {
	OK            bool    `json:"ok"`
	Version       *string `json:"version"`
	Build         *string `json:"build"`
	Manifest      *string `json:"manifest"`
	LibrarySHA256 *string `json:"library_sha256"`
	// SignedBy is the signer the build a call returns must report: a key id, or
	// null (noSigner) for a build no trusted signature covers. Every case whose
	// call returns a build has it, and no other case does (checks.go,
	// signerProblem): an outer nil leaves the member out, and no runner takes a
	// missing member for null.
	SignedBy **string `json:"signed_by,omitempty"`
	// RecordSignedBy is the signer the build's record on disk must name where
	// that is not SignedBy. An outer nil leaves the member out: the two agree.
	RecordSignedBy **string       `json:"record_signed_by,omitempty"`
	Code           *string        `json:"code"`
	Sleeps         []float64      `json:"sleeps"`
	Warnings       []string       `json:"warnings"`
	Requests       ExpectRequests `json:"requests"`
	LockAfter      *string        `json:"lock_after"`
	// Tags is what a `list-tags-` case's listing must return, in order: the
	// tree's own tags/list kept to the two-part lines, in numeric order
	// (aliascases.go). nil for every other case.
	Tags []string `json:"tags"`
	// RecordsIntact names installed manifests whose unpacked/sha256/<hex>/
	// directory must be byte for byte the same after the call as before it
	// (aliascases.go: another fingerprint's build in a shared cache).
	RecordsIntact []string `json:"records_intact"`
	// MessageContains is text the failed call's error message must contain
	// exactly: a retired repository's sanitized message (retiredcases.go).
	// nil for every other case.
	MessageContains *string `json:"message_contains"`
	// MessageExcludes is text the failed call's error message must not
	// contain anywhere (retiredcases.go: no `null` or `undefined` where a
	// registry sent no message). Empty for every other case.
	MessageExcludes []string `json:"message_excludes"`
	// Resolutions is what a `resolve-build-` case's resolve must return, in
	// platform order (resolvebuildcases.go). nil for every other case.
	Resolutions []Resolution `json:"resolutions"`
	// Prune is what a `prune-` case's prune must report and leave behind
	// (prunecases.go). nil for every other case.
	Prune *PruneExpect `json:"prune"`
	// WarningsMax is the most warnings the case may produce in all; with
	// Warnings, an exact count (revocationcases.go). nil for every other case.
	WarningsMax *int `json:"warnings_max"`
	// Notices is every line written to standard error during the case's calls,
	// whole and in order (a setting the channel does not read). Empty leaves the
	// member out: nothing is written.
	Notices []string `json:"notices,omitempty"`
	// Untouched asks that the cache, the system directories and the lock file
	// be the same after the call as before it: names, contents and modes
	// (checkednamescases.go). False leaves the member out.
	Untouched bool `json:"untouched,omitempty"`
	// StoredRevocations names installed builds whose cache entry must hold a
	// stored revocation after the call, by the bundle's digest
	// (revocationcases.go). Empty for every other case.
	StoredRevocations []StoredRevocation `json:"stored_revocations"`
	// ContentExcludes is text a server sent that must not come back: not in the
	// failed call's message, not in any warning, and not in a dump of the error
	// object (errortextcases.go). Absent in every case that plants none.
	ContentExcludes []string `json:"content_excludes,omitempty"`
	// Proxy is what came to the case's stand-in proxy: "unasked", "tls", "plain" or
	// "untrusted" (checks.go, proxyProblem). Empty leaves the member out.
	Proxy string `json:"proxy,omitempty"`
}

// Exception is what a case expects in one binding, in place of its Expect, and
// why (checks.go, exceptionProblem).
type Exception struct {
	Reason string `json:"reason"`
	Expect Expect `json:"expect"`
}

// StoredRevocation is one installed build's stored revocation record: the
// build's platform manifest, and the digest of the bundle the record holds
// byte for byte.
type StoredRevocation struct {
	Manifest string `json:"manifest"`
	Bundle   string `json:"bundle"`
}

// Resolution is one platform's answer to a resolve: the signed version and
// build, and the platform manifest's digest.
type Resolution struct {
	Platform string `json:"platform"`
	Version  string `json:"version"`
	Build    string `json:"build"`
	Manifest string `json:"manifest"`
}

// PruneExpect is a prune's outcome. Removed and InUse are the manifests the
// prune reports, each in report order: removed (or, in a dry run, to be
// removed), and superseded but kept because a process holds them. Gone are
// the paths under the cache's layout that must not exist after the call;
// every other file the layout held before it must. IndexAfter is what
// index.json lists after the call, in order.
type PruneExpect struct {
	Removed    []string `json:"removed"`
	InUse      []string `json:"in_use"`
	Gone       []string `json:"gone"`
	IndexAfter []string `json:"index_after"`
}

// newCase returns a Case with every schema-required array/object field
// non-nil (encoding/json renders a nil slice as `null`, which
// additionalProperties:false-but-type:array schema fields never allow as a
// value — cases.schema.json types every one of these as a bare array, never
// nullable).
func newCase(id, tree string, transports ...string) Case {
	return Case{
		ID:         id,
		Tree:       tree,
		Transports: transports,
		HTTPScript: nil,
		Setup: Setup{
			Cache:                 "empty",
			SystemDirs:            []string{},
			Lock:                  nil,
			BeforeIndexRenameHook: nil,
			Held:                  []string{},
		},
		Request: Request{
			Platform: "linux-arm64",
			Trust:    "test",
			Bases:    []string{"{base}"},
		},
		Env: map[string]string{},
		Expect: Expect{
			OK:                true,
			Sleeps:            []float64{},
			Warnings:          []string{},
			RecordsIntact:     []string{},
			MessageExcludes:   []string{},
			StoredRevocations: []StoredRevocation{},
			Requests: ExpectRequests{
				NoneMatching:      []string{},
				RedirectsFollowed: []RedirectTarget{},
			},
		},
	}
}

// signedBy and noSigner are the two values of expect.signed_by and
// expect.record_signed_by: a key's id, and null.
func signedBy(k SigningKey) **string {
	id := strp(k.KeyID)
	return &id
}

func noSigner() **string {
	var none *string
	return &none
}

func strp(s string) *string { return &s }
func intp(i int) *int       { return &i }
