// Package freelog is a test seam: it counts every native free one abi2.Table
// makes, at the C function itself, so a test can see a second free.
//
// A test needs this because a library refuses a second free of a released
// handle silently: the live-handle counts do not move, so a double free is
// invisible to them. It is not harmless, though. If the allocator hands the
// released address to a new handle of the same kind before the second free,
// that free releases another caller's live handle. Counting the calls to each
// kind's free function, with the pointer each was given, is the only
// observation that tells one free from two.
//
// Install points one table's seven free slots (and, on request, its
// chs_buf_len slot) at recorders that log the kind and the pointer and then
// call the library's own function, so the library behaves exactly as before.
// One log is installed at a time per process; Restore puts the library's
// functions back. Only tests import this package: no package of the binding
// does, so it is never linked into a program that uses the binding.
package freelog

/*
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include "../abi2_table.h"

#define CHTYPES_FREELOG_KINDS 7
#define CHTYPES_FREELOG_CAP 65536

typedef void (*chtypes_freelog_free_fn)(void *);

static pthread_mutex_t chtypes_freelog_mu = PTHREAD_MUTEX_INITIALIZER;
static int chtypes_freelog_on;
static size_t chtypes_freelog_n;
static int chtypes_freelog_kind[CHTYPES_FREELOG_CAP];
static uintptr_t chtypes_freelog_ptr[CHTYPES_FREELOG_CAP];
// The library's own functions, saved at install and never cleared, so a
// recorder that is still running when Restore returns calls a real function.
static chtypes_freelog_free_fn chtypes_freelog_real[CHTYPES_FREELOG_KINDS];
static chtypes_abi2_fn_chs_buf_len chtypes_freelog_real_buf_len;

static void chtypes_freelog_record(int kind, void *p) {
    pthread_mutex_lock(&chtypes_freelog_mu);
    if (chtypes_freelog_n < CHTYPES_FREELOG_CAP) {
        chtypes_freelog_kind[chtypes_freelog_n] = kind;
        chtypes_freelog_ptr[chtypes_freelog_n] = (uintptr_t) p;
    }
    chtypes_freelog_n++;
    chtypes_freelog_free_fn real = chtypes_freelog_real[kind];
    pthread_mutex_unlock(&chtypes_freelog_mu);
    real(p);
}

// One recorder per kind, in the order of the Go Kind constants.
static void chtypes_freelog_buf(void *p) { chtypes_freelog_record(0, p); }
static void chtypes_freelog_error(void *p) { chtypes_freelog_record(1, p); }
static void chtypes_freelog_server(void *p) { chtypes_freelog_record(2, p); }
static void chtypes_freelog_schema(void *p) { chtypes_freelog_record(3, p); }
static void chtypes_freelog_filter(void *p) { chtypes_freelog_record(4, p); }
static void chtypes_freelog_block(void *p) { chtypes_freelog_record(5, p); }
static void chtypes_freelog_cancel(void *p) { chtypes_freelog_record(6, p); }

// A buffer accessor that fails: every buffer claims a length no buffer can
// have, so a caller that sizes a copy by it fails before it reads a byte.
static size_t chtypes_freelog_bad_len(const void *buf) {
    (void) buf;
    return (size_t) -1;
}

static int chtypes_freelog_install(struct chtypes_abi2_table *t) {
    pthread_mutex_lock(&chtypes_freelog_mu);
    if (chtypes_freelog_on) {
        pthread_mutex_unlock(&chtypes_freelog_mu);
        return 0;
    }
    chtypes_freelog_on = 1;
    chtypes_freelog_n = 0;
    chtypes_freelog_real[0] = t->chs_buf_free;
    chtypes_freelog_real[1] = t->chs_error_free;
    chtypes_freelog_real[2] = t->chs_server_free;
    chtypes_freelog_real[3] = t->chs_schema_free;
    chtypes_freelog_real[4] = t->chs_filter_free;
    chtypes_freelog_real[5] = t->chs_block_free;
    chtypes_freelog_real[6] = t->chs_cancel_free;
    chtypes_freelog_real_buf_len = t->chs_buf_len;
    t->chs_buf_free = chtypes_freelog_buf;
    t->chs_error_free = chtypes_freelog_error;
    t->chs_server_free = chtypes_freelog_server;
    t->chs_schema_free = chtypes_freelog_schema;
    t->chs_filter_free = chtypes_freelog_filter;
    t->chs_block_free = chtypes_freelog_block;
    t->chs_cancel_free = chtypes_freelog_cancel;
    pthread_mutex_unlock(&chtypes_freelog_mu);
    return 1;
}

static void chtypes_freelog_restore(struct chtypes_abi2_table *t) {
    pthread_mutex_lock(&chtypes_freelog_mu);
    t->chs_buf_free = chtypes_freelog_real[0];
    t->chs_error_free = chtypes_freelog_real[1];
    t->chs_server_free = chtypes_freelog_real[2];
    t->chs_schema_free = chtypes_freelog_real[3];
    t->chs_filter_free = chtypes_freelog_real[4];
    t->chs_block_free = chtypes_freelog_real[5];
    t->chs_cancel_free = chtypes_freelog_real[6];
    t->chs_buf_len = chtypes_freelog_real_buf_len;
    chtypes_freelog_on = 0;
    pthread_mutex_unlock(&chtypes_freelog_mu);
}

static void chtypes_freelog_fail_buf_len(struct chtypes_abi2_table *t, int fail) {
    pthread_mutex_lock(&chtypes_freelog_mu);
    t->chs_buf_len = fail ? chtypes_freelog_bad_len : chtypes_freelog_real_buf_len;
    pthread_mutex_unlock(&chtypes_freelog_mu);
}

// Copies the pointers kind's free was given, in call order, into out (at most
// cap of them). Returns how many there are, or -1 once the log overflowed.
static long chtypes_freelog_frees(int kind, uintptr_t *out, size_t cap) {
    pthread_mutex_lock(&chtypes_freelog_mu);
    if (chtypes_freelog_n > CHTYPES_FREELOG_CAP) {
        pthread_mutex_unlock(&chtypes_freelog_mu);
        return -1;
    }
    size_t found = 0;
    for (size_t i = 0; i < chtypes_freelog_n; i++) {
        if (chtypes_freelog_kind[i] != kind) continue;
        if (found < cap) out[found] = chtypes_freelog_ptr[i];
        found++;
    }
    pthread_mutex_unlock(&chtypes_freelog_mu);
    return (long) found;
}
*/
import "C"

