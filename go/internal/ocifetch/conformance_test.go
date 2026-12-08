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
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"runtime"
	"runtime/debug"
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
	Expect     confExpect        `json:"expect"`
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
	Spelling      string   `json:"spelling"`
	Platform      string   `json:"platform"`
	Offline       bool     `json:"offline"`
	Frozen        bool     `json:"frozen"`
	LockWrite     bool     `json:"lock_write"`
	Update        bool     `json:"update"`
	AllowUnsigned bool     `json:"allow_unsigned"`
	Trust         string   `json:"trust"`
	Bases         []string `json:"bases"`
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
	OK            bool               `json:"ok"`
	Version       *string            `json:"version"`
	Build         *string            `json:"build"`
	Manifest      *string            `json:"manifest"`
	LibrarySHA256 *string            `json:"library_sha256"`
	Code          *string            `json:"code"`
	Sleeps        []float64          `json:"sleeps"`
	Warnings      []string           `json:"warnings"`
	Requests      confRequestsExpect `json:"requests"`
	LockAfter     *string            `json:"lock_after"`
	Tags          *[]string          `json:"tags"` // a list-tags- case's listing
	RecordsIntact []string           `json:"records_intact"`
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
}

type confRequestsExpect struct {
	Max                *int     `json:"max"`
	NoneMatching       []string `json:"none_matching"`
	AuthOnSecondOrigin bool     `json:"auth_on_second_origin"`
}

type casesFile struct {
	Schema int        `json:"schema"`
	Cases  []confCase `json:"cases"`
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
	runConformance(t, confRun{envFixtures: "CHTYPES_V1_CONFORMANCE", envReport: "CHTYPES_V1_REPORT", channel: "v1"})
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
	runConformance(t, confRun{envFixtures: "CHTYPES_V2_CONFORMANCE", envReport: "CHTYPES_V2_REPORT", channel: ProdV2Name, subroot: ProdV2CacheDir})
}

// confRun is one conformance run: which corpus, which report, which channel.
type confRun struct {
	envFixtures string
	envReport   string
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
}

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

// envRegistryBase is set only by the v1-network and staging jobs: the
// registry transport is opt-in, and runs only where this names a registry.
const envRegistryBase = "CHTYPES_V1_REGISTRY_BASE"

