package ocifetch

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// conformance_steps_test.go — request.steps, the registry-open driver's opens
// where each has its own request and its own expected outcome
// (docs/guides/fetch-v1.md §10, "The registry-open driver").

// confStep is one open: its request, in the case's own terms, and what it must
// do.
type confStep struct {
	Spelling               string         `json:"spelling"`
	Cache                  string         `json:"cache"`
	Bases                  []string       `json:"bases"`
	Trust                  string         `json:"trust"`
	AllowUnsigned          bool           `json:"allow_unsigned"`
	AllowRevoked           bool           `json:"allow_revoked"`
	RequireRevocationCheck bool           `json:"require_revocation_check"`
	Token                  string         `json:"token"`
	WaitS                  float64        `json:"wait_s"`
	CacheAtCheck           *string        `json:"cache_at_check"`
	Expect                 confStepExpect `json:"expect"`
}

type confStepExpect struct {
	OK              bool     `json:"ok"`
	Manifest        *string  `json:"manifest"`
	Code            *string  `json:"code"`
	MessageContains *string  `json:"message_contains"`
	Warnings        []string `json:"warnings"`
	Requests        *int     `json:"requests"`
	SecondsMax      *float64 `json:"seconds_max"`
}

// confOpened is what one open did.
type confOpened struct {
	resolved *Resolved
	err      error
	warnings []string
	requests int
	took     time.Duration
}

// confOpensMade, when set by a plant, is how many of a case's steps the driver
// makes.
var confOpensMade func(steps int) int

// checkSteps refuses a case whose steps the driver would not make one for one,
// and a deadline on a call that has none.
func checkSteps(r confRequest, kind string) string {
	if r.RevocationCheckS != nil && (kind != kindOpen || *r.RevocationCheckS <= 0) {
		return fmt.Sprintf("request.revocation_check_s is %v on a %s call", *r.RevocationCheckS, kind)
	}
	if r.RevocationRetryS != nil && (kind != kindOpen || *r.RevocationRetryS <= 0) {
		return fmt.Sprintf("request.revocation_retry_s is %v on a %s call", *r.RevocationRetryS, kind)
	}
	if r.Steps == nil {
		return ""
	}
	if kind != kindOpen || len(r.Steps) != *r.Opens {
		return fmt.Sprintf("request.steps has %d entries, and request.opens does not say so (%s)", len(r.Steps), kind)
	}
	for i, s := range r.Steps {
		if s.Expect.Requests == nil || s.Expect.Warnings == nil {
			return fmt.Sprintf("request.steps: open %d does not say its requests and its warnings", i+1)
		}
	}
	return ""
}

// shortenCheckDeadline gives the installed-build check the case's own deadline,
// after requiring the one it replaces to be the contract's.
func shortenCheckDeadline(seconds float64) (restore func(), err error) {
	contract := time.Duration(RevocationCheckSeconds * float64(time.Second))
	was := revocationCheckDeadline
	if was != contract {
		return nil, fmt.Errorf("the revocation check's deadline is %s before the case, want %s", was, contract)
	}
	revocationCheckDeadline = time.Duration(seconds * float64(time.Second))
	return func() { revocationCheckDeadline = was }, nil
}

// useCheckRetry gives the binding another time in place of
// timeouts.revocation_retry_s, and returns the one it replaces and what puts that
// back. The test file beside the variable it changes sets it (init); nil is a
// binding with no such time.
var useCheckRetry func(time.Duration) (was time.Duration, restore func())

// shortenCheckRetry gives the binding the case's own time to remember a check that
// ran into its deadline, after requiring the one it replaces to be the contract's.
func shortenCheckRetry(seconds float64) (restore func(), err error) {
	if useCheckRetry == nil {
		return nil, errors.New("request.revocation_retry_s: this binding has no timeouts.revocation_retry_s to shorten")
	}
	contract := time.Duration(RevocationRetrySeconds * float64(time.Second))
	was, restore := useCheckRetry(time.Duration(seconds * float64(time.Second)))
	if was != contract {
		restore()
		return nil, fmt.Errorf("a check that ran into its deadline is remembered for %s before the case, want %s", was, contract)
	}
	return restore, nil
}

