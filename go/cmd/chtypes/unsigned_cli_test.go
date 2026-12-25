package main

// unsigned_cli_test.go — --allow-unsigned and CHTYPES_ALLOW_UNSIGNED through
// the command's own parser (docs/guides/fetch-v1.md §4), over the production
// channel's fixture tree. The texts are spelled out here on purpose: they are
// what a user reads.

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

const (
	unsignedLine = "chtypes: warning: no signature verified under a trusted key; this artifact is used unsigned because the call allows unsigned artifacts"
	notReadLine  = "chtypes: WARNING: CHTYPES_ALLOW_UNSIGNED is set, and this channel does not read it; it is ignored"
	unsignedHint = " (to use it unsigned anyway, pass --allow-unsigned or set the allow-unsigned option of the call)"
)

// runOn runs one command line in what looks like a process of its own: what
// the fetch layer prints about ignored settings, once per process, is captured
// from the start and joins stderr.
func runOn(t *testing.T, use func() (restore func()), env map[string]string, args ...string) (code int, stdout, stderr string) {
	t.Helper()
	defer use()()
	var notices bytes.Buffer
	defer ocifetch.CaptureIgnoredForTests(&notices)()
	code, stdout, stderr = runCLI(t, env, args...)
	return code, stdout, notices.String() + stderr
}

// linesEqual is how many of text's lines are line, whole.
func linesEqual(text, line string) int {
	n := 0
	for _, l := range strings.Split(text, "\n") {
		if l == line {
			n++
		}
	}
	return n
}

// unsignedTree is the production channel's fixture tree and the --trusted-keys
// file of its test key; the spelling names a build with no signature.
func unsignedTree(t *testing.T) (env map[string]string, spelling, trust string) {
	t.Helper()
	root, err := filepath.Abs("../../../tests/fixtures/fetch-v2")
	if err != nil {
		t.Fatal(err)
	}
	key, err := os.ReadFile(filepath.Join(root, "test-key", "public.hex"))
	if err != nil {
		t.Skipf("SKIPPED: the fetch-v2 fixtures are not beside this checkout (%v)", err)
	}
	return map[string]string{
		"CHTYPES_ARTIFACTS_URL": "file://" + filepath.Join(root, "trees", "trust", "v2", "chtypes", "v1"),
		"CHTYPES_CACHE":         t.TempDir(), "CHTYPES_TARGET": "linux-arm64",
	}, "t-no-bundle-allow-unsigned", trustFile(t, strings.TrimSpace(string(key)))
}

func TestAllowUnsignedFlagOnTheProductionChannel(t *testing.T) {
	for _, command := range []string{"fetch", "resolve"} {
		t.Run(command, func(t *testing.T) {
			env, spelling, trust := unsignedTree(t)
			refused := func(what string, code int, out, errText string) {
				t.Helper()
				if code != 1 || out != "" || !strings.Contains(errText, "CHTYPES_ARTIFACT_UNTRUSTED") || strings.Count(errText, unsignedHint) != 1 {
					t.Errorf("%s = %d %q %q; want exit 1, CHTYPES_ARTIFACT_UNTRUSTED with the hint and nothing on stdout", what, code, out, errText)
				}
				if linesEqual(errText, unsignedLine) != 0 {
					t.Errorf("%s says the build is used unsigned: %q", what, errText)
				}
			}
			code, out, errText := runOn(t, ocifetch.UseProdV2ForTests, env, command, spelling, "--trusted-keys", trust)
			refused("without the flag", code, out, errText)
			if strings.Contains(errText, "CHTYPES_ALLOW_UNSIGNED") {
				t.Errorf("without the flag, stderr names the variable: %q", errText)
			}

			env["CHTYPES_ALLOW_UNSIGNED"] = "1"
			code, out, errText = runOn(t, ocifetch.UseProdV2ForTests, env, command, spelling, "--trusted-keys", trust)
			refused("with the variable alone", code, out, errText)
			if n := linesEqual(errText, notReadLine); n != 1 || strings.Count(errText, "CHTYPES_ALLOW_UNSIGNED") != 1 {
				t.Errorf("with the variable alone, stderr says %d times that it is not read: %q", n, errText)
			}

			delete(env, "CHTYPES_ALLOW_UNSIGNED")
			for _, args := range [][]string{{command, spelling, "--allow-unsigned", "--trusted-keys", trust}, {command, "--allow-unsigned", "--trusted-keys", trust, spelling}} {
				env["CHTYPES_CACHE"] = t.TempDir()
				code, out, errText = runOn(t, ocifetch.UseProdV2ForTests, env, args...)
				if code != 0 || strings.TrimSpace(out) == "" || linesEqual(errText, unsignedLine) != 1 || strings.Contains(errText, "ALLOW_UNSIGNED") {
					t.Errorf("%v = %d %q %q; want exit 0 and exactly one line %q", args, code, out, errText, unsignedLine)
				}
			}
		})
	}
}

// Only the commands that take a build off the registry or the cache for use
// have the flag.
func TestOtherCommandsRefuseAllowUnsigned(t *testing.T) {
	// `list` asks its base: one of this machine that no server listens on.
	env := map[string]string{"CHTYPES_ARTIFACTS_URL": "http://127.0.0.1:1/chtypes/v2"}
	trust := trustFile(t, strings.Repeat("5a", publicKeyBytes(t)))
	for _, command := range []string{"list", "verify", "where", "prune"} {
		cache := t.TempDir()
		control, want := []string{command, "--cache", cache}, 0
		switch command {
		case "verify":
			control = append(control, "--trusted-keys", trust)
		case "prune":
			want = 2 // it judges the stored records, and this build has no key to do it with
		}
		if code, _, errText := runOn(t, ocifetch.UseProdV2ForTests, env, control...); command != "list" && code != want {
			t.Errorf("positive control: %s = %d %q, want %d", command, code, errText, want)
		}
		code, out, errText := runOn(t, ocifetch.UseProdV2ForTests, env, command, "--cache", cache, "--allow-unsigned")
		if code != 2 || out != "" || !strings.Contains(errText, "allow-unsigned") {
			t.Errorf("%s --allow-unsigned = %d %q %q, want exit 2 naming the flag", command, code, out, errText)
		}
	}
}

// publicKeyBytes is the length of a public key of the production channel.
func publicKeyBytes(t *testing.T) int {
	t.Helper()
	key, err := ocifetch.NewSignerForTest(ocifetch.ProdV2SignatureAlgorithm, "test key")
	if err != nil {
		t.Skipf("SKIPPED: this build has no crypto/mldsa (%v)", err)
	}
	return len(key.PublicKey())
}

// The dev channel ignores the flag as it ignores the option, in its own words.
func TestAllowUnsignedFlagOnTheDevChannel(t *testing.T) {
	const ignored = "chtypes: WARNING: the AllowUnsigned option is set and IGNORED: this is a 2.0.0-dev SDK, "
	for _, command := range []string{"fetch", "resolve"} {
		code, _, errText := runOn(t, ocifetch.UseDevChannelForTests, map[string]string{"CHTYPES_CACHE": t.TempDir(), "CHTYPES_TARGET": "linux-arm64"},
			command, "26.8", "--offline", "--allow-unsigned")
		if code != 1 || !strings.Contains(errText, "CHTYPES_ARTIFACT_MISSING") || strings.Count(errText, ignored) != 1 || strings.Contains(errText, "does not read it") {
			t.Errorf("%s --allow-unsigned on the dev channel = %d %q; want the miss and one line %q", command, code, errText, ignored)
		}
	}
}
