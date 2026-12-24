package chtypes

// member_parity_test.go: every member of the ABI's documents reaches a caller
// under the name docs/reference/bindings-v1.md gives it, and every option builds
// the member it is named for. tests/fixtures/abi-v2/members.json is generated
// from the description and that page by scripts/abi-v2/check-member-parity.py,
// and the four bindings read the same file. A field this package has and the
// page does not, or the other way round, fails here too.

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

type memberField struct {
	Field string  `json:"field"`
	From  *string `json:"from"`
	Go    string  `json:"go"`
}

type memberFixture struct {
	Schema    string                   `json:"schema"`
	Types     map[string][]memberField `json:"types"`
	Documents []struct {
		ID       string          `json:"id"`
		Document string          `json:"document"`
		Type     string          `json:"type"`
		Doc      json.RawMessage `json:"doc"`
		Want     any             `json:"want"`
	} `json:"documents"`
	Inputs map[string]map[string]any `json:"inputs"`
}

func loadMemberFixture(t *testing.T) memberFixture {
	t.Helper()
	path := filepath.Join("..", "..", "tests", "fixtures", "abi-v2", "members.json")
	raw, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		if os.Getenv("CHTYPES_REQUIRE_FIXTURES") == "1" {
			t.Fatalf("CHTYPES_REQUIRE_FIXTURES=1 and the member fixture is absent: %s", path)
		}
		t.Skipf("SKIP: member fixture absent (%s): the shared fixture is not in this tree", path)
	}
	if err != nil {
		t.Fatal(err)
	}
	var f memberFixture
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Schema != "chtypes.abi-v2.members-fixture/1" || len(f.Documents) == 0 || len(f.Types) == 0 || len(f.Inputs) == 0 {
		t.Fatalf("the member fixture is not the one this test was written for: %q", f.Schema)
	}
	return f
}

// memberCheck compares decoded results with the fixture's, field by field.
type memberCheck struct {
	t      *testing.T
	types  map[string][]memberField
	seen   map[string]bool
	values int
}

func (c *memberCheck) compare(at string, want any, got reflect.Value) {
	c.t.Helper()
	if got.Kind() == reflect.Pointer {
		if got.IsNil() {
			if want != nil {
				c.t.Errorf("%s: nil, want %v", at, want)
			}
			return
		}
		got = got.Elem()
	}
	if want == nil {
		if !got.IsZero() && !(got.Kind() == reflect.Slice && got.Len() == 0) {
			c.t.Errorf("%s: %v, want nothing", at, got)
		}
		return
	}
	switch got.Kind() {
	case reflect.Struct:
		c.record(at, want, got)
	case reflect.Slice:
		list, ok := want.([]any)
		if !ok || len(list) != got.Len() {
			c.t.Errorf("%s: %d entries, want %v", at, got.Len(), want)
			return
		}
		for i, w := range list {
			c.compare(fmt.Sprintf("%s[%d]", at, i), w, got.Index(i))
		}
	case reflect.Map:
		m, ok := want.(map[string]any)
		if !ok || len(m) != got.Len() {
			c.t.Errorf("%s: %v, want %v", at, got, want)
			return
		}
		for k, w := range m {
			v := got.MapIndex(reflect.ValueOf(k))
			if !v.IsValid() {
				c.t.Errorf("%s: no key %q", at, k)
				continue
			}
			c.compare(at+"."+k, w, v)
		}
	case reflect.Interface:
		c.compare(at, want, got.Elem())
	default:
		c.values++
		var g string
		switch {
		case got.Kind() == reflect.String:
			g = got.String()
		case got.CanInt():
			g = strconv.FormatInt(got.Int(), 10)
		case got.CanUint():
			g = strconv.FormatUint(got.Uint(), 10)
		default:
			g = fmt.Sprint(got.Interface())
		}
		w := fmt.Sprint(want)
		if n, ok := want.(float64); ok {
			w = strconv.FormatFloat(n, 'f', -1, 64)
		} else if o, ok := want.(map[string]any); ok {
			raw, err := base64.StdEncoding.DecodeString(fmt.Sprint(o["b64"]))
			if err != nil {
				c.t.Errorf("%s: the fixture's value is not bytes: %v", at, want)
				return
			}
			w = string(raw)
		}
		if g != w {
			c.t.Errorf("%s: %q, want %q", at, g, w)
		}
	}
}

