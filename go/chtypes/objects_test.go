package chtypes

// objects_test.go — the rule for every object of this package (Library,
// Registry, Schema, Filter, Block, Server), wherever a caller hands one over,
// as a receiver, a parameter or an option: one that can't be used is a
// *UsageError that names it, raised before any call, never NULL in its place;
// nothing panics; and one handle is released exactly once, after the calls it
// was given to. The table is complete by construction: the methods come from
// reflection and the parameters from the package's own source, so a new one
// fails here until it has its case. The stub counts what a live count can't
// show (ValidateType("!D:"): second frees, and handles freed inside a call).
// Without CHTYPES_ABI2_STUBS the stub-backed tests skip LOUDLY by name.

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"maps"
	"os"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

const objectTable = "CREATE TABLE t (k UInt8) ENGINE = Memory"

type freeCounters struct {
	DoubleFree  int64 `json:"double_free"`
	FreedInCall int64 `json:"freed_in_call"`
}

func freeProbe(t *testing.T, lib *Library) freeCounters {
	t.Helper()
	out, err := lib.ValidateType("!D:")
	if err != nil {
		t.Fatalf("the frees probe: %v", err)
	}
	var c freeCounters
	if err := json.Unmarshal([]byte(out), &c); err != nil {
		t.Fatalf("the frees probe answered %q: %v", out, err)
	}
	return c
}

func liveCount(t *testing.T, lib *Library, kind string) uint64 {
	t.Helper()
	h, err := lib.LiveHandles()
	if err != nil {
		t.Fatal(err)
	}
	n, ok := h[kind]
	if !ok {
		t.Fatalf("live_handles has no %s: %v", kind, h)
	}
	return n
}

