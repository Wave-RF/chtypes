package ocifetch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// conformance_together_test.go — opens at the same time of an installed build
// (docs/guides/fetch-v1.md, "What a process keeps of a check"). The opens are
// steps of a corpus case, and the fixture server's gate holds the first one's
// request while the others begin. What each open must answer is what the case
// says of its step.

// togetherBound turns a hang into a failure.
const togetherBound = 30 * time.Second

// pairOfOpens is a case's first two steps, over http.
type pairOfOpens struct {
	t        *testing.T
	fixtures string
	origins  [2]int
	c        confCase
	steps    [2]confStep
	cases    []confCase
	before   int // the case's requests before this test
}

// run is a subtest over the same case, with nothing kept from the one before it.
func (p *pairOfOpens) run(name string, f func(p *pairOfOpens)) {
	p.t.Run(name, func(t *testing.T) {
		ResetRevocationMemoForTests()
		defer ResetRevocationMemoForTests()
		again := *p
		again.t = t
		again.before = again.requests()
		f(&again)
	})
}

// sharedRevoked is the case of a revoked build that every open asks for alike.
const sharedRevoked = "open-kept-same-call-revoked"

// timedOut is the case of a check that runs into its deadline.
const timedOut = "open-unread-timeout"

// atOnce runs f over the cases whose id starts with prefix, or the one whose id
// it is, each with nothing kept from the one before it, and fails when there is
// none. The check's own
// deadline is far off: what ends a check here is the registry's answer, or the
// check's own caller.
func atOnce(t *testing.T, prefix string, f func(p *pairOfOpens)) {
	fixtures := repoCorpusOf(t, "fetch-v2")
	raw, err := os.ReadFile(filepath.Join(fixtures, "cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc casesFile
	if err := decodeCorpus(raw, &doc); err != nil {
		t.Fatal(err)
	}
	port, port2, stop := startFixtureServer(t, fixtures)
	defer stop()
	defer UseProdV2ForTests()()
	restore, err := shortenCheckDeadline(2 * togetherBound.Seconds())
	if err != nil {
		t.Fatal(err)
	}
	defer restore()
	ran := 0
	for _, c := range doc.Cases {
		if !strings.HasPrefix(c.ID, prefix) || len(c.Request.Steps) < 2 || (prefix == sharedRevoked || prefix == timedOut) && c.ID != prefix {
			continue
		}
		ran++
		t.Run(c.ID, func(t *testing.T) {
			ResetRevocationMemoForTests()
			defer ResetRevocationMemoForTests()
			f(&pairOfOpens{t: t, fixtures: fixtures, origins: [2]int{port, port2}, c: c, steps: [2]confStep(c.Request.Steps[:2]), cases: doc.Cases})
		})
	}
	if ran == 0 {
		t.Fatalf("no case with steps starts %q", prefix)
	}
}

// ask GETs one of the fixture server's own endpoints for the case. The gate's
// count comes with a 504 when the wait for it passed.
func (p *pairOfOpens) ask(endpoint, query string) map[string]any {
	p.t.Helper()
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/_gate/%s/s-%s%s", p.origins[0], endpoint, p.c.ID, query), http.NoBody)
	if err != nil {
		p.t.Fatal(err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		p.t.Fatal(err)
	}
	defer resp.Body.Close()
	var answer map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&answer); err != nil {
		p.t.Fatalf("/_gate/%s: %s, %v", endpoint, resp.Status, err)
	}
	return answer
}

// held waits until n of the case's requests are held at the registry, for at
// most wait, and returns how many are.
func (p *pairOfOpens) held(n int, wait time.Duration) int {
	p.t.Helper()
	count, _ := p.ask("parked", fmt.Sprintf("?n=%d&wait=%v", n, wait.Seconds()))["parked"].(float64)
	return int(count)
}

// open starts one step's open.
func (p *pairOfOpens) open(ctx context.Context, step int) <-chan confOpened {
	p.t.Helper()
	return p.start(ctx, p.steps[step], nil)
}

// start starts one open, which calls onRequest before each request that is made
// with its options.
func (p *pairOfOpens) start(ctx context.Context, step confStep, onRequest func(*http.Request)) <-chan confOpened {
	p.t.Helper()
	opts, err := stepOptions(p.t, p.t.TempDir(), p.fixtures, ProdV2CacheDir, step, Options{SystemDirs: []string{}, OnRequest: onRequest}, func(template string) (string, error) {
		return expandBase(template, "http", p.fixtures, p.c.Tree, p.c.ID, "", p.origins[0], p.origins[1])
	})
	if err != nil {
		p.t.Fatal(err)
	}
	done := make(chan confOpened, 1)
	go func() {
		defer func() {
			if crashed := recover(); crashed != nil {
				done <- confOpened{err: fmt.Errorf("the open panicked: %v", crashed)}
			}
		}()
		done <- openOnce(ctx, step.Spelling, p.c.Request.Platform, opts, nil)
	}()
	return done
}

func (p *pairOfOpens) answer(step int, done <-chan confOpened) confOpened {
	p.t.Helper()
	select {
	case o := <-done:
		return o
	case <-time.After(togetherBound):
		p.t.Fatalf("open %d has no answer after %s", step+1, togetherBound)
	}
	return confOpened{}
}

// judge compares an open with its step, whose requests are counted apart.
func (p *pairOfOpens) judge(step int, got confOpened) {
	p.t.Helper()
	p.judgeAs(fmt.Sprintf("open %d of two at once", step+1), p.steps[step], got)
}

func (p *pairOfOpens) judgeAs(name string, step confStep, got confOpened) {
	p.t.Helper()
	want := step.Expect
	got.requests = *want.Requests
	want.SecondsMax = nil
	for _, wrong := range append(judgeStep(want, got), saysItsToken(step.Token, got)...) {
		p.t.Errorf("%s: %s", name, wrong)
	}
}

// requests is how many requests the registry has logged for the case.
func (p *pairOfOpens) requests() int {
	p.t.Helper()
	log, err := serverRequestLog(p.origins[0], p.c.ID)
	if err != nil {
		p.t.Fatal(err)
	}
	return len(log)
}

func (p *pairOfOpens) wantRequests(want int, of string) {
	p.t.Helper()
	if made := p.requests() - p.before; made != want {
		p.t.Errorf("the registry logged %d requests, want %d: %s", made, want, of)
	}
}

// both opens the two steps at once and judges both. shares is whether the second
// waits for the first one's check, or makes its own.
func (p *pairOfOpens) both(shares bool) {
	p.t.Helper()
	p.ask("close", "")
	first := p.open(context.Background(), 0)
	if n := p.held(1, togetherBound); n != 1 {
		p.t.Fatalf("the first open has %d requests at the registry, want 1", n)
	}
	second := p.open(context.Background(), 1)
	if shares {
		if n := p.held(2, 500*time.Millisecond); n != 1 {
			p.t.Errorf("%d requests are at the registry, want the first open's alone", n)
		}
	} else if n := p.held(2, togetherBound/6); n != 2 {
		p.t.Errorf("%d requests are at the registry, want one of each open", n)
	}
	p.ask("open", "")
	p.judge(0, p.answer(0, first))
	p.judge(1, p.answer(1, second))
}

// TestTwoOpensShareOneCheck: two opens with one key at once make one check, and
// each has its answer.
func TestTwoOpensShareOneCheck(t *testing.T) {
	atOnce(t, "open-kept-same-call", func(p *pairOfOpens) {
		p.both(true)
		p.wantRequests(*p.steps[0].Expect.Requests, "one check's")
	})
}

// TestTwoOpensOfOtherKeysShareNoCheck: two opens at once whose keys differ in
// one part each make their own check.
func TestTwoOpensOfOtherKeysShareNoCheck(t *testing.T) {
	atOnce(t, "open-kept-by-", func(p *pairOfOpens) {
		p.both(false)
		p.wantRequests(*p.steps[0].Expect.Requests+*p.steps[1].Expect.Requests, "each open's own check")
	})
}

// TestTwoOpensShareACheckThatCouldNotBeMade: two opens at once share a check that
// could not be completed. Each warns, a strict one is refused whichever began
// the check, and the next open checks again.
func TestTwoOpensShareACheckThatCouldNotBeMade(t *testing.T) {
	atOnce(t, "open-unread-server-error-check-required", func(p *pairOfOpens) {
		lax, strict := p.steps[0], p.steps[1]
		for i, steps := range [][2]confStep{{lax, strict}, {strict, lax}} {
			p.steps = steps
			p.both(true)
			p.wantRequests((i+1)**lax.Expect.Requests, "one check's for every two opens")
		}
	})
}

// lastRequest is the request of a check after which it has its answer, over a
// build whose listing names one revocation: the listing, the revocation's
// manifest, its bundle.
const lastRequest = 3

// heldCheck is a check that the first open of a test begins, held at one of its
// requests: before that request leaves, or at the registry.
type heldCheck struct {
	p          *pairOfOpens
	made       atomic.Int32
	reached    chan struct{}
	release    chan struct{}
	atRegistry bool
}

// begin starts step's open and returns once its check is held at request n. then,
// when it is not nil, is what the check does there once let go.
func (p *pairOfOpens) begin(ctx context.Context, step confStep, n int32, atRegistry bool, then func()) (*heldCheck, <-chan confOpened) {
	p.t.Helper()
	h := &heldCheck{p: p, reached: make(chan struct{}), release: make(chan struct{}), atRegistry: atRegistry}
	done := p.start(ctx, step, func(*http.Request) {
		if h.made.Add(1) != n {
			return
		}
		if atRegistry {
			p.ask("close", "")
		}
		close(h.reached)
		if !atRegistry {
			<-h.release
		}
		if then != nil {
			then()
		}
	})
	select {
	case <-h.reached:
	case <-time.After(togetherBound):
		p.t.Fatalf("the first open's check has made %d requests, want %d", h.made.Load(), n)
	}
	if atRegistry && p.held(1, togetherBound) != 1 {
		p.t.Fatalf("the first open's request %d is not at the registry", n)
	}
	return h, done
}

func (h *heldCheck) letGo() {
	if h.atRegistry {
		h.p.ask("open", "")
	} else {
		close(h.release)
	}
}

// TestAnOpenThatEndsLeavesTheCheckToTheOthers: several opens share a check, and
// some of them are canceled, or reach a deadline of their own, before the check's
// request leaves, while the registry has it, or while it has the check's last
// one. Those opens end at once. The others have the one check's answer, which is
// kept; and when every one of them has ended, the next open is not told that the
// check could not be made.
func TestAnOpenThatEndsLeavesTheCheckToTheOthers(t *testing.T) {
	moments := []struct {
		name       string
		request    int32
		atRegistry bool
	}{
		{"before the request", 1, false},
		{"while it runs", 1, true},
		{"just before the answer", lastRequest, true},
	}
	ended := []struct {
		name  string
		opens func(n int) []int
	}{
		{"the open that began it", func(int) []int { return []int{0} }},
		{"an open that waits", func(int) []int { return []int{1} }},
		{"both", func(int) []int { return []int{0, 1} }},
		{"every open", func(n int) (all []int) {
			for i := range n {
				all = append(all, i)
			}
			return all
		}},
	}
	test := func(p *pairOfOpens, request int32, atRegistry bool, ends []int, begin func() (context.Context, context.CancelFunc), want error) {
		steps := p.c.Request.Steps
		ctxs, cancels := make([]context.Context, len(steps)), make([]context.CancelFunc, len(steps))
		for i := range steps {
			ctxs[i], cancels[i] = context.WithCancel(context.Background())
			if slices.Contains(ends, i) {
				ctxs[i], cancels[i] = begin()
			}
			defer cancels[i]()
		}
		opens := make([]<-chan confOpened, len(steps))
		var check *heldCheck
		check, opens[0] = p.begin(ctxs[0], steps[0], request, atRegistry, nil)
		for i := 1; i < len(steps); i++ {
			opens[i] = p.start(ctxs[i], steps[i], nil)
		}
		time.Sleep(300 * time.Millisecond) // the others wait for the check by now
		for _, i := range ends {
			if errors.Is(want, context.Canceled) {
				cancels[i]()
			}
		}
		for _, i := range ends {
			select {
			case got := <-opens[i]:
				if !errors.Is(got.err, want) {
					p.t.Errorf("open %d, which has ended, answers %v, want %v", i+1, got.err, want)
				}
			case <-time.After(togetherBound / 6):
				p.t.Errorf("open %d has ended, and still waits for the check", i+1)
			}
		}
		check.letGo()
		one := *steps[0].Expect.Requests
		if len(ends) < len(steps) {
			for i := range steps {
				if !slices.Contains(ends, i) {
					p.judgeAs(fmt.Sprintf("open %d, which goes on", i+1), steps[i], p.answer(i, opens[i]))
				}
			}
			p.wantRequests(one, "one check's, whichever open ends")
		}
		p.judgeAs("the next open", steps[0], p.answer(len(steps), p.start(context.Background(), steps[0], nil)))
		if len(ends) < len(steps) {
			p.wantRequests(one, "the check that went on is kept")
		}
	}
	canceled := func() (context.Context, context.CancelFunc) { return context.WithCancel(context.Background()) }
	late := func() (context.Context, context.CancelFunc) {
		return context.WithTimeout(context.Background(), 1500*time.Millisecond)
	}
	atOnce(t, sharedRevoked, func(p *pairOfOpens) {
		for _, m := range moments {
			for _, e := range ended {
				p.run(m.name+"/"+e.name+" canceled", func(p *pairOfOpens) {
					test(p, m.request, m.atRegistry, e.opens(len(p.c.Request.Steps)), canceled, context.Canceled)
				})
			}
			p.run(m.name+"/the open that began it past its deadline", func(p *pairOfOpens) {
				test(p, m.request, m.atRegistry, []int{0}, late, context.DeadlineExceeded)
			})
		}
	})
}

// TestACheckThatCrashesCouldNotBeMade: a check that panics, at whichever of its
// requests, could not be made for every open that waits for it, the one that
// began it among them. Each warns, or is refused where the check is required, none
// asks again, and none waits without end. Nothing is kept: the next open checks.
func TestACheckThatCrashesCouldNotBeMade(t *testing.T) {
	atOnce(t, sharedRevoked, func(p *pairOfOpens) {
		var lax, strict confStep
		for _, c := range p.cases {
			if c.ID == "open-unread-server-error-check-required" {
				lax, strict = c.Request.Steps[0], c.Request.Steps[1]
			}
		}
		for request := int32(1); request <= lastRequest; request++ {
			for name, steps := range map[string][]confStep{
				"the first warns":      {lax, lax, strict, lax},
				"the first is refused": {strict, lax, strict, lax},
			} {
				p.run(fmt.Sprintf("at request %d, %s", request, name), func(p *pairOfOpens) {
					opens := make([]<-chan confOpened, len(steps))
					var check *heldCheck
					check, opens[0] = p.begin(context.Background(), steps[0], request, false, func() { panic("planted: the check crashes") })
					for i := 1; i < len(steps); i++ {
						opens[i] = p.start(context.Background(), steps[i], nil)
					}
					time.Sleep(300 * time.Millisecond) // the others wait for the check by now
					check.letGo()
					for i := range steps {
						p.judgeAs(fmt.Sprintf("open %d", i+1), steps[i], p.answer(i, opens[i]))
					}
					p.wantRequests(int(request)-1, "the ones before the crash")
					next := p.c.Request.Steps[0]
					p.judgeAs("the next open", next, p.answer(len(steps), p.start(context.Background(), next, nil)))
					p.wantRequests(int(request)-1+*next.Expect.Requests, "and the next open's own check")
				})
			}
		}
	})
}

// TestACheckThatRunsIntoItsDeadlineIsSharedAndRemembered: opens that wait for one
// check when it runs into its deadline each warn, or are refused where the check
// is required, and it is remembered once: the next open asks nothing and warns. A
// strict one asks, and an open that starts meanwhile has its answer too.
func TestACheckThatRunsIntoItsDeadlineIsSharedAndRemembered(t *testing.T) {
	atOnce(t, timedOut, func(p *pairOfOpens) {
		was := revocationCheckDeadline
		revocationCheckDeadline = 3 * time.Second // time for the others to begin
		defer func() { revocationCheckDeadline = was }()
		lax, reading := p.c.Request.Steps[0], [2]confStep(p.c.Request.Steps[2:4])
		var strict confStep
		for _, c := range p.cases {
			if c.ID == timedOut+"-check-required" {
				strict = c.Request.Steps[0]
			}
		}
		steps := []confStep{lax, strict, lax}
		opens := []<-chan confOpened{p.start(context.Background(), lax, nil)}
		for limit := time.Now().Add(togetherBound); p.requests() == p.before && time.Now().Before(limit); {
			time.Sleep(20 * time.Millisecond)
		}
		for _, step := range steps[1:] {
			opens = append(opens, p.start(context.Background(), step, nil))
		}
		for i := range steps {
			p.judgeAs(fmt.Sprintf("open %d", i+1), steps[i], p.answer(i, opens[i]))
		}
		p.wantRequests(1, "one check's")
		p.judgeAs("the next open", lax, p.answer(len(steps), p.start(context.Background(), lax, nil)))
		p.wantRequests(1, "the next open asks nothing")
		p.steps = reading
		p.both(true)
		p.wantRequests(1+*reading[0].Expect.Requests, "and a strict one asks")
	})
}