import (
	"errors"
	"fmt"
	"reflect"
	"strings"
	"unsafe"
)

// Kind is a handle kind, named for its free function.
type Kind int

// The seven kinds, in the order of the C recorders above.
const (
	Buf    Kind = iota // chs_buf_free
	Error              // chs_error_free
	Server             // chs_server_free
	Schema             // chs_schema_free
	Filter             // chs_filter_free
	Block              // chs_block_free
	Cancel             // chs_cancel_free
)

// Log is one installed recorder.
type Log struct {
	table    any            // the *abi2.Table, held so fns stays valid
	fns      unsafe.Pointer // the table's C function-pointer struct
	restored bool
}

// Install reroutes the free functions of table, an *abi2.Table, through the
// recorders. It reaches the table's unexported function-pointer struct by
// reflection, so the binding needs no hook of its own, and refuses a value
// whose field is not that struct. It fails while another log is installed.
func Install(table any) (*Log, error) {
	v := reflect.ValueOf(table)
	if v.Kind() != reflect.Pointer || v.IsNil() || v.Elem().Kind() != reflect.Struct {
		return nil, fmt.Errorf("freelog: %T is not a pointer to a table", table)
	}
	f := v.Elem().FieldByName("tbl")
	if !f.IsValid() || !strings.HasSuffix(f.Type().Name(), "struct_chtypes_abi2_table") ||
		f.Type().Size() != uintptr(C.sizeof_struct_chtypes_abi2_table) {
		return nil, fmt.Errorf("freelog: %T has no tbl field of type struct chtypes_abi2_table", table)
	}
	fns := unsafe.Pointer(f.UnsafeAddr())
	if C.chtypes_freelog_install((*C.struct_chtypes_abi2_table)(fns)) == 0 {
		return nil, errors.New("freelog: a log is already installed")
	}
	return &Log{table: table, fns: fns}, nil
}

// Restore puts the library's own functions back. A free after it is not
// recorded. A second Restore does nothing.
func (l *Log) Restore() {
	if l.restored {
		return
	}
	l.restored = true
	C.chtypes_freelog_restore((*C.struct_chtypes_abi2_table)(l.fns))
}

// FailBufLen makes every chs_buf_len call answer SIZE_MAX while fail is true,
// so a caller that copies a buffer out fails partway through, with a
// recoverable panic (a NULL chs_buf_data would instead be a fatal checkptr
// error under the race detector).
func (l *Log) FailBufLen(fail bool) {
	var on C.int
	if fail {
		on = 1
	}
	C.chtypes_freelog_fail_buf_len((*C.struct_chtypes_abi2_table)(l.fns), on)
}

// Frees is every pointer kind's free function was given since Install, in
// call order, NULL included. It panics once more frees were made than the
// log holds, rather than answer from a partial record.
func (l *Log) Frees(k Kind) []uintptr {
	n := C.chtypes_freelog_frees(C.int(k), nil, 0)
	if n < 0 {
		panic("freelog: the log overflowed; its counts are no longer complete")
	}
	if n == 0 {
		return nil
	}
	out := make([]uintptr, n)
	got := C.chtypes_freelog_frees(C.int(k), (*C.uintptr_t)(unsafe.Pointer(&out[0])), C.size_t(n))
	if got < 0 {
		panic("freelog: the log overflowed; its counts are no longer complete")
	}
	if int(got) <= len(out) {
		return out[:got]
	}
	// More frees landed between the two reads: read once more at the new size.
	return l.Frees(k)
}

// Count is how many times kind's free function was given p.
func (l *Log) Count(k Kind, p uintptr) int {
	n := 0
	for _, q := range l.Frees(k) {
		if q == p {
			n++
		}
	}
	return n
}