// waitLive collects until kind reads want: a cleanup runs some time after the
// collection that found its object.
func waitLive(t *testing.T, lib *Library, kind string, want uint64) {
	t.Helper()
	for range 2000 {
		runtime.GC()
		if liveCount(t, lib, kind) == want {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Errorf("live %s = %d, want %d", kind, liveCount(t, lib, kind), want)
}

// valueCopy copies the struct o points to, as `c := *o` does.
func valueCopy[T any](o *T) *T {
	c := new(T)
	reflect.ValueOf(c).Elem().Set(reflect.ValueOf(o).Elem())
	return c
}

// wantMisuse requires the *UsageError this package raises itself for the named
// object. The library's own refusals never begin with "the ".
func wantMisuse(t *testing.T, name string, err error) {
	t.Helper()
	var ue *UsageError
	if !errors.As(err, &ue) {
		t.Errorf("err = %v, want a *UsageError", err)
		return
	}
	if want := "the " + name + " "; !strings.HasPrefix(ue.Message, want) {
		t.Errorf("message %q, want it to begin %q: raised before any call, naming the object", ue.Message, want)
	}
}

// noPanic runs f and reports a panic as a failure.
func noPanic(t *testing.T, f func()) {
	t.Helper()
	defer func() {
		if r := recover(); r != nil {
			t.Errorf("panic: %v", r)
		}
	}()
	f()
}

// objectFixture holds one good object of each kind, on one stub image.
type objectFixture struct {
	lib      *Library
	schema   *Schema
	filter   *Filter
	block    *Block
	server   *Server
	registry *Registry
}

func newObjectFixture(t *testing.T) *objectFixture {
	t.Helper()
	fx := &objectFixture{lib: openStub(t, "ok")}
	fx.schema, fx.filter, fx.block, fx.server = fx.newSchema(t), nil, nil, fx.newServer(t)
	fx.filter, fx.block = fx.newFilter(t), fx.newBlock(t)
	reg, err := NewRegistry(WithAutoFetch(false), WithFetchOptions(FetchOptions{
		CacheDir: t.TempDir(), SystemDirs: []string{t.TempDir()}, Offline: true,
	}))
	if err != nil {
		t.Fatal(err)
	}
	fx.registry = reg
	t.Cleanup(func() {
		_ = fx.block.Close()
		_ = fx.filter.Close()
		_ = fx.schema.Close()
		_ = fx.server.Close()
	})
	return fx
}

func must[T any](t *testing.T, v T, err error) T {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
	return v
}

func (fx *objectFixture) newSchema(t *testing.T) *Schema {
	s, err := fx.lib.CompileTable(objectTable)
	return must(t, s, err)
}

func (fx *objectFixture) newFilter(t *testing.T) *Filter {
	f, err := fx.schema.CompileFilter("k > 1")
	return must(t, f, err)
}

func (fx *objectFixture) newBlock(t *testing.T) *Block {
	b, err := fx.schema.ParseBlock(CSV, []byte("1\n"))
	return must(t, b, err)
}

func (fx *objectFixture) newServer(t *testing.T) *Server {
	s, err := fx.lib.NewServer(ServerProfile{Timezone: "UTC"})
	return must(t, s, err)
}

// brokenForms is every way one kind of object can be unusable.
func brokenForms[T any](t *testing.T, fresh func(*testing.T) *T, closeIt func(*T) error) map[string]*T {
	forms := map[string]*T{"nil": nil, "zero value": new(T)}
	if fresh == nil {
		return forms
	}
	closed := fresh(t)
	before := valueCopy(closed)
	if err := closeIt(closed); err != nil {
		t.Fatal(err)
	}
	forms["closed"] = closed
	forms["copy taken before the close"] = before
	forms["copy taken after the close"] = valueCopy(closed)
	return forms
}

// opaqueObjects are the exported structs with a field only this package can
// set: the objects a caller can only get from it.
func opaqueObjects() map[string]reflect.Type {
	return map[string]reflect.Type{
		"Library":        reflect.TypeFor[Library](),
		"Registry":       reflect.TypeFor[Registry](),
		"Schema":         reflect.TypeFor[Schema](),
		"Filter":         reflect.TypeFor[Filter](),
		"Block":          reflect.TypeFor[Block](),
		"Server":         reflect.TypeFor[Server](),
		"ErrorCodeTable": reflect.TypeFor[ErrorCodeTable](),
	}
}

// objectParams is every exported parameter that takes one of the package's
// objects, a context.Context (the cancel source) included, and the calls to
// make with it: an option's parameter has a case for each call that takes the
// option. Receivers need no entry: TestStubObjectReceivers makes every
// method's call.
type objectParam struct {
	refuse func(t *testing.T, fx *objectFixture)
}

func refuseFilter(call func(fx *objectFixture, f *Filter) error) func(*testing.T, *objectFixture) {
	return func(t *testing.T, fx *objectFixture) {
		for form, f := range brokenForms(t, fx.newFilter, (*Filter).Close) {
			t.Run(form, func(t *testing.T) { noPanic(t, func() { wantMisuse(t, "filter", call(fx, f)) }) })
		}
		if err := call(fx, fx.filter); err != nil {
			t.Errorf("the control, an open filter: %v", err)
		}
	}
}

func contextCase(call func(fx *objectFixture, ctx context.Context) error) func(*testing.T, *objectFixture) {
	return func(t *testing.T, fx *objectFixture) {
		noPanic(t, func() { wantMisuse(t, "context", call(fx, nil)) })
	}
}

var objectParams = map[string]map[string]objectParam{
	"WithRowFilter(*Filter)": {
		"Schema.Rows": {refuseFilter(func(fx *objectFixture, f *Filter) error {
			_, err := fx.schema.Rows(CSV, []byte("1\n"), WithRowFilter(f))
			return err
		})},
		"Schema.RowsContext": {refuseFilter(func(fx *objectFixture, f *Filter) error {
			_, err := fx.schema.RowsContext(context.Background(), CSV, []byte("1\n"), WithRowFilter(f))
			return err
		})},
		"Schema.Insert": {refuseFilter(func(fx *objectFixture, f *Filter) error {
			// The stub's echo is no insert_result; reaching the decoder means the call was made.
			_, err := insertEcho(fx.schema, CSV, []byte("1\n"), CSV, WithRowFilter(f))
			return err
		})},
		"Schema.InsertContext": {refuseFilter(func(fx *objectFixture, f *Filter) error {
			_, _, err := fx.schema.insertRaw(context.Background(), CSV, []byte("1\n"), CSV, WithRowFilter(f))
			return err
		})},
	},
	"OnServer(*Server)": {
		"Library.CompileTable": {refuseServer(func(fx *objectFixture, s *Server) (*Schema, error) {
			return fx.lib.CompileTable(objectTable, OnServer(s))
		})},
		"Library.CompileTableContext": {refuseServer(func(fx *objectFixture, s *Server) (*Schema, error) {
			return fx.lib.CompileTableContext(context.Background(), objectTable, OnServer(s))
		})},
	},
	"Filter.Eval(*Block)": {
		"Filter.Eval": {func(t *testing.T, fx *objectFixture) {
			for form, b := range brokenForms(t, fx.newBlock, (*Block).Close) {
				t.Run(form, func(t *testing.T) {
					noPanic(t, func() {
						_, err := fx.filter.Eval(b)
						wantMisuse(t, "block", err)
					})
				})
			}
		}},
	},
	"Schema.RowContext(context.Context)": {"Schema.RowContext": {contextCase(func(fx *objectFixture, ctx context.Context) error {
		_, err := fx.schema.RowContext(ctx, CSV, []byte("1\n"))
		return err
	})}},
	"Schema.RowsContext(context.Context)": {"Schema.RowsContext": {contextCase(func(fx *objectFixture, ctx context.Context) error {
		_, err := fx.schema.RowsContext(ctx, CSV, []byte("1\n"))
		return err
	})}},
	"Schema.InsertContext(context.Context)": {"Schema.InsertContext": {contextCase(func(fx *objectFixture, ctx context.Context) error {
		_, err := fx.schema.InsertContext(ctx, CSV, []byte("1\n"), CSV)
		return err
	})}},
	"Schema.ParseBlockContext(context.Context)": {"Schema.ParseBlockContext": {contextCase(func(fx *objectFixture, ctx context.Context) error {
		_, err := fx.schema.ParseBlockContext(ctx, CSV, []byte("1\n"))
		return err
	})}},
	"Filter.RowsContext(context.Context)": {"Filter.RowsContext": {contextCase(func(fx *objectFixture, ctx context.Context) error {
		_, err := fx.filter.RowsContext(ctx, CSV, []byte("1\n"))
		return err
	})}},
	"Library.CompileTableContext(context.Context)": {"Library.CompileTableContext": {contextCase(func(fx *objectFixture, ctx context.Context) error {
		_, err := fx.lib.CompileTableContext(ctx, objectTable)
		return err
	})}},
	"Registry.ForContext(context.Context)": {"Registry.ForContext": {contextCase(func(fx *objectFixture, ctx context.Context) error {
		_, err := fx.registry.ForContext(ctx, "26.8")
		return err
	})}},
	"Registry.Fetch(context.Context)": {"Registry.Fetch": {contextCase(func(fx *objectFixture, ctx context.Context) error {
		_, err := fx.registry.Fetch(ctx, "26.8")
		return err
	})}},
}

func refuseServer(call func(fx *objectFixture, s *Server) (*Schema, error)) func(*testing.T, *objectFixture) {
	return func(t *testing.T, fx *objectFixture) {
		for form, s := range brokenForms(t, fx.newServer, (*Server).Close) {
			t.Run(form, func(t *testing.T) {
				before := liveCount(t, fx.lib, "chs_schema")
				noPanic(t, func() {
					schema, err := call(fx, s)
					wantMisuse(t, "server", err)
					if schema != nil {
						t.Error("a refused compile returned a schema")
						_ = schema.Close()
					}
				})
				if n := liveCount(t, fx.lib, "chs_schema"); n != before {
					t.Errorf("live chs_schema %d -> %d: a refused compile made a schema", before, n)
				}
			})
		}
		schema, err := call(fx, fx.server)
		if err != nil {
			t.Fatalf("the control, an open server: %v", err)
		}
		_ = schema.Close()
	}
}

// TestStubObjectParameters runs every parameter's case.
func TestStubObjectParameters(t *testing.T) {
	fx := newObjectFixture(t)
	for _, param := range slices.Sorted(maps.Keys(objectParams)) {
		for _, call := range slices.Sorted(maps.Keys(objectParams[param])) {
			t.Run(param+"/"+call, func(t *testing.T) { objectParams[param][call].refuse(t, fx) })
		}
	}
	if c := freeProbe(t, fx.lib); c != (freeCounters{}) {
		t.Errorf("the refusals left %+v", c)
	}
}

// sourceParams reads the exported functions and methods of the package at dir
// that take one of the objects in names or a context.Context, spelled as the
// keys of objectParams, and the exported structs with an unexported field.
func sourceParams(files map[string]string, names map[string]bool) (params map[string]bool, opaque map[string]bool, err error) {
	params, opaque = map[string]bool{}, map[string]bool{}
	fset := token.NewFileSet()
	var decls []ast.Decl
	for name, src := range files {
		f, err := parser.ParseFile(fset, name, src, parser.SkipObjectResolution)
		if err != nil {
			return nil, nil, err
		}
		decls = append(decls, f.Decls...)
	}
	// object is the spelling of the object a type expression holds, "" for none.
	var object func(e ast.Expr) string
	object = func(e ast.Expr) string {
		switch e := e.(type) {
		case *ast.StarExpr:
			if o := object(e.X); o != "" {
				return "*" + o
			}
		case *ast.Ident:
			if names[e.Name] {
				return e.Name
			}
		case *ast.SelectorExpr:
			if x, ok := e.X.(*ast.Ident); ok && x.Name == "context" && e.Sel.Name == "Context" {
				return "context.Context"
			}
		case *ast.ArrayType:
			if o := object(e.Elt); o != "" {
				return "[]" + o
			}
		case *ast.Ellipsis:
			if o := object(e.Elt); o != "" {
				return "..." + o
			}
		case *ast.MapType:
			if o := object(e.Value); o != "" {
				return "map to " + o
			}
			return object(e.Key)
		case *ast.FuncType:
			for _, p := range e.Params.List {
				if o := object(p.Type); o != "" {
					return "func of " + o
				}
			}
		}
		return ""
	}
	for _, d := range decls {
		switch d := d.(type) {
		case *ast.FuncDecl:
			if !d.Name.IsExported() {
				continue
			}
			prefix := ""
			if d.Recv != nil {
				r := d.Recv.List[0].Type
				if s, ok := r.(*ast.StarExpr); ok {
					r = s.X
				}
				id, ok := r.(*ast.Ident)
				if !ok || !id.IsExported() {
					continue
				}
				prefix = id.Name + "."
			}
			for _, p := range d.Type.Params.List {
				if o := object(p.Type); o != "" {
					params[prefix+d.Name.Name+"("+o+")"] = true
				}
			}
		case *ast.GenDecl:
			for _, s := range d.Specs {
				ts, ok := s.(*ast.TypeSpec)
				if !ok || !ts.Name.IsExported() {
					continue
				}
				st, ok := ts.Type.(*ast.StructType)
				if !ok {
					continue
				}
				for _, f := range st.Fields.List {
					if o := object(f.Type); o != "" {
						for _, n := range f.Names {
							if n.IsExported() {
								params[ts.Name.Name+"."+n.Name+" field "+o] = true
							}
						}
					}
					for _, n := range f.Names {
						if !n.IsExported() {
							opaque[ts.Name.Name] = true
						}
					}
					if id, ok := f.Type.(*ast.Ident); ok && len(f.Names) == 0 && !id.IsExported() {
						opaque[ts.Name.Name] = true
					}
				}
			}
		}
	}
	return params, opaque, nil
}

// objectTableProblems compares the source's object parameters and opaque
// structs with objectParams and opaqueObjects.
func objectTableProblems(files map[string]string) ([]string, error) {
	names := map[string]bool{}
	for n := range opaqueObjects() {
		names[n] = true
	}
	params, opaque, err := sourceParams(files, names)
	if err != nil {
		return nil, err
	}
	var problems []string
	for p := range params {
		if len(objectParams[p]) == 0 {
			problems = append(problems, p+" takes one of this package's objects and has no case in objectParams")
		}
	}
	for p := range objectParams {
		if !params[p] {
			problems = append(problems, "objectParams has "+p+", which the package does not")
		}
	}
	for o := range opaque {
		// An error is made by this package and handed to nobody's call.
		if !names[o] && !strings.HasSuffix(o, "Error") {
			problems = append(problems, o+" has a field only this package can set and is not in opaqueObjects")
		}
	}
	slices.Sort(problems)
	return problems, nil
}

func packageSource(t *testing.T) map[string]string {
	t.Helper()
	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatal(err)
	}
	files := map[string]string{}
	for _, e := range entries {
		if !strings.HasSuffix(e.Name(), ".go") || strings.HasSuffix(e.Name(), "_test.go") {
			continue
		}
		b, err := os.ReadFile(e.Name())
		if err != nil {
			t.Fatal(err)
		}
		files[e.Name()] = string(b)
	}
	if len(files) == 0 {
		t.Fatal("read no source file")
	}
	return files
}

// TestEveryObjectParameterHasACase fails when an exported function, method or
// struct field takes one of the package's objects and the table has no case
// for it, and proves on added source that it would.
func TestEveryObjectParameterHasACase(t *testing.T) {
	files := packageSource(t)
	problems, err := objectTableProblems(files)
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range problems {
		t.Error(p)
	}
	for _, planted := range []string{
		"func WithOtherFilter(f *Filter) RowsOption { return nil }",
		"func (s *Schema) Join(others ...*Schema) error { return nil }",
		"func WithFilters(fs []*Filter) RowsOption { return nil }",
		"func (l *Library) Wait(ctx context.Context) error { return nil }",
		"type JoinOptions struct{ Right *Schema }",
		"type Cursor struct{ h int }",
	} {
		with := maps.Clone(files)
		with["planted.go"] = "package chtypes\n\n" + planted + "\n"
		got, err := objectTableProblems(with)
		if err != nil {
			t.Fatal(err)
		}
		if len(got) != len(problems)+1 {
			t.Errorf("with %q added the check reports %v, want one more problem", planted, got)
		}
	}
}

// TestStubObjectReceivers calls every exported method of every object on every
// unusable receiver. A method with an error result is a *UsageError naming the
// object; the others answer their zero value; none panics or keeps a lock.
func TestStubObjectReceivers(t *testing.T) {
	fx := newObjectFixture(t)
	receivers := map[string]map[string]any{}
	add := func(name string, forms map[string]any) { receivers[name] = forms }
	add("Library", anyForms(brokenForms[Library](t, nil, nil)))
	add("Registry", anyForms(brokenForms[Registry](t, nil, nil)))
	add("ErrorCodeTable", anyForms(brokenForms[ErrorCodeTable](t, nil, nil)))
	add("Schema", anyForms(brokenForms(t, fx.newSchema, (*Schema).Close)))
	add("Filter", anyForms(brokenForms(t, fx.newFilter, (*Filter).Close)))
	add("Block", anyForms(brokenForms(t, fx.newBlock, (*Block).Close)))
	add("Server", anyForms(brokenForms(t, fx.newServer, (*Server).Close)))
	for name, typ := range opaqueObjects() {
		if receivers[name] == nil {
			t.Fatalf("no receivers for %s", name)
		}
		ptr := reflect.PointerTo(typ)
		for i := range ptr.NumMethod() {
			m := ptr.Method(i)
			for form, recv := range receivers[name] {
				t.Run(name+"."+m.Name+"/"+form, func(t *testing.T) { callOnBroken(t, fx, name, m, form, recv) })
			}
		}
	}
	if c := freeProbe(t, fx.lib); c != (freeCounters{}) {
		t.Errorf("the refusals left %+v", c)
	}
}

func anyForms[T any](forms map[string]*T) map[string]any {
	out := map[string]any{}
	for k, v := range forms {
		out[k] = v
	}
	return out
}

func callOnBroken(t *testing.T, fx *objectFixture, name string, m reflect.Method, form string, recv any) {
	if form == "zero value" {
		// Its own, so that a call that keeps a lock fails here and not in the next one.
		recv = reflect.New(opaqueObjects()[name]).Interface()
	}
	args := []reflect.Value{reflect.ValueOf(recv)}
	n := m.Type.NumIn()
	if m.Type.IsVariadic() {
		n-- // no options
	}
	for i := 1; i < n; i++ {
		args = append(args, goodArgument(t, fx, m, m.Type.In(i)))
	}
	noPanic(t, func() {
		out := m.Func.Call(args)
		last := len(out) - 1
		if last < 0 {
			return
		}
		if m.Type.Out(last) != reflect.TypeFor[error]() {
			for i, v := range out {
				if v.Kind() == reflect.Slice && v.Len() == 0 {
					continue
				}
				if !v.IsZero() {
					t.Errorf("result %d = %v, want the zero value", i, v)
				}
			}
			return
		}
		err, _ := out[last].Interface().(error)
		if m.Name == "Close" && form != "zero value" {
			if err != nil {
				t.Errorf("closing a nil or closed object is a no-op, got %v", err)
			}
			return
		}
		wantMisuse(t, strings.ToLower(name), err)
		for i := range last {
			if !out[i].IsZero() {
				t.Errorf("result %d of a refused call = %v, want the zero value", i, out[i])
			}
		}
	})
	if name == "Registry" && form == "zero value" {
		free := make(chan struct{})
		go func() {
			_ = recv.(*Registry).Libraries()
			close(free)
		}()
		select {
		case <-free:
		case <-time.After(time.Second):
			t.Fatal("the registry's lock is still held after the call")
		}
	}
}

// goodArgument is an argument nothing is wrong with, so only the receiver can
// be refused.
func goodArgument(t *testing.T, fx *objectFixture, m reflect.Method, typ reflect.Type) reflect.Value {
	t.Helper()
	switch typ {
	case reflect.TypeFor[context.Context]():
		return reflect.ValueOf(context.Background())
	case reflect.TypeFor[Format]():
		return reflect.ValueOf(CSV)
	case reflect.TypeFor[[]byte]():
		return reflect.ValueOf([]byte("1\n"))
	case reflect.TypeFor[string]():
		if strings.HasPrefix(m.Name, "For") || m.Name == "Fetch" {
			return reflect.ValueOf("26.8")
		}
		return reflect.ValueOf("k")
	case reflect.TypeFor[ServerProfile]():
		return reflect.ValueOf(ServerProfile{})
	case reflect.TypeFor[*Block]():
		return reflect.ValueOf(fx.block)
	case reflect.TypeFor[int32]():
		return reflect.ValueOf(int32(6))
	case reflect.TypeFor[int]():
		return reflect.ValueOf(6)
	}
	t.Fatalf("%s takes a %v: give goodArgument one", m.Name, typ)
	return reflect.Value{}
}

// handleKind drives one kind of handle through the copy tests.
type handleKind struct {
	live string
	// pair makes an object and a value copy of it: how to close each, a call
	// that uses the copy, blocked in the library until ctx is done (nil: this
	// kind has no such call), and a call that only uses the copy.
	pair func() handlePair
}

type handlePair struct {
	closeOriginal, closeCopy func() error
	blocked                  func(ctx context.Context) error
	use                      func() error
	dropOriginal, dropCopy   func()
}

func pairOf[T any](o *T, closeIt func(*T) error, blocked func(context.Context, *T) error, use func(*T) error) handlePair {
	c := valueCopy(o)
	p := handlePair{
		closeOriginal: func() error { return closeIt(o) },
		closeCopy:     func() error { return closeIt(c) },
		use:           func() error { return use(c) },
		dropOriginal:  func() { o = nil },
		dropCopy:      func() { c = nil },
	}
	if blocked != nil {
		p.blocked = func(ctx context.Context) error { return blocked(ctx, c) }
	}
	return p
}

func (fx *objectFixture) kinds(t *testing.T) map[string]handleKind {
	block := []byte("!B:1\n")
	return map[string]handleKind{
		"Filter as an option of Rows": {"chs_filter", func() handlePair {
			return pairOf(fx.newFilter(t), (*Filter).Close, func(ctx context.Context, f *Filter) error {
				_, err := fx.schema.RowsContext(ctx, CSV, block, WithRowFilter(f))
				return err
			}, func(f *Filter) error { _, err := fx.schema.Rows(CSV, []byte("1\n"), WithRowFilter(f)); return err })
		}},
		"Filter as an option of Insert": {"chs_filter", func() handlePair {
			return pairOf(fx.newFilter(t), (*Filter).Close, func(ctx context.Context, f *Filter) error {
				_, err := fx.schema.InsertContext(ctx, CSV, block, CSV, WithRowFilter(f))
				return err
			}, func(f *Filter) error {
				_, err := insertEcho(fx.schema, CSV, []byte("1\n"), CSV, WithRowFilter(f))
				return err
			})
		}},
		"Filter as a receiver": {"chs_filter", func() handlePair {
			return pairOf(fx.newFilter(t), (*Filter).Close, func(ctx context.Context, f *Filter) error {
				_, err := f.RowsContext(ctx, CSV, block)
				return err
			}, func(f *Filter) error { _, err := f.Eval(fx.block); return err })
		}},
		"Schema as a receiver": {"chs_schema", func() handlePair {
			return pairOf(fx.newSchema(t), (*Schema).Close, func(ctx context.Context, s *Schema) error {
				_, err := s.RowsContext(ctx, CSV, block)
				return err
			}, func(s *Schema) error { _, err := s.Rows(CSV, []byte("1\n")); return err })
		}},
		"Server as an option of CompileTable": {"chs_server", func() handlePair {
			compile := func(ctx context.Context, stmt string, s *Server) error {
				schema, err := fx.lib.CompileTableContext(ctx, stmt, OnServer(s))
				if err == nil {
					err = schema.Close()
				}
				return err
			}
			return pairOf(fx.newServer(t), (*Server).Close,
				func(ctx context.Context, s *Server) error { return compile(ctx, "!B:x", s) },
				func(s *Server) error { return compile(context.Background(), objectTable, s) })
		}},
		// chs_filter_eval_block takes no body and no options, so no call can be held in it.
		"Block as a parameter": {"chs_block", func() handlePair {
			return pairOf(fx.newBlock(t), (*Block).Close, nil,
				func(b *Block) error { _, err := fx.filter.Eval(b); return err })
		}},
	}
}

func forEachKind(t *testing.T, f func(t *testing.T, fx *objectFixture, k handleKind)) {
	fx := newObjectFixture(t)
	kinds := fx.kinds(t)
	for _, name := range slices.Sorted(maps.Keys(kinds)) {
		t.Run(name, func(t *testing.T) { f(t, fx, kinds[name]) })
	}
}

// wantFrees requires that no handle was freed twice or inside a call.
func wantFrees(t *testing.T, lib *Library, before freeCounters) {
	t.Helper()
	if c := freeProbe(t, lib); c != before {
		t.Errorf("the frees probe reads %+v, want %+v: one release per handle, after the calls it was given to", c, before)
	}
}

// TestStubObjectAndItsCopyReleaseOnce closes an object and its value copy in
// both orders, and from two goroutines at once.
func TestStubObjectAndItsCopyReleaseOnce(t *testing.T) {
	forEachKind(t, func(t *testing.T, fx *objectFixture, k handleKind) {
		live, frees := liveCount(t, fx.lib, k.live), freeProbe(t, fx.lib)
		orders := map[string]func(p handlePair) [2]func() error{
			"original first": func(p handlePair) [2]func() error { return [2]func() error{p.closeOriginal, p.closeCopy} },
			"copy first":     func(p handlePair) [2]func() error { return [2]func() error{p.closeCopy, p.closeOriginal} },
		}
		for name, order := range orders {
			p := k.pair()
			for i, closeOne := range order(p) {
				if err := closeOne(); err != nil {
					t.Errorf("%s: close %d: %v", name, i, err)
				}
				if n := liveCount(t, fx.lib, k.live); n != live {
					t.Errorf("%s: live %s after close %d = %d, want %d", name, k.live, i, n, live)
				}
			}
			var ue *UsageError
			if err := p.use(); !errors.As(err, &ue) {
				t.Errorf("%s: using the copy afterwards = %v, want a *UsageError", name, err)
			}
			wantFrees(t, fx.lib, frees)
		}
		for range 500 {
			p := k.pair()
			start := make(chan struct{})
			var wg sync.WaitGroup
			for _, closeOne := range []func() error{p.closeOriginal, p.closeCopy} {
				wg.Go(func() {
					<-start
					if err := closeOne(); err != nil {
						t.Errorf("a concurrent close: %v", err)
					}
				})
			}
			close(start)
			wg.Wait()
		}
		wantFrees(t, fx.lib, frees)
		if n := liveCount(t, fx.lib, k.live); n != live {
			t.Errorf("live %s after the concurrent closes = %d, want %d", k.live, n, live)
		}
	})
}

// inCall runs a blocked call, then during while the library is inside it, then
// lets the call end, and requires its cancellation.
func inCall(t *testing.T, lib *Library, call func(context.Context) error, during func()) {
	t.Helper()
	before := cancelProbe(t, lib).Inflight
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- call(ctx) }()
	waitInflight(t, lib, before+1)
	during()
	cancel()
	var ce *CanceledError
	if err := <-done; !errors.As(err, &ce) {
		t.Errorf("the call = %v, want a *CanceledError", err)
	}
}

