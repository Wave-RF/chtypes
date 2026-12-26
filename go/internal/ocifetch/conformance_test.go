package ocifetch

// conformance_test.go — TestConformanceV1, the runner v1.yml's
// v1-conformance job invokes (`go test -count=1 -run '^TestConformanceV1$'
// ./internal/ocifetch/`; docs/guides/fetch-v1.md §10). It reads
// CHTYPES_V1_CONFORMANCE and skips loudly when unset, so a bare-copy
// `go test ./...` (scripts/check-standalone.sh) still passes with nothing to
// fetch.
//
// A run produces one row for every (case, transport) pair it has to execute:
// file and http always, registry only where CHTYPES_V1_REGISTRY_BASE names a
// registry. A pair that panics is that pair's FAIL row and the run goes on;
// rows that are not exactly the expected pairs, each once, fail the run. The
// plant subtests at the end of this file plant each of those and require the
// run's own named failure.

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"runtime"
	"runtime/debug"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

type confCase struct {
	ID         string            `json:"id"`
	Tree       string            `json:"tree"`
	Transports []string          `json:"transports"`
	HTTPScript *string           `json:"http_script"`
	Setup      confSetup         `json:"setup"`
	Request    confRequest       `json:"request"`
	Env        map[string]string `json:"env"`
	Expect     confExpect        `json:"expect"` // once decoded, what is expected in Go
	// ExpectIn holds the exceptions that were decided (conformance_proxy_test.go).
	ExpectIn map[string]confException `json:"expect_in"`
}

type confSetup struct {
	Cache                 string   `json:"cache"`
	SystemDirs            []string `json:"system_dirs"`
	Lock                  *string  `json:"lock"`
	BeforeIndexRenameHook *string  `json:"before_index_rename_hook"`
	// Held names installed builds this runner holds (Hold, the call the
	// registry makes before a load) before the call: another process using
	// them.
	Held []string `json:"held"`
}

type confRequest struct {
	Spelling      string `json:"spelling"`
	Platform      string `json:"platform"`
	Offline       bool   `json:"offline"`
	Frozen        bool   `json:"frozen"`
	LockWrite     bool   `json:"lock_write"`
	Update        bool   `json:"update"`
	AllowUnsigned bool   `json:"allow_unsigned"`
	Trust         string `json:"trust"`
	// TrustedKeys is the trust list of trust "listed", for the option word for word.
	TrustedKeys []string `json:"trusted_keys"`
	// SignatureAlgorithm, when set, is what the channel verifies for this case.
	SignatureAlgorithm string   `json:"signature_algorithm"`
	Bases              []string `json:"bases"`
	// OwnFingerprint, when set, runs the case with the dev channel's
	// alias step under that fixture fingerprint (UseOwnFingerprintForTests);
	// null runs it under the v1 contract exactly, which never tries an alias.
	OwnFingerprint *string `json:"own_fingerprint"`
	// Prune is a prune- case's prune.
	Prune *confPrune `json:"prune"`
	// AllowRevoked and RequireRevocationCheck are the revocation check's
	// per-call override and strict mode; Opens, when set, drives the registry
	// open path that many times in one process (docs/guides/fetch-v1.md §10,
	// "The registry-open driver").
	AllowRevoked           bool `json:"allow_revoked"`
	RequireRevocationCheck bool `json:"require_revocation_check"`
	Opens                  *int `json:"opens"`
	// Calls, when set, makes an ensure case's call that many times in one
	// process: the last is judged, and every call's warnings are counted.
	Calls *int `json:"calls"`
	// Steps, when set, gives each open its own request and expected outcome, and
	// RevocationCheckS the revocation check's deadline (conformance_steps_test.go).
	Steps            []confStep `json:"steps"`
	RevocationCheckS *float64   `json:"revocation_check_s"`
	// RevocationRetryS how long a check that ran into its deadline is remembered.
	RevocationRetryS *float64 `json:"revocation_retry_s"`
}

type confStored struct {
	Manifest string `json:"manifest"`
	Bundle   string `json:"bundle"`
}

type confPrune struct {
	Line   *string `json:"line"`
	Keep   int     `json:"keep"`
	DryRun bool    `json:"dry_run"`
}

type confResolution struct {
	Platform string `json:"platform"`
	Version  string `json:"version"`
	Build    string `json:"build"`
	Manifest string `json:"manifest"`
}

type confPruneExpect struct {
	Removed    []string `json:"removed"`
	InUse      []string `json:"in_use"`
	Gone       []string `json:"gone"`
	IndexAfter []string `json:"index_after"`
}

type confExpect struct {
	OK            bool    `json:"ok"`
	Version       *string `json:"version"`
	Build         *string `json:"build"`
	Manifest      *string `json:"manifest"`
	LibrarySHA256 *string `json:"library_sha256"`
	// SignedBy is the signer the build a call returned must report, and
	// RecordSignedBy the one its record on disk must name where that differs.
	SignedBy       confSigner         `json:"signed_by"`
	RecordSignedBy confSigner         `json:"record_signed_by"`
	Code           *string            `json:"code"`
	Sleeps         []float64          `json:"sleeps"`
	Warnings       []string           `json:"warnings"`
	Requests       confRequestsExpect `json:"requests"`
	LockAfter      *string            `json:"lock_after"`
	Tags           *[]string          `json:"tags"` // a list-tags- case's listing
	RecordsIntact  []string           `json:"records_intact"`
	// MessageContains and MessageExcludes are checked against a failed call's
	// error text: what it must contain exactly (a retired repository's
	// sanitized message), and what it must not contain anywhere.
	MessageContains *string  `json:"message_contains"`
	MessageExcludes []string `json:"message_excludes"`
	// Resolutions is a resolve-build- case's answer, in platform order.
	Resolutions *[]confResolution `json:"resolutions"`
	// Prune is a prune- case's report and what it leaves behind.
	Prune *confPruneExpect `json:"prune"`
	// WarningsMax caps the case's warnings in all; StoredRevocations names the
	// entries that must hold a stored revocation afterwards.
	WarningsMax       *int         `json:"warnings_max"`
	StoredRevocations []confStored `json:"stored_revocations"`
	// ContentExcludes is what a server sent and nothing may repeat: not the
	// error's text, not a warning, not a dump of the error object.
	ContentExcludes []string `json:"content_excludes"`
	// Notices is every line written to standard error during the case's calls,
	// whole and in order; absent, they write nothing.
	Notices []string `json:"notices"`
	// Untouched asks that the call leave every directory it was given as it
	// found it: the same names, contents and modes, the lock file's included.
	Untouched bool `json:"untouched"`
	// Proxy is what came to the case's stand-in proxy (checkProxy).
	Proxy string `json:"proxy"`
}

// confSigner is a member that names a signer: a key id, or null for none. It
// keeps a member that is absent (set is false) apart from null, which is a
// value: a case that does not say who signed a build must not read as one that
// says nobody did.
type confSigner struct {
	set   bool
	keyID string // "" for null
}

func (s *confSigner) UnmarshalJSON(raw []byte) error {
	var id *string
	if err := json.Unmarshal(raw, &id); err != nil {
		return err
	}
	if id != nil && *id == "" {
		return fmt.Errorf("a signer is a key id or null, not an empty string")
	}
	*s = confSigner{set: true}
	if id != nil {
		s.keyID = *id
	}
	return nil
}

type confRequestsExpect struct {
	Max                *int     `json:"max"`
	NoneMatching       []string `json:"none_matching"`
	AuthOnSecondOrigin bool     `json:"auth_on_second_origin"`
	// RedirectsFollowed names places the case's redirects lead; each must show
	// in the registry's own request log. A nil list is a corpus that does not
	// say, and is refused (an empty list says there is none).
	RedirectsFollowed []confRedirect `json:"redirects_followed"`
	// Authorization names requests the case must make and the header each must
	// carry, in the server's log.
	Authorization []confAuthorization `json:"authorization"`
}

// confAuthorization is one place a case's requests go and the whole
// Authorization header every one of them carries: null is none.
type confAuthorization struct {
	Origin string  `json:"origin"`
	Path   string  `json:"path"`
	Value  *string `json:"value"`
}

// confRedirect is one place a redirect leads: the origin ("primary", "second"
// or "secure") and the path as the registry logs it.
type confRedirect struct {
	Origin string `json:"origin"`
	Path   string `json:"path"`
}

// confSource is the corpus's own provenance record; the runner reads none of it.
type confSource struct {
	GeneratorCommit string `json:"generator_commit"`
	GoSumSHA256     string `json:"go_sum_sha256"`
}

type casesFile struct {
	Schema int        `json:"schema"`
	Source confSource `json:"source"`
	Cases  []confCase `json:"cases"`
}

// decodeCorpus decodes cases.json into v with this runner's own decoder: a
// repeated key is refused (as everywhere in this package), and so is a key the
// structs above do not declare, at any depth. Only each case's env is a free
// map. An expect_in that is not one of the decided exceptions is refused too. The runner never takes a key it does not implement on trust.
func decodeCorpus(raw []byte, v any) error {
	if err := checkNoDuplicateKeys(raw); err != nil {
		return err
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		return err
	}
	if _, err := dec.Token(); err != io.EOF {
		return fmt.Errorf("trailing data after the corpus")
	}
	if cf, ok := v.(*casesFile); ok {
		return applyExceptions(cf.Cases, "go")
	}
	return nil
}

type reportResult struct {
	ID        string `json:"id"`
	Transport string `json:"transport"`
	Verdict   string `json:"verdict"`
	Detail    string `json:"detail"`
}

type confReport struct {
	Schema      int            `json:"schema"`
	Binding     string         `json:"binding"`
	Toolchain   string         `json:"toolchain"`
	CasesSHA256 string         `json:"cases_sha256"`
	Results     []reportResult `json:"results"`
}

// TestConformanceV1 is the v1 fetch-layer conformance runner for the Go
// binding (docs/guides/fetch-v1.md §10).
func TestConformanceV1(t *testing.T) {
	// This package's tests run under the v1 fetch contract (main_test.go):
	// the cases are its specification. The ABI v2 dev channel narrows it, and
	// its own rules (r5, r6) are TestDevChannel* in this package.
	runConformance(t, confRun{envFixtures: "CHTYPES_V1_CONFORMANCE", envReport: "CHTYPES_V1_REPORT", envRegistry: envRegistryBaseV1, channel: "v1"})
	// The runner's own guards, planted, as subtests: they run wherever this
	// test runs its corpus, and never where it skipped.
	runConformancePlants(t)
}

// TestConformanceProdV2 runs the same cases, regenerated for generation 2
// (tests/fixtures/fetch-v2: ABI 2 predicates, schema-2 records), under the
// production generation-2 channel: the v1 contract with abi 2, schema-2
// records and the v2 subroot (docs/guides/fetch-v1.md, "Generation 2 after the
// lock"). Gated on CHTYPES_V2_CONFORMANCE, skipping loudly when unset.
func TestConformanceProdV2(t *testing.T) {
	if os.Getenv("CHTYPES_V2_CONFORMANCE") == "" {
		t.Skip("CHTYPES_V2_CONFORMANCE is not set; skipping the production-v2 conformance suite (docs/guides/fetch-v1.md §10)")
	}
	defer UseProdV2ForTests()()
	runConformance(t, confRun{envFixtures: "CHTYPES_V2_CONFORMANCE", envReport: "CHTYPES_V2_REPORT", envRegistry: envRegistryBaseV2, channel: ProdV2Name, subroot: ProdV2CacheDir})
}

// confRun is one conformance run: which corpus, which report, which channel.
type confRun struct {
	envFixtures string
	envReport   string
	envRegistry string // names the registry the registry transport reads
	channel     string // the ChannelName() the run must be under
	subroot     string // where an explicit cache directory's layout lives
}

// confT is the part of *testing.T the runner uses. The plant subtests hand the
// runner a recorder instead, so that a run's own verdict (whether it failed,
// and with which message) is something a test can read.
type confT interface {
	Helper()
	Logf(format string, args ...any)
	Errorf(format string, args ...any)
	Fatalf(format string, args ...any)
	Skipf(format string, args ...any)
	TempDir() string
	Cleanup(func())
}

// Two points a plant subtest replaces, each the real one otherwise.
// confCheckInstalled is the check_installed call the registry-open driver
// makes. confSystemDirProbe, when set, runs after the system directories are
// read-only and before the call, and an error from it is the call's.
var (
	confEnsure         = Ensure
	confCheckInstalled = CheckInstalled
	confSystemDirProbe func(systemDirs []string) error
	confBeforeCall     func()                // when set, runs just before a pair's call
	confInCache        func(cacheDir string) // the same, and is told the call's cache directory
)

// confCaseFunc runs one (case, transport) pair and returns its row.
type confCaseFunc func(t confT, fixturesDir, subroot string, port, port2 int, registryBase string, c confCase, transport string) reportResult

// confInputs is what one run is given, beside which corpus it is (confRun).
type confInputs struct {
	fixturesDir  string // the corpus
	reportPath   string // where the report goes; empty writes none
	registryBase string // what {base} expands to on the registry transport
	// notRun names the transports this run leaves out, each with its reason.
	notRun map[string]string
	// The two points a plant subtest replaces; nil is the runner's own.
	runCase confCaseFunc
	keepRow func(reportResult) bool
}

// The registry transport is opt-in, and runs only where the variable of the
// corpus's generation names a registry: each corpus has its own, since the two
// are published as different repositories.
const (
	envRegistryBaseV1 = "CHTYPES_V1_REGISTRY_BASE"
	envRegistryBaseV2 = "CHTYPES_V2_REGISTRY_BASE"
)

// httpsPairsRun is whether this platform's verifier reads SSL_CERT_FILE.
const httpsPairsRun = runtime.GOOS == "linux"

func runConformance(t confT, run confRun) {
	fixturesDir := os.Getenv(run.envFixtures)
	if fixturesDir == "" {
		t.Skipf("%s is not set; skipping the conformance suite (docs/guides/fetch-v1.md §10)", run.envFixtures)
	}
	in := confInputs{
		fixturesDir:  fixturesDir,
		reportPath:   os.Getenv(run.envReport),
		registryBase: os.Getenv(run.envRegistry),
		notRun:       map[string]string{},
	}
	if in.registryBase == "" {
		// registry-transport results come from a run that names a registry
		in.notRun["registry"] = run.envRegistry + " is not set"
	}
	if !httpsPairsRun {
		// The https origin's CA is trusted through SSL_CERT_FILE, which the
		// system verifier of another platform does not read.
		in.notRun["https"] = "only Linux reads the test CA from SSL_CERT_FILE"
	}
	runCorpus(t, run, in)
}

