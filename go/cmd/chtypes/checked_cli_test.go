package main

// checked_cli_test.go: what a command refuses before it asks for anything
// (docs/guides/fetch-v1.md §3, "Checked names").

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

// Every request on the command line, and the platform's variable, is checked
// before the first request is made and before the cache is touched.
func TestACommandChecksItsNamesFirst(t *testing.T) {
	var asked atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		asked.Add(1)
		w.WriteHeader(http.StatusNotFound)
	}))
	t.Cleanup(srv.Close)
	for _, tc := range []struct {
		target, want string
		args         []string
	}{
		{"linux-arm64", `chtypes: "../26.9" is not a valid v1 version spelling`, []string{"fetch", "26.8", "../26.9"}},
		{"linux-arm64", `chtypes: "26.9\n" is not a valid v1 version spelling`, []string{"fetch", "26.8", "26.9\n"}},
		{"linux-arm64", `chtypes: "26.8?x" is not a valid v1 version spelling`, []string{"resolve", "26.8?x"}},
		{"linux-arm64\n", `chtypes: "linux-arm64\n" is not a platform (`, []string{"fetch", "26.8"}},
		{"../linux", `chtypes: "../linux" is not a platform (`, []string{"fetch", "26.8", "--offline"}},
		{"linux-riscv64", `chtypes: "linux-riscv64" is not a platform this SDK knows (one of linux-amd64, `, []string{"fetch", "26.8"}},
	} {
		cache := filepath.Join(t.TempDir(), "cache")
		env := map[string]string{"CHTYPES_ARTIFACTS_URL": srv.URL + "/chtypes/v2", "CHTYPES_CACHE": cache, "CHTYPES_TARGET": tc.target}
		code, out, errText := runOn(t, ocifetch.UseProdV2ForTests, env, tc.args...)
		if code != 2 || out != "" || !strings.HasPrefix(errText, tc.want) || asked.Load() != 0 {
			t.Errorf("%q for %q: exit %d after %d requests, stdout %q, stderr %q; want exit 2 and %q", tc.args, tc.target, code, asked.Load(), out, errText, tc.want)
		}
		if _, err := os.Stat(cache); !os.IsNotExist(err) {
			t.Errorf("%q for %q touched the cache (%v)", tc.args, tc.target, err)
		}
	}
}

// A download token that cannot be sent is refused by every command that reads
// it, which names the variable and prints no part of the token.
func TestNoCommandPrintsATokenThatCannotBeSent(t *testing.T) {
	const word = "s3cr3t-w0rd"
	const want = "chtypes: CHTYPES_DOWNLOAD_TOKEN holds a line break or another character that is not allowed [CHTYPES_SOURCE_INCOMPATIBLE]\n"
	for _, token := range []string{word + "\n", word + "\r\n" + word, "\n" + word} {
		for _, args := range [][]string{
			{"fetch", "26.8"}, {"fetch", "--all"}, {"fetch", "--offline", "26.8"}, {"resolve", "26.8"}, {"resolve", "26.8", "--json"}, {"list"},
		} {
			env := map[string]string{
				"CHTYPES_ARTIFACTS_URL": "http://127.0.0.1:1/chtypes/v2", "CHTYPES_CACHE": t.TempDir(),
				"CHTYPES_TARGET": "linux-arm64", "CHTYPES_DOWNLOAD_TOKEN": token,
			}
			if code, out, errText := runOn(t, ocifetch.UseProdV2ForTests, env, args...); code != ocifetch.CodeSourceIncompatible.ExitCode() || out != "" || errText != want {
				t.Errorf("%q with %q: exit %d, stdout %q, stderr %q; want %q alone", args, token, code, out, errText, want)
			}
		}
	}
}
