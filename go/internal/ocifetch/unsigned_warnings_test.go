package ocifetch

import (
	"context"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

// The three warnings an allow-unsigned skip returns. The other bindings return
// the same text, character for character, and the conformance corpus matches
// warnings by substring, so these literals are the one place the full text is
// pinned.
const (
	wantWarnUnsignedReferrer = "chtypes: no referrer signature verified under a trusted key; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
	wantWarnUnsignedLocked   = "chtypes: the locked bundle is unsigned or untrusted; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
	wantWarnUnsignedSigned   = "chtypes: no signature found; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned"
)

func TestUnsignedWarningTextsAreCanonical(t *testing.T) {
	// A manifest with no verified referrer, under AllowUnsigned: the first text.
	reg, _ := buildFakeRegistry(t)
	srv := httptest.NewServer(reg.handler())
	defer srv.Close()
	opts := testOptions(t, srv.URL)
	opts.TrustedKeys = nil
	opts.AllowUnsigned = true
	ro, err := resolveOptions(opts)
	if err != nil {
		t.Fatal(err)
	}
	if !ro.allowUnsigned {
		t.Skip("this channel ignores AllowUnsigned")
	}
	plat, _ := platformByKey("linux-arm64")
	stmt, _, w, err := newSession(ro).verifyManifestTrustListing(context.Background(), ro.bases,
		digestOf([]byte("a manifest with no referrer")), digestOf([]byte("its layer")), plat, "26.8", ro.trustedKeys, true)
	if err != nil || stmt != nil {
		t.Fatalf("verifyManifestTrustListing = %+v, %v; want no statement and no error", stmt, err)
	}
	if len(w) != 1 || w[0] != wantWarnUnsignedReferrer {
		t.Errorf("warnings = %q, want exactly [%q]", w, wantWarnUnsignedReferrer)
	}

	// The two texts built inline are pinned by their source: a changed
	// literal fails here.
	for file, wants := range map[string][]string{
		"ensure.go":  {wantWarnUnsignedLocked, wantWarnUnsignedSigned},
		"goldens.go": {wantWarnUnsignedSigned},
	} {
		src, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		for _, want := range wants {
			if !strings.Contains(string(src), `"`+want+`"`) {
				t.Errorf("%s does not carry the literal %q", file, want)
			}
		}
	}
}

// A lock or an update under AllowUnsigned that leaves out a platform whose
// manifest is unsigned says so, with the same warning Ensure gives, and pins
// only the platforms that verify.
func TestLockUnsignedOtherPlatformWarns(t *testing.T) {
	reg, _ := buildFakeRegistry(t)
	for k := range reg.routes {
		if strings.HasPrefix(k, "referrers/") {
			delete(reg.routes, k)
		}
	}
	srv := httptest.NewServer(reg.handler())
	defer srv.Close()
	opts := testOptions(t, srv.URL)
	opts.AllowUnsigned = true
	ro, err := resolveOptions(opts)
	if err != nil {
		t.Fatal(err)
	}
	if !ro.allowUnsigned {
		t.Skip("this channel ignores AllowUnsigned")
	}
	manifestDigest := digestOf([]byte("a manifest with no referrer"))
	layerDigest := digestOf([]byte("its layer"))
	plat, _ := platformByKey("linux-amd64")
	stmt, w, err := newSession(ro).verifyLockedPlatform(context.Background(), ro, manifestDigest, layerDigest, plat, "26.8")
	if err != nil {
		t.Fatalf("verifyLockedPlatform: %v", err)
	}
	if stmt != nil {
		t.Errorf("an unsigned platform produced a statement: %+v", stmt)
	}
	if len(w) != 1 || w[0] != wantWarnUnsignedReferrer {
		t.Errorf("warnings = %q, want exactly [%q]", w, wantWarnUnsignedReferrer)
	}
}
