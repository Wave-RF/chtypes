package chtypes

// decoder_cases_test.go — the documents every binding's decoders answer the
// same way (tests/fixtures/abi-v2/decoder-cases.json): a member the description
// says is always there is refused when it is missing, and a result never keeps
// what its outcome does not carry. The four bindings read the same file. It
// needs no library.

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

type decoderCases struct {
	Schema string `json:"schema"`
	Cases  []struct {
		ID       string          `json:"id"`
		Document string          `json:"document"`
		Doc      json.RawMessage `json:"doc"`
		Want     any             `json:"want"`
		Names    string          `json:"names"`
	} `json:"cases"`
	Raw []struct {
		ID       string `json:"id"`
		Document string `json:"document"`
		Doc      []byte `json:"b64"`
		Want     any    `json:"want"`
	} `json:"raw"`
	MemoryLimits []string       `json:"memory_limits"`
	BuildInfo    map[string]any `json:"build_info"`
}

func loadDecoderCases(t *testing.T) decoderCases {
	t.Helper()
	path := filepath.Join("..", "..", "tests", "fixtures", "abi-v2", "decoder-cases.json")
	raw, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		if os.Getenv("CHTYPES_REQUIRE_FIXTURES") == "1" {
			t.Fatalf("CHTYPES_REQUIRE_FIXTURES=1 and the decoder cases are absent: %s", path)
		}
		t.Skipf("SKIP: decoder cases absent (%s): the shared fixture is not in this tree", path)
	}
	if err != nil {
		t.Fatal(err)
	}
	var f decoderCases
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Schema != "chtypes.abi-v2.decoder-cases/1" || len(f.Cases) < 30 || len(f.Raw) < 10 || len(f.MemoryLimits) < 5 || len(f.BuildInfo) != 14 {
		t.Fatalf("the decoder cases are not the ones this test was written for: %q, %d cases", f.Schema, len(f.Cases))
	}
	return f
}

func TestDecoderCases(t *testing.T) {
	f := loadDecoderCases(t)
	type answer struct {
		by             string
		columns        []string
		payload, spans bool
		err            error
	}
	for _, c := range f.Cases {
		var got []answer
		switch c.Document {
		case "row":
			_, err := decodeRow(c.Doc)
			got = append(got, answer{err: err})
		case "batch":
			// Both decoders: the fast one, with its fallback, and the generic one.
			v, err := decodeBatch(c.Doc, []byte("x"))
			got = append(got, answer{"fast ", v.ExportColumns, v.Payload != nil, v.Spans != nil, err})
			v, err = decodeBatchGeneric(c.Doc, []byte("x"))
			got = append(got, answer{"generic ", v.ExportColumns, v.Payload != nil, v.Spans != nil, err})
		case "insert_result":
			v, err := decodeInsertResult(c.Doc, []byte("x"))
			got = append(got, answer{"", v.ExportColumns, v.Output != nil, false, err})
		case "error_code_table":
			_, err := decodeErrorCodes(c.Doc)
			got = append(got, answer{err: err})
		default:
			t.Fatalf("%s: this test reads no %s document", c.ID, c.Document)
		}
		for _, g := range got {
			if c.Want == "internal" {
				var internal *InternalError
				if !errors.As(g.err, &internal) || !strings.Contains(g.err.Error(), c.Names) {
					t.Errorf("%s%s: %v, want an *InternalError naming %q", g.by, c.ID, g.err, c.Names)
				}
				continue
			}
			if g.err != nil {
				t.Errorf("%s%s: %v", g.by, c.ID, g.err)
				continue
			}
			want := c.Want.(map[string]any)
			if v, ok := want["export_columns"]; ok {
				var names []string
				if list, ok := v.([]any); ok {
					for _, e := range list {
						names = append(names, memberBytes(t, e.(map[string]any), "name"))
					}
				}
				if !reflect.DeepEqual(g.columns, names) {
					t.Errorf("%s%s: export columns %q, want %q", g.by, c.ID, g.columns, names)
				}
			}
			for key, have := range map[string]bool{"payload": g.payload, "spans": g.spans} {
				if v, ok := want[key]; ok && v != have {
					t.Errorf("%s%s: %s is %v, want %v", g.by, c.ID, key, have, v)
				}
			}
		}
	}
	for _, digits := range f.MemoryLimits {
		n, err := strconv.ParseUint(digits, 10, 64)
		if err != nil {
			t.Fatal(err)
		}
		doc, err := insertConfig([]InsertCallOption{WithMemoryLimit(n)}).insertOpts.json("insert options")
		if want := `{"memory_limit_bytes":"` + digits + `"}`; err != nil || string(doc) != want {
			t.Errorf("memory limit %s: %s, %v, want %s", digits, doc, err, want)
		}
	}
}

// A document's strings are text. encoding/json reads a string that is not as
// U+FFFD, with no error.
func TestDecoderRefusesAStringThatIsNotText(t *testing.T) {
	for _, c := range loadDecoderCases(t).Raw {
		messages := map[string]func() (string, error){
			"row": func() (string, error) { r, err := decodeRow(c.Doc); return r.ErrMsg, err },
		}
		if c.Document == "batch" {
			message := func(b BatchResult, err error) (string, error) {
				if err != nil || len(b.Rows) != 1 {
					return "", err
				}
				return b.Rows[0].ErrMsg, nil
			}
			messages = map[string]func() (string, error){
				"batch":         func() (string, error) { return message(decodeBatch(c.Doc, nil)) },
				"generic batch": func() (string, error) { return message(decodeBatchGeneric(c.Doc, nil)) },
			}
		}
		for by, message := range messages {
			got, err := message()
			if c.Want == "internal" {
				var internal *InternalError
				if !errors.As(err, &internal) {
					t.Errorf("%s: %s: %q, %v, want an *InternalError", by, c.ID, got, err)
				}
				continue
			}
			want, _ := base64.StdEncoding.DecodeString(c.Want.(map[string]any)["err_msg"].(string))
			if err != nil || got != string(want) {
				t.Errorf("%s: %s: %q, %v, want %q", by, c.ID, got, err, want)
			}
		}
	}
}

// A build_info without one of its members is the artifact's own fault, and
// never a build that reads as an empty one.
func TestBuildInfoNeedsEveryMember(t *testing.T) {
	info := loadDecoderCases(t).BuildInfo
	decode := func() error {
		raw, err := json.Marshal(info)
		if err != nil {
			t.Fatal(err)
		}
		_, err = decodeBuildInfo(raw)
		return err
	}
	if err := decode(); err != nil {
		t.Fatal(err)
	}
	without := func(m map[string]any, key string) {
		kept := m[key]
		delete(m, key)
		if err := decode(); err == nil || !strings.Contains(err.Error(), key) {
			t.Errorf("without %s: %v, want an error that names it", key, err)
		}
		m[key] = kept
	}
	for _, key := range []string{"schema", "abi", "abi_fingerprint", "clickhouse_version", "channel", "clickhouse_minor", "clickhouse_commit",
		"core_commit", "build", "inputs_sha256", "os", "arch", "toolchain", "capabilities"} {
		without(info, key)
	}
	for _, key := range []string{"input_formats", "export_formats", "doc_flags", "features"} {
		without(info["capabilities"].(map[string]any), key)
	}
	info["toolchain"] = "clang"
	if err := decode(); err == nil {
		t.Error("a toolchain that is no object was accepted")
	}
}