func (c *memberCheck) record(at string, want any, got reflect.Value) {
	c.t.Helper()
	name := got.Type().Name()
	fields, ok := c.types[name]
	if !ok {
		c.t.Errorf("%s: %s is not a result type of the reference", at, name)
		return
	}
	have := map[string]bool{}
	for i := range got.NumField() {
		if f := got.Type().Field(i); f.IsExported() {
			have[f.Name] = true
		}
	}
	members, _ := want.(map[string]any)
	for _, f := range fields {
		if !have[f.Go] {
			if !c.seen[name] {
				c.t.Errorf("%s has no field %s, which the reference gives it", name, f.Go)
			}
			continue
		}
		delete(have, f.Go)
		w, in := members[f.Field]
		if !in && f.From == nil {
			continue // derived from other fields; its own tests cover it
		}
		c.compare(at+"."+f.Go, w, got.FieldByName(f.Go))
	}
	for extra := range have {
		if !c.seen[name] {
			c.t.Errorf("%s.%s is not a field the reference gives it", name, extra)
		}
	}
	c.seen[name] = true
}

func TestMemberParityDocuments(t *testing.T) {
	f := loadMemberFixture(t)
	c := &memberCheck{t: t, types: f.Types, seen: map[string]bool{}}
	fast := 0
	for _, d := range f.Documents {
		type decoded struct {
			by string
			v  any
		}
		var got []decoded
		var err error
		add := func(by string, v any, e error) {
			got, err = append(got, decoded{by, v}), errors.Join(err, e)
		}
		switch d.Document {
		case "row":
			v, e := decodeRow(d.Doc)
			add("", v, e)
		case "batch":
			// Both paths of the batch decoder: the generic one, which any document
			// falls back to, must not hide what the fast one leaves out.
			if v, ok := decodeBatchFast(d.Doc, nil); ok {
				fast++
				add("fast ", v, nil)
			}
			v, e := decodeBatchGeneric(d.Doc, nil)
			add("generic ", v, e)
		case "insert_result":
			v, e := decodeInsertResult(d.Doc, nil)
			add("", v, e)
		case "filter_result":
			v, e := decodeFilterResult(d.Doc)
			add("", v, e)
		case "schema_description":
			v, e := decodeSchemaDescription(d.Doc)
			add("", v, e)
		case "discovery":
			v, e := decodeDiscovery(d.Doc)
			add("", v, e)
		case "error_code_table":
			v, e := decodeErrorCodes(d.Doc)
			if e != nil {
				t.Errorf("%s: %v", d.ID, e)
				continue
			}
			add("", v.All(), nil)
		case "build_info":
			v, e := decodeBuildInfo(d.Doc)
			add("", v, e)
		default:
			t.Errorf("%s: this test reads no %s document", d.ID, d.Document)
			continue
		}
		if err != nil {
			t.Errorf("%s: %v", d.ID, err)
			continue
		}
		for _, g := range got {
			c.compare(g.by+d.ID, d.Want, reflect.ValueOf(g.v))
		}
	}
	for name := range f.Types {
		if !c.seen[name] {
			t.Errorf("no sample reached %s", name)
		}
	}
	if fast == 0 {
		t.Error("the fast batch decoder answered no sample")
	}
	if c.values < 1000 {
		t.Errorf("only %d values were compared", c.values)
	}
}

// memberBytes is a fixture's `<key>` or `<key>_b64` as the bytes it stands for.
func memberBytes(t *testing.T, o map[string]any, key string) string {
	t.Helper()
	if s, ok := o[key].(string); ok {
		return s
	}
	s, _ := o[key+"_b64"].(string)
	raw, err := base64.StdEncoding.DecodeString(s)
	if err != nil || len(raw) == 0 {
		t.Fatalf("%v has no %s", o, key)
	}
	return string(raw)
}

