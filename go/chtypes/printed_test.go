package chtypes

// printed_test.go: what a public object shows in every way Go prints one
// (docs/guides/fetch-v1.md §8, "What a printed object shows"), by the sections
// printed_objects and printing_ways of tests/fixtures/redirect-rules/cases.json.

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

type printedRow struct {
	Name, Token, Base, Printed string
	AnonymousToken             string `json:"anonymous_token"`
	SameAs                     string `json:"same_as"`
	Hidden                     []string
}

type printingWay struct {
	Name, Language, Way string
	Of                  []string
}

func readPrintingRules(t *testing.T) (rows []printedRow, ways []printingWay) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(repoRootDir(t), "tests", "fixtures", "redirect-rules", "cases.json"))
	if errors.Is(err, os.ErrNotExist) {
		t.Skipf("SKIPPED: the shared redirect-rules table is not beside this checkout (%v)", err)
	}
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		PrintedObjects []json.RawMessage `json:"printed_objects"`
		PrintingWays   []printingWay     `json:"printing_ways"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	for _, b := range table.PrintedObjects {
		var row printedRow
		d := json.NewDecoder(bytes.NewReader(b))
		d.DisallowUnknownFields() // a field this test does not read is not judged
		if err := d.Decode(&row); err != nil || len(row.Hidden) == 0 {
			t.Fatalf("a row of printed_objects: %+v, %v", row, err)
		}
		rows = append(rows, row)
	}
	for _, w := range table.PrintingWays {
		if w.Language == "go" {
			ways = append(ways, w)
		}
	}
	if len(rows) == 0 || len(ways) == 0 {
		t.Fatalf("the table has %d printed objects and %d ways of Go", len(rows), len(ways))
	}
	return rows, ways
}

// printAs prints v in way.
func printAs(t *testing.T, way string, v any) string {
	t.Helper()
	var out bytes.Buffer
	switch way {
	case "%v", "%+v", "%#v", "%s", "%q", "%x", "%X", "%d":
		fmt.Fprintf(&out, way, v)
	case "json.Marshal":
		b, err := json.Marshal(v)
		fmt.Fprintf(&out, "%s %v", b, err)
	case "slog.JSONHandler":
		slog.New(slog.NewJSONHandler(&out, nil)).Info("m", "k", v)
	case "slog.TextHandler":
		slog.New(slog.NewTextHandler(&out, nil)).Info("m", "k", v)
	default:
		t.Fatalf("the table prints an object by %q, which this test does not know", way)
	}
	return out.String()
}

// printedAs is v as the table says it is printed: itself, or what of it a
// caller's own value holds. Both a value and a pointer to it are held.
func printedAs(t *testing.T, of string, v any) []any {
	t.Helper()
	pointer := reflect.New(reflect.TypeOf(v))
	pointer.Elem().Set(reflect.ValueOf(v))
	var out []any
	for _, held := range []reflect.Value{reflect.ValueOf(v), pointer} {
		switch of {
		case "value", "pointer":
			if (of == "pointer") == (held == pointer) {
				out = append(out, held.Interface())
			}
		case "exported field":
			s := reflect.New(reflect.StructOf([]reflect.StructField{{Name: "Held", Type: held.Type()}})).Elem()
			s.Field(0).Set(held)
			out = append(out, s.Interface(), s.Addr().Interface())
		case "map value":
			m := reflect.MakeMap(reflect.MapOf(reflect.TypeFor[string](), held.Type()))
			m.SetMapIndex(reflect.ValueOf("held"), held)
			out = append(out, m.Interface(), map[string]any{"held": held.Interface()})
		case "slice element":
			s := reflect.MakeSlice(reflect.SliceOf(held.Type()), 0, 1)
			out = append(out, reflect.Append(s, held).Interface(), []any{held.Interface()})
		default:
			t.Fatalf("the table prints an object as %q, which this test does not know", of)
		}
	}
	return out
}

// answersOfTheLibrary are the exported types no fetch option, base or token
// reaches: what a loaded build answers, what a caller gives one, and names.
var answersOfTheLibrary = strings.Fields(`
	AtMergeEntry BatchResult Block BlockOption CallError Capabilities Column ColumnDefault ColumnsOption
	CompileOption Computed DeclinedLayer DeclinedSetting DeclinedTier DefaultKind DefaultSupport DeferDefaults DiscoverQueryParam
	DiscoveredColumn Discovery DocFlags EngineCell ErrorCode ErrorCodeEntry ErrorCodeTable EvalOption Filter FilterOption FilterOutcome
	FilterResult FilterRowError Format Framing Header InsertCallOption InsertOption InsertResult InternalError MergeReason Outcome
	ParamEncoding Posture Reason RefusalSite RowFilterOption RowOption RowResult RowsOption Schema SchemaDescription SchemaError
	SchemaReplicated SchemaServer Server ServerProfile SettingsOption SetupOptions Source Span Status Transform UnsupportedError
	Value Verdict VerdictBasis