// confTrustedKeys is the trust list request.trust names. "release" is none: the
// binding resolves its own.
func confTrustedKeys(t confT, fixturesDir, trust string) []string {
	t.Helper()
	switch trust {
	case "test":
		return []string{confKeyHex(t, fixturesDir, "test-key")}
	case "test-and-other":
		return []string{confKeyHex(t, fixturesDir, "test-key"), confKeyHex(t, fixturesDir, "other-key")}
	}
	return []string{}
}

// listsOf is every trust list a case's request names.
func listsOf(req confRequest) []string {
	trusts := []string{req.Trust}
	for _, s := range req.Steps {
		trusts = append(trusts, s.Trust)
	}
	return trusts
}

// ownTrustLines is, on a channel that says which keys a call trusts instead of
// the default ones, that line for each list of the harness's own in trusts: not
// what a case is about, so not in its expect.notices.
func ownTrustLines(t confT, channel, fixturesDir string, trusts ...string) []string {
	t.Helper()
	if channel == "v1" {
		return nil
	}
	var lines []string
	for _, trust := range trusts {
		if trust == "test" || trust == "test-and-other" {
			lines = append(lines, trustReplacedLine(t, confTrustedKeys(t, fixturesDir, trust)))
		}
	}
	return lines
}

func trustReplacedLine(t confT, keys []string) string {
	t.Helper()
	ids := make([]string, len(keys))
	for i, k := range keys {
		ids[i] = keyIDOfHex(t, k)
	}
	return strings.NewReplacer("{n}", strconv.Itoa(len(keys)), "{source}", TextTrustListOption, "{keyids}", strings.Join(ids, ", ")).
		Replace(TextWarningTrustReplaced)
}

func keyIDOfHex(t confT, key string) string {
	t.Helper()
	raw, err := hex.DecodeString(key)
	if err != nil {
		t.Fatalf("a fixture public key: %v", err)
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:8])
}

// withoutLines is text without the whole lines that are one of drop.
func withoutLines(text string, drop []string) string {
	var kept strings.Builder
	for line := range strings.SplitAfterSeq(text, "\n") {
		if whole, ended := strings.CutSuffix(line, "\n"); !ended || !slices.Contains(drop, whole) {
			kept.WriteString(line)
		}
	}
	return kept.String()
}

func confKeyHex(t confT, fixturesDir, name string) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(fixturesDir, name, "public.hex"))
	if err != nil {
		t.Fatalf("reading the fixtures' %s/public.hex: %v", name, err)
	}
	return strings.TrimSpace(string(b))
}

// openOnce is one open: the two calls a registry makes before it loads a build,
// resolve_installed then check_installed. A failed check contributes no
// warnings; the resolve's still count. between, unless nil, runs between the
// two calls.
func openOnce(ctx context.Context, spelling, platform string, opts *Options, between func() error) (out confOpened) {
	resolved, err := ResolveInstalled(Request{Spelling: spelling, Platform: platform}, platform, opts)
	if err == nil && resolved == nil {
		err = newError(CodeArtifactMissing, spelling, platform, "", nil, "no installed artifact satisfies %s", spelling)
	}
	if err == nil && between != nil {
		err = between()
	}
	if err == nil {
		out.warnings = append(out.warnings, resolved.Warnings...)
		var w []string
		if w, err = confCheckInstalled(ctx, resolved, opts); err == nil {
			out.warnings = append(out.warnings, w...)
			out.resolved = resolved
		}
	}
	out.err = err
	return out
}

