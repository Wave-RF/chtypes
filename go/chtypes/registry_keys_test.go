package chtypes

// registry_keys_test.go: the TrustedKeys option through the public package: what an
// open says of it, what it is refused with, and that no value holding it prints it.

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

// emptyRegistry is a registry that has nothing, and how many requests it had.
func emptyRegistry(t *testing.T) (base string, asked *atomic.Int32) {
	t.Helper()
	asked = new(atomic.Int32)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		asked.Add(1)
		w.WriteHeader(http.StatusNotFound)
	}))
	t.Cleanup(srv.Close)
	return srv.URL + "/chtypes/v2", asked
}

// Each open that trusts other keys than the default says so in one line, whatever
// it looks up, checks and fetches, and so does each Fetch. A second open says it
// again.
func TestAnOpenNamesTheKeysItTrustsOnce(t *testing.T) {
	defer ocifetch.UseProdV2ForTests()()
	ocifetch.ResetRevocationMemoForTests()
	defer ocifetch.ResetRevocationMemoForTests()
	t.Setenv(ocifetch.EnvTrustedKeysName, "")
	b := installRevokedBuild(t) // its revocation is stored nowhere here, so an open gets as far as loading it
	raw, err := hex.DecodeString(b.trusted)
	if err != nil {
		t.Fatal(err)
	}
	line := "chtypes: WARNING: trusting 1 key(s) from the trusted-keys option instead of the default trust list: " +
		sha256Digest(raw).Hex()[:16] + "\n"
	for _, tc := range []struct{ name, version string }{
		{"installed: a lookup, a check and a load", "26.13.2.1"},
		{"not installed: a lookup and a fetch", "26.12"},
	} {
		base, asked := emptyRegistry(t)
		reg, err := NewRegistry(WithFetchOptions(FetchOptions{
			CacheDir: b.cache, SystemDirs: []string{}, TrustedKeys: []string{b.trusted}, Bases: []string{base},
		}), WithAutoFetch(true))
		if err != nil {
			t.Fatal(err)
		}
		var out bytes.Buffer
		restore := ocifetch.CaptureIgnoredForTests(&out)
		for n := 1; n <= 3; n++ {
			before := asked.Load()
			if n < 3 {
				_, err = reg.For(tc.version) // the library is none, so no open is remembered
			} else {
				_, err = reg.Fetch(t.Context(), "26.12")
			}
			if err == nil || asked.Load() == before {
				t.Errorf("%s: call %d: %v after %d requests; want it to ask and to fail", tc.name, n, err, asked.Load()-before)
			}
			if want := strings.Repeat(line, n); out.String() != want {
				t.Errorf("%s: after call %d stderr is %q, want %q", tc.name, n, out.String(), want)
			}
		}
		restore()
	}
}

// A trust list that cannot be used is the caller's misuse: an open and a Fetch end
// with it before a request, and it is no ArtifactError.
func TestATrustListThatCannotBeUsedIsMisuse(t *testing.T) {
	defer ocifetch.UseProdV2ForTests()()
	t.Setenv(ocifetch.EnvTrustedKeysName, "")
	secret := strings.Repeat("c0ffee", 20)
	for want, keys := range map[string][]string{
		"chtypes: this build carries no production key yet; use a development release of chtypes, or pass your own trusted keys (--trusted-keys or the trusted-keys option) where the call takes them": nil,
		"chtypes: the trusted-keys option: entry 1 is not hex": {secret + "z"},
		"chtypes: the trusted-keys option: entry 1 names an algorithm that is not one of Ed25519, MLDSA65-Ed25519-SHA512": {
			secret + ":" + secret},
	} {
		base, asked := emptyRegistry(t)
		reg, err := NewRegistry(WithFetchOptions(FetchOptions{
			CacheDir: t.TempDir(), SystemDirs: []string{}, TrustedKeys: keys, Bases: []string{base},
		}), WithAutoFetch(true))
		if err != nil {
			t.Fatal(err)
		}
		_, open := reg.For("26.8")
		_, fetch := reg.Fetch(t.Context(), "26.8")
		for name, err := range map[string]error{"an open": open, "a Fetch": fetch} {
			var artifact *ArtifactError
			if err == nil || !strings.Contains(err.Error(), want) || errors.As(err, &artifact) || strings.Contains(fmt.Sprintf("%v %+v %#v", err, err, err), secret[:12]) {
				t.Errorf("%s: %v (%T); want %s", name, err, err, want)
			}
		}
		if asked.Load() != 0 {
			t.Errorf("%s: %d requests", want, asked.Load())
		}
	}
}

// No way of printing the options shows an entry of TrustedKeys, which could be
// another secret given by mistake; each shows that there is one.
func TestFetchOptionsPrintNoTrustedKey(t *testing.T) {
	const secret = "s3cr3t-w0rd"
	o := FetchOptions{TrustedKeys: []string{secret, "Ed25519:" + secret}}
	marshaled, err := json.Marshal(o)
	if err != nil {
		t.Fatal(err)
	}
	var logged bytes.Buffer
	slog.New(slog.NewJSONHandler(&logged, nil)).Info("m", "o", o)
	slog.New(slog.NewTextHandler(&logged, nil)).Info("m", "o", &o)
	reg, err := NewRegistry(WithFetchOptions(o))
	if err != nil {
		t.Fatal(err)
	}
	shown := map[string]string{"encoding/json": string(marshaled), "log/slog": logged.String()}
	for _, verb := range []string{"%v", "%+v", "%#v", "%s", "%q"} {
		shown[verb], shown[verb+" of a pointer"] = fmt.Sprintf(verb, o), fmt.Sprintf(verb, &o)
	}
	for how, text := range shown {
		if strings.Contains(text, secret) || strings.Count(text, "(set)") < 2 {
			t.Errorf("%s: %s", how, text)
		}
	}
	for _, verb := range []string{"%v", "%+v", "%#v"} {
		if text := fmt.Sprintf(verb, reg); strings.Contains(text, secret) {
			t.Errorf("a Registry with %s: %s", verb, text)
		}
	}
	if o.TrustedKeys[0] != secret {
		t.Error("printing changed the options")
	}
}