func runConformance(t confT, run confRun) {
	fixturesDir := os.Getenv(run.envFixtures)
	if fixturesDir == "" {
		t.Skipf("%s is not set; skipping the conformance suite (docs/guides/fetch-v1.md §10)", run.envFixtures)
	}
	in := confInputs{
		fixturesDir:  fixturesDir,
		reportPath:   os.Getenv(run.envReport),
		registryBase: os.Getenv(envRegistryBase),
		notRun:       map[string]string{},
	}
	if in.registryBase == "" {
		// the v1-network job produces registry-transport results separately
		in.notRun["registry"] = envRegistryBase + " is not set"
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
	if err := strictUnmarshal(raw, &cf); err != nil {
		t.Fatalf("parsing cases.json: %v", err)
	}
	if len(cf.Cases) == 0 {
		t.Fatalf("cases.json names zero cases")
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

	// The fixture server is needed exactly when an http pair is expected. One
	// that is not found, or does not start, fails the run there.
	var port, port2 int
	if perTransport["http"] > 0 {
		var stop func()
		port, port2, stop = startFixtureServer(t, fixturesDir)
		defer stop()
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
			result := runCaseRecovered(runCase, t, fixturesDir, run.subroot, port, port2, in.registryBase, c, transport)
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
	defer applyCaseEnv(c.Env)()
	return runCase(t, fixturesDir, subroot, port, port2, registryBase, c, transport)
}

// caseEnvPrefix is the namespace of every variable the fetch layer and its
// callers read.
const caseEnvPrefix = "CHTYPES_"

// applyCaseEnv gives one pair the environment its case names, and nothing else
// of that namespace: every CHTYPES_ variable the process holds is unset, so a
// run does not depend on the shell it was started from, and then the case's env
// map is set. The returned function puts the process environment back exactly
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
		if name, value, _ := strings.Cut(kv, "="); strings.HasPrefix(name, caseEnvPrefix) {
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

// startFixtureServer starts the fixtures lane's scripted server (under
// scripts/fetch-v1/) and parses its "LISTENING <port> <port2>" line.
func startFixtureServer(t confT, fixturesDir string) (port, port2 int, stop func()) {
	t.Helper()
	scriptPath := findServerScript(t)
	cmd := exec.CommandContext(context.Background(), "python3", scriptPath, "--fixtures", fixturesDir, "--port", "0")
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
	case "registry":
		if registryBase == "" {
			return "", fmt.Errorf("registry transport requested with no CHTYPES_V1_REGISTRY_BASE set")
		}
		return strings.ReplaceAll(template, "{base}", registryBase), nil
	default:
		return "", fmt.Errorf("unknown transport %q", transport)
	}
}

// runOneCase executes c against one transport and returns its report row.
func runOneCase(t confT, fixturesDir, subroot string, port, port2 int, registryBase string, c confCase, transport string) reportResult {
	t.Helper()
	row := reportResult{ID: c.ID, Transport: transport}
	// Every case starts as a new process would: no kept revocation outcome
	// (the cases reuse manifests across cache directories).
	ResetRevocationMemoForTests()

	bases := make([]string, 0, len(c.Request.Bases))
	for _, tmpl := range c.Request.Bases {
		b, err := expandBase(tmpl, transport, fixturesDir, c.Tree, c.ID, registryBase, port, port2)
		if err != nil {
			row.Verdict, row.Detail = "fail", err.Error()
			return row
		}
		bases = append(bases, b)
	}

	cacheDir := t.TempDir()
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

	var systemDirs []string
	for _, name := range c.Setup.SystemDirs {
		sysDir := t.TempDir()
		if err := copyDir(filepath.Join(fixturesDir, "layouts", name), sysDir); err != nil {
			row.Verdict, row.Detail = "fail", fmt.Sprintf("seeding the system-dir fixture %q: %v", name, err)
			return row
		}
		systemDirs = append(systemDirs, sysDir)
	}

	trustedKeysHex := []string{}
	if c.Request.Trust == "test" {
		trustedKeysHex = []string{testKeyHexForConformance(t, fixturesDir)}
	}
	preInstallKeys, err := resolvePreInstallKeys(trustedKeysHex)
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

	if c.Setup.BeforeIndexRenameHook != nil {
		opts.HookBeforeIndexRename = indexRenameHookFor(*c.Setup.BeforeIndexRenameHook, layoutDir)
	}

	// The dev channel's alias step (docs/guides/fetch-v1.md §3), under the
	// case's fixture fingerprint; a null one leaves the v1 contract as it is.
	if fp := c.Request.OwnFingerprint; fp != nil {
		defer UseOwnFingerprintForTests(*fp)()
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
	var warnings, listedTags []string
	var resolutions []Resolution
	var pruned []Superseded
	var runErr error

	switch {
	case c.Request.Opens != nil:
		// The registry-open driver (docs/guides/fetch-v1.md §10): the two calls
		// a registry makes before it loads a build, resolve_installed then
		// check_installed, N times in one process; the last open is judged and
		// every open's warnings are counted.
		for i := 0; i < *c.Request.Opens; i++ {
			resolvedManifest, resolvedLibrarySHA256, resolvedVersion, resolvedBuild = "", "", nil, nil
			resolved, ferr := ResolveInstalled(Request{Spelling: c.Request.Spelling, Platform: c.Request.Platform}, c.Request.Platform, opts)
			if ferr == nil && resolved == nil {
				ferr = newError(CodeArtifactMissing, c.Request.Spelling, c.Request.Platform, "", nil, "no installed artifact satisfies %s", c.Request.Spelling)
			}
			if ferr == nil {
				warnings = append(warnings, resolved.Warnings...)
				var w []string
				w, ferr = CheckInstalled(ctx, resolved, opts)
				warnings = append(warnings, w...)
			}
			runErr = ferr
			if ferr == nil {
				resolvedManifest = string(resolved.Digests.Manifest)
				resolvedLibrarySHA256 = sha256FileHex(resolved.LibraryPath)
				resolvedVersion, resolvedBuild = &resolved.Version, &resolved.Build
			}
		}
	case strings.HasPrefix(c.ID, "resolve-build-"):
		// What a request resolves to on every platform, never a layer
		// (docs/guides/fetch-v1.md §10).
		resolutions, warnings, runErr = Resolve(ctx, c.Request.Spelling, opts)
	case strings.HasPrefix(c.ID, "prune-"):
		p := PruneOptions{Keep: c.Request.Prune.Keep, DryRun: c.Request.Prune.DryRun}
		if c.Request.Prune.Line != nil {
			p.Line = *c.Request.Prune.Line
		}
		pruned, runErr = Prune(opts, p)
	case strings.HasPrefix(c.ID, "goldens-"):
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
	case strings.HasPrefix(c.ID, "fixtures-"):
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
	case strings.HasPrefix(c.ID, "list-tags-"):
		// The listing (docs/guides/fetch-v1.md §10): what `chtypes list`
		// names as published, from the registry's tags/list.
		listedTags, runErr = ListTags(ctx, opts)
	case strings.HasPrefix(c.ID, "resolve-installed-"):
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
			warnings = resolved.Warnings
		}
	default:
		resolved, ferr := Ensure(ctx, Request{Spelling: c.Request.Spelling, Platform: c.Request.Platform}, opts)
		runErr = ferr
		if ferr == nil {
			resolvedManifest = string(resolved.Digests.Manifest)
			resolvedLibrarySHA256 = sha256FileHex(resolved.LibraryPath)
			resolvedVersion, resolvedBuild = &resolved.Version, &resolved.Build
			warnings = resolved.Warnings
		}
	}

	if detail := compareOutcome(c.Expect, runErr, resolvedVersion, resolvedBuild, resolvedManifest, resolvedLibrarySHA256, warnings, sleeps); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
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
	if detail := checkRequests(c.Expect.Requests, reqSnapshot, sawAuthOnSecondOrigin); detail != "" {
		row.Verdict, row.Detail = "fail", detail
		return row
	}
	// Over http, the same expectations hold for what the registry itself
	// logged (GET /_log/s-<case-id>, docs/guides/fetch-v1.md §10), which every
	// binding's runner reads: what was served, not what this process believes
	// it asked for.
	if transport == "http" {
		logged, authOnSecond, err := serverRequestLog(port, c.ID)
		if err != nil {
			row.Verdict, row.Detail = "fail", "reading the registry's request log: "+err.Error()
			return row
		}
		if detail := checkRequests(c.Expect.Requests, logged, authOnSecond); detail != "" {
			row.Verdict, row.Detail = "fail", "registry log: "+detail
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

// resolvePreInstallKeys resolves the trust list a case's installed.json
// pre-install step verifies against: the same keys Options.TrustedKeys will
// carry for the real call, falling back to the default release keys when
// none are configured (an installed.json fixture under "trust": "release"
// never occurs today, but this keeps the two trust resolutions consistent).
func resolvePreInstallKeys(hexKeys []string) ([]ed25519.PublicKey, error) {
	if len(hexKeys) > 0 {
		return parseHexKeys(hexKeys)
	}
	keys := make([]ed25519.PublicKey, 0, len(ReleaseKeys))
	for _, rk := range ReleaseKeys {
		pk, err := hexToPublicKey(rk.Ed25519Hex)
		if err != nil {
			return nil, err
		}
		keys = append(keys, pk)
	}
	return keys, nil
}

// preInstallFromDir reads dir/installed.json, if present, and verifies and
// unpacks every manifest digest it names, offline, from dir's own local
// blobs (docs/guides/fetch-v1.md §10).
func preInstallFromDir(dir string, trustedKeys []ed25519.PublicKey) error {
	data, err := os.ReadFile(filepath.Join(dir, "installed.json"))
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	var doc struct {
		Installed []string `json:"installed"`
	}
	if uerr := strictUnmarshal(data, &doc); uerr != nil {
		return fmt.Errorf("parsing %s/installed.json: %w", dir, uerr)
	}
	l := newLayout(dir, false)
	for _, digestStr := range doc.Installed {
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
	b, err := os.ReadFile(filepath.Join(fixturesDir, "test-key", "public.hex"))
	if err != nil {
		t.Fatalf("reading the fixtures' test-key/public.hex: %v", err)
	}
	return strings.TrimSpace(string(b))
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
func compareOutcome(expect confExpect, runErr error, version, build *string, manifest, librarySHA256 string, warnings []string, sleeps []time.Duration) string {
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
		for _, got := range warnings {
			if strings.Contains(got, want) {
				found = true
				break
			}
		}
		if !found {
			return fmt.Sprintf("warnings %v do not contain a warning matching %q", warnings, want)
		}
	}
	if expect.WarningsMax != nil && len(warnings) > *expect.WarningsMax {
		return fmt.Sprintf("%d warnings, want at most %d: %q", len(warnings), *expect.WarningsMax, warnings)
	}
	return ""
}

// checkRequests applies expect.requests against the observed request log
// (every request this process itself made, across every retry and
// redirect — §10's "GET /_log/s-<id>" need, served here by an OnRequest
// hook instead, which also works for the file transport, which has no such
// endpoint).
func checkRequests(expect confRequestsExpect, reqTexts []string, sawAuthOnSecondOrigin bool) string {
	if expect.Max != nil && len(reqTexts) > *expect.Max {
		return fmt.Sprintf("made %d requests, want at most %d: %v", len(reqTexts), *expect.Max, reqTexts)
	}
	for _, pattern := range expect.NoneMatching {
		for _, text := range reqTexts {
			if noneMatchingViolated(pattern, text) {
				return fmt.Sprintf("request %q matches the forbidden pattern %q", text, pattern)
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

// serverRequestLog reads one case's request log from the fixture server
// (server.py: GET /_log/s-<case-id>, never reset within a run), as
// "METHOD path" lines, and whether any request to the second origin carried
// an Authorization header.
func serverRequestLog(port int, caseID string) ([]string, bool, error) {
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/_log/s-%s", port, caseID), nil)
	if err != nil {
		return nil, false, err
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, false, fmt.Errorf("status %d", resp.StatusCode)
	}
	var entries []struct {
		Method  string            `json:"method"`
		Path    string            `json:"path"`
		Origin  string            `json:"origin"`
		Headers map[string]string `json:"headers"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&entries); err != nil {
		return nil, false, err
	}
	texts := make([]string, 0, len(entries))
	authOnSecond := false
	for _, e := range entries {
		texts = append(texts, e.Method+" "+e.Path)
		for k := range e.Headers {
			if e.Origin == "second" && strings.EqualFold(k, "Authorization") {
				authOnSecond = true
			}
		}
	}
	return texts, authOnSecond, nil
}

// noneMatchingViolated reports whether text matches pattern. Go's RE2
// engine (encoding/regexp) cannot compile a negative lookahead such as
// "GET .*/manifests/(?!sha256:)" (cases.json's one use of the shape, for
// fixtures-digest-pin-no-tag-fallback), so that one shape — "<prefix>(?!
// <negated>)" — is handled by hand: the prefix must match, and what follows
// it must not start with the negated text. Any other pattern is a plain
// RE2 regex.
func noneMatchingViolated(pattern, text string) bool {
	if idx := strings.Index(pattern, "(?!"); idx >= 0 {
		end := strings.Index(pattern[idx:], ")")
		if end < 0 {
			return false
		}
		prefix := pattern[:idx]
		negated := pattern[idx+3 : idx+end]
		re, err := regexp.Compile("^" + prefix)
		if err != nil {
			return false
		}
		loc := re.FindStringIndex(text)
		if loc == nil {
			return false
		}
		return !strings.HasPrefix(text[loc[1]:], negated)
	}
	re, err := regexp.Compile(pattern)
	if err != nil {
		return false
	}
	return re.MatchString(text)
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
func repoCorpus(t *testing.T) string {
	t.Helper()
	dir, err := filepath.Abs(filepath.Join("..", "..", "..", "tests", "fixtures", "fetch-v1"))
	if err == nil {
		_, err = os.Stat(filepath.Join(dir, "cases.json"))
	}
	if err != nil {
		if os.Getenv("CHTYPES_REQUIRE_FIXTURES") == "1" {
			t.Fatalf("CHTYPES_REQUIRE_FIXTURES=1 and the fetch-v1 corpus is absent: %v", err)
		}
		t.Skipf("the fetch-v1 corpus is absent (%v); this plant did not run", err)
	}
	return dir
}

// runPlanted runs runCorpus over the repository's v1 corpus on the file
// transport alone, with in's plant, and reads back what the run did.
func runPlanted(t *testing.T, in confInputs) confPlanted {
	t.Helper()
	if in.fixturesDir == "" {
		in.fixturesDir = repoCorpus(t)
	}
	in.reportPath = filepath.Join(t.TempDir(), "report.json")
	in.notRun = map[string]string{"http": confNotSelected, "registry": confNotSelected}
	out := confPlanted{rec: &confRecorder{T: t}, produced: -1}

	raw, err := os.ReadFile(filepath.Join(in.fixturesDir, "cases.json"))
	if err != nil {
		t.Fatalf("reading the corpus: %v", err)
	}
	var cf casesFile
	if err := strictUnmarshal(raw, &cf); err != nil {
		t.Fatalf("parsing the corpus: %v", err)
	}
	if out.expected, err = expectedPairs(cf.Cases, in.notRun); err != nil {
		t.Fatalf("%v", err)
	}

	done := make(chan struct{})
	go func() {
		defer close(done)
		defer func() { out.aborted = recover() }()
		runCorpus(out.rec, confRun{channel: "v1"}, in)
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
		if _, err := fmt.Sscanf(line, "v1 conformance: %d result(s) over %d case(s)", &out.produced, &cases); err == nil {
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
	const cases, withEnv, own = 26, 1, "set for one pair"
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