// openSteps makes a case's opens in order. Each has a fresh copy of its cache in
// a directory of its own, so that what an earlier open wrote on disk answers no
// later one: only this process's memory is shared.
//
// served, over http, is how many requests the registry has logged for the case,
// and an open's requests are those logged while it ran. A binding may report one
// it never sent: its deadline passed first.
func openSteps(ctx context.Context, t confT, fixturesDir, subroot string, cacheDirs []string, c confCase, base Options, expand func(string) (string, error), served func() (int, error)) ([]confOpened, error) {
	steps := c.Request.Steps
	if confOpensMade != nil {
		steps = steps[:confOpensMade(len(steps))]
	}
	var made []confOpened
	for i, s := range steps {
		opts, err := stepOptions(t, cacheDirs[i], fixturesDir, subroot, s, base, expand)
		if err != nil {
			return nil, err
		}
		time.Sleep(time.Duration(s.WaitS * float64(time.Second)))
		before, err := served()
		if err != nil {
			return nil, err
		}
		start := time.Now()
		var between func() error
		if s.CacheAtCheck != nil {
			between = func() error { return replaceCache(fixturesDir, opts.CacheDir, subroot, *s.CacheAtCheck) }
		}
		opened := openOnce(ctx, s.Spelling, c.Request.Platform, opts, between)
		opened.took = time.Since(start)
		after, err := served()
		if err != nil {
			return nil, err
		}
		opened.requests = after - before
		made = append(made, opened)
	}
	return made, nil
}

// stepOptions is one step's options, over a fresh copy of its cache in cacheDir.
func stepOptions(t confT, cacheDir, fixturesDir, subroot string, s confStep, base Options, expand func(string) (string, error)) (*Options, error) {
	opts := base
	opts.Bases = nil
	for _, template := range s.Bases {
		b, err := expand(template)
		if err != nil {
			return nil, err
		}
		opts.Bases = append(opts.Bases, b)
	}
	opts.CacheDir = cacheDir
	if err := os.MkdirAll(cacheDir, 0o755); err != nil {
		return nil, err
	}
	if err := replaceCache(fixturesDir, opts.CacheDir, subroot, s.Cache); err != nil {
		return nil, err
	}
	opts.TrustedKeys, opts.Token = confTrustedKeys(t, fixturesDir, s.Trust), s.Token
	opts.AllowUnsigned, opts.AllowRevoked, opts.RequireRevocationCheck = s.AllowUnsigned, s.AllowRevoked, s.RequireRevocationCheck
	return &opts, nil
}

// replaceCache makes the cache directory a copy of the named layout.
func replaceCache(fixturesDir, cacheDir, subroot, name string) error {
	layoutDir := filepath.Join(cacheDir, subroot)
	if err := os.RemoveAll(layoutDir); err != nil {
		return err
	}
	if name == "empty" {
		return nil
	}
	if err := os.MkdirAll(layoutDir, 0o755); err != nil {
		return err
	}
	if err := copyDir(filepath.Join(fixturesDir, "layouts", name), layoutDir); err != nil {
		return fmt.Errorf("seeding the cache fixture %q: %w", name, err)
	}
	return nil
}

// judgeSteps compares every open with its step, and names each that differs: an
// open that was not made is one.
func judgeSteps(steps []confStep, made []confOpened) string {
	var wrong []string
	for i, s := range steps {
		if i >= len(made) {
			wrong = append(wrong, fmt.Sprintf("open %d was not made", i+1))
			continue
		}
		for _, w := range append(judgeStep(s.Expect, made[i]), saysItsToken(s.Token, made[i])...) {
			wrong = append(wrong, fmt.Sprintf("open %d: %s", i+1, w))
		}
	}
	return strings.Join(wrong, "; ")
}

