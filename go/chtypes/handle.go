package chtypes

// handle.go — the one way this package reaches the native handle of one of
// its own objects (Server, Schema, Filter, Block), whether the object is the
// receiver of a method, a parameter, or an option (bindings-v1.md section 3).
//
// NULL has a meaning of its own where a handle is optional: as chs_preview_batch's
// and chs_preview_insert's filter it is "no filter", and as chs_schema_create's
// server it is "the image's own server". So the object a caller gives must
// never cross as NULL. Every use goes through hold, which returns either a live
// handle, held for the call, or a *UsageError. An option goes through give and
// holdOption, which keep "the option was given" apart from the value given. A
// handle reaches a call only as held.native, and only hold and holdOption
// return a held.
//
// An object's handle and its close guard sit behind one pointer, live. A value
// copy of an object shares that pointer, so it closes with the original, and it
// keeps the handle from being collected.

import (
	"sync"

	"github.com/wave-rf/chtypes/go/v2/internal/abi2"
)

// nativeHandle is a generated handle: *abi2.Server, *abi2.Schema,
// *abi2.Filter or *abi2.Block. Each frees itself once nothing refers to it
// (its finalizer), so an object the caller abandons needs none of its own.
type nativeHandle interface {
	*abi2.Server | *abi2.Schema | *abi2.Filter | *abi2.Block
	Close() error
}

// live is one handle and its close guard: calls hold it shared, and Close
// waits for them. A call that holds it also keeps it reachable, so neither a
// Close nor the collector frees the handle before the call has returned.
type live[H nativeHandle] struct {
	mu     sync.RWMutex
	closed bool
	h      H
}

// object is one of this package's objects, as hold reads it: its name for a
// refusal, whether the pointer itself is nil, and its handle, nil for an object
// this package did not make.
type object[H nativeHandle] interface {
	object() (what string, isNil bool, l *live[H])
}

// held is one handle held for one call. The zero held is the option that was
// left out: it holds nothing, and its native is NULL.
type held[H nativeHandle] struct{ l *live[H] }

func (h held[H]) given() bool { return h.l != nil }

// native is the handle to pass to the library.
func (h held[H]) native() H {
	if h.l == nil {
		return nil
	}
	return h.l.h
}

// leave ends the hold.
func (h held[H]) leave() {
	if h.l != nil {
		h.l.mu.RUnlock()
	}
}

// noHandle is the refusal of an object this package did not make, such as a
// zero value.
func noHandle(what string) error {
	return usageError("%s has no handle: it was not made by this package", what)
}

// hold takes o's handle for one call, or refuses o with a *UsageError: a nil
// pointer, an object with no handle (a zero value), and a closed object. Every
// hold that returns no error is paired with leave.
func hold[H nativeHandle](o object[H]) (held[H], error) {
	what, isNil, l := o.object()
	if isNil {
		return held[H]{}, usageError("%s is nil", what)
	}
	if l == nil || l.h == nil {
		return held[H]{}, noHandle(what)
	}
	l.mu.RLock()
	if l.closed {
		l.mu.RUnlock()
		return held[H]{}, usageError("%s is closed", what)
	}
	return held[H]{l}, nil
}

// give is what an option that takes one of this package's objects records. The
// result is never a nil interface, whatever o points to: "given" is the
// interface, and the value is the pointer in it. So an option given a nil
// object is refused, and never read as an option left out.
func give[H nativeHandle](o object[H]) object[H] { return o }

// holdOption is hold for an option: a nil interface is the option left out,
// and holds nothing.
func holdOption[H nativeHandle](o object[H]) (held[H], error) {
	if o == nil {
		return held[H]{}, nil
	}
	return hold(o)
}

// shut closes o once, after the calls already inside have returned. A closed
// object, and a nil one, are a no-op; one with no handle is a *UsageError.
func shut[H nativeHandle](o object[H]) error {
	what, isNil, l := o.object()
	if isNil {
		return nil
	}
	if l == nil || l.h == nil {
		return noHandle(what)
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.closed {
		return nil
	}
	l.closed = true
	return l.h.Close()
}

// noCopy makes `go vet` (copylocks) report a copy of the struct that holds it.
type noCopy struct{}

func (*noCopy) Lock()   {}
func (*noCopy) Unlock() {}