// runCorpus runs every pair of one corpus that in selects, writes the report
// and gives the run's verdict.
func runCorpus(t confT, run confRun, in confInputs) {
	fixturesDir := in.fixturesDir
	t.Logf("fetch contract: %s (corpus %s)", ChannelName(), fixturesDir)
	if ChannelName() != run.channel {
		t.Fatalf("these conformance cases must run under the %q contract, not %q", run.channel, ChannelName())
	}
	abs, err := filepath.Abs(fixturesDir)
	if err == nil {
		fixturesDir = abs
	}

	raw, err := os.ReadFile(filepath.Join(fixturesDir, "cases.json"))
	if err != nil {
		t.Fatalf("reading cases.json under %s: %v", fixturesDir, err)
	}
	sum := sha256.Sum256(raw)
	casesSHA256 := hex.EncodeToString(sum[:])

	var cf casesFile
	if err := decodeCorpus(raw, &cf); err != nil {
		t.Fatalf("parsing cases.json: %v", err)
	}
	if len(cf.Cases) == 0 {
		t.Fatalf("cases.json names zero cases")
	}
	if err := checkCorpusShape(cf.Cases); err != nil {
		t.Fatalf("%v", err)
	}

	// Which pairs this run must produce a row for is settled before any runs:
	// the corpus, less the transports left out, each named here with its reason.
	expected, err := expectedPairs(cf.Cases, in.notRun)
	if err != nil {
		t.Fatalf("%v", err)
	}
	perTransport := map[string]int{}
	for _, p := range expected {
		perTransport[p.transport]++
	}
	t.Logf("%s conformance selection: %d pair(s) to run (%s)", run.channel, len(expected), countsByName(perTransport))
	for _, transport := range sortedKeys(in.notRun) {
		var leftOut []string
		for _, c := range cf.Cases {
			for _, tr := range c.Transports {
				if tr == transport {
					leftOut = append(leftOut, c.ID)
				}
			}
		}
		t.Logf("%s conformance selection: %s not run (%s): %d pair(s): %s", run.channel, transport, in.notRun[transport], len(leftOut), strings.Join(leftOut, ", "))
	}

	// The fixture server is needed exactly when an http or https pair is expected. One
	// that is not found, or does not start, fails the run there.
	var port, port2 int
	if perTransport["http"]+perTransport["https"] > 0 {
		var stop func()
		port, port2, stop = startFixtureServer(t, fixturesDir)
		defer stop()
	}
	if perTransport["https"] > 0 {
		// The CA is trusted for the whole process and the whole run: the
		// system roots are read once, at the first certificate checked.
		_, ca, err := secureOrigin(port)
		if err != nil {
			t.Fatalf("the https origin: %v", err)
		}
		caFile := filepath.Join(t.TempDir(), "ca.pem")
		if err := os.WriteFile(caFile, []byte(ca), 0o600); err != nil {
			t.Fatalf("the https origin: %v", err)
		}
		if err := os.Setenv("SSL_CERT_FILE", caFile); err != nil {
			t.Fatalf("the https origin: %v", err)
		}
	}

	report := confReport{Schema: 1, Binding: "go", Toolchain: goToolchainID(), CasesSHA256: casesSHA256}

	runCase := in.runCase
	if runCase == nil {
		runCase = runOneCase
	}
	for _, c := range cf.Cases {
		for _, transport := range c.Transports {
			if _, leftOut := in.notRun[transport]; leftOut {
				continue // named in the selection above, and not an expected pair
			}
			var result reportResult
			if in.runCase == nil && port != 0 && (namesProxy(c) || namesNoHost(c)) {
				result = runInOwnProcess(t, fixturesDir, run.subroot, port, port2, c, transport)
			} else {
				result = runCaseRecovered(runCase, t, fixturesDir, run.subroot, port, port2, in.registryBase, c, transport)
			}
			if in.keepRow == nil || in.keepRow(result) {
				report.Results = append(report.Results, result)
			}
		}
	}

	// The rows against the pairs: a run that lost a row, or grew one, fails.
	produced := report.Results
	missing, extra, duplicated := checkRows(expected, produced)
	failed := 0
	for _, r := range produced {
		if r.Verdict != "pass" {
			failed++
		}
	}
	// A census that cannot be empty: a run that executed nothing is a failure.
	t.Logf("%s conformance: %d result(s) over %d case(s)", run.channel, len(produced), len(cf.Cases))
	// The run's verdict, in one line that says what the exit code says.
	counts := fmt.Sprintf("%d expected pair(s), %d row(s)", len(expected), len(produced))
	if failed+len(missing)+len(extra)+len(duplicated) > 0 || len(produced) == 0 {
		t.Logf("%s conformance verdict: FAIL (%s: %d failed, %d missing, %d extra, %d duplicated)", run.channel, counts, failed, len(missing), len(extra), len(duplicated))
	} else {
		t.Logf("%s conformance verdict: pass (%s)", run.channel, counts)
	}
	if len(produced) == 0 {
		t.Fatalf("the %s conformance run executed zero cases", run.channel)
	}

	if path := in.reportPath; path != "" {
		// A pair with no row is written as a FAIL row, so a report can never be
		// shorter than the run it stands for and read as a pass.
		for _, p := range missing {
			report.Results = append(report.Results, reportResult{ID: p.id, Transport: p.transport, Verdict: "fail", Detail: "no result: the run produced no row for this pair"})
		}
		out, err := json.MarshalIndent(&report, "", "  ")
		if err != nil {
			t.Fatalf("marshaling the report: %v", err)
		}
		if err := os.WriteFile(path, out, 0o644); err != nil {
			t.Fatalf("writing the report to %s: %v", path, err)
		}
	}

	for _, r := range produced {
		if r.Verdict != "pass" {
			t.Errorf("%s [%s]: %s", r.ID, r.Transport, r.Detail)
		}
	}
	if len(missing)+len(extra)+len(duplicated) > 0 {
		msg := fmt.Sprintf("the rows are not the %d expected pair(s), each once:", len(expected))
		if len(missing) > 0 {
			msg += "\n  missing: " + namePairs(missing)
		}
		if len(extra) > 0 {
			msg += "\n  extra: " + namePairs(extra)
		}
		if len(duplicated) > 0 {
			msg += "\n  duplicated: " + namePairs(duplicated)
		}
		t.Errorf("%s", msg)
	}
}

// confPair is one (case id, transport) pair.
type confPair struct{ id, transport string }

// expectedPairs is every pair a run must produce one row for, in corpus order:
// each transport each case lists, less the transports left out. A corpus that
// names a pair twice is refused.
func expectedPairs(cases []confCase, notRun map[string]string) ([]confPair, error) {
	var pairs []confPair
	seen := map[confPair]bool{}
	for _, c := range cases {
		for _, transport := range c.Transports {
			p := confPair{c.ID, transport}
			if seen[p] {
				return nil, fmt.Errorf("cases.json names %s [%s] more than once", c.ID, transport)
			}
			seen[p] = true
			if _, leftOut := notRun[transport]; !leftOut {
				pairs = append(pairs, p)
			}
		}
	}
	return pairs, nil
}

// checkRows compares the rows a run produced with the pairs it had to
// produce: the pairs with no row, the rows for no expected pair, and the pairs
// with more than one row. All three are empty when the rows are exactly the
// expected pairs, each once.
func checkRows(expected []confPair, rows []reportResult) (missing, extra, duplicated []confPair) {
	counts := map[confPair]int{}
	var order []confPair
	for _, r := range rows {
		p := confPair{r.ID, r.Transport}
		if counts[p] == 0 {
			order = append(order, p)
		}
		counts[p]++
	}
	wanted := map[confPair]bool{}
	for _, p := range expected {
		wanted[p] = true
		if counts[p] == 0 {
			missing = append(missing, p)
		}
	}
	for _, p := range order {
		if !wanted[p] {
			extra = append(extra, p)
		}
		if counts[p] > 1 {
			duplicated = append(duplicated, p)
		}
	}
	return missing, extra, duplicated
}

func namePairs(pairs []confPair) string {
	names := make([]string, 0, len(pairs))
	for _, p := range pairs {
		names = append(names, p.id+" ["+p.transport+"]")
	}
	return strings.Join(names, ", ")
}

func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func countsByName(counts map[string]int) string {
	if len(counts) == 0 {
		return "none"
	}
	parts := make([]string, 0, len(counts))
	for _, name := range sortedKeys(counts) {
		parts = append(parts, fmt.Sprintf("%s %d", name, counts[name]))
	}
	return strings.Join(parts, ", ")
}

// runCaseRecovered runs one pair in its case's environment and never leaves it
// without a row: a panic from inside the pair is that pair's FAIL, naming what
// was raised and where, and the run goes on to the next pair.
func runCaseRecovered(runCase confCaseFunc, t confT, fixturesDir, subroot string, port, port2 int, registryBase string, c confCase, transport string) (row reportResult) {
	defer func() {
		if r := recover(); r != nil {
			row = reportResult{ID: c.ID, Transport: transport, Verdict: "fail", Detail: fmt.Sprintf("the runner panicked: %v\n%s", r, panicSite(debug.Stack()))}
		}
	}()
	defer applyCaseEnv(expandEnv(c.ID, c.Env, port, port2))()
	return runCase(t, fixturesDir, subroot, port, port2, registryBase, c, transport)
}

// expandEnv is a case's env with "{second-origin}" as in a script: the fixture
// server's second origin, for a case whose proxy is one that logs what it is
// asked. "{proxy}" is the host and port of the case's stand-in proxy, opened here.
func expandEnv(caseID string, env map[string]string, port, port2 int) map[string]string {
	out := make(map[string]string, len(env))
	for name, value := range env {
		if strings.Contains(value, "{proxy}") {
			at, err := openProxy(port, caseID)
			if err != nil {
				panic(fmt.Sprintf("opening the stand-in proxy: %v", err))
			}
			value = strings.ReplaceAll(value, "{proxy}", at)
		}
		out[name] = strings.ReplaceAll(value, "{second-origin}", fmt.Sprintf("http://127.0.0.1:%d", port2))
	}
	return out
}

// caseEnvPrefix is the namespace of every variable the fetch layer and its
// callers read.
const caseEnvPrefix = "CHTYPES_"

// applyCaseEnv gives one pair the environment its case names, and nothing else
// of that namespace: every CHTYPES_ variable the process holds is unset, and
// every one that names a proxy, so a run does not depend on the shell it was
// started from, and then the case's env map is set. The returned function puts the process environment back exactly
// as it was. The runner translates no variable into an option: the fetch layer
// reads them.
//
// The process environment is one per process. A test that has not called
// t.Parallel never runs beside another test of its package, and no test of
// this package calls it, so no other test runs inside a pair.
func applyCaseEnv(env map[string]string) (restore func()) {
	type was struct {
		value string
		set   bool
	}
	before := map[string]was{}
	for _, kv := range os.Environ() {
		if name, value, _ := strings.Cut(kv, "="); strings.HasPrefix(name, caseEnvPrefix) || proxyVariable(name) {
			before[name] = was{value, true}
		}
	}
	for name := range env {
		if _, held := before[name]; !held {
			value, set := os.LookupEnv(name)
			before[name] = was{value, set}
		}
	}
	put := func(name string, to was) error {
		if to.set {
			return os.Setenv(name, to.value)
		}
		return os.Unsetenv(name)
	}
	restore = func() {
		for name, to := range before {
			_ = put(name, to) // a name that held a value takes it back
		}
	}
	for name := range before {
		if err := put(name, was{}); err != nil {
			restore()
			panic(fmt.Sprintf("the case's environment: unsetting %s: %v", name, err))
		}
	}
	for name, value := range env {
		if err := put(name, was{value, true}); err != nil {
			restore()
			panic(fmt.Sprintf("the case's environment: setting %s: %v", name, err))
		}
	}
	return restore
}

// panicSite is the part of a recovered panic's stack that says where it was
// raised: the frames after the runtime's own panic frame, a few of them.
func panicSite(stack []byte) string {
	lines := strings.Split(strings.TrimRight(string(stack), "\n"), "\n")
	for i, line := range lines {
		if strings.HasPrefix(line, "panic(") && i+2 < len(lines) {
			lines = lines[i+2:]
			break
		}
	}
	if len(lines) > 8 {
		lines = lines[:8]
	}
	return strings.Join(lines, "\n")
}

func goToolchainID() string {
	// A short, stable identity for the report's "toolchain" field
	// (report.schema.json); v1.yml's matrix names the exact leg separately.
	// v1.yml's matrix names the Go leg by minor line ("go1.27.x") and
	// parity.py requires that exact string, while runtime.Version() is
	// the patch release ("go1.27.1"); report the matrix's spelling.
	if v := os.Getenv("CHTYPES_V1_TOOLCHAIN"); v != "" {
		return v
	}
	v := runtime.Version()
	if m := goMinorRE.FindStringSubmatch(v); m != nil {
		return m[1] + ".x"
	}
	return v
}

var goMinorRE = regexp.MustCompile(`^(go\d+\.\d+)(?:\.\d+|rc\d+|beta\d+)?`)

// fixtureTLSDir is where the fixture servers keep their https origin's CA
// (server.py --tls-dir); TestMain makes it and removes it.
var fixtureTLSDir string

// startFixtureServer starts the fixtures lane's scripted server (under
// scripts/fetch-v1/) and parses its "LISTENING <port> <port2>" line.
func startFixtureServer(t confT, fixturesDir string) (port, port2 int, stop func()) {
	t.Helper()
	scriptPath := findServerScript(t)
	// One test CA for every server of this process: the system roots are read
	// once, so the second corpus's server must use the first one's.
	cmd := exec.CommandContext(context.Background(), "python3", scriptPath, "--fixtures", fixturesDir, "--port", "0", "--tls-dir", fixtureTLSDir)
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatalf("StdoutPipe: %v", err)
	}
	cmd.Stderr = os.Stderr
	if err := cmd.Start(); err != nil {
		t.Fatalf("starting %s: %v", scriptPath, err)
	}
	scanner := bufio.NewScanner(stdout)
	var line string
	ready := make(chan struct{})
	go func() {
		if scanner.Scan() {
			line = scanner.Text()
		}
		close(ready)
	}()
	select {
	case <-ready:
	case <-time.After(10 * time.Second):
		_ = cmd.Process.Kill()
		t.Fatalf("timed out waiting for %s to print LISTENING", scriptPath)
	}
	fields := strings.Fields(line)
	if len(fields) != 3 || fields[0] != "LISTENING" {
		_ = cmd.Process.Kill()
		t.Fatalf("expected %q to print \"LISTENING <port> <port2>\", got %q", scriptPath, line)
	}
	p1, err1 := strconv.Atoi(fields[1])
	p2, err2 := strconv.Atoi(fields[2])
	if err1 != nil || err2 != nil {
		_ = cmd.Process.Kill()
		t.Fatalf("could not parse ports from %q", line)
	}
	return p1, p2, func() { _ = cmd.Process.Kill() }
}

