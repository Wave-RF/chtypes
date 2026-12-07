package abi2

// free_once_test.go: every handle is freed exactly once, counted at the C free
// itself by the freelog seam. The stub refuses a second free of a released
// handle silently, so its live-handle counts cannot see a double free; the
// count of calls to each free function, with the pointer each was given, can.
// Without CHTYPES_ABI2_STUBS every test here skips LOUDLY by name.

import (
	"encoding/hex"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"

	"github.com/wave-rf/chtypes/go/v2/internal/abi2/freelog"
)

// freeOnceStubs is the stub directory, or a loud skip by name without one.
func freeOnceStubs(t *testing.T) string {
	t.Helper()
	dir := os.Getenv("CHTYPES_ABI2_STUBS")
	if dir == "" {
		t.Skip("SKIPPED: CHTYPES_ABI2_STUBS is not set (scripts/abi-v1/build-stubs.sh --out DIR); the free-once tests did not run")
	}
	return dir
}

// freeLogStub opens a private copy of the "ok" stub (its own image, so no
// other test's handle reaches these slots) and installs a free log on it.
func freeLogStub(t *testing.T) (*Table, *freelog.Log) {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(freeOnceStubs(t), "ok.so"))
	if err != nil {
		t.Fatalf("reading the ok stub: %v", err)
	}
	dst := filepath.Join(t.TempDir(), "libstub-ok.so")
	if err := os.WriteFile(dst, b, 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("CHTYPES_ALLOW_UNVERIFIED_LIBRARY", "1")
	tbl, err := OpenUnverified(dst, true, nil, nil)
	if err != nil {
		t.Fatalf("opening the ok stub: %v", err)
	}
	log, err := freelog.Install(tbl)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(log.Restore)
	return tbl, log
}

type sentinel struct {
	_ *int // a pointer, so the tiny allocator never batches it with another object
	_ [48]byte
}

// collect forces rounds of garbage collection, each waiting for the finalizer
// of a sentinel made unreachable just before it, and never sleeps. runtime.GC
// returns with every finalizer of its cycle queued, and the finalizer
// goroutine takes the whole queue and runs it to the end before it takes the
// next: so once a round's sentinel has run, every finalizer an earlier round
// queued has run too.
func collect(tb testing.TB, rounds int) {
	tb.Helper()
	for i := 0; i < rounds; i++ {
		done := make(chan struct{})
		func() {
			s := &sentinel{}
			runtime.SetFinalizer(s, func(*sentinel) { close(done) })
		}()
		runtime.GC()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			tb.Fatalf("collection round %d: a sentinel's finalizer did not run within 10s of runtime.GC", i)
		}
	}
}

// collectUntil collects until cond holds (a bounded number of rounds), then
// three rounds more, so a free that would follow the first one has its chance.
func collectUntil(tb testing.TB, what string, cond func() bool) {
	tb.Helper()
	for i := 0; !cond(); i++ {
		if i == 20 {
			tb.Fatalf("%s: not after 20 forced collections", what)
		}
		collect(tb, 1)
	}
	collect(tb, 3)
}

var kindNames = map[freelog.Kind]string{
	freelog.Buf: "chs_buf", freelog.Error: "chs_error", freelog.Server: "chs_server",
	freelog.Schema: "chs_schema", freelog.Filter: "chs_filter", freelog.Block: "chs_block",
	freelog.Cancel: "chs_cancel",
}

// mintedKinds are the kinds a test can hold a live handle of: a chs_error
// never leaves the generated wrapper (TestFreeOnceErrorPerCall counts those).
var mintedKinds = []freelog.Kind{
	freelog.Buf, freelog.Server, freelog.Schema, freelog.Filter, freelog.Block, freelog.Cancel,
}