func TestMemberParityOptions(t *testing.T) {
	f := loadMemberFixture(t)
	text := func(v any) string { return v.(string) }
	entries := func(v any) (out []map[string]any) {
		for _, e := range v.([]any) {
			out = append(out, e.(map[string]any))
		}
		return out
	}
	// The one option of each member. `cancel` is no option of Go's: the call's
	// context carries it, and cancel_test.go covers it.
	insert := map[string]func(v any) InsertCallOption{
		"insertable_columns": func(v any) InsertCallOption {
			var names []string
			for _, e := range entries(v) {
				names = append(names, memberBytes(t, e, "name"))
			}
			return WithInsertableColumns(names)
		},
		"column_defaults": func(v any) InsertCallOption {
			var list []ColumnDefault
			for _, e := range entries(v) {
				list = append(list, ColumnDefault{Name: memberBytes(t, e, "name"), Value: memberBytes(t, e, "value")})
			}
			return WithColumnDefaults(list)
		},
		"defer_defaults": func(v any) InsertCallOption { return WithDeferDefaults(DeferDefaults(text(v))) },
		"memory_limit_bytes": func(v any) InsertCallOption {
			n, err := strconv.ParseUint(text(v), 10, 64)
			if err != nil {
				t.Fatal(err)
			}
			return WithMemoryLimit(n)
		},
	}
	schema := map[string]func(v any) CompileOption{
		"posture": func(v any) CompileOption { return WithPosture(Posture(text(v))) },
	}
	filter := map[string]func(v any) FilterOption{
		"param_encoding": func(v any) FilterOption { return WithParamEncoding(ParamEncoding(text(v))) },
	}
	check := func(name string, got []byte, err error) {
		t.Helper()
		var doc map[string]any
		if err == nil {
			err = json.Unmarshal(got, &doc)
		}
		want := map[string]any{}
		for k, v := range f.Inputs[name] {
			if k != "cancel" {
				want[k] = v
			}
		}
		if err != nil || !reflect.DeepEqual(doc, want) {
			t.Errorf("%s: %s (%v), want %v", name, got, err, want)
		}
	}

	doc, err := insertConfig(namedOptions(t, "insert_options", f.Inputs, insert)).insertOpts.json("insert options")
	check("insert_options", doc, err)
	doc, err = compileConfig(namedOptions(t, "schema_options", f.Inputs, schema)).schemaOpts.json("schema options")
	check("schema_options", doc, err)
	doc, err = filterConfig(namedOptions(t, "filter_options", f.Inputs, filter)).filterOpts.json("filter options")
	check("filter_options", doc, err)

	profile := f.Inputs["server_profile"]
	stringMap := func(key string) map[string]string {
		out := map[string]string{}
		for k, v := range profile[key].(map[string]any) {
			out[k] = v.(string)
		}
		return out
	}
	doc, err = serverProfileJSON(ServerProfile{Timezone: text(profile["timezone"]), Settings: stringMap("settings")})
	check("server_profile", doc, err)
	if n := reflect.TypeFor[ServerProfile]().NumField(); n != len(profile) {
		t.Errorf("ServerProfile has %d fields, the profile %d members", n, len(profile))
	}
	if len(f.Inputs) != 4 {
		t.Errorf("the fixture has %d options documents, this test builds 4", len(f.Inputs))
	}
}

// describedMembers lists, as "document.member", every member of every document
// spec/abi-v2/abi.json marks as an options document.
func describedMembers(t *testing.T) []string {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "spec", "abi-v2", "abi.json"))
	if err != nil {
		t.Fatal(err)
	}
	var d struct {
		Inputs map[string]struct {
			Options bool `json:"options"`
			Schema  struct {
				Properties map[string]json.RawMessage `json:"properties"`
			} `json:"schema"`
		} `json:"inputs"`
	}
	if err := json.Unmarshal(raw, &d); err != nil {
		t.Fatal(err)
	}
	var out []string
	for name, in := range d.Inputs {
		if !in.Options {
			continue
		}
		for key := range in.Schema.Properties {
			out = append(out, name+"."+key)
		}
	}
	if len(out) == 0 {
		t.Fatal("spec/abi-v2/abi.json lists no options member")
	}
	return out
}