// secureOrigin asks the fixture server where its https origin is and which CA,
// as PEM, a client must trust to reach it (server.py: GET /_secure).
func secureOrigin(port int) (origin, ca string, err error) {
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/_secure", port), nil)
	if err != nil {
		return "", "", err
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return "", "", err
	}
	defer resp.Body.Close()
	var at struct {
		Origin string `json:"origin"`
		CA     string `json:"ca"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&at); err != nil {
		return "", "", err
	}
	if resp.StatusCode != http.StatusOK || at.Origin == "" || at.CA == "" {
		return "", "", fmt.Errorf("GET /_secure answered %d %+v", resp.StatusCode, at)
	}
	return at.Origin, at.CA, nil
}

func findServerScript(t confT) string {
	t.Helper()
	// go/internal/ocifetch -> repository root -> scripts/fetch-v1/ -> server.py
	candidate := filepath.Join("..", "..", "..", "scripts", "fetch-v1", "server.py")
	if _, err := os.Stat(candidate); err != nil {
		t.Fatalf("the fixtures lane's scripted server was not found at %s: %v", candidate, err)
	}
	return candidate
}

// expandBase turns one of a case's request.bases templates ("{base}", or
// "{base}" embedded in a longer string such as "{base}/does-not-exist") into
// a real base URL for transport (docs/guides/fetch-v1.md §2, §10). "{base2}"
// (http transport only, lane 0B 2026-10-02) is the same "s-<case-id>/chtypes/v1"
// suffix rooted at server.py's SECOND origin (its "LISTENING <port> <port2>"
// line) — a case needing two genuinely independent bases over the same case
// id, such as mirror-failover-5xx/-digest-404, whose base[1] is served from
// the script's own second_origin_routes with its own response-sequence
// cursor.
func expandBase(template, transport, fixturesDir, tree, caseID, registryBase string, port, port2 int) (string, error) {
	if strings.Contains(template, "{http-base}") { // an https pair whose chain starts at the first http origin
		return strings.ReplaceAll(template, "{http-base}", fmt.Sprintf("http://127.0.0.1:%d/s-%s/chtypes/v1", port, caseID)), nil
	}
	if strings.Contains(template, "{wildcard-base}") { // the same, at this machine's address that is not loopback
		return strings.ReplaceAll(template, "{wildcard-base}", fmt.Sprintf("http://0.0.0.0:%d/s-%s/chtypes/v1", port, caseID)), nil
	}
	if strings.Contains(template, "{BASE}") { // "{base}" with its scheme in capitals
		base, err := expandBase("{base}", transport, fixturesDir, tree, caseID, registryBase, port, port2)
		scheme, rest, _ := strings.Cut(base, ":")
		return strings.ReplaceAll(template, "{BASE}", strings.ToUpper(scheme)+":"+rest), err
	}
	switch transport {
	case "file":
		abs, err := filepath.Abs(filepath.Join(fixturesDir, "trees", tree, "v2", "chtypes", "v1"))
		if err != nil {
			return "", err
		}
		return strings.ReplaceAll(template, "{base}", "file://"+abs), nil
	case "http":
		out := strings.ReplaceAll(template, "{base}", fmt.Sprintf("http://127.0.0.1:%d/s-%s/chtypes/v1", port, caseID))
		out = strings.ReplaceAll(out, "{base2}", fmt.Sprintf("http://127.0.0.1:%d/s-%s/chtypes/v1", port2, caseID))
		return out, nil
	case "https":
		origin, _, err := secureOrigin(port)
		if err != nil {
			return "", fmt.Errorf("the https origin: %w", err)
		}
		return strings.ReplaceAll(template, "{base}", origin+"/s-"+caseID+"/chtypes/v1"), nil
	case "registry":
		if registryBase == "" {
			return "", fmt.Errorf("registry transport requested with no registry base set")
		}
		return strings.ReplaceAll(template, "{base}", registryBase), nil
	default:
		return "", fmt.Errorf("unknown transport %q", transport)
	}
}

// expandTexts gives the texts c expects, a message or a warning of the case or of
// one of its steps, the addresses that "{base}" and "{base2}" stand for.
func expandTexts(c *confCase, expand func(string) (string, error)) (err error) {
	one := func(text string) string {
		if err == nil && strings.Contains(text, "{base") {
			text, err = expand(text)
		}
		return text
	}
	message := func(text *string) *string {
		if text == nil {
			return nil
		}
		expanded := one(*text)
		return &expanded
	}
	all := func(texts []string) []string {
		texts = slices.Clone(texts)
		for i := range texts {
			texts[i] = one(texts[i])
		}
		return texts
	}
	c.Expect.MessageContains, c.Expect.Warnings = message(c.Expect.MessageContains), all(c.Expect.Warnings)
	c.Request.Steps = slices.Clone(c.Request.Steps)
	for i := range c.Request.Steps {
		want := &c.Request.Steps[i].Expect
		want.MessageContains, want.Warnings = message(want.MessageContains), all(want.Warnings)
	}
	return err
}

// runOneCase executes c against one transport and returns its report row.
func runOneCase(t confT, fixturesDir, subroot string, port, port2 int, registryBase string, c confCase, transport string) (row reportResult) {
	t.Helper()
	row = reportResult{ID: c.ID, Transport: transport}
	// Every case starts as a new process would: no kept revocation outcome
	// (the cases reuse manifests across cache directories).
	ResetRevocationMemoForTests()

	// What the case asks of the call is read before the call: a request
	// pattern that does not parse, or an expectation the call cannot produce,
	// fails the row whether or not any request is made.
	patterns, perr := parseRequestPatterns(c.Expect.Requests.NoneMatching)
	if perr != nil {
		row.Verdict, row.Detail = "fail", perr.Error()
		return row
	}
	kind := callKind(c)
	if detail := checkExpectFitsKind(c.Expect, kind); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
	}
	calls := 1
	if c.Request.Calls != nil {
		if calls = *c.Request.Calls; kind != kindEnsure || calls < 1 {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("request.calls is %d on a %s call", calls, kind)
			return row
		}
	}
	if detail := checkSteps(c.Request, kind); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
	}
	if s := c.Request.RevocationCheckS; s != nil {
		restore, derr := shortenCheckDeadline(*s)
		if derr != nil {
			row.Verdict, row.Detail = "fail", derr.Error()
			return row
		}
		defer restore()
	}
	if s := c.Request.RevocationRetryS; s != nil {
		restore, rerr := shortenCheckRetry(*s)
		if rerr != nil {
			row.Verdict, row.Detail = "fail", rerr.Error()
			return row
		}
		defer restore()
	}

	expand := func(template string) (string, error) {
		return expandBase(template, transport, fixturesDir, c.Tree, c.ID, registryBase, port, port2)
	}
	if err := expandTexts(&c, expand); err != nil {
		row.Verdict, row.Detail = "fail", err.Error()
		return row
	}
	bases := make([]string, 0, len(c.Request.Bases))
	for _, tmpl := range c.Request.Bases {
		b, err := expand(tmpl)
		if err != nil {
			row.Verdict, row.Detail = "fail", err.Error()
			return row
		}
		bases = append(bases, b)
	}

	// A variable that holds an address is written as one of request.bases is.
	// runCaseRecovered puts the environment back.
	for name, tmpl := range c.Env {
		if !strings.Contains(tmpl, "{base") {
			continue
		}
		value, err := expandBase(tmpl, transport, fixturesDir, c.Tree, c.ID, registryBase, port, port2)
		if err == nil {
			err = os.Setenv(name, value)
		}
		if err != nil {
			row.Verdict, row.Detail = "fail", err.Error()
			return row
		}
	}

	// The pair's own directory. The cache lies three folders down in it, so that
	// a path that climbs out of the cache still ends where wroteOutside looks.
	pairDir := t.TempDir()
	cacheDir := filepath.Join(pairDir, "a", "b", "cache")
	var stepCacheDirs []string // one for each open of a case with steps
	for i := range c.Request.Steps {
		stepCacheDirs = append(stepCacheDirs, filepath.Join(pairDir, "a", "b", fmt.Sprintf("cache-of-open-%d", i+1)))
	}
	if err := os.MkdirAll(cacheDir, 0o755); err != nil {
		row.Verdict, row.Detail = "fail", err.Error()
		return row
	}
	// An explicit cache directory is used through the contract's subroot, so
	// that is where a seeded layout lives (empty for the v1 contract).
	layoutDir := filepath.Join(cacheDir, subroot)
	if c.Setup.Cache != "" && c.Setup.Cache != "empty" {
		if err := os.MkdirAll(layoutDir, 0o755); err != nil {
			row.Verdict, row.Detail = "fail", err.Error()
			return row
		}
		if err := copyDir(filepath.Join(fixturesDir, "layouts", c.Setup.Cache), layoutDir); err != nil {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("seeding the cache fixture %q: %v", c.Setup.Cache, err)
			return row
		}
	}

	// Never nil: a nil list is the binding's default, its built-in directories,
	// and a case that names no system directory searches none.
	systemDirs := []string{}
	for i, name := range c.Setup.SystemDirs {
		sysDir := filepath.Join(filepath.Dir(cacheDir), fmt.Sprintf("system-%d", i))
		if err := copyDir(filepath.Join(fixturesDir, "layouts", name), sysDir); err != nil {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("seeding the system-dir fixture %q: %v", name, err)
			return row
		}
		systemDirs = append(systemDirs, sysDir)
	}

	trustedKeysHex := confTrustedKeys(t, fixturesDir, c.Request.Trust)
	if c.Request.Trust == "listed" {
		trustedKeysHex = c.Request.TrustedKeys
	}
	preInstallHex := trustedKeysHex
	if c.Request.Trust == "listed" || c.Request.Trust == "release" {
		// What is installed before the call is no part of it: the corpus's own keys.
		preInstallHex = confTrustedKeys(t, fixturesDir, "test-and-other")
	}
	preInstallKeys, err := parseHexKeys(preInstallHex)
	if err != nil {
		row.Verdict, row.Detail = "fail", err.Error()
		return row
	}

	// "Cache fixtures and installed.json" (docs/guides/fetch-v1.md §10): a
	// layout fixture that carries installed.json names manifest digests
	// that must already be INSTALLED, not merely present, before the
	// case's clock starts — verified and unpacked now, offline, from local
	// blobs, for every one of this case's cache/system directories.
	for _, dir := range append([]string{layoutDir}, systemDirs...) {
		if err := preInstallFromDir(dir, preInstallKeys); err != nil {
			row.Verdict, row.Detail = "fail", err.Error()
			return row
		}
	}

	// A system directory is read-only to the call: no binding may write into
	// one. The write bit comes back when the pair is over, ahead of the
	// temporary directory's removal (a cleanup registered after the first
	// TempDir call runs before that removal).
	for _, dir := range systemDirs {
		if err := setTreeReadOnly(dir, true); err != nil {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("making the system directory read-only: %v", err)
			return row
		}
		dir := dir
		t.Cleanup(func() { _ = setTreeReadOnly(dir, false) })
	}
	if confSystemDirProbe != nil {
		if err := confSystemDirProbe(systemDirs); err != nil {
			row.Verdict, row.Detail = "fail", err.Error()
			return row
		}
	}

	// records_intact: each named install's directory, as the pre-install left
	// it, compared after the call.
	intactBefore := map[string]map[string]string{}
	for _, d := range c.Expect.RecordsIntact {
		snap, err := snapshotInstall(layoutDir, d)
		if err != nil || len(snap) == 0 {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("records_intact: %s is not installed before the call (%v)", d, err)
			return row
		}
		intactBefore[d] = snap
	}

	var sleeps []time.Duration
	clock := Clock{
		Now: time.Now,
		Sleep: func(_ context.Context, d time.Duration) {
			sleeps = append(sleeps, d)
		},
	}

	var reqMu sync.Mutex
	var reqTexts []string
	sawAuthOnSecondOrigin := false
	secondOriginHost := fmt.Sprintf("127.0.0.1:%d", port2)
	onRequest := func(req *http.Request) {
		reqMu.Lock()
		defer reqMu.Unlock()
		reqTexts = append(reqTexts, req.Method+" "+req.URL.String())
		if req.URL.Host == secondOriginHost && req.Header.Get("Authorization") != "" {
			sawAuthOnSecondOrigin = true
		}
	}

	lockPath := filepath.Join(cacheDir, "chtypes.lock")
	if c.Setup.Lock != nil {
		src, rerr := os.ReadFile(filepath.Join(fixturesDir, "locks", "inputs", *c.Setup.Lock+".json"))
		if rerr != nil {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("reading input lock %q: %v", *c.Setup.Lock, rerr)
			return row
		}
		if werr := os.WriteFile(lockPath, src, 0o644); werr != nil {
			row.Verdict, row.Detail = "fail", werr.Error()
			return row
		}
	}

	opts := &Options{
		Bases:      bases,
		CacheDir:   cacheDir,
		SystemDirs: systemDirs,
		// "stall-timeout-retried" needs its stall actually detected
		// quickly: the production defaults (30s connect, 60s idle-read)
		// would blow through this function's own 30s ctx deadline on the
		// FIRST attempt, which then makes every subsequent attempt fail
		// instantly too (the parent context is already past its
		// deadline) — exhausting the retry budget without the real retry
		// ever being exercised. A short, test-only timeout keeps every
		// case's wall-clock time trivial and lets a real stall resolve
		// through a real retry instead.
		ConnectTimeout:  2 * time.Second,
		IdleReadTimeout: 2 * time.Second,
		AllowUnsigned:   c.Request.AllowUnsigned,
		Offline:         c.Request.Offline,
		Frozen:          c.Request.Frozen,
		LockWrite:       c.Request.LockWrite,
		Update:          c.Request.Update,
		LockPath:        lockPath,
		Clock:           &clock,
		OnRequest:       onRequest,
		TrustedKeys:     trustedKeysHex,

		AllowRevoked:           c.Request.AllowRevoked,
		RequireRevocationCheck: c.Request.RequireRevocationCheck,
	}

	// What the call searches is the case's directories and no other. Options the
	// binding refuses are the call's own failure, judged below.
	wantDirs := append([]string{layoutDir}, systemDirs...)
	if dirs, derr := SearchDirs(opts); derr == nil && !slices.Equal(dirs, wantDirs) {
		row.Verdict, row.Detail = "fail", fmt.Sprintf("the call searches %q, want %q", dirs, wantDirs)
		return row
	}

	if c.Setup.BeforeIndexRenameHook != nil {
		opts.HookBeforeIndexRename = indexRenameHookFor(*c.Setup.BeforeIndexRenameHook, layoutDir)
	}

	// The dev channel's alias step (docs/guides/fetch-v1.md §3), under the
	// case's fixture fingerprint; a null one leaves the v1 contract as it is.
	if fp := c.Request.OwnFingerprint; fp != nil {
		defer UseOwnFingerprintForTests(*fp)()
	}
	if a := c.Request.SignatureAlgorithm; a != "" {
		defer UseSignatureAlgorithmForTests(a)()
	}

	// untouched: everything under the cache directory (the lock file is in it)
	// and each system directory, compared after the call.
	watched := append([]string{cacheDir}, systemDirs...)
	var treesBefore []map[string]string
	if c.Expect.Untouched {
		var serr error
		if treesBefore, serr = snapshotTrees(watched); serr != nil {
			row.Verdict, row.Detail = "fail", "untouched: before the call: "+serr.Error()
			return row
		}
	}

	// The case's env map is in the process environment for this pair
	// (applyCaseEnv): the fetch layer reads each variable itself, and opts
	// holds only what the case's request names and the harness needs.

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	// held: each named build held by this process, as a process using it
	// holds it, through the very call the registry makes before a load.
	for _, d := range c.Setup.Held {
		if got := Hold(filepath.Join(layoutDir, UnpackedDirName(), Digest(d).Hex())); got != HoldHeld {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("held: holding %s = %v, want HoldHeld", d, got)
			return row
		}
	}
	// A prune- case compares every file of the layout before and after.
	var filesBefore []string
	if c.Request.Prune != nil {
		filesBefore = layoutFiles(layoutDir)
	}

	var resolvedManifest, resolvedLibrarySHA256 string
	var resolvedVersion, resolvedBuild *string
	var returned *Resolved // the build the call returned, where it returns one
	var warnings, listedTags []string
	var resolutions []Resolution
	var pruned []Superseded
	var opened []confOpened // the registry-open driver's opens
	var runErr error

	// What the calls print goes to the case, from here until they return.
	stdio, serr := captureStdio(t.TempDir())
	if serr != nil {
		row.Verdict, row.Detail = "fail", "capturing what the call prints: "+serr.Error()
		return row
	}
	defer func() {
		// A call that panicked still shows what it had printed.
		if !stdio.done {
			if out, errOut, err := stdio.finish(); err == nil && out+errOut != "" {
				t.Logf("%s [%s]: the call did not return, having printed %q on standard output and %q on standard error", c.ID, transport, out, errOut)
			}
		}
	}()
	if confBeforeCall != nil {
		confBeforeCall()
	}
	if confInCache != nil {
		confInCache(cacheDir)
	}
	switch kind {
	case kindOpen:
		// The registry-open driver (docs/guides/fetch-v1.md §10): the two calls
		// a registry makes before it loads a build, resolve_installed then
		// check_installed, N times in one process; the last open is judged and
		// every open's warnings are counted.
		// A case with steps gives each open its own request, and judges each.
		if c.Request.Steps != nil {
			var oerr error
			if opened, oerr = openSteps(ctx, t, fixturesDir, subroot, stepCacheDirs, c, *opts, expand, func() (int, error) {
				if transport == "http" || transport == "https" {
					entries, err := serverRequestLog(port, c.ID)
					return len(entries), err
				}
				reqMu.Lock()
				defer reqMu.Unlock()
				return len(reqTexts), nil
			}); oerr != nil {
				row.Verdict, row.Detail = "fail", oerr.Error()
				return row
			}
		} else {
			for i := 0; i < *c.Request.Opens; i++ {
				opened = append(opened, openOnce(ctx, c.Request.Spelling, c.Request.Platform, opts, nil))
			}
		}
		for _, o := range opened {
			warnings = append(warnings, o.warnings...)
			resolvedManifest, resolvedLibrarySHA256, resolvedVersion, resolvedBuild = "", "", nil, nil
			runErr, returned = o.err, o.resolved
			if returned != nil {
				resolvedManifest = string(returned.Digests.Manifest)
				resolvedLibrarySHA256 = sha256FileHex(returned.LibraryPath)
				resolvedVersion, resolvedBuild = &returned.Version, &returned.Build
			}
		}
	case kindResolveBuild:
		// What a request resolves to on every platform, never a layer
		// (docs/guides/fetch-v1.md §10).
		resolutions, warnings, runErr = Resolve(ctx, c.Request.Spelling, opts)
	case kindPrune:
		p := PruneOptions{Keep: c.Request.Prune.Keep, DryRun: c.Request.Prune.DryRun}
		if c.Request.Prune.Line != nil {
			p.Line = *c.Request.Prune.Line
		}
		pruned, runErr = Prune(opts, p)
	case kindGoldens:
		// request.spelling is the SUBJECT (a platform manifest); FetchSigned
		// itself discovers its goldens referrers, verifies each and returns
		// the highest revision (docs/guides/fetch-v1.md §9).
		signed, ferr := FetchSigned(ctx, "", c.Request.Spelling, PredicateTypeGoldens, opts)
		runErr = ferr
		if ferr == nil {
			sum := sha256.Sum256(signed.Bytes)
			resolvedManifest, resolvedLibrarySHA256 = string(signed.Digests.Manifest), hex.EncodeToString(sum[:])
			warnings = signed.Warnings
		}
	case kindFixtures:
		// The fixtures repository is a sibling path under the same base
		// (FixturesRepoSuffix), reached directly by digest — no referrer
		// indirection, unlike goldens.
		signed, ferr := FetchSigned(ctx, FixturesRepoSuffix, c.Request.Spelling, PredicateTypeFixtures, opts)
		runErr = ferr
		if ferr == nil {
			sum := sha256.Sum256(signed.Bytes)
			resolvedManifest, resolvedLibrarySHA256 = string(signed.Digests.Manifest), hex.EncodeToString(sum[:])
			warnings = signed.Warnings
		}
	case kindListTags:
		// The listing (docs/guides/fetch-v1.md §10): what `chtypes list`
		// names as published, from the registry's tags/list.
		listedTags, runErr = ListTags(ctx, opts)
	case kindResolveInstalled:
		// The cache-only seam entry (docs/guides/fetch-v1.md §10): a miss is
		// reported as CHTYPES_ARTIFACT_MISSING, the code --offline gives.
		resolved, ferr := ResolveInstalled(Request{Spelling: c.Request.Spelling, Platform: c.Request.Platform}, c.Request.Platform, opts)
		if ferr == nil && resolved == nil {
			ferr = newError(CodeArtifactMissing, c.Request.Spelling, c.Request.Platform, "", nil, "no installed artifact satisfies %s", c.Request.Spelling)
		}
		runErr = ferr
		if ferr == nil {
			resolvedManifest = string(resolved.Digests.Manifest)
			resolvedLibrarySHA256 = sha256FileHex(resolved.LibraryPath)
			resolvedVersion, resolvedBuild = &resolved.Version, &resolved.Build
			returned = resolved
			warnings = resolved.Warnings
		}
	default:
		for i := 0; i < calls; i++ {
			resolvedManifest, resolvedLibrarySHA256, resolvedVersion, resolvedBuild = "", "", nil, nil
			returned = nil
			resolved, ferr := confEnsure(ctx, Request{Spelling: c.Request.Spelling, Platform: c.Request.Platform}, opts)
			runErr = ferr
			if ferr == nil {
				resolvedManifest = string(resolved.Digests.Manifest)
				resolvedLibrarySHA256 = sha256FileHex(resolved.LibraryPath)
				resolvedVersion, resolvedBuild = &resolved.Version, &resolved.Build
				returned = resolved
				warnings = append(warnings, resolved.Warnings...)
			}
		}
	}

	stdout, stderr, serr := stdio.finish()
	if serr != nil {
		row.Verdict, row.Detail = "fail", "reading what the call printed: "+serr.Error()
		return row
	}
	notices := ""
	if os.Getenv(envPiped) == "" {
		notices = checkNotices(c.Expect.Notices, stdout, withoutLines(stderr, ownTrustLines(t, ChannelName(), fixturesDir, listsOf(c.Request)...)))
	}
	// A row that fails for another reason says what was wrongly printed too.
	defer func() {
		if row.Verdict == "fail" && !strings.Contains(row.Detail, notices) {
			row.Detail += "; " + notices
		}
	}()

	if detail := checkContentExcluded(c.Expect.ContentExcludes, runErr, warnings); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
	}
	if detail := judgeSteps(c.Request.Steps, opened); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
	}
	// Of a repeated call, the last one's own warnings are what it is judged by.
	judgedWarnings := warnings
	if calls > 1 {
		judgedWarnings = nil
		if returned != nil {
			judgedWarnings = returned.Warnings
		}
	}
	if detail := compareOutcome(c.Expect, runErr, resolvedVersion, resolvedBuild, resolvedManifest, resolvedLibrarySHA256, warnings, judgedWarnings, sleeps); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
	}
	if notices != "" {
		row.Verdict, row.Detail = "fail", notices
		return row
	}
	if detail := wroteOutside(pairDir, slices.Concat([]string{cacheDir}, stepCacheDirs, systemDirs)); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
	}
	if returned != nil {
		if detail := checkSigner(c.Expect, returned); detail != "" {
			row.Verdict, row.Detail = "fail", detail
			return row
		}
	}
	for _, s := range c.Expect.StoredRevocations {
		path := filepath.Join(layoutDir, UnpackedDirName(), Digest(s.Manifest).Hex(), CacheRevocationRecord)
		if got := sha256FileHex(path); "sha256:"+got != s.Bundle {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("stored_revocations: %s holds sha256 %q, want %s", path, got, s.Bundle)
			return row
		}
	}
	for _, d := range c.Expect.RecordsIntact {
		after, err := snapshotInstall(layoutDir, d)
		if err != nil || !reflect.DeepEqual(after, intactBefore[d]) {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("records_intact: the install of %s changed (%d file(s) before, %d after, %v)", d, len(intactBefore[d]), len(after), err)
			return row
		}
	}
	if c.Expect.Untouched {
		after, err := snapshotTrees(watched)
		if err != nil {
			row.Verdict, row.Detail = "fail", "untouched: after the call: "+err.Error()
			return row
		}
		for i := range watched {
			if d := treeDifference(treesBefore[i], after[i]); d != "" {
				row.Verdict, row.Detail = "fail", fmt.Sprintf("untouched: the call changed %s: %s", filepath.Base(watched[i]), d)
				return row
			}
		}
	}
	if c.Expect.Tags != nil && runErr == nil && strings.Join(listedTags, " ") != strings.Join(*c.Expect.Tags, " ") {
		row.Verdict, row.Detail = "fail", fmt.Sprintf("listed %q, want %q", listedTags, *c.Expect.Tags)
		return row
	}
	if c.Expect.Resolutions != nil && runErr == nil {
		got := make([]confResolution, 0, len(resolutions))
		for _, r := range resolutions {
			got = append(got, confResolution{Platform: r.Platform, Version: r.Version, Build: r.Build, Manifest: string(r.Manifest)})
		}
		if !reflect.DeepEqual(got, *c.Expect.Resolutions) {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("resolved %+v, want %+v", got, *c.Expect.Resolutions)
			return row
		}
	}
	if c.Expect.Prune != nil && runErr == nil {
		if detail := checkPrune(*c.Expect.Prune, pruned, layoutDir, filesBefore); detail != "" {
			row.Verdict, row.Detail = "fail", detail
			return row
		}
	}

	reqMu.Lock()
	reqSnapshot := append([]string(nil), reqTexts...)
	reqMu.Unlock()
	if detail := checkRequests(c.Expect.Requests, patterns, reqSnapshot, sawAuthOnSecondOrigin); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
	}
	// Over http, the same expectations hold for what the registry itself
	// logged (GET /_log/s-<case-id>, docs/guides/fetch-v1.md §10), which every
	// binding's runner reads: what was served, not what this process believes
	// it asked for.
	if transport == "http" || transport == "https" {
		entries, err := serverRequestLog(port, c.ID)
		if err != nil {
			row.Verdict, row.Detail = "fail", "reading the registry's request log: "+err.Error()
			return row
		}
		if detail := checkRequests(c.Expect.Requests, patterns, entries.lines(), entries.authOnSecondOrigin()); detail != "" {
			row.Verdict, row.Detail = "fail", "registry log: "+detail
			return row
		}
		if detail := checkRedirectsFollowed(c.Expect.Requests.RedirectsFollowed, entries); detail != "" {
			row.Verdict, row.Detail = "fail", detail
			return row
		}
		if detail := checkAuthorization(c.Expect.Requests.Authorization, entries); detail != "" {
			row.Verdict, row.Detail = "fail", detail
			return row
		}
	}

	// What came to the stand-in proxy of a case that has one.
	if c.Expect.Proxy != "" {
		var seen proxySeen
		if err := askProxy(port, "/_proxy/s-"+c.ID, &seen); err != nil {
			row.Verdict, row.Detail = "fail", "reading what the stand-in proxy saw: "+err.Error()
			return row
		}
		if detail := checkProxy(c.Expect.Proxy, c.Expect.ContentExcludes, seen); detail != "" {
			row.Verdict, row.Detail = "fail", detail
			return row
		}
	}

	if c.Expect.LockAfter != nil {
		if detail := checkLockAfter(fixturesDir, *c.Expect.LockAfter, lockPath); detail != "" {
			row.Verdict, row.Detail = "fail", detail
			return row
		}
	}

	row.Verdict = "pass"
	return row
}

// preInstallFromDir reads dir/installed.json, if present, and verifies and
// unpacks every manifest digest it names, offline, from dir's own local
// blobs (docs/guides/fetch-v1.md §10).
func preInstallFromDir(dir string, trustedKeys []trustedKey) error {
	data, err := os.ReadFile(filepath.Join(dir, "installed.json"))
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	var doc struct {
		Installed *[]string `json:"installed"`
	}
	if uerr := strictUnmarshal(data, &doc); uerr != nil {
		return fmt.Errorf("parsing %s/installed.json: %w", dir, uerr)
	}
	if doc.Installed == nil {
		return fmt.Errorf("%s/installed.json has no \"installed\" key", dir)
	}
	l := newLayout(dir, false)
	for _, digestStr := range *doc.Installed {
		if err := installPreseededByDigest(l, Digest(digestStr), trustedKeys); err != nil {
			return fmt.Errorf("pre-installing %s from %s/installed.json: %w", digestStr, dir, err)
		}
	}
	return nil
}

// indexRenameHookFor builds the runner-side race hook a case's
// before_index_rename_hook names (docs/guides/fetch-v1.md §10: "the name of
// a race hook the RUNNER installs"). "index-race-reapply" is the only one
// any case uses today: it simulates a second process completing its own
// index.json write between this fetch's read and its own rename, so the
// read-check-rename loop (layout.go's addIndexEntry) must observe the
// change and re-merge onto it rather than clobbering it.
func indexRenameHookFor(name, cacheDir string) func() {
	if name != "index-race-reapply" {
		return nil
	}
	var once sync.Once
	return func() {
		once.Do(func() {
			competing := Descriptor{
				MediaType: MediaTypeManifest,
				Digest:    Digest("sha256:" + strings.Repeat("c0ffee00", 8)),
				Size:      1,
			}
			_ = newLayout(cacheDir, false).addIndexEntry(competing, nil)
		})
	}
}

func copyDir(src, dst string) error {
	return filepath.Walk(src, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		if info.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		b, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		return os.WriteFile(target, b, 0o644)
	})
}

func testKeyHexForConformance(t confT, fixturesDir string) string {
	t.Helper()
	return confKeyHex(t, fixturesDir, "test-key")
}

func sha256FileHex(path string) string {
	b, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

// compareOutcome checks the outcome of one Ensure/FetchSigned call against
// expect and returns an empty string on a match, or the failed assertion
// otherwise.
func compareOutcome(expect confExpect, runErr error, version, build *string, manifest, librarySHA256 string, warnings, judgedWarnings []string, sleeps []time.Duration) string {
	if expect.OK {
		if runErr != nil {
			return fmt.Sprintf("expected ok, got error: %v", runErr)
		}
		if expect.Version != nil && (version == nil || *version != *expect.Version) {
			got := "<nil>"
			if version != nil {
				got = *version
			}
			return fmt.Sprintf("version = %q, want %q", got, *expect.Version)
		}
		if expect.Build != nil && (build == nil || *build != *expect.Build) {
			got := "<nil>"
			if build != nil {
				got = *build
			}
			return fmt.Sprintf("build = %q, want %q", got, *expect.Build)
		}
		if expect.Manifest != nil && manifest != *expect.Manifest {
			return fmt.Sprintf("manifest digest = %q, want %q", manifest, *expect.Manifest)
		}
		if expect.LibrarySHA256 != nil && librarySHA256 != *expect.LibrarySHA256 {
			return fmt.Sprintf("library_sha256 = %q, want %q", librarySHA256, *expect.LibrarySHA256)
		}
	} else if runErr == nil {
		return "expected a failure, got ok"
	} else if expect.Code != nil {
		var fe *FetchError
		if !fetchErrorAs(runErr, &fe) {
			return fmt.Sprintf("expected code %s, got a non-FetchError: %v", *expect.Code, runErr)
		}
		if string(fe.Code) != *expect.Code {
			return fmt.Sprintf("code = %s, want %s: %v", fe.Code, *expect.Code, runErr)
		}
	} else if isTrustListText(expect.MessageContains) {
		if !isTrustListError(runErr, *expect.MessageContains) {
			return fmt.Sprintf("expected the trust list refused with exactly %q, got: %v", *expect.MessageContains, runErr)
		}
	} else if !isUsageError(runErr) {
		return fmt.Sprintf("expected a usage error, got: %v", runErr)
	}
	if !expect.OK && runErr != nil {
		text := runErr.Error()
		if expect.MessageContains != nil && !strings.Contains(text, *expect.MessageContains) {
			return fmt.Sprintf("the error %q does not contain %q", text, *expect.MessageContains)
		}
		for _, bad := range expect.MessageExcludes {
			if strings.Contains(text, bad) {
				return fmt.Sprintf("the error %q contains %q", text, bad)
			}
		}
	}
	if expect.Sleeps != nil {
		if len(sleeps) != len(expect.Sleeps) {
			return fmt.Sprintf("sleeps = %v, want %v", sleeps, expect.Sleeps)
		}
		for i, want := range expect.Sleeps {
			if sleeps[i] != time.Duration(want*float64(time.Second)) {
				return fmt.Sprintf("sleeps[%d] = %v, want %gs", i, sleeps[i], want)
			}
		}
	}
	for _, want := range expect.Warnings {
		found := false
		for _, got := range judgedWarnings {
			if strings.Contains(got, want) {
				found = true
				break
			}
		}
		if !found {
			return fmt.Sprintf("warnings %v do not contain a warning matching %q", judgedWarnings, want)
		}
	}
	if expect.WarningsMax != nil && len(warnings) > *expect.WarningsMax {
		return fmt.Sprintf("%d warnings, want at most %d: %q", len(warnings), *expect.WarningsMax, warnings)
	}
	return ""
}

// isUsageError is whether err refuses what the caller asked for, which is what
// `code: null` asks of a failed call: a *SpellingError, and no FetchError
// anywhere in the chain. Any other error without a code is a failure of its own.
func isUsageError(err error) bool {
	var fe *FetchError
	var refused *SpellingError
	return !fetchErrorAs(err, &fe) && errors.As(err, &refused)
}

// isTrustListError is whether err refuses the call's trust list as the case says
// it must: its whole text is the case's own, one of the shared texts about the
// trusted-keys option or an empty default list, and it carries no code. The type
// of that error is each binding's own.
func isTrustListError(err error, want string) bool {
	var fe *FetchError
	return !fetchErrorAs(err, &fe) && err.Error() == want
}

// isTrustListText is whether a case's message is one of those shared texts.
func isTrustListText(want *string) bool {
	return want != nil && (*want == TextTrustNoDefault || strings.HasPrefix(*want, "chtypes: "+TextTrustListOption+": "))
}

// The process's own streams, taken as the package loads: under `go test -json`
// the testing package later sets os.Stderr to os.Stdout, which it does in no
// program a user runs.
var processStdout, processStderr = os.Stdout, os.Stderr

// capturedStdio is this process's standard output and standard error while a
// case's calls run: descriptors 1 and 2 themselves, each on a file of its own,
// so a line reaches the case however it was printed (os.Stderr, also one kept
// from before, log, the println builtin). Only a copy of descriptor 1 or 2 made
// before the call would still reach the original. The runner's pairs run one
// at a time and print nothing during a call, so what is there is the fetch
// layer's.
type capturedStdio struct {
	files  [2]*os.File // what descriptors 1 and 2 are now
	saved  [2]*os.File // what they were
	vars   [2]*os.File // what os.Stdout and os.Stderr were
	warned map[string]bool
	done   bool
}

// captureStdio starts a capture, with no setting warned about in this process,
// as a new process would start. The caller always calls restore.
func captureStdio(dir string) (*capturedStdio, error) {
	c := &capturedStdio{}
	if os.Getenv(envPiped) != "" {
		c.done = true // this process's own descriptors are what is judged (conformance_piped_test.go)
		return c, nil
	}
	for i, name := range []string{"stdout", "stderr"} {
		f, err := os.Create(filepath.Join(dir, "captured-"+name))
		if err != nil {
			c.closeFiles()
			return nil, err
		}
		c.files[i] = f
		if c.saved[i], err = dupDescriptor(i + 1); err != nil {
			c.closeFiles()
			return nil, err
		}
	}
	ignoredMu.Lock()
	c.warned, ignoredWarned = ignoredWarned, map[string]bool{}
	ignoredMu.Unlock()
	// Each name is on its own descriptor for the while, however the tests run.
	c.vars = [2]*os.File{os.Stdout, os.Stderr}
	os.Stdout, os.Stderr = processStdout, processStderr
	// A crash or a test timeout during the call still reports where it always
	// did: the runtime writes it to this descriptor too.
	err := debug.SetCrashOutput(c.saved[1], debug.CrashOptions{})
	for i := range c.files {
		if err == nil {
			err = redirectDescriptor(int(c.files[i].Fd()), i+1)
		}
	}
	if err != nil {
		return nil, errors.Join(err, c.restore())
	}
	return c, nil
}

// restore puts both descriptors back, and the settings warned about before.
// A second call does nothing.
func (c *capturedStdio) restore() error {
	if c.done {
		return nil
	}
	c.done = true
	os.Stdout, os.Stderr = c.vars[0], c.vars[1]
	err := errors.Join(
		redirectDescriptor(int(c.saved[0].Fd()), 1),
		redirectDescriptor(int(c.saved[1].Fd()), 2),
		debug.SetCrashOutput(nil, debug.CrashOptions{}),
	)
	ignoredMu.Lock()
	ignoredWarned = c.warned
	ignoredMu.Unlock()
	c.closeFiles()
	return err
}

func (c *capturedStdio) closeFiles() {
	for i := range c.files {
		if c.files[i] != nil {
			c.files[i].Close()
		}
		if c.saved[i] != nil {
			c.saved[i].Close()
		}
	}
}

// finish restores, and returns what was printed on each.
func (c *capturedStdio) finish() (stdout, stderr string, err error) {
	if err := c.restore(); err != nil {
		return "", "", err
	}
	if c.files[0] == nil {
		return "", "", nil // nothing was captured
	}
	out, outErr := os.ReadFile(c.files[0].Name())
	errOut, errErr := os.ReadFile(c.files[1].Name())
	return string(out), string(errOut), errors.Join(outErr, errErr)
}

// noNewline ends a printed line that its newline does not.
const noNewline = " (with no newline at its end)"

// printedLines is what was printed as its lines, such that two texts give the
// same lines only if they are the same bytes: a carriage return stays in its
// line, and a last line with no newline says so.
func printedLines(text string) []string {
	if text == "" {
		return nil
	}
	lines := strings.Split(text, "\n")
	if last := len(lines) - 1; lines[last] == "" {
		lines = lines[:last]
	} else {
		lines[last] += noNewline
	}
	return lines
}

// checkNotices holds what the case's calls printed to expect.notices: those
// lines on standard error, whole and in order, no others, and nothing on
// standard output, which is a program's own.
func checkNotices(want []string, stdout, stderr string) string {
	got := printedLines(stderr)
	if !slices.Equal(got, want) {
		return fmt.Sprintf("printed %q, want %q", got, want)
	}
	if stdout != "" {
		return fmt.Sprintf("printed on standard output %q, want nothing", stdout)
	}
	return ""
}

// checkSigner holds the build a call returned to expect.signed_by, and the
// record of that build on disk, verified.json in the directory the call
// returned, to expect.record_signed_by, which is signed_by where the case does
// not say otherwise.
func checkSigner(expect confExpect, resolved *Resolved) string {
	if resolved.SignedBy != expect.SignedBy.keyID {
		return fmt.Sprintf("the returned build's signed_by = %s, want %s", signerText(resolved.SignedBy), signerText(expect.SignedBy.keyID))
	}
	want := expect.SignedBy
	if expect.RecordSignedBy.set {
		want = expect.RecordSignedBy
	}
	path := filepath.Join(filepath.Dir(resolved.LibraryPath), CacheVerifiedRecord)
	raw, err := os.ReadFile(path)
	if err != nil {
		return fmt.Sprintf("the record's signed_by: %v", err)
	}
	var record struct {
		SignedBy confSigner `json:"signed_by"`
	}
	if err := json.Unmarshal(raw, &record); err != nil {
		return fmt.Sprintf("the record's signed_by: parsing %s: %v", path, err)
	}
	if !record.SignedBy.set {
		return fmt.Sprintf("the record's signed_by: %s has no such member", path)
	}
	if record.SignedBy.keyID != want.keyID {
		return fmt.Sprintf("the record's signed_by = %s, want %s (%s)", signerText(record.SignedBy.keyID), signerText(want.keyID), path)
	}
	return ""
}

// signerText is a signer as the corpus writes it, null for none.
func signerText(keyID string) string {
	if keyID == "" {
		return "null"
	}
	return keyID
}

// checkRequests applies expect.requests against the observed request log
// (every request this process itself made, across every retry and
// redirect — §10's "GET /_log/s-<id>" need, served here by an OnRequest
// hook instead, which also works for the file transport, which has no such
// endpoint).
func checkRequests(expect confRequestsExpect, patterns []requestPattern, reqTexts []string, sawAuthOnSecondOrigin bool) string {
	if expect.Max != nil && len(reqTexts) > *expect.Max {
		return fmt.Sprintf("made %d requests, want at most %d: %v", len(reqTexts), *expect.Max, reqTexts)
	}
	for _, pattern := range patterns {
		for _, text := range reqTexts {
			if pattern.matches(text) {
				return fmt.Sprintf("request %q matches the forbidden pattern %q", text, pattern.source)
			}
		}
	}
	if expect.AuthOnSecondOrigin != sawAuthOnSecondOrigin {
		return fmt.Sprintf("auth_on_second_origin = %v, want %v", sawAuthOnSecondOrigin, expect.AuthOnSecondOrigin)
	}
	return ""
}

// checkPrune compares a prune's report with expect, then the layout it left:
// every path in expect.Gone is gone, every other file the layout held before
// the call is still there, and index.json lists exactly expect.IndexAfter.
func checkPrune(expect confPruneExpect, got []Superseded, layoutDir string, before []string) string {
	removed, inUse := []string{}, []string{}
	for _, s := range got {
		if s.InUse {
			inUse = append(inUse, string(s.Manifest))
		} else {
			removed = append(removed, string(s.Manifest))
		}
	}
	if !reflect.DeepEqual(removed, expect.Removed) {
		return fmt.Sprintf("prune reported removed %v, want %v", removed, expect.Removed)
	}
	if !reflect.DeepEqual(inUse, expect.InUse) {
		return fmt.Sprintf("prune reported in use %v, want %v", inUse, expect.InUse)
	}
	underGone := func(rel string) bool {
		for _, g := range expect.Gone {
			if rel == g || strings.HasPrefix(rel, g+"/") {
				return true
			}
		}
		return false
	}
	var want []string
	for _, rel := range before {
		if !underGone(rel) {
			want = append(want, rel)
		}
	}
	if after := layoutFiles(layoutDir); strings.Join(after, "\n") != strings.Join(want, "\n") {
		return fmt.Sprintf("the layout after the prune holds %v, want %v", after, want)
	}
	for _, g := range expect.Gone {
		if _, err := os.Lstat(filepath.Join(layoutDir, filepath.FromSlash(g))); err == nil {
			return fmt.Sprintf("%s is still there after the prune", g)
		}
	}
	index := []string{}
	if b, err := os.ReadFile(filepath.Join(layoutDir, "index.json")); err == nil {
		var idx ociLayoutIndex
		if err := json.Unmarshal(b, &idx); err != nil {
			return fmt.Sprintf("index.json after the prune: %v", err)
		}
		for _, d := range idx.Manifests {
			index = append(index, string(d.Digest))
		}
	}
	if !reflect.DeepEqual(index, expect.IndexAfter) {
		return fmt.Sprintf("index.json lists %v after the prune, want %v", index, expect.IndexAfter)
	}
	return ""
}

// layoutFiles is every file under dir, as slash-separated relative paths,
// sorted. index.json, whose bytes a prune rewrites, is one of them, and its
// entries are compared on their own.
func layoutFiles(dir string) []string {
	var out []string
	_ = filepath.Walk(dir, func(path string, info os.FileInfo, err error) error {
		if err != nil || info.IsDir() {
			return nil
		}
		rel, _ := filepath.Rel(dir, path)
		out = append(out, filepath.ToSlash(rel))
		return nil
	})
	sort.Strings(out)
	return out
}

// snapshotInstall is every file under <cache>/unpacked/sha256/<hex>/ for the
// manifest digest d, by relative path, as its sha256: what records_intact
// compares before and after a call.
func snapshotInstall(cacheDir, d string) (map[string]string, error) {
	root := filepath.Join(cacheDir, UnpackedDirName(), Digest(d).Hex())
	out := map[string]string{}
	err := filepath.Walk(root, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		if info.IsDir() {
			return nil
		}
		b, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(root, path)
		sum := sha256.Sum256(b)
		out[rel] = hex.EncodeToString(sum[:])
		return nil
	})
	return out, err
}

// snapshotTrees is, for each directory of dirs, everything in it by relative
// path, the directory itself included: its mode, and a file's sha256 or a
// link's target. What expect.untouched compares before and after a call.
func snapshotTrees(dirs []string) ([]map[string]string, error) {
	var out []map[string]string
	for _, root := range dirs {
		tree := map[string]string{}
		err := filepath.Walk(root, func(path string, info os.FileInfo, err error) error {
			if err != nil {
				return err
			}
			entry := info.Mode().String()
			switch {
			case info.Mode()&os.ModeSymlink != 0:
				target, err := os.Readlink(path)
				if err != nil {
					return err
				}
				entry += " " + target
			case info.Mode().IsRegular():
				b, err := os.ReadFile(path)
				if err != nil {
					return err
				}
				sum := sha256.Sum256(b)
				entry += " " + hex.EncodeToString(sum[:])
			}
			rel, err := filepath.Rel(root, path)
			tree[rel] = entry
			return err
		})
		if err != nil {
			return nil, err
		}
		out = append(out, tree)
	}
	return out, nil
}

// wroteOutside names the first thing in a pair's directory that lies in none of
// the directories the call was given (the lock file is in the cache's), or "".
func wroteOutside(pairDir string, given []string) string {
	found := ""
	err := filepath.Walk(pairDir, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		for _, dir := range given {
			if path == dir {
				return filepath.SkipDir
			}
			if strings.HasPrefix(dir, path+string(filepath.Separator)) {
				return nil // on the way to it
			}
		}
		found, err = filepath.Rel(pairDir, path)
		if err != nil {
			return err
		}
		return filepath.SkipAll
	})
	if err != nil {
		return "looking for what the call wrote outside the cache: " + err.Error()
	}
	if found == "" {
		return ""
	}
	return "wrote outside the cache: " + found
}

// treeDifference names the first entry, by name, that two snapshots of one
// directory do not share, or "".
func treeDifference(before, after map[string]string) string {
	names := map[string]bool{}
	for name := range before {
		names[name] = true
	}
	for name := range after {
		names[name] = true
	}
	for _, name := range sortedKeys(names) {
		was, had := before[name]
		is, has := after[name]
		switch {
		case !had:
			return fmt.Sprintf("%q is new", name)
		case !has:
			return fmt.Sprintf("%q is gone", name)
		case was != is:
			return fmt.Sprintf("%q was %s and is %s", name, was, is)
		}
	}
	return ""
}

// serverEntry is one request the fixture server logged.
type serverEntry struct {
	method, path, origin string
	authorized           bool   // carried an Authorization header, by any spelling
	authorization        string // that header's value
}

type serverLog []serverEntry

// lines is the log as "METHOD path" lines, the form request patterns judge.
func (l serverLog) lines() []string {
	out := make([]string, 0, len(l))
	for _, e := range l {
		out = append(out, e.method+" "+e.path)
	}
	return out
}

// authOnSecondOrigin is whether any request to the second origin carried an
// Authorization header.
func (l serverLog) authOnSecondOrigin() bool {
	for _, e := range l {
		if e.origin == "second" && e.authorized {
			return true
		}
	}
	return false
}

// serverRequestLog reads one case's request log from the fixture server
// (server.py: GET /_log/s-<case-id>, never reset within a run): method, path
// and origin of each request, and whether it carried an Authorization header.
func serverRequestLog(port int, caseID string) (serverLog, error) {
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/_log/s-%s", port, caseID), nil)
	if err != nil {
		return nil, err
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("status %d", resp.StatusCode)
	}
	var entries []struct {
		Method  string            `json:"method"`
		Path    string            `json:"path"`
		Origin  string            `json:"origin"`
		Headers map[string]string `json:"headers"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&entries); err != nil {
		return nil, err
	}
	out := make(serverLog, 0, len(entries))
	for _, e := range entries {
		entry := serverEntry{method: e.Method, path: e.Path, origin: e.Origin}
		for k, v := range e.Headers {
			if strings.EqualFold(k, "Authorization") {
				entry.authorized, entry.authorization = true, v
			}
		}
		out = append(out, entry)
	}
	return out, nil
}

