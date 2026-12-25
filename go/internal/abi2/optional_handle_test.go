package abi2

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"unsafe"
)

// optionalHandles are the calls with an optional handle, by the parameter's
// name in the ABI description. Each is given the handle and reports whether the
// library answered with a result.
var optionalHandles = map[string]func(t *testing.T, tbl *Table, ptr unsafe.Pointer, given bool) (bool, *CallError){
	"chs_schema_create server": func(_ *testing.T, tbl *Table, ptr unsafe.Pointer, given bool) (bool, *CallError) {
		var server *Server
		if given {
			server = &Server{ptr: ptr, tbl: tbl}
		}
		schema, err := tbl.SchemaCreate(server, []byte("CREATE TABLE t (k UInt8) ENGINE = Memory"), nil, nil)
		defer schema.Close()
		return schema != nil, err
	},
	"chs_preview_batch filter": func(t *testing.T, tbl *Table, ptr unsafe.Pointer, given bool) (bool, *CallError) {
		var filter *Filter
		if given {
			filter = &Filter{ptr: ptr, tbl: tbl}
		}
		doc, export, err := tbl.PreviewBatch(mintedSchema(t, tbl), 1, []byte("1\n"), nil, nil, filter, 0, 0, nil)
		defer doc.Close()
		defer export.Close()
		return doc != nil, err
	},
	"chs_preview_insert filter": func(t *testing.T, tbl *Table, ptr unsafe.Pointer, given bool) (bool, *CallError) {
		var filter *Filter
		if given {
			filter = &Filter{ptr: ptr, tbl: tbl}
		}
		doc, rows, err := tbl.PreviewInsert(mintedSchema(t, tbl), 1, []byte("1\n"), nil, nil, filter, 1, nil)
		defer doc.Close()
		defer rows.Close()
		return doc != nil, err
	},
}

func mintedSchema(t *testing.T, tbl *Table) *Schema {
	t.Helper()
	schema, err := tbl.SchemaCreate(nil, []byte("CREATE TABLE t (k UInt8) ENGINE = Memory"), nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { schema.Close() })
	return schema
}

// TestOptionalHandleWithoutAPointer: only a nil handle is one that was left out.
// One that was given but holds no pointer is an error of this layer, and the
// library is never called with NULL in its place.
func TestOptionalHandleWithoutAPointer(t *testing.T) {
	tbl, _ := freeLogStub(t)
	raw, err := os.ReadFile(filepath.Join(repoRoot(t), "spec", "abi-v2", "abi.json"))
	if err != nil {
		t.Fatal(err)
	}
	var abi struct {
		Functions []struct {
			Name    string `json:"name"`
			Returns struct {
				Kind string `json:"kind"`
			} `json:"returns"`
			Params []struct {
				Name     string `json:"name"`
				Kind     string `json:"kind"`
				Nullable bool   `json:"nullable"`
			} `json:"params"`
		} `json:"functions"`
	}
	if err := json.Unmarshal(raw, &abi); err != nil {
		t.Fatal(err)
	}
	described := 0
	for _, f := range abi.Functions {
		for _, p := range f.Params {
			if f.Returns.Kind != "status" || p.Kind != "handle" || !p.Nullable {
				continue
			}
			described++
			name := f.Name + " " + p.Name
			call := optionalHandles[name]
			if call == nil {
				t.Errorf("%s: an optional handle without a case", name)
				continue
			}
			t.Run(name, func(t *testing.T) {
				if answered, err := call(t, tbl, nil, false); !answered || err != nil {
					t.Errorf("left out: answered %v, error %v; want an answer", answered, err)
				}
				answered, err := call(t, tbl, nil, true)
				if answered || err == nil || err.Status != "CHS_INVALID_ARGUMENT" {
					t.Errorf("given without a pointer: answered %v, error %v; want CHS_INVALID_ARGUMENT and no answer", answered, err)
				}
			})
		}
	}
	if described != len(optionalHandles) {
		t.Errorf("the description has %d optional handles, this table %d", described, len(optionalHandles))
	}
}
