package chtypes

// registry_trust_test.go — an open uses an installed build only under its own
// registry's trust policy (docs/guides/fetch-v1.md §9), and says what the
// fetch layer warned about, once per load.

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

// unsignedWarning is in the fetch layer's warning that a build is used with no
// trusted signature.
const unsignedWarning = "no referrer signature verified under a trusted key; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"

// anotherKey is a well-formed public key that signed nothing here.
var anotherKey = strings.Repeat("ab", 32)

// captureOpenWarnings collects what opens print.
func captureOpenWarnings(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	was := openWarnings
	openWarnings = &buf
	t.Cleanup(func() { openWarnings = was })
	return &buf
}

// rewriteSigner makes the installed build at dir's record name signedBy
// (nil: no signer) and, when lib is not nil, its library hold lib.
func rewriteSigner(t *testing.T, dir string, signedBy any, lib []byte) {
	t.Helper()
	path := filepath.Join(dir, ocifetch.CacheVerifiedRecord)
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var rec map[string]any
	if err := json.Unmarshal(b, &rec); err != nil {
		t.Fatal(err)
	}
	rec["signed_by"] = signedBy
	if lib != nil {
		rec["library_sha256"], rec["library_bytes"] = sha256Digest(lib).Hex(), len(lib)
		if err := os.WriteFile(filepath.Join(dir, rec["library"].(string)), lib, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(path, mustJSON(t, rec), 0o644); err != nil {
		t.Fatal(err)
	}
}

// An untrusted entry is no answer to an open: one that may fetch fetches past
// it and replaces it, one that may not is refused with the fetch layer's text.
func TestOpenDoesNotUseAnUntrustedEntry(t *testing.T) {
	fx := newFetchFixture(t)
	reg := fx.registry(t, "fetch-trust")
	res, err := reg.Fetch(t.Context(), "26.8")
	if err != nil {
		t.Fatal(err)
	}
	planted := []byte("not what the registry signed")
	for _, signer := range []any{nil, "0123456789abcdef"} {
		rewriteSigner(t, res.Dir, signer, planted)
		text := "an entry installed without a signature was not used"
		if signer != nil {
			text = "an entry whose signer this call does not trust was not used"
		}
		text += ", and no other installed artifact satisfies 26.8 for " + res.Platform
		cacheOnly, err := NewRegistry(WithFetchOptions(FetchOptions{
			CacheDir: fx.cache, SystemDirs: []string{}, TrustedKeys: []string{fx.trusted},
		}), WithAutoFetch(false))
		if err != nil {
			t.Fatal(err)
		}
		_, err = cacheOnly.For("26.8")
		var ae *ArtifactError
		if !errors.As(err, &ae) || ae.Code != CodeArtifactUntrusted || !strings.Contains(err.Error(), text) {
			t.Fatalf("an open that may not fetch, signer %v = %v, want CHTYPES_ARTIFACT_UNTRUSTED: %s", signer, err, text)
		}
		if got, err := os.ReadFile(res.LibraryPath); err != nil || !bytes.Equal(got, planted) {
			t.Fatalf("the refused open changed the library: %q, %v", got, err)
		}

		before := fx.requests(t, "fetch-trust")["GET "+fx.layerPath]
		// The served bytes are no library, so this open ends in a load error;
		// what it installed is what matters.
		_, err = fx.registry(t, "fetch-trust").For("26.8")
		if errors.As(err, &ae); ae == nil || ae.Code == CodeArtifactUntrusted {
			t.Fatalf("an open that may fetch, signer %v = %v, want the fetch to run", signer, err)
		}
		if got, err := os.ReadFile(res.LibraryPath); err != nil || !bytes.Equal(got, notALibrary) {
			t.Errorf("after an open that may fetch, signer %v, the library is %q, %v; want the registry's", signer, got, err)
		}
		if after := fx.requests(t, "fetch-trust")["GET "+fx.layerPath]; after != before+1 {
			t.Errorf("signer %v: the open made %d layer requests, want 1", signer, after-before)
		}
	}
}

// An open says once per load that its build has no trusted signature, whether
// the cache or a fetch answered it, and an open the registry's memo answers
// says nothing.
func TestOpenPrintsItsWarningsOncePerLoad(t *testing.T) {
	fx := newFlightFixture(t)
	out := captureOpenWarnings(t)
	count := func() int { return strings.Count(out.String(), unsignedWarning) }
	open := func() {
		t.Helper()
		reg, err := NewRegistry(WithFetchOptions(FetchOptions{
			Bases: []string{fx.origin + "/s-flight-trust/chtypes/v1"}, CacheDir: fx.cache, SystemDirs: []string{},
			TrustedKeys: []string{anotherKey}, AllowUnsigned: true,
		}), WithAutoFetch(true))
		if err != nil {
			t.Fatal(err)
		}
		before := count()
		if _, err := reg.For("26.8"); err != nil {
			t.Fatal(err)
		}
		if got := count() - before; got != 1 {
			t.Errorf("the open printed the unsigned warning %d times in %q, want once", got, out.String())
		}
		whole := out.Len()
		if _, err := reg.For("26.8"); err != nil {
			t.Fatal(err)
		}
		if out.Len() != whole {
			t.Errorf("a second open in one registry printed %q, want nothing", out.String()[whole:])
		}
	}
	open() // a fetch
	layers := fx.requests(t, "flight-trust")["GET "+fx.layerPath]
	if layers != 1 {
		t.Fatalf("%d layer requests after the first open, want 1", layers)
	}
	open() // the cache
	if got := fx.requests(t, "flight-trust")["GET "+fx.layerPath]; got != layers {
		t.Errorf("the open the cache answered downloaded the layer")
	}
	// A cache fault the lookup only warns about is one of them.
	notADir := filepath.Join(t.TempDir(), "system")
	if err := os.WriteFile(notADir, []byte("a file"), 0o644); err != nil {
		t.Fatal(err)
	}
	reg, err := NewRegistry(WithFetchOptions(FetchOptions{
		CacheDir: fx.cache, SystemDirs: []string{notADir}, TrustedKeys: []string{anotherKey}, AllowUnsigned: true, Offline: true,
	}))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := reg.For("26.8"); err != nil {
		t.Fatal(err)
	}
	if got := strings.Count(out.String(), notADir); got != 1 {
		t.Errorf("the open named the unusable system directory %d times in %q, want once", got, out.String())
	}
	// A registry that trusts the signer opens the same entry after a fetch that
	// verifies it, and prints no such warning.
	before := count()
	if _, err := fx.registry(t, "flight-trust").For("26.8"); err != nil {
		t.Fatal(err)
	}
	if got := count() - before; got != 0 {
		t.Errorf("an open of a signed build printed the unsigned warning %d times", got)
	}
}