// checkRedirectsFollowed requires every place a case's redirects lead to show
// in the registry's own log: at least one request on that origin for that
// path, the query ignored. The log is what was served, so a binding that stops
// at the 3xx leaves nothing there.
func checkRedirectsFollowed(want []confRedirect, log serverLog) string {
	for _, w := range want {
		found := false
		for _, e := range log {
			path, _, _ := strings.Cut(e.path, "?")
			if e.origin == w.Origin && path == w.Path {
				found = true
				break
			}
		}
		if !found {
			return fmt.Sprintf("redirect not followed: no request logged on the %s origin for %s", w.Origin, w.Path)
		}
	}
	return ""
}

// checkAuthorization requires, for each place named, at least one request in
// the registry's own log, and exactly the named Authorization header (or none)
// on every request there.
func checkAuthorization(want []confAuthorization, log serverLog) string {
	text := func(set bool, value string) string {
		if !set {
			return "no Authorization header"
		}
		return fmt.Sprintf("Authorization %q", value)
	}
	for _, w := range want {
		wanted := ""
		if w.Value != nil {
			wanted = *w.Value
		}
		requests := 0
		for _, e := range log {
			if path, _, _ := strings.Cut(e.path, "?"); e.origin != w.Origin || path != w.Path {
				continue
			}
			requests++
			if e.authorized != (w.Value != nil) || e.authorization != wanted {
				return fmt.Sprintf("authorization: a request to the %s origin for %s carried %s, want %s", w.Origin, w.Path, text(e.authorized, e.authorization), text(w.Value != nil, wanted))
			}
		}
		if requests == 0 {
			return fmt.Sprintf("authorization: no request logged on the %s origin for %s", w.Origin, w.Path)
		}
	}
	return ""
}

