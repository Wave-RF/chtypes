package chtypes

// byte_cases_test.go — the bytes a caller gives reach the library exactly, or
// the call is a *UsageError, and never U+FFFD in their place. The cases are
// tests/fixtures/abi-v2/byte-cases.json, which the four bindings read; what
// arrived is what the stub library says it received.

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/wave-rf/chtypes/go/v2/internal/abi2"
)

type byteCase struct {
	ID    string `json:"id"`
	Bytes []byte `json:"b64"`
	UTF8  bool   `json:"utf8"`
}

type byteCases struct {
	Schema string     `json:"schema"`
	Values []byteCase `json:"values"`
	SQL    []byteCase `json:"sql"`
	Keys   []byteCase `json:"keys"`
	Shown  []struct {
		ID    string `json:"id"`
		Bytes []byte `json:"b64"`
		Text  string `json:"text"`
	} `json:"shown"`
}

func loadByteCases(t *testing.T) byteCases {
	t.Helper()
	path := filepath.Join("..", "..", "tests", "fixtures", "abi-v2", "byte-cases.json")
	raw, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		if os.Getenv("CHTYPES_REQUIRE_FIXTURES") == "1" {
			t.Fatalf("CHTYPES_REQUIRE_FIXTURES=1 and the byte cases are absent: %s", path)
		}
		t.Skipf("SKIP: byte cases absent (%s): the shared fixture is not in this tree", path)
	}
	if err != nil {
		t.Fatal(err)
	}
	var f byteCases
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Schema != "chtypes.abi-v2.byte-cases/1" || len(f.Values) < 260 || len(f.SQL) < 5 || len(f.Keys) < 5 {
		t.Fatalf("the byte cases are not the ones this test was written for: %q, %d values", f.Schema, len(f.Values))
	}
	return f
}

// arrived is the argument the stub answered with: the message of its refusal.
func arrived(t *testing.T, what string, err error) string {
	t.Helper()
	var refused *SchemaError
	if !errors.As(err, &refused) {
		t.Fatalf("%s: %v, want the stub's answer", what, err)
	}
	return refused.Message
}

// member is the bytes of one byte-string member of a document: a JSON string,
// or its base64 form.
func member(t *testing.T, plain any, b64 any) string {
	t.Helper()
	if s, ok := plain.(string); ok {
		return s
	}
	raw, err := base64.StdEncoding.DecodeString(fmt.Sprint(b64))
	if err != nil {
		t.Fatalf("neither text nor base64: %v, %v", plain, b64)
	}
	return string(raw)
}