// saysItsToken names each text an open gives, a warning or its error, as printed
// and as a debugger prints it, that holds the token it was called with or that
// token's SHA-256.
func saysItsToken(token string, got confOpened) (wrong []string) {
	if token == "" {
		return nil
	}
	texts := slices.Clone(got.warnings)
	if got.err != nil {
		texts = append(texts, got.err.Error(), fmt.Sprintf("%+v", got.err), fmt.Sprintf("%#v", got.err))
	}
	digest := sha256.Sum256([]byte(token))
	for _, text := range texts {
		if strings.Contains(text, token) || strings.Contains(text, hex.EncodeToString(digest[:])) {
			wrong = append(wrong, fmt.Sprintf("says its token: %q", text))
		}
	}
	return wrong
}

func orNull(s *string) string {
	if s == nil {
		return "null"
	}
	return *s
}

func judgeStep(want confStepExpect, got confOpened) (wrong []string) {
	say := func(format string, args ...any) { wrong = append(wrong, fmt.Sprintf(format, args...)) }
	switch {
	case want.OK && got.err != nil:
		say("failed with %v, want the build", got.err)
	case want.OK:
		if m := string(got.resolved.Digests.Manifest); want.Manifest == nil || m != *want.Manifest {
			say("returned %s, want %s", m, orNull(want.Manifest))
		}
	case got.err == nil:
		say("returned %s, want %s", got.resolved.Digests.Manifest, orNull(want.Code))
	default:
		var fe *FetchError
		if !errors.As(got.err, &fe) || want.Code == nil || string(fe.Code) != *want.Code {
			say("failed with %v, want %s", got.err, orNull(want.Code))
		} else if want.MessageContains == nil || !strings.Contains(got.err.Error(), *want.MessageContains) {
			say("failed with %q, want a message that contains %q", got.err.Error(), orNull(want.MessageContains))
		}
	}
	same := len(got.warnings) == len(want.Warnings)
	for i := 0; same && i < len(want.Warnings); i++ {
		same = strings.Contains(got.warnings[i], want.Warnings[i])
	}
	if !same {
		say("warned %q, want %q", got.warnings, want.Warnings)
	}
	if got.requests != *want.Requests {
		say("made %d requests, want %d", got.requests, *want.Requests)
	}
	if want.SecondsMax != nil && got.took.Seconds() > *want.SecondsMax {
		say("took %.2f s, want at most %v s", got.took.Seconds(), *want.SecondsMax)
	}
	return wrong
}

// ---- plants ----------------------------------------------------------------

// editStep returns an edit of one member of one step's expect.
func editStep(step int, key string, value any) func(c map[string]any) {
	return func(c map[string]any) {
		request, _ := c["request"].(map[string]any)
		steps, _ := request["steps"].([]any)
		s, _ := steps[step].(map[string]any)
		expect, _ := s["expect"].(map[string]any)
		expect[key] = value
	}
}

func editRequest(key string, value any) func(c map[string]any) {
	return func(c map[string]any) {
		request, _ := c["request"].(map[string]any)
		request[key] = value
	}
}

// checkInstalledAs has the driver call check_installed through wrap.
func checkInstalledAs(wrap func(ctx context.Context, res *Resolved, opts *Options) ([]string, error)) func() func() {
	return func() func() {
		confCheckInstalled = wrap
		return func() { confCheckInstalled = CheckInstalled }
	}
}