// checkContentExcluded requires that no text in bad is in a failed call's
// message, in a warning, or anywhere in the error object: its fields, exported
// or not, and every error it wraps.
func checkContentExcluded(bad []string, runErr error, warnings []string) string {
	for _, b := range bad {
		if runErr != nil && strings.Contains(runErr.Error(), b) {
			return fmt.Sprintf("content_excludes: the error message contains %q: %.300q", b, runErr.Error())
		}
		for _, w := range warnings {
			if strings.Contains(w, b) {
				return fmt.Sprintf("content_excludes: a warning contains %q: %.300q", b, w)
			}
		}
		if at := findInValue(reflect.ValueOf(runErr), b, "error", map[uintptr]bool{}); at != "" {
			return fmt.Sprintf("content_excludes: the error object contains %q at %s", b, at)
		}
	}
	return ""
}

// findInValue is where text is held in v, as a path of fields, or "". It reads
// strings and byte slices through every pointer, interface, struct, slice and
// map, unexported fields included.
func findInValue(v reflect.Value, text, at string, seen map[uintptr]bool) string {
	switch v.Kind() {
	case reflect.String:
		if strings.Contains(v.String(), text) {
			return at
		}
	case reflect.Interface:
		if !v.IsNil() {
			return findInValue(v.Elem(), text, at, seen)
		}
	case reflect.Pointer:
		if v.IsNil() || seen[v.Pointer()] {
			return ""
		}
		seen[v.Pointer()] = true
		return findInValue(v.Elem(), text, at, seen)
	case reflect.Struct:
		for i := range v.NumField() {
			if found := findInValue(v.Field(i), text, at+"."+v.Type().Field(i).Name, seen); found != "" {
				return found
			}
		}
	case reflect.Slice, reflect.Array:
		if v.Type().Elem().Kind() == reflect.Uint8 {
			held := make([]byte, v.Len())
			for i := range held {
				held[i] = byte(v.Index(i).Uint())
			}
			if bytes.Contains(held, []byte(text)) {
				return at
			}
			return ""
		}
		for i := range v.Len() {
			if found := findInValue(v.Index(i), text, fmt.Sprintf("%s[%d]", at, i), seen); found != "" {
				return found
			}
		}
	case reflect.Map:
		for it := v.MapRange(); it.Next(); {
			for _, part := range []reflect.Value{it.Key(), it.Value()} {
				if found := findInValue(part, text, at+"[...]", seen); found != "" {
					return found
				}
			}
		}
	}
	return ""
}

// confOrigins are the fixture server's origins, as its log names them.
var confOrigins = map[string]bool{"primary": true, "second": true, "secure": true}

// checkCorpusShape refuses a corpus that does not say where each case's
// redirects lead (the field is required; an empty list says there are none).
func checkCorpusShape(cases []confCase) error {
	for _, c := range cases {
		if c.Expect.Requests.RedirectsFollowed == nil {
			return fmt.Errorf("case %s: expect.requests.redirects_followed is missing", c.ID)
		}
		for _, r := range c.Expect.Requests.RedirectsFollowed {
			if !confOrigins[r.Origin] || r.Path == "" {
				return fmt.Errorf("case %s: expect.requests.redirects_followed entry %+v needs an origin (primary, second or secure) and a path", c.ID, r)
			}
		}
		for _, a := range c.Expect.Requests.Authorization {
			if !confOrigins[a.Origin] || a.Path == "" {
				return fmt.Errorf("case %s: expect.requests.authorization entry %+v needs an origin (primary, second or secure) and a path", c.ID, a)
			}
		}
	}
	return nil
}

// requestPattern is one parsed none_matching entry. A pattern has exactly one
// of four forms, and the literal in it is matched as text, never as a regular
// expression:
//
//	GET .*<lit>                      some GET line contains lit
//	GET .*<lit>$                     some GET line ends with lit
//	GET .*/manifests/(?!sha256:)     some GET of a manifest whose reference
//	                                 does not start with sha256:
//	<lit>                            some line contains lit
//
// lit is made of letters, digits and / . _ : - only.
type requestPattern struct {
	source string
	form   int
	lit    string
}

const (
	patGETContains = iota
	patGETSuffix
	patGETTagManifest
	patContains
)

var requestLiteral = regexp.MustCompile(`^[A-Za-z0-9/._:-]+$`)

func parseRequestPattern(p string) (requestPattern, error) {
	bad := fmt.Errorf("unparseable request pattern %q", p)
	if p == "GET .*/manifests/(?!sha256:)" {
		return requestPattern{source: p, form: patGETTagManifest}, nil
	}
	if rest, ok := strings.CutPrefix(p, "GET .*"); ok {
		if lit, ok := strings.CutSuffix(rest, "$"); ok {
			if !requestLiteral.MatchString(lit) {
				return requestPattern{}, bad
			}
			return requestPattern{source: p, form: patGETSuffix, lit: lit}, nil
		}
		if !requestLiteral.MatchString(rest) {
			return requestPattern{}, bad
		}
		return requestPattern{source: p, form: patGETContains, lit: rest}, nil
	}
	if !requestLiteral.MatchString(p) {
		return requestPattern{}, bad
	}
	return requestPattern{source: p, form: patContains, lit: p}, nil
}

// parseRequestPatterns parses every entry, and names the first that does not.
func parseRequestPatterns(list []string) ([]requestPattern, error) {
	out := make([]requestPattern, 0, len(list))
	for _, p := range list {
		parsed, err := parseRequestPattern(p)
		if err != nil {
			return nil, err
		}
		out = append(out, parsed)
	}
	return out, nil
}

// matches is whether the request line ("METHOD target") is one the pattern
// forbids.
func (p requestPattern) matches(line string) bool {
	if p.form == patContains {
		return strings.Contains(line, p.lit)
	}
	target, isGET := strings.CutPrefix(line, "GET ")
	if !isGET {
		return false
	}
	switch p.form {
	case patGETContains:
		return strings.Contains(target, p.lit)
	case patGETSuffix:
		return strings.HasSuffix(target, p.lit)
	default: // patGETTagManifest
		const marker = "/manifests/"
		for rest := target; ; {
			i := strings.Index(rest, marker)
			if i < 0 {
				return false
			}
			rest = rest[i+len(marker):]
			if !strings.HasPrefix(rest, "sha256:") {
				return true
			}
		}
	}
}

// What a case's call is, from its id and request: the kind decides which
// call the runner makes and which results the call returns.
const (
	kindEnsure           = "ensure"
	kindOpen             = "open"
	kindResolveBuild     = "resolve-build"
	kindPrune            = "prune"
	kindGoldens          = "goldens"
	kindFixtures         = "fixtures"
	kindListTags         = "list-tags"
	kindResolveInstalled = "resolve-installed"
)