// TestStubCloseWaitsForACallOnTheCopy: closing the original while a call runs
// on its copy waits for that call.
func TestStubCloseWaitsForACallOnTheCopy(t *testing.T) {
	forEachKind(t, func(t *testing.T, fx *objectFixture, k handleKind) {
		live, frees := liveCount(t, fx.lib, k.live), freeProbe(t, fx.lib)
		p := k.pair()
		if p.blocked == nil {
			_ = p.closeOriginal()
			return
		}
		closed := make(chan struct{})
		inCall(t, fx.lib, p.blocked, func() {
			go func() {
				_ = p.closeOriginal()
				close(closed)
			}()
			select {
			case <-closed:
				t.Error("Close returned while a call that was given the copy still ran")
			case <-time.After(50 * time.Millisecond):
			}
			if n := liveCount(t, fx.lib, k.live); n != live+1 {
				t.Errorf("live %s during the call = %d, want %d", k.live, n, live+1)
			}
		})
		<-closed
		wantFrees(t, fx.lib, frees)
		if n := liveCount(t, fx.lib, k.live); n != live {
			t.Errorf("live %s after the call = %d, want %d", k.live, n, live)
		}
	})
}

// TestStubCollectingTheOriginalKeepsTheCopy: a copy keeps the handle. The
// original is dropped and collected before the copy is used, and the handle is
// released once, after the last of the two is gone.
func TestStubCollectingTheOriginalKeepsTheCopy(t *testing.T) {
	forEachKind(t, func(t *testing.T, fx *objectFixture, k handleKind) {
		live, frees := liveCount(t, fx.lib, k.live), freeProbe(t, fx.lib)
		p := k.pair()
		p.closeOriginal = nil
		p.dropOriginal()
		collectTwice()
		if n := liveCount(t, fx.lib, k.live); n != live+1 {
			t.Errorf("live %s with only the copy left = %d, want %d", k.live, n, live+1)
		}
		if err := p.use(); err != nil {
			t.Errorf("using the copy: %v", err)
		}
		if p.blocked != nil {
			inCall(t, fx.lib, p.blocked, func() {
				collectTwice()
				if n := liveCount(t, fx.lib, k.live); n != live+1 {
					t.Errorf("live %s during the call = %d, want %d", k.live, n, live+1)
				}
			})
		}
		p.dropCopy()
		waitLive(t, fx.lib, k.live, live)
		wantFrees(t, fx.lib, frees)
	})
}