`)

// Every exported type is one this test prints, or one that holds nothing of a
// fetch. A new type is neither, and fails here until it is looked at.
func wantEveryExportedType(t *testing.T, printed map[string]bool) {
	t.Helper()
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	declared := map[string]bool{}
	for _, name := range files {
		if strings.HasSuffix(name, "_test.go") {
			continue
		}
		f, err := parser.ParseFile(token.NewFileSet(), name, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		for _, d := range f.Decls {
			if g, ok := d.(*ast.GenDecl); ok && g.Tok == token.TYPE {
				for _, s := range g.Specs {
					if name := s.(*ast.TypeSpec).Name; name.IsExported() {
						declared[name.Name] = true
					}
				}
			}
		}
	}
	for name := range declared {
		if named := slices.Contains(answersOfTheLibrary, name); printed[name] == named {
			t.Errorf("the type %s is printed here: %v, and is named as one that holds nothing of a fetch: %v; want one of the two", name, printed[name], named)
		}
	}
	for _, name := range slices.Concat(answersOfTheLibrary, sortedKeys(printed)) {
		if !declared[name] {
			t.Errorf("%s is no exported type of the package", name)
		}
	}
}

func sortedKeys(m map[string]bool) []string {
	var out []string
	for k := range m {
		out = append(out, k)
	}
	slices.Sort(out)
	return out
}

// loginFront passes to origin what carries row's token, and answers anything else
// 401; its login server gives an anonymous token to whoever asks. What is under
// /refused/ it answers 403 with the token in every place an answer has.
func loginFront(t *testing.T, origin string, row *printedRow) string {
	t.Helper()
	to, err := url.Parse(origin)
	if err != nil {
		t.Fatal(err)
	}
	pass := httputil.NewSingleHostReverseProxy(to)
	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		token := cmp.Or(row.Token, row.AnonymousToken)
		switch {
		case r.URL.Path == "/token" && row.AnonymousToken != "":
			_ = json.NewEncoder(w).Encode(map[string]string{"token": token})
		case token != "" && r.Header.Get("Authorization") != "Bearer "+token:
			w.Header().Set("WWW-Authenticate", `Bearer realm="`+srv.URL+`/token"`)
			w.WriteHeader(http.StatusUnauthorized)
		case strings.Contains(r.URL.Path, "/refused/"):
			w.Header().Set("WWW-Authenticate", "Bearer "+token)
			w.WriteHeader(http.StatusForbidden)
			_, _ = io.WriteString(w, token)
		default:
			pass.ServeHTTP(w, r)
		}
	}))
	t.Cleanup(srv.Close)
	return srv.URL
}

// printedObjects makes every public object of a fetch whose bases are bases and
// whose download token is token, each given as the option and in the variable.
func printedObjects(t *testing.T, fx *flightFixture, bases []string, token string) map[string][]any {
	t.Helper()
	made := map[string][]any{}
	add := func(v any) {
		for v != nil {
			at := reflect.ValueOf(v)
			if at.Kind() == reflect.Pointer {
				at = at.Elem()
			}
			made[at.Type().Name()] = append(made[at.Type().Name()], at.Interface())
			err, ok := v.(error)
			if !ok {
				return
			}
			if v = nil; errors.Unwrap(err) != nil {
				v = errors.Unwrap(err)
			}
		}
	}
	out := captureOpenWarnings(t)
	served := bases
	for _, way := range []string{"option", "variable"} {
		for _, mode := range []string{"fetched", "refused", "unpublished", "canceled"} {
			if err := os.RemoveAll(fx.cache); err != nil {
				t.Fatal(err)
			}
			if bases = served; mode == "refused" {
				bases = []string{strings.Replace(served[0], "/chtypes/", "/refused/", 1)}
			}
			o := FetchOptions{CacheDir: fx.cache, SystemDirs: []string{}, TrustedKeys: []string{fx.trusted}}
			t.Setenv(ocifetch.EnvBasesName, "")
			t.Setenv(ocifetch.EnvTokenName, "")
			if way == "option" {
				o.Bases, o.Token = bases, token
			} else {
				t.Setenv(ocifetch.EnvBasesName, strings.Join(bases, ","))
				t.Setenv(ocifetch.EnvTokenName, token)
			}
			option := WithFetchOptions(o)
			reg, err := NewRegistry(option, WithAutoFetch(true))
			if err != nil {
				t.Fatal(err)
			}
			for _, v := range []any{o, option, reg} {
				add(v)
			}
			ended := attemptsOf(t, reg)
			ctx, cancel := context.WithCancel(t.Context())
			request := map[string]string{"fetched": "26.8", "refused": "26.8", "unpublished": "26.9", "canceled": "26.8"}[mode]
			if mode == "canceled" {
				cancel()
			}
			res, err := reg.Fetch(ctx, request)
			add(res)
			add(err)
			lib, err := reg.ForContext(ctx, request) // the library is none, so this is an error of the loader's at best
			if lib != nil {
				add(lib)
			}
			add(err)
			// A canceled fetch may or may not have installed the build, so what is
			// installed after it depends on timing and is not printed.
			if mode != "canceled" {
				installed, err := reg.Installed()
				for _, res := range installed {
					add(res)
				}
				add(err)
			}
			misuse := o
			misuse.TrustedKeys = []string{"no key"}
			if reg, err = NewRegistry(WithFetchOptions(misuse)); err != nil {
				t.Fatal(err)
			}
			_, err = reg.Fetch(t.Context(), "26.8")
			add(err)
			// What an open that found a build keeps of it.
			add(&Library{Version: res.Version, Path: res.LibraryPath, resolved: &res, info: BuildInfo{}})
			add(BuildInfo{})
			add(&CanceledError{})
			add(&Revocation{Advisories: []Advisory{{}}})
			add(Advisory{})
			cancel()
			ended(way + " " + mode) // the next round empties the cache folder
		}
	}
	add(printedText(out.String()))
	return made
}

// attemptsOf follows what the opens and fetches of reg begin, and gives the wait for
// the end of all of it. A canceled call returns at once, and what it began may still
// write into the cache then.
func attemptsOf(t *testing.T, reg *Registry) (ended func(round string)) {
	var attempts, fetches []<-chan struct{} // under reg.mu
	reg.onWait = func(request string) {
		reg.mu.Lock()
		defer reg.mu.Unlock()
		if f := reg.flights[request]; f != nil {
			attempts = append(attempts, f.done)
		}
	}
	reg.onFetchWait = func(request string) {
		reg.mu.Lock()
		defer reg.mu.Unlock()
		if f := reg.fetches[request]; f != nil { // none is one that has ended
			fetches = append(fetches, f.done)
		}
	}
	all := func(round, what string, of *[]<-chan struct{}) {
		t.Helper()
		reg.mu.Lock()
		waits := *of
		reg.mu.Unlock()
		for _, done := range waits {
			select {
			case <-done:
			case <-time.After(flightBound):
				t.Fatalf("%s: %s of the round has not ended after %v", round, what, flightBound)
			}
		}
	}
	return func(round string) {
		t.Helper()
		all(round, "an open", &attempts) // an open begins its fetch before it ends
		all(round, "a fetch", &fetches)
	}
}

// printedText is what an open printed of its warnings.
type printedText string

var (
	addresses = regexp.MustCompile(`(0[xX])?[0-9a-fA-F]{6,}|[0-9]{9,}`)
	times     = regexp.MustCompile(`"?time"?[:=]\S+`)
)

func TestWhatAPrintedObjectShows(t *testing.T) {
	rows, ways := readPrintingRules(t)
	fx := newFetchFixture(t)
	fx.cache = filepath.Join(t.TempDir(), "cache")
	printed := map[string]string{} // by row, object, way and form
	names := map[string]bool{}
	var row printedRow
	front := loginFront(t, fx.origin, &row) // one address for every row, so two of them can print the same
	for _, row = range rows {
		var bases []string
		token := cmp.Or(row.Token, row.AnonymousToken)
		show := row.Printed
		if row.Base != "" {
			// A host that is there and listens to nothing: no lookup is waited for.
			at := strings.NewReplacer("https://zz-host.test", "https://127.0.0.1:1", "zz-word@zz-host.test", "zz-word@127.0.0.1:1")
			bases, show = []string{at.Replace(row.Base)}, at.Replace(show)
		} else {
			bases = []string{front + "/s-fetch-installs/chtypes/v1"}
		}
		made := printedObjects(t, fx, bases, row.Token)
		if token != "" {
			if res := made["Resolved"]; !slices.ContainsFunc(res, func(v any) bool { return v.(Resolved).Version != "" }) {
				t.Fatalf("%s: nothing was fetched: %+v", row.Name, made["ArtifactError"])
			}
		}
		for name, objects := range made {
			names[name] = true
			for i, v := range objects {
				for _, way := range ways {
					for _, of := range way.Of {
						for j, as := range printedAs(t, of, v) {
							text := printAs(t, way.Way, as)
							at := fmt.Sprintf("%s %d, %s of a %s, %d", name, i, way.Way, of, j)
							for _, hidden := range row.Hidden {
								if strings.Contains(text, hidden) {
									t.Errorf("%s: %s holds %q: %.600s", row.Name, at, hidden, text)
								}
							}
							printed[row.Name+": "+at] = times.ReplaceAllString(addresses.ReplaceAllString(text, "#"), "")
							// The first options are those that were given the base.
							if name == "FetchOptions" && i == 0 && row.Base != "" && !slices.Contains([]string{"%x", "%X"}, way.Way) && !strings.Contains(text, show) {
								t.Errorf("%s: %s does not show %q: %.600s", row.Name, at, show, text)
							}
						}
					}
				}
			}
		}
		if row.SameAs != "" {
			compared := 0
			for at, text := range printed {
				rest, ok := strings.CutPrefix(at, row.Name+": ")
				if !ok {
					continue
				}
				compared++
				if other := printed[row.SameAs+": "+rest]; other != text {
					t.Errorf("%s: %s prints another text than for %s:\n%.600s\n%.600s", row.Name, rest, row.SameAs, text, other)
				}
			}
			if compared == 0 {
				t.Errorf("%s: nothing to compare with %s", row.Name, row.SameAs)
			}
		}
	}
	delete(names, "printedText") // the test's own
	for name := range names {    // the causes, and the errors of misuse, are other packages' types
		if !ast.IsExported(name) || name == "FetchError" || name == "PinningError" || name == "LoadError" {
			delete(names, name)
		}
	}
	wantEveryExportedType(t, names)
}

// Options are read from JSON as any struct is, and what is printed of them is no
// setting that works: a token in it is refused before any request.
func TestFetchOptionsAreReadFromJSON(t *testing.T) {
	var o FetchOptions
	if err := json.Unmarshal([]byte(`{"Bases":["https://a.test/r?x=y"],"Token":"word","Offline":true}`), &o); err != nil {
		t.Fatal(err)
	}
	if want := (FetchOptions{Bases: []string{"https://a.test/r?x=y"}, Token: "word", Offline: true}); !reflect.DeepEqual(o, want) {
		t.Errorf("read %#v", o)
	}
	b, err := json.Marshal(o)
	if err != nil {
		t.Fatal(err)
	}
	var again FetchOptions
	if err := json.Unmarshal(b, &again); err != nil {
		t.Fatal(err)
	}
	if _, err := CacheRoot(again); !errors.Is(err, ErrSourceIncompatible) {
		t.Errorf("options read from %s: %v, want the token refused", b, err)
	}
	// Printing takes nothing from the options themselves.
	if o.Token != "word" || o.Bases[0] != "https://a.test/r?x=y" {
		t.Errorf("printing changed the options to %q, %q", o.Token, o.Bases)
	}
	if got := fmt.Sprintf("%v", &o); !strings.Contains(got, "(set)") {
		t.Errorf("%s does not say that a token is set", got)
	}
	if got := fmt.Sprintf("%v %v", FetchOptions{}, (*FetchOptions)(nil)); strings.Contains(got, "(set)") || !strings.HasSuffix(got, "<nil>") {
		t.Errorf("empty options and none are printed as %s", got)
	}
}