func callKind(c confCase) string {
	switch {
	case c.Request.Opens != nil:
		return kindOpen
	case strings.HasPrefix(c.ID, "resolve-build-"):
		return kindResolveBuild
	case strings.HasPrefix(c.ID, "prune-"):
		return kindPrune
	case strings.HasPrefix(c.ID, "goldens-"):
		return kindGoldens
	case strings.HasPrefix(c.ID, "fixtures-"):
		return kindFixtures
	case strings.HasPrefix(c.ID, "list-tags-"):
		return kindListTags
	case strings.HasPrefix(c.ID, "resolve-installed-"):
		return kindResolveInstalled
	}
	return kindEnsure
}

// checkExpectFitsKind refuses an expect.version, an expect.build or a signer on
// a call that returns no build, where it could never be judged, and a case
// whose call returns a build and that does not say who signed it.
func checkExpectFitsKind(expect confExpect, kind string) string {
	buildKind := kind == kindEnsure || kind == kindOpen || kind == kindResolveInstalled
	if buildKind && expect.OK {
		if !expect.SignedBy.set {
			return "expect.signed_by is missing on a case whose call returns a build"
		}
		return ""
	}
	if expect.SignedBy.set {
		return "expect.signed_by is set on a case whose call returns no build"
	}
	if expect.RecordSignedBy.set {
		return "expect.record_signed_by is set on a case whose call returns no build"
	}
	if buildKind {
		return ""
	}
	if expect.Version != nil {
		return fmt.Sprintf("expect.version is set on a %s call, which returns no version", kind)
	}
	if expect.Build != nil {
		return fmt.Sprintf("expect.build is set on a %s call, which returns no build", kind)
	}
	return ""
}

// setTreeReadOnly takes the write bit off every file (0444) and directory
// (0555) under root, or puts it back (0644, 0755).
func setTreeReadOnly(root string, readOnly bool) error {
	dirMode, fileMode := os.FileMode(0o755), os.FileMode(0o644)
	if readOnly {
		dirMode, fileMode = 0o555, 0o444
	}
	var dirs []string
	err := filepath.Walk(root, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		if info.IsDir() {
			dirs = append(dirs, path)
			return nil
		}
		return os.Chmod(path, fileMode)
	})
	// A directory keeps its search bit either way, so changing its mode after
	// the walk never leaves one the walk could not enter.
	for i := len(dirs) - 1; i >= 0 && err == nil; i-- {
		err = os.Chmod(dirs[i], dirMode)
	}
	return err
}

// checkLockAfter compares the lock file this case wrote (if any) against
// its named expected-lock fixture, structurally (field order never
// matters).
func checkLockAfter(fixturesDir, name, lockPath string) string {
	wantBytes, err := os.ReadFile(filepath.Join(fixturesDir, "locks", "expected", name+".json"))
	if err != nil {
		return fmt.Sprintf("reading expected lock %q: %v", name, err)
	}
	gotBytes, err := os.ReadFile(lockPath)
	if err != nil {
		return fmt.Sprintf("reading the written lock at %s: %v", lockPath, err)
	}
	var want, got any
	if err := json.Unmarshal(wantBytes, &want); err != nil {
		return fmt.Sprintf("expected lock %q is not valid JSON: %v", name, err)
	}
	if err := json.Unmarshal(gotBytes, &got); err != nil {
		return fmt.Sprintf("written lock is not valid JSON: %v", err)
	}
	if !reflect.DeepEqual(want, got) {
		return fmt.Sprintf("written lock does not match expected %q:\n got: %s\nwant: %s", name, gotBytes, wantBytes)
	}
	return ""
}

func fetchErrorAs(err error, target **FetchError) bool {
	for err != nil {
		if fe, ok := err.(*FetchError); ok {
			*target = fe
			return true
		}
		u, ok := err.(interface{ Unwrap() error })
		if !ok {
			return false
		}
		err = u.Unwrap()
	}
	return false
}

// ---------------------------------------------------------------------------
// The runner's own guards, planted. Each plant subtest below runs the runner
// itself (runCorpus, the function both conformance tests run) over the
// repository's own fetch-v1 corpus with one thing planted, and passes only when
// the run fails by its own named verdict. A plant that did not happen fails the
// subtest, and so does a run that merely aborted: neither is a caught plant.
// They need no variable set and no network: the corpus is found by path, and
// only a transport that needs no server is run.
// ---------------------------------------------------------------------------

const confNotSelected = "not selected by this test"

func runConformancePlants(t *testing.T) {
	t.Run("plant-panic-is-a-fail-row", plantPanicIsAFailRow)
	t.Run("plant-dropped-row-fails-the-run", plantDroppedRowFailsTheRun)
	t.Run("plant-case-environment", plantCaseEnvironment)
	t.Run("plant-redirect-not-followed", plantRedirectNotFollowed)
	t.Run("plant-unknown-key-in-expect", plantUnknownKeyInExpect)
	t.Run("plant-unknown-key-in-requests", plantUnknownKeyInRequests)
	t.Run("plant-system-dir-written", plantSystemDirWritten)
	t.Run("plant-unparseable-request-pattern", plantUnparseableRequestPattern)
	t.Run("plant-warnings-on-expected-failure", plantWarningsOnExpectedFailure)
	t.Run("plant-failed-check-installed-warnings", plantFailedCheckInstalledWarnings)
	t.Run("plant-version-on-a-listing", plantVersionOnAListing)
	t.Run("plant-build-on-a-listing", plantBuildOnAListing)
	t.Run("plant-signed-fetch-warning-counted", plantSignedFetchWarningCounted)
	t.Run("plant-notice-not-printed", plantNoticeNotPrinted)
	t.Run("plant-notice-not-expected", plantNoticeNotExpected)
	t.Run("plant-stray-print", plantStrayPrint)
	t.Run("piped", pipedCases)
	t.Run("plant-piped", plantPiped)
	t.Run("plant-piped-mark-set-by-hand", plantPipedMarkSetByHand)
	t.Run("plant-exceptions", plantExceptions)
	t.Run("plant-proxy-seen", plantProxySeen)
	t.Run("plant-proxy", plantProxy)
	t.Run("plant-calls-are-made", plantCallsAreMade)
	t.Run("plant-warning-only-once", plantWarningOnlyOnce)
	t.Run("plant-calls-on-a-listing", plantCallsOnAListing)
	t.Run("plant-steps", plantSteps)
	t.Run("plant-signer-missing", plantSignerMissing)
	t.Run("plant-signer-on-a-refusal", plantSignerOnARefusal)
	t.Run("plant-wrong-signer", plantWrongSigner)
	t.Run("plant-wrong-record-signer", plantWrongRecordSigner)
	t.Run("plant-wrong-authorization", plantWrongAuthorization)
	t.Run("plant-authorization-never-requested", plantAuthorizationNeverRequested)
	t.Run("plant-content-in-the-message", plantContentInTheMessage)
	t.Run("plant-content-in-a-warning", plantContentInAWarning)
	t.Run("plant-content-in-the-error-object", plantContentInTheErrorObject)
	t.Run("plant-touched", plantTouched)
	t.Run("plant-wrote-outside", plantWroteOutside)
	t.Run("plant-not-a-usage-error", plantNotAUsageError)
	t.Run("plant-trust-list-rules", plantTrustListRules)
}

// confRecorder stands in for *testing.T in a planted run: it keeps what the
// run logged and how it failed, and fails nothing itself. Helper and TempDir
// are the real test's.
type confRecorder struct {
	*testing.T
	mu      sync.Mutex
	logs    []string
	errors  []string
	fatal   string
	skipped string
}

func (r *confRecorder) Logf(format string, args ...any) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.logs = append(r.logs, fmt.Sprintf(format, args...))
}

func (r *confRecorder) Errorf(format string, args ...any) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.errors = append(r.errors, fmt.Sprintf(format, args...))
}

// Fatalf and Skipf end the run as the real ones do: the calling goroutine
// exits, and its deferred calls run.
func (r *confRecorder) Fatalf(format string, args ...any) {
	r.mu.Lock()
	r.fatal = fmt.Sprintf(format, args...)
	r.mu.Unlock()
	runtime.Goexit()
}

func (r *confRecorder) Skipf(format string, args ...any) {
	r.mu.Lock()
	r.skipped = fmt.Sprintf(format, args...)
	r.mu.Unlock()
	runtime.Goexit()
}

// failed is whether the run failed by its own verdict, as a test would have.
func (r *confRecorder) failed() bool { return len(r.errors) > 0 || r.fatal != "" }

func (r *confRecorder) logged(text string) bool {
	for _, line := range r.logs {
		if strings.Contains(line, text) {
			return true
		}
	}
	return false
}

// confPlanted is what one planted run did.
type confPlanted struct {
	rec      *confRecorder
	aborted  any // non-nil: the run itself panicked
	rows     []reportResult
	expected []confPair
	produced int // the row count on the run's summary line
}

// repoCorpus is the repository's own fetch-v1 corpus. A bare copy of go/ has
// none: the plants then skip by name, and fail instead where
// CHTYPES_REQUIRE_FIXTURES is "1" (the repository's main CI).
func repoCorpus(t *testing.T) string { return repoCorpusOf(t, "fetch-v1") }

// repoCorpusOf is the repository's corpus of one generation ("fetch-v1" or
// "fetch-v2").
func repoCorpusOf(t *testing.T, name string) string {
	t.Helper()
	dir, err := filepath.Abs(filepath.Join("..", "..", "..", "tests", "fixtures", name))
	if err == nil {
		_, err = os.Stat(filepath.Join(dir, "cases.json"))
	}
	if err != nil {
		if os.Getenv("CHTYPES_REQUIRE_FIXTURES") == "1" {
			t.Fatalf("CHTYPES_REQUIRE_FIXTURES=1 and the %s corpus is absent: %v", name, err)
		}
		t.Skipf("the %s corpus is absent (%v); this plant did not run", name, err)
	}
	return dir
}

// runPlanted runs runCorpus over the repository's v1 corpus on the file
// transport alone, with in's plant, and reads back what the run did.
func runPlanted(t *testing.T, in confInputs) confPlanted {
	t.Helper()
	return runPlantedOn(t, plantSpec{}, in)
}

// plantSpec says which generation a planted run is under and which transports
// it runs; the zero value is the v1 corpus on the file transport.
type plantSpec struct {
	v2         bool
	transports []string
}

// runPlantedOn is runPlanted under spec: the production generation-2 contract
// for a v2 plant, and the transports the spec names (with the fixture server
// started where http is one).
func runPlantedOn(t *testing.T, spec plantSpec, in confInputs) confPlanted {
	t.Helper()
	run := confRun{channel: "v1"}
	if spec.v2 {
		defer UseProdV2ForTests()()
		run = confRun{channel: ProdV2Name, subroot: ProdV2CacheDir}
	}
	if in.fixturesDir == "" {
		if spec.v2 {
			in.fixturesDir = repoCorpusOf(t, "fetch-v2")
		} else {
			in.fixturesDir = repoCorpus(t)
		}
	}
	in.reportPath = filepath.Join(t.TempDir(), "report.json")
	in.notRun = map[string]string{"http": confNotSelected, "https": confNotSelected, "registry": confNotSelected}
	transports := spec.transports
	if len(transports) == 0 {
		transports = []string{"file"}
	}
	for _, name := range transports {
		delete(in.notRun, name)
	}
	out := confPlanted{rec: &confRecorder{T: t}, produced: -1}

	raw, err := os.ReadFile(filepath.Join(in.fixturesDir, "cases.json"))
	if err != nil {
		t.Fatalf("reading the corpus: %v", err)
	}
	var cf casesFile
	if err := decodeCorpus(raw, &cf); err != nil {
		// A corpus the run itself will refuse: there are no pairs to expect.
		cf = casesFile{}
	}
	if out.expected, err = expectedPairs(cf.Cases, in.notRun); err != nil {
		t.Fatalf("%v", err)
	}

	done := make(chan struct{})
	go func() {
		defer close(done)
		defer func() { out.aborted = recover() }()
		runCorpus(out.rec, run, in)
	}()
	<-done

	if data, err := os.ReadFile(in.reportPath); err == nil {
		var report confReport
		if err := json.Unmarshal(data, &report); err != nil {
			t.Fatalf("the run's report is not JSON: %v", err)
		}
		out.rows = report.Results
	}
	for _, line := range out.rec.logs {
		var cases int
		if _, err := fmt.Sscanf(line, run.channel+" conformance: %d result(s) over %d case(s)", &out.produced, &cases); err == nil {
			break
		}
	}
	return out
}

// A pair that panics reads FAIL: the run fails, the pair's row names what was
// raised, and the pairs after it still run and have their rows.
func plantPanicIsAFailRow(t *testing.T) {
	const message = "planted by plant-panic-is-a-fail-row"
	calls, raised := 0, false
	run := runPlanted(t, confInputs{
		runCase: func(ct confT, fixturesDir, subroot string, port, port2 int, registryBase string, c confCase, transport string) reportResult {
			calls++
			if calls == 2 { // not the first pair: one before it has passed
				raised = true
				panic(message)
			}
			return runOneCase(ct, fixturesDir, subroot, port, port2, registryBase, c, transport)
		},
	})

	if !raised {
		t.Fatalf("the plant did not happen: %d pair(s) ran, never a second", calls)
	}
	if run.aborted != nil {
		t.Fatalf("NOT CAUGHT: the run aborted on the planted panic and recorded no row: %v", run.aborted)
	}
	if !run.rec.failed() {
		t.Fatalf("NOT CAUGHT: the run passed with the planted panic in it")
	}
	at := -1
	for i, r := range run.rows {
		if strings.Contains(r.Detail, message) {
			if at >= 0 {
				t.Fatalf("more than one row names the planted panic")
			}
			at = i
		}
	}
	if at < 0 {
		t.Fatalf("NOT CAUGHT: no row names the planted panic (the run failed with %q, %q)", run.rec.fatal, run.rec.errors)
	}
	row := run.rows[at]
	if row.Verdict != "fail" || !strings.Contains(row.Detail, "panicked") {
		t.Fatalf("the planted pair's row is %q %q, want a fail that says it panicked", row.Verdict, row.Detail)
	}
	// The run went on: every expected pair has its row, and each pair after the
	// planted one passed, as it does with nothing planted.
	if len(run.rows) != len(run.expected) || run.produced != len(run.expected) {
		t.Fatalf("the run has %d row(s) and reported %d, want %d", len(run.rows), run.produced, len(run.expected))
	}
	for i, r := range run.rows {
		if (confPair{r.ID, r.Transport}) != run.expected[i] {
			t.Fatalf("row %d is %s [%s], want %s [%s]", i, r.ID, r.Transport, run.expected[i].id, run.expected[i].transport)
		}
		if i > at && r.Verdict != "pass" {
			t.Fatalf("%s [%s], after the planted pair, did not pass: %s", r.ID, r.Transport, r.Detail)
		}
	}
	if after := len(run.rows) - at - 1; after <= 100 {
		t.Fatalf("only %d pair(s) ran after the planted one", after)
	}
	want := fmt.Sprintf("%s [%s]: %s", row.ID, row.Transport, row.Detail)
	if len(run.rec.errors) != 1 || run.rec.errors[0] != want {
		t.Fatalf("the run failed with %q, want exactly %q", run.rec.errors, want)
	}
	if !run.rec.logged("v1 conformance verdict: FAIL") {
		t.Fatalf("the run failed and its verdict line does not say so: %q", run.rec.logs)
	}
}

// A run that loses a row fails, names the pair with no row, and cannot leave a
// shorter report that reads as a pass.
func plantDroppedRowFailsTheRun(t *testing.T) {
	kept := 0
	var dropped []confPair
	run := runPlanted(t, confInputs{
		keepRow: func(r reportResult) bool {
			if kept == 1 && len(dropped) == 0 { // the second row the run produces
				dropped = append(dropped, confPair{r.ID, r.Transport})
				return false
			}
			kept++
			return true
		},
	})

	if len(dropped) != 1 {
		t.Fatalf("the plant did not happen: no row was dropped")
	}
	if run.aborted != nil {
		t.Fatalf("the run aborted, so the plant cannot be judged: %v", run.aborted)
	}
	if run.produced != len(run.expected)-1 {
		t.Fatalf("the plant did not happen: the run produced %d row(s) of %d", run.produced, len(run.expected))
	}
	if !run.rec.failed() {
		t.Fatalf("NOT CAUGHT: a run that lost a row passed")
	}
	named := false
	for _, e := range run.rec.errors {
		if strings.Contains(e, "missing: "+namePairs(dropped)) {
			named = true
		}
	}
	if !named {
		t.Fatalf("NOT CAUGHT: the run failed without naming the missing pair: %q %q", run.rec.fatal, run.rec.errors)
	}
	// The report holds the pair as a FAIL row, so it is no shorter than the run.
	var ofPair []reportResult
	for _, r := range run.rows {
		if (confPair{r.ID, r.Transport}) == dropped[0] {
			ofPair = append(ofPair, r)
		}
	}
	if len(ofPair) != 1 || ofPair[0].Verdict != "fail" || !strings.HasPrefix(ofPair[0].Detail, "no result") {
		t.Fatalf("the report's row(s) for the dropped pair: %+v, want one fail that says no result", ofPair)
	}
	if len(run.rows) != len(run.expected) {
		t.Fatalf("the report has %d row(s), want %d", len(run.rows), len(run.expected))
	}
	if !run.rec.logged("v1 conformance verdict: FAIL") || !run.rec.logged(" 1 missing,") {
		t.Fatalf("the run failed and its verdict line does not say so: %q", run.rec.logs)
	}
}