// collectTwice runs two collections, and gives the cleanups they queued time
// to run.
func collectTwice() {
	for range 2 {
		runtime.GC()
		time.Sleep(5 * time.Millisecond)
	}
}

// TestStubAnObjectOnlyTheCallHoldsLivesThroughIt: the caller keeps no
// reference of its own to the filter or server it hands over, and a collection
// runs while the library is inside the call.
func TestStubAnObjectOnlyTheCallHoldsLivesThroughIt(t *testing.T) {
	fx := newObjectFixture(t)
	block := []byte("!B:1\n")
	calls := map[string]struct {
		live string
		call func(context.Context) error
	}{
		"WithRowFilter in Rows": {"chs_filter", func(ctx context.Context) error {
			_, err := fx.schema.RowsContext(ctx, CSV, block, WithRowFilter(fx.newFilter(t)))
			return err
		}},
		"WithRowFilter in Insert": {"chs_filter", func(ctx context.Context) error {
			_, err := fx.schema.InsertContext(ctx, CSV, block, CSV, WithRowFilter(fx.newFilter(t)))
			return err
		}},
		"the filter's own Rows": {"chs_filter", func(ctx context.Context) error {
			_, err := fx.newFilter(t).RowsContext(ctx, CSV, block)
			return err
		}},
		"OnServer in CompileTable": {"chs_server", func(ctx context.Context) error {
			_, err := fx.lib.CompileTableContext(ctx, "!B:x", OnServer(fx.newServer(t)))
			return err
		}},
	}
	for _, name := range slices.Sorted(maps.Keys(calls)) {
		c := calls[name]
		t.Run(name, func(t *testing.T) {
			live, frees := liveCount(t, fx.lib, c.live), freeProbe(t, fx.lib)
			inCall(t, fx.lib, c.call, func() {
				collectTwice()
				if n := liveCount(t, fx.lib, c.live); n != live+1 {
					t.Errorf("live %s during the call = %d, want %d", c.live, n, live+1)
				}
			})
			waitLive(t, fx.lib, c.live, live)
			wantFrees(t, fx.lib, frees)
		})
	}
}