// An option the binding has no name for never replaces one the call sets itself:
// over every member of every options document, in both orders, the clash is a
// *UsageError, and the same key alone still goes through.
func TestExtraMemberNeverReplacesTheCallsOwn(t *testing.T) {
	f := loadMemberFixture(t)
	tried := map[string]bool{}
	for name, want := range f.Inputs {
		if name == "server_profile" {
			continue // a struct: it takes no other member
		}
		for key := range want {
			tried[name+"."+key] = true
			raw := rawMember(`"mine"`)
			for order, sets := range map[string][2]any{"named first": {"x", raw}, "extra first": {raw, "x"}} {
				var doc optionDoc
				doc.set(key, sets[0])
				doc.set(key, sets[1])
				doc.set(key, "again")
				var usage *UsageError
				if b, err := doc.json(name); !errors.As(err, &usage) || !strings.Contains(err.Error(), key) {
					t.Errorf("%s.%s, %s: %s, %v, want a *UsageError naming the key", name, key, order, b, err)
				}
			}
			var alone optionDoc
			alone.set(key, raw)
			if b, err := alone.json(name); err != nil || string(b) != `{"`+key+`":"mine"}` {
				t.Errorf("%s.%s alone: %s, %v", name, key, b, err)
			}
		}
	}
	for _, member := range describedMembers(t) {
		if !tried[member] {
			t.Errorf("%s is in spec/abi-v2/abi.json and was not tried", member)
		}
		delete(tried, member)
	}
	for member := range tried {
		t.Errorf("%s was tried and is not in spec/abi-v2/abi.json", member)
	}
	// An empty name is a name like another: the library judges it.
	one := []byte("1")
	for name, doc := range map[string]optionDoc{
		"insert": insertConfig([]InsertCallOption{WithInsertOption("", one)}).insertOpts,
		"row":    rowConfig([]RowOption{WithInsertOption("", one)}).insertOpts,
		"schema": compileConfig([]CompileOption{WithSchemaOption("", one)}).schemaOpts,
		"filter": filterConfig([]FilterOption{WithFilterOption("", one)}).filterOpts,
	} {
		if b, err := doc.json(name); err != nil || string(b) != `{"":1}` {
			t.Errorf("%s options, an empty name: %s, %v", name, b, err)
		}
	}
	// The public options reach that rule.
	for name, doc := range map[string]optionDoc{
		"insert": insertConfig([]InsertCallOption{WithInsertOption("defer_defaults", []byte(`"none"`)), WithDeferDefaults(DeferDefaultsServer)}).insertOpts,
		"schema": compileConfig([]CompileOption{WithPosture(PostureLoad), WithSchemaOption("posture", []byte(`"load"`))}).schemaOpts,
		"filter": filterConfig([]FilterOption{WithParamEncoding(ParamEncodingRaw), WithFilterOption("param_encoding", []byte(`"raw"`))}).filterOpts,
	} {
		var usage *UsageError
		if b, err := doc.json(name); !errors.As(err, &usage) {
			t.Errorf("%s options: %s, %v, want a *UsageError", name, b, err)
		}
	}
}

// namedOptions is every member of an options document through its named option.
func namedOptions[O any](t *testing.T, name string, inputs map[string]map[string]any, by map[string]func(any) O) []O {
	t.Helper()
	var out []O
	for k, v := range inputs[name] {
		if k == "cancel" {
			continue
		}
		o, ok := by[k]
		if !ok {
			t.Errorf("%s.%s has no option", name, k)
			continue
		}
		out = append(out, o(v))
	}
	for k := range by {
		if _, ok := inputs[name][k]; !ok {
			t.Errorf("%s has no member %s", name, k)
		}
	}
	return out
}