// mint makes one live handle of kind k on tbl and returns it with its pointer.
func mint(t *testing.T, tbl *Table, k freelog.Kind) (interface{ Close() error }, uintptr) {
	t.Helper()
	schema := func() *Schema {
		s, cerr := tbl.SchemaCreate(nil, []byte("CREATE TABLE t (x Int32)"), nil, nil)
		if cerr != nil {
			t.Fatalf("chs_schema_create: %v", cerr)
		}
		return s
	}
	switch k {
	case freelog.Buf:
		b, cerr := tbl.TypeValidate([]byte("UInt8"))
		if cerr != nil {
			t.Fatalf("chs_type_validate: %v", cerr)
		}
		return b, uintptr(b.ptr)
	case freelog.Server:
		s, cerr := tbl.ServerCreate([]byte("{}"), []byte("{}"))
		if cerr != nil {
			t.Fatalf("chs_server_create: %v", cerr)
		}
		return s, uintptr(s.ptr)
	case freelog.Schema:
		s := schema()
		return s, uintptr(s.ptr)
	case freelog.Filter:
		s := schema()
		defer s.Close() // the filter holds its schema inside the library
		f, cerr := tbl.FilterCreate(s, []byte("x < 5"), []byte("{}"), []byte("{}"), []byte("{}"))
		if cerr != nil {
			t.Fatalf("chs_filter_create: %v", cerr)
		}
		return f, uintptr(f.ptr)
	case freelog.Block:
		s := schema()
		defer s.Close()
		b, cerr := tbl.BlockCreate(s, 0, []byte("a\x00\xffz"), []byte("{}"), []byte("[]"), []byte("{}"))
		if cerr != nil {
			t.Fatalf("chs_block_create: %v", cerr)
		}
		return b, uintptr(b.ptr)
	case freelog.Cancel:
		c, id, cerr := tbl.CancelCreate()
		if cerr != nil {
			t.Fatalf("chs_cancel_create: %v", cerr)
		}
		tbl.Take(id)
		return c, uintptr(c.ptr)
	}
	t.Fatalf("no way to mint a %s", kindNames[k])
	return nil, 0
}

// TestFreeOnceCloseTwiceThenFinalizer: Close frees a handle once, a second
// Close and the finalizer free it never again, and a handle nobody closes is
// freed once, by its finalizer.
func TestFreeOnceCloseTwiceThenFinalizer(t *testing.T) {
	tbl, log := freeLogStub(t)
	closed := map[freelog.Kind]uintptr{}
	for _, k := range mintedKinds {
		closed[k] = func() uintptr {
			h, p := mint(t, tbl, k)
			if err := h.Close(); err != nil {
				t.Fatal(err)
			}
			if n := log.Count(k, p); n != 1 {
				t.Errorf("%s: Close made %d frees, want 1", kindNames[k], n)
			}
			if err := h.Close(); err != nil {
				t.Fatal(err)
			}
			return p // the handle is unreachable from here on: its finalizer may run
		}()
	}
	dropped := map[freelog.Kind]uintptr{}
	for _, k := range mintedKinds {
		_, p := mint(t, tbl, k) // never closed: only the finalizer frees it
		dropped[k] = p
	}
	collectUntil(t, "every unclosed handle freed by its finalizer", func() bool {
		for k, p := range dropped {
			if log.Count(k, p) == 0 {
				return false
			}
		}
		return true
	})
	for _, k := range mintedKinds {
		if n := log.Count(k, closed[k]); n != 1 {
			t.Errorf("%s: Close, Close and the finalizer made %d frees, want 1", kindNames[k], n)
		}
		if n := log.Count(k, dropped[k]); n != 1 {
			t.Errorf("%s: the finalizer alone made %d frees, want 1", kindNames[k], n)
		}
	}
}

// TestFreeOnceDispatcherFree: the generated dispatcher's free branches free
// the handle they minted once, and its finalizer never frees it again. Each
// kind runs on its own image, so the count of its free function is the count
// for that one handle. Only these four kinds can reach a free branch through
// the dispatcher: it mints a nested handle from a create's non-buf output, and
// chs_cancel_create's other output, the id, is not the JSON document its
// buffer reader requires, so a chs_cancel_free case fails while minting.
func TestFreeOnceDispatcherFree(t *testing.T) {
	freeOnceStubs(t)
	hexArg := func(s string) Arg { h := hex.EncodeToString([]byte(s)); return Arg{BytesHex: &h} }
	intArg := func(n int64) Arg { return Arg{Int: &n} }
	handle := func(fn string, args ...Arg) Arg { return Arg{Handle: &HandleArg{Fn: fn, Args: args}} }
	schema := handle("chs_schema_create", Arg{NullHandle: true}, hexArg("CREATE TABLE t (x Int32)"), hexArg(""), hexArg(""))
	for _, c := range []struct {
		kind freelog.Kind
		arg  Arg
	}{
		{freelog.Server, handle("chs_server_create", hexArg("{}"), hexArg("{}"))},
		{freelog.Schema, schema},
		{freelog.Filter, handle("chs_filter_create", schema, hexArg("x < 5"), hexArg("{}"), hexArg("{}"), hexArg("{}"))},
		{freelog.Block, handle("chs_block_create", schema, intArg(0), hexArg("a\x00\xffz"), hexArg("{}"), hexArg("[]"), hexArg("{}"))},
	} {
		name := kindNames[c.kind]
		t.Run(name, func(t *testing.T) {
			tbl, log := freeLogStub(t)
			r, err := invoke(tbl, name+"_free", []Arg{c.arg})
			if err != nil {
				t.Fatalf("%s_free: %v", name, err)
			}
			if r.Error != nil {
				t.Fatalf("%s_free: %v", name, r.Error)
			}
			frees := func() []uintptr { return log.Frees(c.kind) }
			if got := frees(); len(got) != 1 || got[0] == 0 {
				t.Fatalf("%s_free made the frees %v, want one of a live handle", name, got)
			}
			// The finalizer of a handle the dispatcher freed raw would free it again.
			collect(t, 4)
			if got := frees(); len(got) != 1 {
				t.Errorf("%s_free, then the finalizer: %d frees %v, want 1", name, len(got), got)
			}
		})
	}
}

