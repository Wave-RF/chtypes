package chtypes

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// A warning an open writes on standard error prints as printed.Text gives it:
// the shared cases of tests/fixtures/cli/printed-text.json.
func TestAnOpensWarningPrintsNoControlCharacter(t *testing.T) {
	path := filepath.Join("..", "..", "tests", "fixtures", "cli", "printed-text.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		if os.Getenv("CHTYPES_REQUIRE_FIXTURES") == "1" {
			t.Fatal(err)
		}
		t.Skipf("SKIPPED: the shared cases are not beside this checkout (%v)", err)
	}
	var f struct {
		Cases []struct{ ID, Text, Printed string }
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) < 8 {
		t.Fatalf("%d cases, %v", len(f.Cases), err)
	}
	out := captureOpenWarnings(t)
	for _, c := range f.Cases {
		out.Reset()
		printWarnings([]string{"chtypes: " + c.Text})
		if got := out.String(); got != "chtypes: "+c.Printed+"\n" {
			t.Errorf("%s: printed %q, want %q", c.ID, got, c.Printed)
		}
	}
}