// plantCorpus is the first n cases of the repository's corpus as a corpus of
// its own, in a temporary directory: those cases after edit has had them, and
// every other entry of the corpus linked beside them.
func plantCorpus(t *testing.T, n int, edit func(cases []any)) string {
	t.Helper()
	src := repoCorpus(t)
	raw, err := os.ReadFile(filepath.Join(src, "cases.json"))
	if err != nil {
		t.Fatalf("reading the corpus: %v", err)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parsing the corpus: %v", err)
	}
	cases, _ := doc["cases"].([]any)
	if len(cases) < n {
		t.Fatalf("the corpus has %d case(s), fewer than the %d this plant runs", len(cases), n)
	}
	cases = cases[:n]
	edit(cases)
	doc["cases"] = cases
	out, err := json.Marshal(doc)
	if err != nil {
		t.Fatalf("writing the plant's corpus: %v", err)
	}
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "cases.json"), out, 0o644); err != nil {
		t.Fatalf("writing the plant's corpus: %v", err)
	}
	entries, err := os.ReadDir(src)
	if err != nil {
		t.Fatalf("reading the corpus: %v", err)
	}
	for _, e := range entries {
		if e.Name() == "cases.json" {
			continue
		}
		if err := os.Symlink(filepath.Join(src, e.Name()), filepath.Join(dir, e.Name())); err != nil {
			t.Fatalf("linking the corpus: %v", err)
		}
	}
	return dir
}

// A pair runs in its case's environment and in nothing else of that namespace.
// With two stray variables in the process environment, and one case given a
// variable of its own: no pair sees a stray one, only that case's pair sees its
// variable, the strays are back when the run ends, and no verdict moves.
func plantCaseEnvironment(t *testing.T) {
	const cases, withEnv, own = 26, 1, "set-for-one-pair"
	stray := map[string]string{EnvAllowUnsignedName: "1", EnvTrustedKeysName: strings.Repeat("0", 64)}
	for name, value := range stray {
		t.Setenv(name, value)
	}
	if _, held := os.LookupEnv(EnvTokenName); held {
		// the variable this plant gives one case must start unset here
		t.Setenv(EnvTokenName, "")
		if err := os.Unsetenv(EnvTokenName); err != nil {
			t.Fatalf("unsetting %s: %v", EnvTokenName, err)
		}
	}
	var ownCase string
	dir := plantCorpus(t, cases, func(list []any) {
		c, _ := list[withEnv].(map[string]any)
		ownCase, _ = c["id"].(string)
		c["env"] = map[string]any{EnvTokenName: own}
	})

	type seen struct {
		pair  confPair
		stray []string
		own   string
	}
	var saw []seen
	run := runPlanted(t, confInputs{
		fixturesDir: dir,
		runCase: func(ct confT, fixturesDir, subroot string, port, port2 int, registryBase string, c confCase, transport string) reportResult {
			now := seen{pair: confPair{c.ID, transport}, own: os.Getenv(EnvTokenName)}
			for _, name := range sortedKeys(stray) {
				if value, held := os.LookupEnv(name); held {
					now.stray = append(now.stray, name+"="+value)
				}
			}
			saw = append(saw, now)
			return runOneCase(ct, fixturesDir, subroot, port, port2, registryBase, c, transport)
		},
	})

	// The plant happened: the strays were in the process environment around
	// the run, and the run reached pairs before and after the case with a
	// variable of its own.
	for name, value := range stray {
		if got, held := os.LookupEnv(name); !held || got != value {
			t.Fatalf("%s is %q (set: %v) after the run, want %q: the run did not put the environment back", name, got, held, value)
		}
	}
	if got, held := os.LookupEnv(EnvTokenName); held {
		t.Fatalf("NOT HELD: %s=%q is still set after the run: a case's variable outlived its case", EnvTokenName, got)
	}
	if run.aborted != nil {
		t.Fatalf("the run aborted, so the plant cannot be judged: %v", run.aborted)
	}
	if len(saw) != len(run.expected) || len(saw) < 20 {
		t.Fatalf("the plant did not happen: %d pair(s) ran of %d expected", len(saw), len(run.expected))
	}
	ownPairs := 0
	for _, s := range saw {
		if len(s.stray) > 0 {
			t.Fatalf("NOT HELD: %s [%s] ran with %v in its environment", s.pair.id, s.pair.transport, s.stray)
		}
		switch {
		case s.pair.id == ownCase && s.own == own:
			ownPairs++
		case s.pair.id == ownCase:
			t.Fatalf("NOT HELD: %s [%s] ran with %s=%q, want the case's own %q", s.pair.id, s.pair.transport, EnvTokenName, s.own, own)
		case s.own != "":
			t.Fatalf("NOT HELD: %s [%s] ran with %s=%q, which belongs to %s", s.pair.id, s.pair.transport, EnvTokenName, s.own, ownCase)
		}
	}
	if ownPairs != 1 {
		t.Fatalf("the plant did not happen: %d pair(s) of %s ran, want 1", ownPairs, ownCase)
	}
	// No verdict moved: every pair has its row, and every row passes.
	if run.rec.failed() {
		t.Fatalf("NOT HELD: the run failed with the stray variables set: %q %q", run.rec.fatal, run.rec.errors)
	}
	if len(run.rows) != len(run.expected) {
		t.Fatalf("the report has %d row(s), want %d", len(run.rows), len(run.expected))
	}
	for i, r := range run.rows {
		if (confPair{r.ID, r.Transport}) != run.expected[i] || r.Verdict != "pass" {
			t.Fatalf("row %d is %s [%s] %s: %s", i, r.ID, r.Transport, r.Verdict, r.Detail)
		}
	}
}

// plantCorpusOf is the named cases of one of the repository's corpora as a
// corpus of its own, in a temporary directory: those cases after edit has had
// them (it may be nil), the http scripts named in scripts after their edit, and
// every other entry of the corpus linked beside them.
func plantCorpusOf(t *testing.T, src string, ids []string, edit func(c map[string]any), scripts map[string]func(script map[string]any)) string {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(src, "cases.json"))
	if err != nil {
		t.Fatalf("reading the corpus: %v", err)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parsing the corpus: %v", err)
	}
	all, _ := doc["cases"].([]any)
	var picked []any
	for _, id := range ids {
		for _, v := range all {
			if c, _ := v.(map[string]any); c["id"] == id {
				if edit != nil {
					edit(c)
				}
				picked = append(picked, c)
			}
		}
	}
	if len(picked) != len(ids) {
		t.Fatalf("the corpus names %d of the %d case(s) %v this plant runs", len(picked), len(ids), ids)
	}
	doc["cases"] = picked
	out, err := json.Marshal(doc)
	if err != nil {
		t.Fatalf("writing the plant's corpus: %v", err)
	}
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "cases.json"), out, 0o644); err != nil {
		t.Fatalf("writing the plant's corpus: %v", err)
	}
	entries, err := os.ReadDir(src)
	if err != nil {
		t.Fatalf("reading the corpus: %v", err)
	}
	for _, e := range entries {
		if e.Name() == "cases.json" || (e.Name() == "http" && len(scripts) > 0) {
			continue
		}
		if err := os.Symlink(filepath.Join(src, e.Name()), filepath.Join(dir, e.Name())); err != nil {
			t.Fatalf("linking the corpus: %v", err)
		}
	}
	if len(scripts) > 0 {
		httpDir := filepath.Join(dir, "http")
		if err := os.Mkdir(httpDir, 0o755); err != nil {
			t.Fatalf("writing the plant's scripts: %v", err)
		}
		files, err := os.ReadDir(filepath.Join(src, "http"))
		if err != nil {
			t.Fatalf("reading the corpus's scripts: %v", err)
		}
		for _, f := range files {
			from := filepath.Join(src, "http", f.Name())
			id := strings.TrimSuffix(f.Name(), ".json")
			if edit, planted := scripts[id]; planted {
				b, err := os.ReadFile(from)
				if err != nil {
					t.Fatalf("reading %s: %v", from, err)
				}
				var script map[string]any
				if err := json.Unmarshal(b, &script); err != nil {
					t.Fatalf("parsing %s: %v", from, err)
				}
				edit(script)
				if b, err = json.Marshal(script); err != nil {
					t.Fatalf("writing the plant's script: %v", err)
				}
				if err := os.WriteFile(filepath.Join(httpDir, f.Name()), b, 0o644); err != nil {
					t.Fatalf("writing the plant's script: %v", err)
				}
				delete(scripts, id)
				continue
			}
			if err := os.Symlink(from, filepath.Join(httpDir, f.Name())); err != nil {
				t.Fatalf("linking the corpus's scripts: %v", err)
			}
		}
		if len(scripts) > 0 {
			t.Fatalf("the corpus has no http script for %v", scripts)
		}
	}
	return dir
}

// expectPlanted is how a plant of one pair is judged. The unplanted run, the
// same pair with nothing planted, must pass: no failure, every expected pair
// with a passing row. The planted run must fail, and its failure (a pair's
// row, or what ended the run) must contain want. A planted run that did not
// fail, or failed some other way, is not caught.
type plantedPair struct {
	spec    plantSpec
	src     string // the corpus planted from (the repository's, by default)
	ids     []string
	edit    func(c map[string]any) // the plant, on each picked case
	scripts map[string]func(map[string]any)
	want    string
	before  func() func() // sets up the plant's process-wide state; returns its undo
}

func (p plantedPair) run(t *testing.T) {
	t.Helper()
	src := p.src
	if src == "" {
		if p.spec.v2 {
			src = repoCorpusOf(t, "fetch-v2")
		} else {
			src = repoCorpus(t)
		}
	}
	plantScripts := func() map[string]func(map[string]any) {
		out := map[string]func(map[string]any){}
		for id, f := range p.scripts {
			out[id] = f
		}
		return out
	}

	// Unplanted: the same cases, nothing edited.
	control := runPlantedOn(t, p.spec, confInputs{fixturesDir: plantCorpusOf(t, src, p.ids, nil, nil)})
	if control.aborted != nil || control.rec.failed() || len(control.rows) != len(p.ids)*len(p.transports()) {
		t.Fatalf("the unplanted run does not pass (aborted %v, failed %q %q, %d row(s)): %v", control.aborted, control.rec.fatal, control.rec.errors, len(control.rows), p.ids)
	}
	for _, r := range control.rows {
		if r.Verdict != "pass" {
			t.Fatalf("the unplanted run's %s [%s] did not pass: %s", r.ID, r.Transport, r.Detail)
		}
	}

	// Planted.
	if p.before != nil {
		defer p.before()()
	}
	scripts := plantScripts()
	if len(scripts) == 0 {
		scripts = nil
	}
	run := runPlantedOn(t, p.spec, confInputs{fixturesDir: plantCorpusOf(t, src, p.ids, p.edit, scripts)})
	if run.aborted != nil {
		t.Fatalf("the run aborted, so the plant cannot be judged: %v", run.aborted)
	}
	if !run.rec.failed() {
		t.Fatalf("NOT CAUGHT: the run passed with the plant in it")
	}
	text := run.rec.fatal + "\n" + strings.Join(run.rec.errors, "\n")
	if !strings.Contains(text, p.want) {
		t.Fatalf("NOT CAUGHT: the run failed, but not with %q: %q %q", p.want, run.rec.fatal, run.rec.errors)
	}
	t.Logf("caught: %s", p.want)
}

func (p plantedPair) transports() []string {
	if len(p.spec.transports) == 0 {
		return []string{"file"}
	}
	return p.spec.transports
}

// setExpect returns an edit that sets one key of a case's expect.
func setExpect(key string, value any) func(c map[string]any) {
	return func(c map[string]any) {
		expect, _ := c["expect"].(map[string]any)
		expect[key] = value
	}
}

// A redirect the binding does not follow is a failure: the planted script
// answers the request that should have been redirected with the tree's own
// response, so the second origin is never asked.
func plantRedirectNotFollowed(t *testing.T) {
	const id = "redirect-cross-origin-drops-auth"
	plantedPair{
		spec: plantSpec{transports: []string{"http"}},
		ids:  []string{id},
		scripts: map[string]func(map[string]any){id: func(script map[string]any) {
			routes, _ := script["routes"].([]any)
			route, _ := routes[0].(map[string]any)
			route["responses"] = []any{map[string]any{"from_tree": true}}
		}},
		want: "redirect not followed: no request logged on the second origin for /v2/s-" + id + "/chtypes/v1/manifests/26.12",
	}.run(t)
}

// A key the runner does not implement refuses the corpus, before any pair.
func plantUnknownKeyInExpect(t *testing.T) {
	plantedPair{
		ids:  []string{"line-ok"},
		edit: setExpect("planted_unknown", true),
		want: `unknown field "planted_unknown"`,
	}.run(t)
}

func plantUnknownKeyInRequests(t *testing.T) {
	plantedPair{
		ids: []string{"line-ok"},
		edit: func(c map[string]any) {
			expect, _ := c["expect"].(map[string]any)
			requests, _ := expect["requests"].(map[string]any)
			requests["planted_unknown"] = true
		},
		want: `unknown field "planted_unknown"`,
	}.run(t)
}

// A call that writes into a system directory fails: the directory is read-only
// to it. The plant is the write, made at the call's own point.
func plantSystemDirWritten(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permissions do not bind the superuser; this plant did not run")
	}
	plantedPair{
		ids: []string{"system-dir-readonly"},
		before: func() func() {
			confSystemDirProbe = func(dirs []string) error {
				return os.WriteFile(filepath.Join(dirs[0], "planted"), []byte("x"), 0o644)
			}
			return func() { confSystemDirProbe = nil }
		},
		want: "permission denied",
	}.run(t)
}

// A request pattern outside the four forms fails the pair, though the pair
// makes no request.
func plantUnparseableRequestPattern(t *testing.T) {
	plantedPair{
		ids: []string{"spelling-refused"},
		edit: func(c map[string]any) {
			expect, _ := c["expect"].(map[string]any)
			requests, _ := expect["requests"].(map[string]any)
			requests["none_matching"] = []any{"GET .*/manifests/(26"}
		},
		want: `unparseable request pattern "GET .*/manifests/(26"`,
	}.run(t)
}

// Warnings are judged on a call that fails as expected, not only on one that
// succeeds.
func plantWarningsOnExpectedFailure(t *testing.T) {
	plantedPair{
		spec: plantSpec{v2: true},
		ids:  []string{"open-warm-revoked"},
		edit: setExpect("warnings", []any{"planted-warning"}),
		want: `do not contain a warning matching "planted-warning"`,
	}.run(t)
}

// A check_installed that fails contributes no warnings: the plant has it
// return one beside its own error, and a case that expects that warning must
// not see it.
func plantFailedCheckInstalledWarnings(t *testing.T) {
	plantedPair{
		spec: plantSpec{v2: true},
		ids:  []string{"open-revoked-record"},
		edit: setExpect("warnings", []any{"planted-warning"}),
		before: func() func() {
			confCheckInstalled = func(ctx context.Context, res *Resolved, opts *Options) ([]string, error) {
				w, err := CheckInstalled(ctx, res, opts)
				return append(w, "planted-warning"), err
			}
			return func() { confCheckInstalled = CheckInstalled }
		},
		want: `do not contain a warning matching "planted-warning"`,
	}.run(t)
}

// A line a case expects and its call never prints fails the row.
func plantNoticeNotPrinted(t *testing.T) {
	plantedPair{
		ids:  []string{"line-ok"},
		edit: setExpect("notices", []any{"planted notice"}),
		want: `printed [], want ["planted notice"]`,
	}.run(t)
}

// A line the fetch layer prints and the case does not expect fails the row, on
// a call that succeeds as on one that is refused: here the plant prints one
// before the call, through the fetch layer's own printer.
func plantNoticeNotExpected(t *testing.T) {
	for _, id := range []string{"line-ok", "no-bundle"} {
		plantedPair{
			ids: []string{id},
			before: func() func() {
				confBeforeCall = func() { warnIgnored("a planted setting") }
				return func() { confBeforeCall = nil }
			},
			want: `printed ["chtypes: WARNING: a planted setting is set and IGNORED`,
		}.run(t)
	}
}

// strayChild has a process of its own print, on the standard error it inherits.
func strayChild() {
	cmd := exec.CommandContext(context.Background(), "sh", "-c", "echo a stray line >&2")
	cmd.Stderr = os.Stderr
	if err := cmd.Run(); err != nil {
		panic(err)
	}
}

