package chtypes

// The row numbers of a Native export (row_positions), against the cases all four
// bindings read: tests/fixtures/abi-v2/row-positions.json.

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"testing"
)

type rowPositionsCase struct {
	ID           string            `json:"id"`
	Settings     map[string]string `json:"settings"`
	Filter       string            `json:"filter"`
	Body         string            `json:"body"`
	Document     json.RawMessage   `json:"document"`
	RowPositions []*uint64         `json:"row_positions"`
	Exported     []uint8           `json:"exported"`
}

func loadRowPositions(t *testing.T) (table string, cases []rowPositionsCase) {
	t.Helper()
	raw, err := os.ReadFile("../../tests/fixtures/abi-v2/row-positions.json")
	if errors.Is(err, os.ErrNotExist) {
		t.Skip("SKIP: no shared fixtures here (a copy of go/ alone)")
	}
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Table string             `json:"table"`
		Cases []rowPositionsCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if len(f.Cases) < 10 {
		t.Fatalf("%d cases", len(f.Cases))
	}
	return f.Table, f.Cases
}

func checkRowPositions(t *testing.T, c rowPositionsCase, by string, got BatchResult) {
	t.Helper()
	// DeepEqual tells an empty list (nothing to export) from an absent one.
	if !reflect.DeepEqual(got.RowPositions, c.RowPositions) || got.Spans != nil {
		t.Errorf("%s: %s: row positions %s, spans %v, want %s", by, c.ID, asJSON(got.RowPositions), got.Spans, asJSON(c.RowPositions))
	}
	if c.RowPositions != nil && len(got.RowPositions) != len(got.Rows) {
		t.Errorf("%s: %s: %d positions for %d rows", by, c.ID, len(got.RowPositions), len(got.Rows))
	}
}

func asJSON(v any) string {
	b, _ := json.Marshal(v)
	return string(b)
}

func TestRowPositionsAreDecoded(t *testing.T) {
	_, cases := loadRowPositions(t)
	for _, c := range cases {
		for by, decode := range map[string]func(raw, payload []byte) (BatchResult, error){"batch": decodeBatch, "generic batch": decodeBatchGeneric} {
			got, err := decode(c.Document, nil)
			if err != nil {
				t.Fatalf("%s: %s: %v", by, c.ID, err)
			}
			checkRowPositions(t, c, by, got)
		}
	}
	if _, ok := decodeBatchFast(cases[0].Document, nil); !ok {
		t.Error("the fast decoder leaves a document with row positions to the generic one")
	}
	// A declined export has none, whatever the document says.
	declined := []byte(`{"outcome":"rejected","code":27,"row_positions":[0],"export_declined":"refused","export_columns":[],"rows":[]}`)
	for by, decode := range map[string]func(raw, payload []byte) (BatchResult, error){"batch": decodeBatch, "generic batch": decodeBatchGeneric} {
		if got, err := decode(declined, nil); err != nil || got.RowPositions != nil {
			t.Errorf("%s: a declined export: %v, %v", by, asJSON(got.RowPositions), err)
		}
		if _, err := decode([]byte(`{"outcome":"accepted","code":0,"row_positions":[{"off":0,"len":1}],"rows":[]}`), nil); err == nil {
			t.Errorf("%s: a span read as a row's number", by)
		}
	}
}

// The same calls on a real library, already installed: nothing is fetched. Each
// number must index the export's block.
func TestRowPositionsIndexTheNativeBlock(t *testing.T) {
	table, cases := loadRowPositions(t)
	registry, err := NewRegistry(WithAutoFetch(false))
	if err != nil {
		t.Fatal(err)
	}
	ran := 0
	for _, line := range []string{"26.3", "26.8", "26.10"} {
		library, err := registry.For(line)
		if errors.Is(err, ErrArtifactMissing) {
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		ran++
		schema, err := library.CompileTable(table)
		if err != nil {
			t.Fatal(err)
		}
		for _, c := range cases {
			opts := []RowsOption{WithExport(Native), WithSettings(c.Settings)}
			if c.Filter != "" {
				filter, err := schema.CompileFilter(c.Filter)
				if err != nil {
					t.Fatal(err)
				}
				opts = append(opts, WithRowFilter(filter))
			}
			got, err := schema.Rows(JSONEachRow, []byte(c.Body), opts...)
			if err != nil {
				t.Fatal(err)
			}
			checkRowPositions(t, c, line, got)
			// The block's first column is `a`, a UInt8: two counts, a name, a type,
			// then one byte a row.
			var exported []uint8
			if len(got.Payload) > 0 {
				exported = got.Payload[10 : 10+int(got.Payload[1])]
			}
			if string(exported) != string(c.Exported) {
				t.Errorf("%s: %s: the block holds a = %v, want %v", line, c.ID, exported, c.Exported)
			}
		}
	}
	if ran == 0 {
		t.Skip("SKIP: no library is installed for 26.3, 26.8 or 26.10")
	}
}
