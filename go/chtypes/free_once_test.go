package chtypes

// free_once_test.go — the cancel token and each call's error are freed
// exactly once, counted at the C free itself by the freelog seam
// (go/internal/abi2/freelog). The stub refuses a second free of a released
// handle silently, so live-handle counts cannot see one; the count of calls to
// each free function can. Without CHTYPES_ABI2_STUBS every test here skips
// LOUDLY by name.

import (
	"context"
	"errors"
	"runtime"
	"testing"
	"time"

	"github.com/wave-rf/chtypes/go/v2/internal/abi2/freelog"
)

// installFreeLog counts lib's frees until the test ends. Each openStub is its
// own image, so only this test's handles reach these slots.
func installFreeLog(t *testing.T, lib *Library) *freelog.Log {
	t.Helper()
	log, err := freelog.Install(lib.tbl)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(log.Restore)
	return log
}

type gcSentinel struct {
	_ *int // a pointer, so the tiny allocator never batches it with another object
	_ [48]byte
}

// collectRounds forces rounds of garbage collection, each waiting for the
// finalizer of a sentinel made unreachable just before it, and never sleeps.
// runtime.GC returns with every finalizer of its cycle queued, and the
// finalizer goroutine runs the whole queue it took before it takes the next:
// once a round's sentinel has run, every finalizer an earlier round queued has
// run too.
func collectRounds(t *testing.T, rounds int) {
	t.Helper()
	for i := 0; i < rounds; i++ {
		done := make(chan struct{})
		func() {
			s := &gcSentinel{}
			runtime.SetFinalizer(s, func(*gcSentinel) { close(done) })
		}()
		runtime.GC()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			t.Fatalf("collection round %d: a sentinel's finalizer did not run within 10s of runtime.GC", i)
		}
	}
}

func distinctNonNull(ps []uintptr) bool {
	seen := map[uintptr]bool{}
	for _, p := range ps {
		if p == 0 || seen[p] {
			return false
		}
		seen[p] = true
	}
	return true
}

// TestStubCancelTokenFreedOnce: finish frees the token once on each of its
// three paths (the fire never ran, the context was done at arm, the fire ran
// and was drained), and leaves the handle reading released, so a later Close
// and the finalizer free it never again.
func TestStubCancelTokenFreedOnce(t *testing.T) {
	lib := openStub(t, "ok")
	log := installFreeLog(t, lib)
	finishThenClose := func(ctx context.Context, fire func(*cancelArm)) {
		doc := optionDoc{}
		a, err := armCancel(ctx, lib.tbl, &doc)
		if err != nil || a == nil {
			t.Fatalf("armCancel = %v, %v", a, err)
		}
		if fire != nil {
			fire(a)
		}
		if err := a.finish(nil); err != nil {
			t.Fatalf("finish: %v", err)
		}
		if n := len(log.Frees(freelog.Cancel)); n == 0 {
			t.Fatal("finish freed no token")
		}
		// After finish the token reads released: this Close frees nothing.
		if err := a.tok.Close(); err != nil {
			t.Fatal(err)
		}
	}

	never, cancelNever := context.WithCancel(context.Background())
	finishThenClose(never, nil)
	cancelNever()

	done, cancelDone := context.WithCancel(context.Background())
	cancelDone()
	finishThenClose(done, nil)

	later, cancelLater := context.WithCancel(context.Background())
	finishThenClose(later, func(a *cancelArm) {
		cancelLater()
		<-a.fired // the arranged fire has run; finish's stop then reports it started
	})

	collectRounds(t, 3)
	if got := log.Frees(freelog.Cancel); len(got) != 3 || !distinctNonNull(got) {
		t.Errorf("three tokens, each finished then closed: chs_cancel_free was given %v, want 3 distinct tokens once each", got)
	}
}

// TestStubCancelableCallsFreeOnce: every context call frees its token once and
// a canceled call its chs_error once, and an answered call frees no error.
func TestStubCancelableCallsFreeOnce(t *testing.T) {
	fx := newCancelFixture(t)
	log := installFreeLog(t, fx.lib)
	calls := fx.calls()
	body := func(c cancelCall) []byte {
		if c.name == "CompileTableContext" {
			return []byte("CREATE TABLE t (x UInt8) ENGINE = Memory")
		}
		return []byte(`{"x":1}`)
	}

	for _, c := range calls {
		ctx, cancel := context.WithCancel(context.Background())
		if _, err := c.run(ctx, body(c)); err != nil {
			t.Fatalf("%s under a live context: %v", c.name, err)
		}
		cancel()
	}
	collectRounds(t, 3)
	if got := log.Frees(freelog.Cancel); len(got) != len(calls) || !distinctNonNull(got) {
		t.Errorf("%d answered calls: chs_cancel_free was given %v, want %d distinct tokens once each", len(calls), got, len(calls))
	}
	if got := log.Frees(freelog.Error); len(got) != 0 {
		t.Errorf("%d answered calls freed the errors %v, want none", len(calls), got)
	}

	canceled, cancel := context.WithCancel(context.Background())
	cancel()
	for _, c := range calls {
		var ce *CanceledError
		if _, err := c.run(canceled, body(c)); !errors.As(err, &ce) {
			t.Fatalf("%s under a canceled context: %v, want a *CanceledError", c.name, err)
		}
	}
	collectRounds(t, 3)
	if got := log.Frees(freelog.Cancel); len(got) != 2*len(calls) || !distinctNonNull(got) {
		t.Errorf("%d calls: chs_cancel_free was given %v, want %d distinct tokens once each", 2*len(calls), got, 2*len(calls))
	}
	if got := log.Frees(freelog.Error); len(got) != len(calls) || !distinctNonNull(got) {
		t.Errorf("%d canceled calls: chs_error_free was given %v, want %d distinct errors once each", len(calls), got, len(calls))
	}
}
