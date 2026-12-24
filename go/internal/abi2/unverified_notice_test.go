package abi2

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The path that the line of an unverified open names prints as printed.Text gives it:
// the shared cases of tests/fixtures/cli/printed-text.json.
func TestTheUnverifiedLinePrintsNoControlCharacter(t *testing.T) {
	path := filepath.Join("..", "..", "..", "tests", "fixtures", "cli", "printed-text.json")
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
	was := unverifiedOut
	defer func() { unverifiedOut = was }()
	for _, c := range f.Cases {
		var out bytes.Buffer
		unverifiedOut = &out
		warnUnverifiedOnce("/no/such/" + c.Text)
		if got := out.String(); !strings.Contains(got, "/no/such/"+c.Printed+" UNVERIFIED") {
			t.Errorf("%s: printed %q, want it to name %q", c.ID, got, c.Printed)
		}
	}
}