func plantSteps(t *testing.T) {
	const kept, revoked = "open-kept-same-call", "open-kept-same-call-revoked"
	for _, p := range []struct {
		name string
		pair plantedPair
	}{
		{"an open that makes another number of requests", plantedPair{ids: []string{kept}, edit: editStep(1, "requests", 1),
			want: "open 2: made 0 requests, want 1"}},
		{"an open that returns a refused build", plantedPair{ids: []string{revoked}, edit: func(c map[string]any) {
			editStep(2, "ok", false)(c)
			editStep(2, "code", "CHTYPES_ARTIFACT_REVOKED")(c)
			editStep(2, "message_contains", "revoked")(c)
		}, want: "want CHTYPES_ARTIFACT_REVOKED"}},
		{"an open that fails with another code", plantedPair{ids: []string{revoked}, edit: editStep(1, "code", "CHTYPES_SOURCE_UNREACHABLE"),
			want: "want CHTYPES_SOURCE_UNREACHABLE"}},
		{"an open that fails with another message", plantedPair{ids: []string{revoked}, edit: editStep(1, "message_contains", "planted text"),
			want: `want a message that contains "planted text"`}},
		{"an open that does not warn", plantedPair{ids: []string{kept}, edit: editStep(1, "warnings", []any{"planted"}),
			want: `open 2: warned [], want ["planted"]`}},
		{"an open that warns", plantedPair{ids: []string{kept}, before: checkInstalledAs(func(ctx context.Context, res *Resolved, opts *Options) ([]string, error) {
			w, err := CheckInstalled(ctx, res, opts)
			return append(w, "planted"), err
		}), want: `open 2: warned ["planted"], want []`}},
		{"an open that says its token", plantedPair{spec: plantSpec{transports: []string{"http"}}, ids: []string{"open-unread-token-refused"},
			before: checkInstalledAs(func(ctx context.Context, res *Resolved, opts *Options) ([]string, error) {
				w, err := CheckInstalled(ctx, res, opts)
				for i := range w {
					w[i] += " " + opts.Token
				}
				return w, err
			}), want: "open 1: says its token: "}},
		{"an open that takes too long", plantedPair{ids: []string{kept}, edit: editStep(1, "seconds_max", 0.01),
			before: checkInstalledAs(func(ctx context.Context, res *Resolved, opts *Options) ([]string, error) {
				time.Sleep(30 * time.Millisecond)
				return CheckInstalled(ctx, res, opts)
			}), want: "s, want at most 0.01 s"}},
		{"an open the driver does not make", plantedPair{ids: []string{kept}, before: func() func() {
			confOpensMade = func(n int) int { return n - 1 }
			return func() { confOpensMade = nil }
		}, want: "open 3 was not made"}},
		{"fewer opens than steps", plantedPair{ids: []string{kept}, edit: editRequest("opens", 2),
			want: "request.steps has 3 entries, and request.opens does not say so (open)"}},
		{"a key the runner does not know", plantedPair{ids: []string{kept}, edit: editStep(1, "planted_unknown", true),
			want: `unknown field "planted_unknown"`}},
		{"a request the binding does not report", plantedPair{spec: plantSpec{transports: []string{"file", "http"}}, ids: []string{kept},
			before: checkInstalledAs(func(ctx context.Context, res *Resolved, opts *Options) ([]string, error) {
				req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.Replace(opts.Bases[0], "/s-", "/v2/s-", 1)+"/planted", http.NoBody)
				if err != nil {
					return nil, err
				}
				if resp, err := http.DefaultClient.Do(req); err == nil {
					resp.Body.Close()
				}
				return CheckInstalled(ctx, res, opts)
			}), want: "open 2: made 1 requests, want 0"}},
		{"the case's deadline reaches the check", plantedPair{ids: []string{kept}, edit: editRequest("revocation_check_s", 1),
			before: checkInstalledAs(func(context.Context, *Resolved, *Options) ([]string, error) {
				return nil, fmt.Errorf("planted: the deadline is %s", revocationCheckDeadline)
			}), want: "planted: the deadline is 1s"}},
		{"a deadline that is not the contract's", plantedPair{ids: []string{kept}, edit: editRequest("revocation_check_s", 1),
			before: func() func() {
				was := revocationCheckDeadline
				revocationCheckDeadline = 7 * time.Second
				return func() { revocationCheckDeadline = was }
			}, want: "the revocation check's deadline is 7s before the case, want 5s"}},
	} {
		t.Log(p.name)
		p.pair.spec.v2 = true
		p.pair.run(t)
	}
}
