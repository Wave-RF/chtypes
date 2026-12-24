package chtypes

// insert_options' memory_limit_bytes on a real library, already installed:
// nothing is fetched. The library judges the text of a limit: one that is not
// its decimal form is refused, at every call that takes the document, and a
// well-formed one is honored. The binding's own option takes a number, so the
// texts go through WithInsertOption.

import (
	"errors"
	"strings"
	"testing"
)

func TestMemoryLimitTextIsJudgedByTheLibrary(t *testing.T) {
	registry, err := NewRegistry(WithAutoFetch(false))
	if err != nil {
		t.Fatal(err)
	}
	ran := 0
	for _, line := range []string{"26.3", "26.8", "26.10"} {
		t.Run(line, func(t *testing.T) {
			library, err := registry.For(line)
			if errors.Is(err, ErrArtifactMissing) {
				t.Skipf("SKIP: memory limit: no library is installed for %s", line)
			}
			if err != nil {
				t.Fatal(err)
			}
			ran++
			schema, err := library.CompileTable("CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a")
			if err != nil {
				t.Fatal(err)
			}
			defer schema.Close()
			filter, err := schema.CompileFilter("a < 10")
			if err != nil {
				t.Fatal(err)
			}
			defer filter.Close()
			body := []byte("{\"a\":1}\n")

			for _, text := range []string{"-1", "007", "1e3", "", "1000000000000000000"} {
				limit := WithInsertOption("memory_limit_bytes", []byte(`"`+text+`"`))
				_, row := schema.Row(JSONEachRow, body, limit)
				_, rows := schema.Rows(JSONEachRow, body, limit)
				_, insert := schema.Insert(JSONEachRow, body, ExportNone, limit)
				_, block := schema.ParseBlock(JSONEachRow, body, limit)
				_, eval := filter.Rows(JSONEachRow, body, limit)
				for call, err := range map[string]error{"row": row, "rows": rows, "insert": insert, "parse_block": block, "filter rows": eval} {
					var usage *UsageError
					if !errors.As(err, &usage) || !strings.Contains(err.Error(), "memory_limit_bytes") {
						t.Errorf("%s with the limit %q: %v, want a *UsageError that names the member", call, text, err)
					}
				}
			}

			limit := WithMemoryLimit(512 << 20)
			if got, err := schema.Row(JSONEachRow, body, limit); err != nil || got.Outcome != Accepted {
				t.Errorf("row under a limit: %v %q, %v", got.Outcome, got.ErrMsg, err)
			}
			if got, err := schema.Rows(JSONEachRow, body, limit); err != nil || got.Outcome != Accepted {
				t.Errorf("rows under a limit: %v %q, %v", got.Outcome, got.ErrMsg, err)
			}
			if got, err := schema.Insert(JSONEachRow, body, ExportNone, limit); err != nil || got.Outcome != Accepted {
				t.Errorf("insert under a limit: %v %q, %v", got.Outcome, got.ErrMsg, err)
			}
			if block, err := schema.ParseBlock(JSONEachRow, body, limit); err != nil {
				t.Errorf("parse_block under a limit: %v", err)
			} else {
				block.Close()
			}
			if got, err := filter.Rows(JSONEachRow, body, limit); err != nil || got.Outcome != FilterOK {
				t.Errorf("filter rows under a limit: %v %q, %v", got.Outcome, got.ErrMsg, err)
			}
		})
	}
	if ran == 0 {
		t.Skip("SKIP: memory limit: no library is installed for 26.3, 26.8 or 26.10")
	}
}
