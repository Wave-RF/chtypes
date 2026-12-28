package main

// helpnotice_test.go — what `chtypes --help` says of the channel is what the
// binding's own version is: a development version says UNSTABLE and "staging
// only", and a released one never does, so a released version whose command line
// still says it fails. python/tests/cli/test_help_notice.py,
// ts/test/cli-help-notice.test.ts and rust/tests/cli_help_notice.rs are the same
// test. The notice itself is scripts/cli-parity/help-notice-dev.txt and
// help-notice-release.txt: scripts/check-cli-parity.sh holds the one of the
// binding's own version, and TestHelpFollowsTheChannel holds both. Nothing here
// reaches the network.

import (
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

// checkHelpNotice holds help to the notice of a development version (dev) or of
// a released one.
func checkHelpNotice(t *testing.T, what, help string, dev bool) {
	t.Helper()
	channel, other := "\nChannel v2, ", "\nChannel v2-dev, "
	if dev {
		channel, other = other, channel
	}
	if strings.Count(help, channel) != 1 || strings.Contains(help, other) {
		t.Errorf("%s: want one paragraph that begins %q, and none that begins %q:\n%s", what, channel, other, help)
	}
	for _, words := range []string{"unstable", "staging only", "not for production"} {
		if strings.Contains(strings.ToLower(help), words) != dev {
			t.Errorf("%s: says %q: %v, want %v:\n%s", what, words, !dev, dev, help)
		}
	}
}

func TestHelpSaysWhatTheVersionIs(t *testing.T) {
	if _, err := exec.LookPath("go"); err != nil {
		t.Skipf("SKIPPED: no go toolchain on PATH to build the real binary (%v)", err)
	}
	// The module's own version, which a release changes; a local build's
	// --version is not it.
	source, err := os.ReadFile(filepath.Join("..", "..", "internal", "ocifetch", "useragent.go"))
	if err != nil {
		t.Fatal(err)
	}
	found := regexp.MustCompile(`(?m)^const bindingVersion = "([0-9]+\.[0-9]+\.[0-9]+(-dev\.[0-9]+)?)"$`).FindAllSubmatch(source, -1)
	if len(found) != 1 {
		t.Fatalf("useragent.go names %d released or development versions, want 1", len(found))
	}
	version, dev := string(found[0][1]), len(found[0][2]) > 0
	// Built as a user's is: no test seam, whatever this test runs under.
	bin := filepath.Join(t.TempDir(), "chtypes.exe")
	build := exec.CommandContext(t.Context(), "go", "build", "-tags=", "-o", bin, ".")
	build.Env = withoutGOFLAGS(os.Environ())
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("go build: %v\n%s", err, out)
	}
	for _, args := range [][]string{{"--help"}, {"fetch", "-h"}} {
		out, err := exec.CommandContext(t.Context(), bin, args...).Output()
		if err != nil {
			t.Fatalf("chtypes %v: %v", args, err)
		}
		checkHelpNotice(t, "version "+version+", "+strings.Join(args, " "), string(out), dev)
	}
}

func TestHelpFollowsTheChannel(t *testing.T) {
	for _, c := range []struct {
		name   string
		use    func() func()
		dev    bool
		notice string
	}{
		{"dev", ocifetch.UseDevChannelForTests, true, "help-notice-dev.txt"},
		{"production", ocifetch.UseProdV2ForTests, false, "help-notice-release.txt"},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Cleanup(c.use())
			code, out, errText := runCLI(t, nil, "--help")
			if code != 0 || errText != "" {
				t.Fatalf("--help = %d, stderr %q", code, errText)
			}
			checkHelpNotice(t, "--help", out, c.dev)
			// A usage error prints the same text.
			if code, _, errText := runCLI(t, nil, "frobnicate"); code != 2 || !strings.HasSuffix(errText, out) {
				t.Errorf("a usage error = %d %q, want exit 2 and the usage text", code, errText)
			}
			// Last: a bare copy of go/ has no shared notices, and skips from here.
			path := filepath.Join("..", "..", "..", "scripts", "cli-parity", c.notice)
			if _, err := os.Stat(path); err != nil && os.Getenv("CHTYPES_REQUIRE_FIXTURES") != "1" {
				t.Skipf("SKIPPED: the shared notices are not beside this checkout (%v)", err)
			}
			if notice := string(mustRead(t, path)); !strings.HasSuffix(out, "\n\n"+notice) {
				t.Errorf("--help: the last paragraph is not %s:\n%s", c.notice, out)
			}
		})
	}
}