func TestStubByteCases(t *testing.T) {
	f := loadByteCases(t)
	lib := openStub(t, "ok")
	schema, err := lib.CompileTable("CREATE TABLE t (x Int32) ENGINE = Memory")
	if err != nil {
		t.Fatal(err)
	}
	filter, err := schema.CompileFilter("x = 1")
	if err != nil {
		t.Fatal(err)
	}
	values := map[string]string{}
	names := make([]string, 0, len(f.Values))
	defaults := make([]ColumnDefault, 0, len(f.Values))
	for _, c := range f.Values {
		values[c.ID] = string(c.Bytes)
		names = append(names, string(c.Bytes))
		defaults = append(defaults, ColumnDefault{Name: string(c.Bytes), Value: string(c.Bytes)})
	}

	// Every place a map of values is taken.
	settings := WithSettings(values)
	ask := []byte("!A:settings")
	maps := map[string]func() error{
		"compile":     func() error { _, err := lib.CompileTable("!A:settings", settings); return err },
		"row":         func() error { _, err := schema.Row(JSONEachRow, ask, settings); return err },
		"rows":        func() error { _, err := schema.Rows(JSONEachRow, ask, settings); return err },
		"insert":      func() error { _, err := schema.Insert(JSONEachRow, ask, JSONEachRow, settings); return err },
		"parse block": func() error { _, err := schema.ParseBlock(JSONEachRow, ask, settings); return err },
		"filter rows": func() error { _, err := filter.Rows(JSONEachRow, ask, settings); return err },
		"filter":      func() error { _, err := schema.CompileFilter("!A:settings", settings); return err },
		"params":      func() error { _, err := schema.CompileFilter("!A:query_params", WithFilterParams(values)); return err },
	}
	for _, e := range []ParamEncoding{ParamEncodingEscaped, ParamEncodingRaw} {
		maps["params "+string(e)] = func() error {
			_, err := schema.CompileFilter("!A:query_params", WithFilterParams(values), WithParamEncoding(e))
			return err
		}
	}
	docs := map[string]string{}
	for what, call := range maps {
		docs[what] = arrived(t, what, call())
	}
	profile, err := serverProfileJSON(ServerProfile{Settings: values})
	if err != nil {
		t.Fatal(err)
	}
	var server struct {
		Settings json.RawMessage `json:"settings"`
	}
	if err := json.Unmarshal(profile, &server); err != nil {
		t.Fatal(err)
	}
	docs["server profile"] = string(server.Settings)
	resetSetup(t)
	if err := Setup(SetupOptions{Defaults: values}); err != nil {
		t.Fatal(err)
	}
	_, def, err := commitSetup()
	if err != nil {
		t.Fatal(err)
	}
	docs["setup defaults"] = string(def)
	resetSetup(t)
	for what, doc := range docs {
		var got map[string]any
		if err := json.Unmarshal([]byte(doc), &got); err != nil || len(got) != len(f.Values) {
			t.Fatalf("%s: %d values arrived, %v", what, len(got), err)
		}
		for _, c := range f.Values {
			object, _ := got[c.ID].(map[string]any)
			if v := member(t, got[c.ID], object["b64"]); v != string(c.Bytes) {
				t.Errorf("%s: %s arrived as %q", what, c.ID, v)
			}
		}
	}

	// Column names, and the names and values of column defaults.
	var listed []map[string]any
	_, err = schema.Rows(JSONEachRow, []byte("!A:columns"), WithColumns(names))
	if err := json.Unmarshal([]byte(arrived(t, "columns", err)), &listed); err != nil || len(listed) != len(f.Values) {
		t.Fatalf("columns: %d arrived, %v", len(listed), err)
	}
	var options struct {
		Insertable []map[string]any `json:"insertable_columns"`
		Defaults   []map[string]any `json:"column_defaults"`
	}
	_, err = schema.Rows(JSONEachRow, []byte("!A:options"), WithInsertableColumns(names), WithColumnDefaults(defaults))
	if err := json.Unmarshal([]byte(arrived(t, "options", err)), &options); err != nil || len(options.Insertable) != len(f.Values) || len(options.Defaults) != len(f.Values) {
		t.Fatalf("options: %d and %d arrived, %v", len(options.Insertable), len(options.Defaults), err)
	}
	for i, c := range f.Values {
		for what, v := range map[string]string{
			"columns":              member(t, listed[i]["name"], listed[i]["name_b64"]),
			"insertable_columns":   member(t, options.Insertable[i]["name"], options.Insertable[i]["name_b64"]),
			"column_defaults name": member(t, options.Defaults[i]["name"], options.Defaults[i]["name_b64"]),
			"column_defaults":      member(t, options.Defaults[i]["value"], options.Defaults[i]["value_b64"]),
		} {
			if v != string(c.Bytes) {
				t.Errorf("%s: %s arrived as %q", what, c.ID, v)
			}
		}
	}

	// SQL text, and the setup time zone: the stub's refusal repeats what follows
	// its third colon.
	for _, c := range f.SQL {
		text := "!S:CHS_REJECTED:0::" + string(c.Bytes)
		calls := map[string]func() error{
			"CREATE TABLE": func() error { _, err := lib.CompileTable(text); return err },
			"filter":       func() error { _, err := schema.CompileFilter(text); return err },
			"type":         func() error { _, err := lib.ValidateType(text); return err },
			"name":         func() error { _, err := lib.QuoteIdentifier(text); return err },
			"name, needed": func() error { _, err := lib.QuoteIdentifierIfNeeded(text); return err },
			"literal":      func() error { _, err := lib.QuoteLiteral(text); return err },
			"setup zone": func() error {
				resetSetup(t)
				if err := Setup(SetupOptions{Timezone: text}); err != nil {
					return err
				}
				_, err := OpenUnverified(stubFile(t, "ok"), true)
				return err
			},
		}
		for what, call := range calls {
			if v := arrived(t, what, call()); v != string(c.Bytes) {
				t.Errorf("%s: %s arrived as %q", what, c.ID, v)
			}
		}
		// An extra member's value is JSON text the library judges, as given.
		_, err := schema.CompileFilter("!A:options", WithFilterOption("k", []byte(`"`+string(c.Bytes)+`"`)))
		if !json.Valid([]byte(`"` + string(c.Bytes) + `"`)) {
			var misuse *UsageError
			if !errors.As(err, &misuse) {
				t.Errorf("extra: %s: %v, want a *UsageError", c.ID, err)
			}
		} else if v := arrived(t, "extra", err); v != `{"k":"`+string(c.Bytes)+`"}` {
			t.Errorf("extra: %s arrived as %q", c.ID, v)
		}
	}
	resetSetup(t)

	// A JSON object cannot carry a key that is not UTF-8.
	for _, c := range f.Keys {
		if c.UTF8 != utf8.Valid(c.Bytes) {
			t.Fatalf("%s: utf8 is %v", c.ID, c.UTF8)
		}
		one := map[string]string{string(c.Bytes): "1"}
		_, serverErr := serverProfileJSON(ServerProfile{Settings: one})
		_, macroErr := serverProfileJSON(ServerProfile{Macros: one})
		_, settingsErr := schema.CompileFilter("!A:settings", WithSettings(one))
		_, paramsErr := schema.CompileFilter("!A:query_params", WithFilterParams(one))
		_, optionErr := schema.CompileFilter("!A:options", WithFilterOption(string(c.Bytes), []byte("1")))
		for what, err := range map[string]error{"server": serverErr, "macros": macroErr, "settings": settingsErr, "params": paramsErr, "extra": optionErr} {
			var misuse *UsageError
			if !c.UTF8 {
				if !errors.As(err, &misuse) {
					t.Errorf("%s: the key %s: %v, want a *UsageError", what, c.ID, err)
				}
				continue
			}
			if what == "server" || what == "macros" {
				if err != nil {
					t.Errorf("%s: the key %s: %v", what, c.ID, err)
				}
				continue
			}
			var got map[string]any
			if err := json.Unmarshal([]byte(arrived(t, what, err)), &got); err != nil || len(got) != 1 || got[string(c.Bytes)] == nil {
				t.Errorf("%s: the key %s arrived as %v, %v", what, c.ID, got, err)
			}
		}
	}
}

// An error prints its message as the other bindings do: text as it is, and a byte
// that is not valid UTF-8 as \xNN.
func TestAnErrorShowsTheBytesOfItsMessage(t *testing.T) {
	f := loadByteCases(t)
	if len(f.Shown) < 15 {
		t.Fatalf("%d cases", len(f.Shown))
	}
	for _, c := range f.Shown {
		for _, status := range []string{"CHS_REJECTED", "unknown(99)"} {
			err := callError(&abi2.CallError{Status: status, Message: string(c.Bytes), Column: "c\xff"})
			if !strings.HasSuffix(err.Error(), ": "+c.Text+` (column "c\xff")`) {
				t.Errorf("%s: %q, want it to end in %q", c.ID, err.Error(), c.Text)
			}
			if ce, ok := AsCallError(err); !ok || !strings.HasSuffix(ce.Message, string(c.Bytes)) {
				t.Errorf("%s: the message is not the bytes given", c.ID)
			}
		}
	}
	// The setup's own message names a zone that is not UTF-8 by its bytes.
	if s := describeSetup(SetupOptions{Timezone: "a\xff\\"}); !strings.Contains(s, `"a\xff\\"`) {
		t.Errorf("the setup message: %s", s)
	}
}
