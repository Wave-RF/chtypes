package main

// trusted_cli_test.go: --trusted-keys and the trust list each command needs.

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

const noTrustList = "chtypes: this build carries no production key yet; use a development release of chtypes, or pass your own trusted keys (--trusted-keys or the trusted-keys option) where the call takes them\n"

// deadRegistry has nothing, and counts what it is asked.
func deadRegistry(t *testing.T) (base string, asked *atomic.Int32) {
	t.Helper()
	asked = new(atomic.Int32)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		asked.Add(1)
		w.WriteHeader(http.StatusNotFound)
	}))
	t.Cleanup(srv.Close)
	return srv.URL + "/chtypes/v2", asked
}

// aLock is a lock file whose one request a frozen fetch or an update reads.
func aLock(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "chtypes.lock")
	digest := "sha256:" + strings.Repeat("a", 64)
	if err := os.WriteFile(path, []byte(`{"schema":1,"abi":2,"platforms":["linux-arm64"],"requests":{"26.8":{"linux-arm64":{"version":"26.8.1.1","build":"20260801.000001","manifest":"`+
		digest+`","layer":"`+digest+`","bundle":"`+digest+`"}}}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// Without a trust list, a command that judges a signature or a stored record ends
// as a usage error before it asks for anything, and the others work.
func TestWhichCommandsNeedATrustList(t *testing.T) {
	lock := aLock(t)
	for _, tc := range []struct {
		needs bool
		args  []string
	}{
		{true, []string{"fetch", "26.8"}},
		{true, []string{"fetch", "--all"}},
		{true, []string{"fetch", "--offline", "26.8"}},
		{true, []string{"fetch", "--offline", "--all"}},
		{true, []string{"fetch", "26.8", "--lock", filepath.Join(t.TempDir(), "new.lock")}},
		{true, []string{"fetch", "26.8", "--frozen", "--lock", lock}},
		{true, []string{"fetch", "--all", "--frozen", "--lock", lock}},
		{true, []string{"fetch", "--update", "--lock", lock}},
		{true, []string{"resolve", "26.8"}},
		{true, []string{"resolve", "26.8", "--json"}},
		{true, []string{"resolve", "26.8", "--offline"}},
		{true, []string{"verify"}},
		{true, []string{"prune"}},
		{true, []string{"prune", "--dry-run"}},
		{false, []string{"list", "--offline"}},
		{false, []string{"where"}},
		{false, []string{"where", "--strict"}},
		{false, []string{"where", "--all"}},
	} {
		for _, variable := range []string{"", strings.Repeat("ab", 32)} {
			base, asked := deadRegistry(t)
			env := map[string]string{"CHTYPES_ARTIFACTS_URL": base, "CHTYPES_CACHE": t.TempDir(), "CHTYPES_TARGET": "linux-arm64", "CHTYPES_TRUSTED_KEYS": variable}
			code, out, errText := runOn(t, ocifetch.UseProdV2ForTests, env, tc.args...)
			notRead := ""
			if variable != "" {
				notRead = "chtypes: WARNING: CHTYPES_TRUSTED_KEYS is set, and this channel does not read it; it is ignored\n"
			}
			if tc.needs && (code != 2 || out != "" || errText != notRead+noTrustList) {
				t.Errorf("%q = %d %q %q; want exit 2 and %q", tc.args, code, out, errText, notRead+noTrustList)
			}
			if !tc.needs && (code != 0 || errText != notRead) {
				t.Errorf("%q = %d %q; it judges no signature, so it needs no trust list", tc.args, code, errText)
			}
			if asked.Load() != 0 {
				t.Errorf("%q asked for %d things", tc.args, asked.Load())
			}
		}
	}
	// The one that asks for the published names does without a list too.
	base, asked := deadRegistry(t)
	env := map[string]string{"CHTYPES_ARTIFACTS_URL": base, "CHTYPES_CACHE": t.TempDir()}
	if _, _, errText := runOn(t, ocifetch.UseProdV2ForTests, env, "list"); asked.Load() == 0 || strings.Contains(errText, "trusted-keys") {
		t.Errorf("list: %q after %d requests; want it to ask for the names", errText, asked.Load())
	}
}

// fetch, resolve and verify take --trusted-keys, and no other command does.
func TestWhichCommandsTakeTrustedKeys(t *testing.T) {
	trust := trustFile(t, strings.Repeat("5a", publicKeyBytes(t)))
	missing := filepath.Join(t.TempDir(), "s3cr3t-name")
	for command, takes := range map[string]bool{"fetch": true, "resolve": true, "verify": true, "list": false, "where": false, "prune": false} {
		env := map[string]string{"CHTYPES_CACHE": t.TempDir(), "CHTYPES_ARTIFACTS_URL": "http://127.0.0.1:1/chtypes/v2", "CHTYPES_TARGET": "linux-arm64"}
		args := []string{command}
		if command == "fetch" || command == "resolve" {
			args = append(args, "26.8", "--offline")
		}
		code, _, errText := runOn(t, ocifetch.UseProdV2ForTests, env, append(args, "--trusted-keys", trust)...)
		notices := strings.Count(errText, "chtypes: WARNING: trusting 1 key(s) from the --trusted-keys file instead of the default trust list: ")
		if takes && (code == 2 || notices != 1) {
			t.Errorf("%s --trusted-keys = %d %q; want it taken, with one notice", command, code, errText)
		}
		if !takes && (code != 2 || !strings.Contains(errText, "flag provided but not defined: -trusted-keys") || notices != 0) {
			t.Errorf("%s --trusted-keys = %d %q; want exit 2 naming the flag", command, code, errText)
		}
		if !takes {
			continue
		}
		code, out, errText := runOn(t, ocifetch.UseProdV2ForTests, env, append(args, "--trusted-keys", missing)...)
		if want := "chtypes: the --trusted-keys file: it cannot be read\n"; code != 2 || out != "" || errText != want {
			t.Errorf("%s with no such file = %d %q %q; want exit 2 and %q", command, code, out, errText, want)
		}
		if code, _, errText := runOn(t, ocifetch.UseProdV2ForTests, env, append(args, "--trusted-keys")...); code != 2 || !strings.Contains(errText, "trusted-keys") {
			t.Errorf("%s with no value = %d %q; want exit 2 naming the flag", command, code, errText)
		}
	}
}

// The shared files (tests/fixtures/fetch-v2/trusted-keys/cases.json), each given to
// every command that takes one: the notice, or the refusal alone before a request.
func TestTrustedKeysFilesTable(t *testing.T) {
	dir := filepath.Join("..", "..", "..", "tests", "fixtures", "fetch-v2", "trusted-keys")
	body, err := os.ReadFile(filepath.Join(dir, "cases.json"))
	if err != nil {
		t.Skipf("SKIPPED: the fetch-v2 fixtures are not beside this checkout (%v)", err)
	}
	var table struct {
		Cases []struct {
			Name string  `json:"name"`
			File *string `json:"file"`
			OK   bool    `json:"ok"`
			Text string  `json:"text"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(body, &table); err != nil {
		t.Fatal(err)
	}
	good := 0
	for _, c := range table.Cases {
		path := filepath.Join(t.TempDir(), "s3cr3t-name")
		if c.File != nil {
			path = filepath.Join(dir, *c.File)
			if _, err := os.Stat(path); err != nil {
				t.Errorf("%s: %v", c.Name, err)
			}
		}
		if c.OK {
			good++
		}
		for _, args := range [][]string{{"verify"}, {"fetch", "26.8"}, {"fetch", "--all"}, {"resolve", "26.8"}} {
			base, asked := deadRegistry(t)
			env := map[string]string{"CHTYPES_ARTIFACTS_URL": base, "CHTYPES_CACHE": t.TempDir(), "CHTYPES_TARGET": "linux-arm64"}
			code, out, errText := runOn(t, ocifetch.UseProdV2ForTests, env, append(args, "--trusted-keys", path)...)
			if c.OK && (code == 2 || linesEqual(errText, c.Text) != 1) {
				t.Errorf("%s: %q = %d %q; want the file taken and one line %q", c.Name, args, code, errText, c.Text)
			}
			if !c.OK && (code != 2 || out != "" || errText != c.Text+"\n" || asked.Load() != 0) {
				t.Errorf("%s: %q = %d %q %q after %d requests; want exit 2 and %q alone", c.Name, args, code, out, errText, asked.Load(), c.Text)
			}
		}
	}
	if good == 0 || good == len(table.Cases) {
		t.Fatalf("%d cases, %d of them files that are taken", len(table.Cases), good)
	}
	t.Logf("trusted-keys: %d files", len(table.Cases))
}

// One command says once which keys it trusts, however many versions it names.
func TestOneCommandNamesTheKeysItTrustsOnce(t *testing.T) {
	env, spelling, trust := unsignedTree(t)
	const notice = "chtypes: WARNING: trusting 1 key(s) from the --trusted-keys file instead of the default trust list: "
	for _, args := range [][]string{
		{"fetch", spelling, spelling, "--allow-unsigned", "--trusted-keys", trust},
		{"fetch", spelling, spelling, "--offline", "--trusted-keys", trust},
		{"fetch", "--all", "--trusted-keys", trust},
	} {
		if _, _, errText := runOn(t, ocifetch.UseProdV2ForTests, env, args...); strings.Count(errText, notice) != 1 {
			t.Errorf("%q: %q; want the notice once", args, errText)
		}
	}
}

// The dev channel names the flag among what it ignores, and opens no file.
func TestTrustedKeysFlagOnTheDevChannel(t *testing.T) {
	const ignored = "chtypes: WARNING: the TrustedKeys option is set and IGNORED: "
	for _, args := range [][]string{{"fetch", "26.8", "--offline"}, {"resolve", "26.8", "--offline"}, {"verify"}} {
		code, _, errText := runOn(t, ocifetch.UseDevChannelForTests, map[string]string{"CHTYPES_CACHE": t.TempDir(), "CHTYPES_TARGET": "linux-arm64"},
			append(args, "--trusted-keys", filepath.Join(t.TempDir(), "none"))...)
		if code == 2 || strings.Count(errText, ignored) != 1 || strings.Contains(errText, "cannot be read") || strings.Contains(errText, "trusting") {
			t.Errorf("%q on the dev channel = %d %q; want the flag ignored in one line", args, code, errText)
		}
	}
}