// A line that does not go through the fetch layer's own printer fails the row
// too, whatever printed it, on standard error or standard output.
func plantStrayPrint(t *testing.T) {
	for _, stray := range []struct {
		name  string
		print func()
		want  string
	}{
		{"fmt to os.Stderr", func() { fmt.Fprintln(os.Stderr, "a stray line") }, `printed ["a stray line"], want []`},
		{"a stream kept from before", func() { fmt.Fprintln(processStderr, "a stray line") }, `printed ["a stray line"], want []`},
		{"no newline", func() { fmt.Fprint(os.Stderr, "a stray line") }, `printed ["a stray line (with no newline at its end)"], want []`},
		{"a carriage return", func() { fmt.Fprint(os.Stderr, "a stray line\r\n") }, `printed ["a stray line\r"], want []`},
		{"a child process", strayChild, `printed ["a stray line"], want []`},
		{"log", func() { log.Print("a stray line") }, `a stray line"], want []`},
		{"the println builtin", func() { println("a stray line") }, `printed ["a stray line"], want []`},
		{"fmt to standard output", func() { fmt.Println("a stray line") }, `printed on standard output "a stray line\n", want nothing`},
	} {
		// Also with os.Stderr set to os.Stdout around the run, as `go test
		// -json` has it, so this plant says the same however it is run.
		for _, aliased := range []bool{false, true} {
			t.Logf("%s (os.Stderr set to os.Stdout: %t)", stray.name, aliased)
			plantedPair{
				ids: []string{"line-ok"},
				before: func() func() {
					confBeforeCall = stray.print
					stderr := os.Stderr
					if aliased {
						os.Stderr = os.Stdout
					}
					return func() { confBeforeCall, os.Stderr = nil, stderr }
				},
				want: stray.want,
			}.run(t)
		}
	}
}

// request.calls makes the call that many times and counts every call's
// warnings: a case whose one call returns one warning returns two in two calls.
func plantCallsAreMade(t *testing.T) {
	plantedPair{
		ids: []string{"no-bundle-allow-unsigned"},
		edit: func(c map[string]any) {
			request, _ := c["request"].(map[string]any)
			request["calls"] = 2
			setExpect("warnings_max", 1)(c)
		},
		want: "2 warnings, want at most 1",
	}.run(t)
}

// A warning the first call returns and the last does not fails the row: a
// result says how it was taken every time, not once per process.
func plantWarningOnlyOnce(t *testing.T) {
	plantedPair{
		ids: []string{"no-bundle-allow-unsigned"},
		edit: func(c map[string]any) {
			request, _ := c["request"].(map[string]any)
			request["calls"] = 2
			setExpect("warnings_max", 2)(c)
		},
		before: func() func() {
			warned := false
			confEnsure = func(ctx context.Context, req Request, opts *Options) (*Resolved, error) {
				resolved, err := Ensure(ctx, req, opts)
				if err == nil && warned {
					resolved.Warnings = nil
				}
				warned = true
				return resolved, err
			}
			return func() { confEnsure = Ensure }
		},
		want: "warnings [] do not contain a warning matching",
	}.run(t)
}

// request.calls on a call the runner does not repeat is a corpus error.
func plantCallsOnAListing(t *testing.T) {
	plantedPair{
		ids: []string{"list-tags-empty-repository"},
		edit: func(c map[string]any) {
			request, _ := c["request"].(map[string]any)
			request["calls"] = 2
		},
		want: "request.calls is 2 on a list-tags call",
	}.run(t)
}

// A call that writes fails a case that asks it to leave everything as it was.
func plantTouched(t *testing.T) {
	plantedPair{
		ids:  []string{"line-ok"},
		edit: setExpect("untouched", true),
		want: "untouched: the call changed ",
	}.run(t)
	// A name, a content, a mode, a link's target and an entry that goes are
	// each seen, and an unchanged tree has no difference.
	dir := t.TempDir()
	file, link := filepath.Join(dir, "file"), filepath.Join(dir, "link")
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(os.WriteFile(file, []byte("a"), 0o600))
	must(os.Symlink("file", link))
	take := func() map[string]string {
		trees, err := snapshotTrees([]string{dir})
		must(err)
		return trees[0]
	}
	before := take()
	if d := treeDifference(before, take()); d != "" {
		t.Fatalf("an unchanged tree differs: %s", d)
	}
	for _, step := range []struct {
		name string
		do   func() error
	}{
		{"content", func() error { return os.WriteFile(file, []byte("b"), 0o600) }},
		{"mode", func() error { return os.Chmod(file, 0o400) }},
		{"new entry", func() error { return os.Mkdir(filepath.Join(dir, "new"), 0o700) }},
		{"link", func() error { return errors.Join(os.Remove(link), os.Symlink("new", link)) }},
		{"entry gone", func() error { return os.Remove(link) }},
	} {
		must(step.do())
		after := take()
		if treeDifference(before, after) == "" {
			t.Fatalf("NOT CAUGHT: %s", step.name)
		}
		before = after
	}
}

// A call that makes a directory two folders above its cache fails a case that
// asks nothing about it.
func plantWroteOutside(t *testing.T) {
	plantedPair{
		ids: []string{"line-ok"},
		before: func() func() {
			confInCache = func(cacheDir string) {
				if err := os.Mkdir(filepath.Join(cacheDir, "..", "..", "checked-names-outside"), 0o755); err != nil {
					t.Error(err)
				}
			}
			return func() { confInCache = nil }
		},
		want: "wrote outside the cache: " + filepath.Join("a", "checked-names-outside"),
	}.run(t)
}

// A failure that carries a code, and one that is only an error, are not the
// refusal of a request that `code: null` asks for.
// The runner leaves out the line about its own trust list alone, and takes a
// refused trust list only by its whole text.
func plantTrustListRules(t *testing.T) {
	fixturesDir := repoCorpusOf(t, "fetch-v2")
	own := ownTrustLines(t, "v2", fixturesDir, "listed", "release", "test")
	if len(own) != 1 || !strings.Contains(own[0], corpusKeyID(t, "fetch-v2")) {
		t.Fatalf("the harness's own lines are %q, want one, for its own list alone", own)
	}
	if v1 := ownTrustLines(t, "v1", fixturesDir, "test"); v1 != nil {
		t.Fatalf("the v1 contract prints no such line, and the harness leaves out %q", v1)
	}
	if got, want := withoutLines(own[0]+"\n"+own[0]+" more\n", own), own[0]+" more\n"; got != want {
		t.Fatalf("NOT CAUGHT: left %q, want %q", got, want)
	}
	want := TextTrustNoDefault
	other := "a spelling is refused"
	if !isTrustListText(&want) || isTrustListText(&other) || isTrustListText(nil) || !isTrustListError(errors.New(want), want) {
		t.Fatal("the shared text is not taken as a refused trust list, or another text is")
	}
	for name, err := range map[string]error{
		"a longer text":     errors.New(want + " more"),
		"a wrapped text":    fmt.Errorf("fetch: %w", errors.New(want)),
		"an error's code":   newError(CodeArtifactUntrusted, "", "", "", nil, "%s", want),
		"another list text": errors.New("chtypes: " + TextTrustListOption + ": entry 1: planted"),
	} {
		if isTrustListError(err, want) {
			t.Errorf("NOT CAUGHT: %s read as the refused trust list", name)
		}
	}
}

func plantNotAUsageError(t *testing.T) {
	plantedPair{
		ids:  []string{"tampered-layer"},
		edit: setExpect("code", nil),
		want: "expected a usage error, got: ",
	}.run(t)
	if isUsageError(errors.New("an error of its own")) {
		t.Fatal("NOT CAUGHT: an error with no code read as a usage error")
	}
}

// A version or a build expected of a listing is a corpus error: the call
// returns neither.
func plantVersionOnAListing(t *testing.T) {
	plantedPair{
		ids:  []string{"list-tags-empty-repository"},
		edit: setExpect("version", "26.8"),
		want: "expect.version is set on a list-tags call, which returns no version",
	}.run(t)
}

func plantBuildOnAListing(t *testing.T) {
	plantedPair{
		ids:  []string{"list-tags-empty-repository"},
		edit: setExpect("build", "20261001.183455"),
		want: "expect.build is set on a list-tags call, which returns no build",
	}.run(t)
}

// A case whose call returns a build and that does not say who signed it fails
// by name, for each of the three calls that return one: an absent member is
// never read as null.
func plantSignerMissing(t *testing.T) {
	for _, p := range []plantedPair{
		{ids: []string{"line-ok"}},
		{ids: []string{"no-bundle-allow-unsigned"}},
		{ids: []string{"resolve-installed-cache-record-canonical"}},
		{spec: plantSpec{v2: true}, ids: []string{"open-warm-offline-zero"}},
	} {
		p.edit = func(c map[string]any) {
			expect, _ := c["expect"].(map[string]any)
			delete(expect, "signed_by")
		}
		p.want = "expect.signed_by is missing on a case whose call returns a build"
		p.run(t)
	}
}

// A signer on a case whose call returns no build could never be judged.
func plantSignerOnARefusal(t *testing.T) {
	plantedPair{
		ids:  []string{"no-bundle"},
		edit: setExpect("signed_by", nil),
		want: "expect.signed_by is set on a case whose call returns no build",
	}.run(t)
	plantedPair{
		ids:  []string{"list-tags-empty-repository"},
		edit: setExpect("record_signed_by", nil),
		want: "expect.record_signed_by is set on a case whose call returns no build",
	}.run(t)
}

// Two signers no build of these cases has: plantedSigner is no key's id, and
// the fixture key's id is wrong for a build nothing signed.
const plantedSigner = "0000000000000000"

// corpusKeyID is the id of a corpus's own test key.
func corpusKeyID(t *testing.T, corpus string) string {
	t.Helper()
	return keyIDOfHex(t, confKeyHex(t, repoCorpusOf(t, corpus), "test-key"))
}

// The signer a call returns with a build is judged, and null and a key id are
// never taken for each other.
func plantWrongSigner(t *testing.T) {
	key := corpusKeyID(t, "fetch-v1")
	for _, p := range []struct {
		id     string
		signer any
		want   string
	}{
		{"line-ok", plantedSigner, "the returned build's signed_by = " + key + ", want " + plantedSigner},
		{"line-ok", nil, "the returned build's signed_by = " + key + ", want null"},
		{"resolve-installed-cache-record-canonical", nil, "the returned build's signed_by = " + key + ", want null"},
		{"no-bundle-allow-unsigned", key, "the returned build's signed_by = null, want " + key},
	} {
		plantedPair{ids: []string{p.id}, edit: setExpect("signed_by", p.signer), want: p.want}.run(t)
	}
	plantedPair{
		spec: plantSpec{v2: true},
		ids:  []string{"open-warm-offline-zero"},
		edit: setExpect("signed_by", nil),
		want: "the returned build's signed_by = " + corpusKeyID(t, "fetch-v2") + ", want null",
	}.run(t)
}

// The record on disk is judged beside what the call returned.
func plantWrongRecordSigner(t *testing.T) {
	key := corpusKeyID(t, "fetch-v1")
	for _, p := range []struct {
		id     string
		signer any
		want   string
	}{
		{"line-ok", plantedSigner, "the record's signed_by = " + key + ", want " + plantedSigner},
		{"line-ok", nil, "the record's signed_by = " + key + ", want null"},
		{"no-bundle-allow-unsigned", plantedSigner, "the record's signed_by = null, want " + plantedSigner},
	} {
		plantedPair{ids: []string{p.id}, edit: setExpect("record_signed_by", p.signer), want: p.want}.run(t)
	}
}

// TestConformancePreInstallNeedsTheKey plants an installed.json that lost its
// key: `{}` and `{"installed": null}` must fail by name, while an explicit
// empty list pre-installs nothing and is valid.
func TestConformancePreInstallNeedsTheKey(t *testing.T) {
	for _, body := range []string{`{}`, `{"installed": null}`} {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "installed.json"), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
		err := preInstallFromDir(dir, nil)
		if err == nil || !strings.Contains(err.Error(), `has no "installed" key`) {
			t.Errorf("%s: want an error naming the missing key, got %v", body, err)
		}
	}
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "installed.json"), []byte(`{"installed": []}`), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := preInstallFromDir(dir, nil); err != nil {
		t.Errorf(`"installed": [] must be valid, got %v`, err)
	}
}

// TestConformanceRowCheck is the row check on its own: a missing pair, a row
// for no pair and a pair with two rows are each named, and rows that are
// exactly the pairs are not.
func TestConformanceRowCheck(t *testing.T) {
	expected := []confPair{{"a", "file"}, {"a", "http"}, {"b", "file"}}
	rows := func(pairs ...confPair) []reportResult {
		out := make([]reportResult, 0, len(pairs))
		for _, p := range pairs {
			out = append(out, reportResult{ID: p.id, Transport: p.transport, Verdict: "pass"})
		}
		return out
	}
	for _, tc := range []struct {
		name                       string
		rows                       []reportResult
		missing, extra, duplicated []confPair
	}{
		{name: "exactly the pairs", rows: rows(expected...)},
		{name: "a missing pair", rows: rows(expected[0], expected[2]), missing: []confPair{{"a", "http"}}},
		{name: "a row for no pair", rows: rows(append(expected[:3:3], confPair{"c", "file"})...), extra: []confPair{{"c", "file"}}},
		{name: "a pair with two rows", rows: rows(append(expected[:3:3], confPair{"b", "file"})...), duplicated: []confPair{{"b", "file"}}},
		{name: "no rows", missing: expected},
	} {
		missing, extra, duplicated := checkRows(expected, tc.rows)
		if !reflect.DeepEqual(missing, tc.missing) || !reflect.DeepEqual(extra, tc.extra) || !reflect.DeepEqual(duplicated, tc.duplicated) {
			t.Errorf("%s: missing %v, extra %v, duplicated %v; want %v, %v, %v", tc.name, missing, extra, duplicated, tc.missing, tc.extra, tc.duplicated)
		}
	}
	if _, err := expectedPairs([]confCase{{ID: "a", Transports: []string{"file", "file"}}}, nil); err == nil {
		t.Errorf("a corpus that names a pair twice was not refused")
	}
}

// The warnings of a signed fetch (fixtures, goldens) are counted: the plant
// says the call warns nothing, and the call's real warning fails the row.
func plantSignedFetchWarningCounted(t *testing.T) {
	for _, id := range []string{"goldens-allow-unsigned", "fixtures-allow-unsigned"} {
		t.Run(id, func(t *testing.T) {
			plantedPair{
				ids: []string{id},
				edit: func(c map[string]any) {
					expect, _ := c["expect"].(map[string]any)
					expect["warnings"] = []any{}
					expect["warnings_max"] = 0
				},
				want: "1 warnings, want at most 0",
			}.run(t)
		})
	}
}

// setAuthorization plants one expect.requests.authorization entry.
func setAuthorization(path string, value any) func(c map[string]any) {
	return func(c map[string]any) {
		expect, _ := c["expect"].(map[string]any)
		requests, _ := expect["requests"].(map[string]any)
		requests["authorization"] = []any{map[string]any{"origin": "primary", "path": path, "value": value}}
	}
}

// A request that carries another Authorization header than the case names is a
// failure: here the token is sent, and the planted case says none is.
func plantWrongAuthorization(t *testing.T) {
	const path = "/v2/s-download-token-sent/chtypes/v1/manifests/26.12"
	plantedPair{
		spec: plantSpec{transports: []string{"http"}},
		ids:  []string{"download-token-sent"},
		edit: setAuthorization(path, nil),
		want: "authorization: a request to the primary origin for " + path + ` carried Authorization "Bearer test-static-token", want no Authorization header`,
	}.run(t)
}

// A place nothing was requested from says nothing about a header, and fails.
func plantAuthorizationNeverRequested(t *testing.T) {
	const path = "/v2/s-download-token-sent/chtypes/v1/manifests/never"
	plantedPair{
		spec: plantSpec{transports: []string{"http"}},
		ids:  []string{"download-token-sent"},
		edit: setAuthorization(path, nil),
		want: "authorization: no request logged on the primary origin for " + path,
	}.run(t)
}

// Text a case excludes is looked for in the message of the failed call.
func plantContentInTheMessage(t *testing.T) {
	plantedPair{
		ids:  []string{"unsigned-config-wrong-version"},
		edit: setExpect("content_excludes", []any{"26.7.1.1"}),
		want: `content_excludes: the error message contains "26.7.1.1"`,
	}.run(t)
}

// And in every warning of a call that returned.
func plantContentInAWarning(t *testing.T) {
	plantedPair{
		ids:  []string{"config-unknown-member-allow-unsigned"},
		edit: setExpect("content_excludes", []any{"unsigned"}),
		want: `content_excludes: a warning contains "unsigned"`,
	}.run(t)
}

// plantedCause is an error whose text says nothing and which keeps a body in a
// field nobody exports.
type plantedCause struct{ body []byte }

func (*plantedCause) Error() string { return "the cause" }

// And in the error object, where neither the message nor a warning shows it.
func plantContentInTheErrorObject(t *testing.T) {
	const text = "planted-content"
	clean := newError(CodeArtifactCorrupt, "", "", "", &plantedCause{body: []byte("nothing")}, "corrupt")
	if got := checkContentExcluded([]string{text}, clean, nil); got != "" {
		t.Fatalf("the unplanted error is refused: %s", got)
	}
	planted := newError(CodeArtifactCorrupt, "", "", "", fmt.Errorf("wrapped: %w", &plantedCause{body: []byte("a " + text)}), "corrupt")
	const want = `content_excludes: the error object contains "planted-content" at error.Err.err.body`
	if got := checkContentExcluded([]string{text}, planted, nil); got != want {
		t.Fatalf("NOT CAUGHT: got %q, want %q", got, want)
	}
	t.Logf("caught: %s", want)
}