// TestStubAnAnswerWithoutVerdictsHandsNothingOut: a call given a filter whose
// answer lacks what the filter adds returns an *InternalError and no part of
// the answer, the export and the output rows included.
func TestStubAnAnswerWithoutVerdictsHandsNothingOut(t *testing.T) {
	lib := openStub(t, "filter-answers")
	schema, err := lib.CompileTable(objectTable)
	if err != nil {
		t.Fatal(err)
	}
	defer schema.Close()
	filter, err := schema.CompileFilter("k > 1")
	if err != nil {
		t.Fatal(err)
	}
	defer filter.Close()
	check := func(call, body string, result any, err error) {
		t.Helper()
		var ie *InternalError
		if !errors.As(err, &ie) {
			t.Errorf("%s of %q = %v, want an *InternalError", call, body, err)
		}
		if !reflect.ValueOf(result).IsZero() {
			t.Errorf("%s of %q handed out %.200s", call, body, fmt.Sprint(result))
		}
	}
	for _, body := range []string{"!V:no_verdicts", "!V:one_verdict_missing", "!V:skipped_row_without_verdict", "!V:no_rows_and_no_counts"} {
		res, err := schema.Rows(CSV, []byte(body), WithRowFilter(filter), WithExport(CSV))
		check("Rows", body, res, err)
	}
	for _, body := range []string{"!V:no_counts", "!V:no_rows_cut", "!V:no_rows_undecided"} {
		res, err := schema.Insert(CSV, []byte(body), CSV, WithRowFilter(filter))
		check("Insert", body, res, err)
	}
	for _, body := range []string{"!V:no_verdicts", "!V:one_verdict_missing"} {
		res, err := filter.Rows(CSV, []byte(body))
		check("Filter.Rows", body, res, err)
	}
}