// TestFreeOnceErrorPerCall: the library contract is that a non-OK status may
// carry a chs_error the caller frees, and an OK status never does. The
// generated wrappers free that error exactly once on every non-OK call, also
// when building the Go error fails partway (its finalizer then frees it, once),
// and never on an OK call.
func TestFreeOnceErrorPerCall(t *testing.T) {
	tbl, log := freeLogStub(t)
	errorFrees := func() []uintptr { return log.Frees(freelog.Error) }

	// OK calls: no chs_error, so no error free, before or after collection.
	for _, expr := range []string{"UInt8", "Nullable(String)", "Array(Int32)"} {
		b, cerr := tbl.TypeValidate([]byte(expr))
		if cerr != nil {
			t.Fatalf("%s: %v", expr, cerr)
		}
		tbl.Take(b)
	}
	if cerr := tbl.SetDefaults([]byte(`{"max_threads":"1"}`)); cerr != nil {
		t.Fatalf("chs_set_defaults: %v", cerr)
	}
	collect(t, 3)
	if got := errorFrees(); len(got) != 0 {
		t.Fatalf("OK calls made the error frees %v, want none", got)
	}

	// Non-OK calls: one error free each, made by the call itself (counted
	// before any collection), and none after.
	statuses := []string{"CHS_REJECTED", "CHS_DECLINED", "CHS_INVALID_ARGUMENT", "CHS_INTERNAL", "CHS_CANCELED"}
	for _, s := range statuses {
		b, cerr := tbl.TypeValidate([]byte("!S:" + s + ":62:SYNTAX_ERROR:the message"))
		if cerr == nil || cerr.Status != s || b != nil {
			t.Fatalf("%s: got %v, %v", s, b, cerr)
		}
	}
	if cerr := tbl.SetDefaults([]byte("!S:CHS_REJECTED:1:BAD_ARGUMENTS:no output but the error")); cerr == nil || cerr.Status != "CHS_REJECTED" {
		t.Fatalf("chs_set_defaults with an injected status: %v", cerr)
	}
	want := len(statuses) + 1
	if got := errorFrees(); len(got) != want || !distinctNonNull(got) {
		t.Fatalf("%d non-OK calls made the error frees %v, want %d distinct", want, got, want)
	}
	collect(t, 3)
	if got := errorFrees(); len(got) != want {
		t.Fatalf("after collection: %d error frees %v, want %d", len(got), got, want)
	}

	// Building the Go error fails partway: every buffer claims an impossible
	// length, so copying the error's first field out panics inside
	// makeCallError, before the error's Close. The error's finalizer, armed
	// before makeCallError ran, is then its one free.
	log.FailBufLen(true)
	recovered := func() (r any) {
		defer func() { r = recover() }()
		tbl.TypeValidate([]byte("!S:CHS_REJECTED:62:SYNTAX_ERROR:the message"))
		return nil
	}()
	log.FailBufLen(false)
	if recovered == nil {
		t.Fatal("a failing buffer accessor did not make building the Go error fail")
	}
	if got := errorFrees(); len(got) != want {
		t.Fatalf("the failed build freed the error before its finalizer ran: %v", got)
	}
	collectUntil(t, "the error of a failed build freed by its finalizer", func() bool { return len(errorFrees()) > want })
	if got := errorFrees(); len(got) != want+1 || !distinctNonNull(got) {
		t.Errorf("after a failed build and collection: error frees %v, want %d distinct", got, want+1)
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
