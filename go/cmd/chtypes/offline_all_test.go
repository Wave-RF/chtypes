package main

// offline_all_test.go — `fetch --all --offline`: the lines the cache holds for
// the platform, whoever signed them, with no request (docs/guides/fetch-v1.md
// §9).

import (
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

// installByHand writes one installed build's entry under cache and returns its
// directory. signedBy nil is a record with no signer.
func installByHand(t *testing.T, cache, version, platform string, signedBy any) string {
	t.Helper()
	digest := func(s string) string {
		sum := sha256.Sum256([]byte(s))
		return hex.EncodeToString(sum[:])
	}
	lib := "library " + version
	osName, arch, _ := strings.Cut(platform, "-")
	build := "20260801.000001"
	record, err := json.Marshal(map[string]any{
		"schema": 1, "platform": platform, "version": version, "channel": nil, "build": build,
		"library": "lib.so", "library_sha256": digest(lib), "library_bytes": len(lib),
		"digests": map[string]any{
			"index": nil, "manifest": "sha256:" + digest(version+platform), "layer": "sha256:" + digest(lib), "bundle": nil, "bundle_manifest": nil,
		},
		"signed_by": signedBy,
		"predicate": map[string]any{
			"abi": 1, "os": osName, "arch": arch, "clickhouse_version": version, "build": build,
			"library": "lib.so", "library_sha256": digest(lib), "library_bytes": len(lib),
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(cache, ocifetch.UnpackedDirName(), digest(version+platform))
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	for name, b := range map[string][]byte{"lib.so": []byte(lib), ocifetch.CacheVerifiedRecord: record} {
		if err := os.WriteFile(filepath.Join(dir, name), b, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

func TestFetchAllOfflineIsTheInstalledLines(t *testing.T) {
	pub, _, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(pub)
	trusted := hex.EncodeToString(sum[:8])
	requests := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests++
		http.NotFound(w, r)
	}))
	defer srv.Close()
	cache := t.TempDir()
	env := map[string]string{
		"CHTYPES_ARTIFACTS_URL": srv.URL + "/chtypes/v1", "CHTYPES_TRUSTED_KEYS": hex.EncodeToString(pub),
		"CHTYPES_CACHE": cache, "CHTYPES_TARGET": "linux-arm64",
	}
	offlineEnv := func() map[string]string {
		e := map[string]string{"CHTYPES_OFFLINE": "1"}
		for k, v := range env {
			e[k] = v
		}
		return e
	}

	// Nothing installed for the platform, though another platform has a build.
	installByHand(t, cache, "26.5.1.1", "linux-amd64", trusted)
	const none = "chtypes: no build is installed for linux-arm64; offline [CHTYPES_ARTIFACT_MISSING]\n"
	if code, out, errText := runCLI(t, env, "fetch", "--all", "--offline"); code != 1 || out != "" || errText != none {
		t.Errorf("with nothing installed = %d %q %q, want 1 and %q", code, out, errText, none)
	}
	if code, _, errText := runCLI(t, offlineEnv(), "fetch", "--all"); code != 1 || errText != none {
		t.Errorf("with nothing installed under CHTYPES_OFFLINE=1 = %d %q, want 1 and %q", code, errText, none)
	}

	// Every line for the platform, in numeric order.
	three := installByHand(t, cache, "26.3.1.1", "linux-arm64", trusted)
	ten := installByHand(t, cache, "26.10.1.1", "linux-arm64", trusted)
	eight := installByHand(t, cache, "26.8.1.1", "linux-arm64", trusted)
	want := three + "\n" + eight + "\n" + ten + "\n"
	if code, out, errText := runCLI(t, env, "fetch", "--all", "--offline"); code != 0 || out != want || errText != "" {
		t.Errorf("three lines = %d %q %q, want %q", code, out, errText, want)
	}

	// A line only untrusted builds hold fails; the lines after it still answer.
	installByHand(t, cache, "26.4.1.1", "linux-arm64", nil)
	installByHand(t, cache, "26.9.1.1", "linux-arm64", "0123456789abcdef")
	wantErr := "chtypes: an entry installed without a signature was not used, and no other installed artifact satisfies 26.4 for linux-arm64 [CHTYPES_ARTIFACT_UNTRUSTED]\n" +
		"chtypes: an entry whose signer this call does not trust was not used, and no other installed artifact satisfies 26.9 for linux-arm64 [CHTYPES_ARTIFACT_UNTRUSTED]\n"
	if code, out, errText := runCLI(t, env, "fetch", "--all", "--offline"); code != 1 || out != want || errText != wantErr {
		t.Errorf("beside two untrusted lines = %d\n%q\n%q\nwant 1\n%q\n%q", code, out, errText, want, wantErr)
	}
	if code, out, _ := runCLI(t, offlineEnv(), "fetch", "--all"); code != 1 || out != want {
		t.Errorf("the same under CHTYPES_OFFLINE=1 = %d %q, want 1 and %q", code, out, want)
	}

	// With unsigned allowed all five answer, each untrusted one with the warning.
	env["CHTYPES_ALLOW_UNSIGNED"] = "1"
	code, out, errText := runCLI(t, env, "fetch", "--all", "--offline")
	if code != 0 || strings.Count(out, "\n") != 5 || strings.Count(errText, "no referrer signature verified under a trusted key") != 2 {
		t.Errorf("with unsigned allowed = %d %q %q, want five directories and two warnings", code, out, errText)
	}
	if requests != 0 {
		t.Errorf("%d requests, want none", requests)
	}
}

// A cache that cannot be read is not reported as an empty one.
func TestFetchAllOfflineNamesWhatItCannotRead(t *testing.T) {
	cache := filepath.Join(t.TempDir(), "cache")
	if err := os.WriteFile(cache, []byte("not a directory"), 0o644); err != nil {
		t.Fatal(err)
	}
	env := map[string]string{"CHTYPES_CACHE": cache, "CHTYPES_TARGET": "linux-arm64"}
	code, out, errText := runCLI(t, env, "fetch", "--all", "--offline")
	if code != 1 || out != "" || !strings.HasPrefix(errText, "chtypes: no build is installed for linux-arm64; offline. ") || !strings.Contains(errText, cache) {
		t.Errorf("with a cache that is a file = %d %q %q, want the miss and a note naming %s", code, out, errText, cache)
	}
}
