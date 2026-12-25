package chtypes

// registry_check_test.go: an open and the revocation check of the installed
// build that answers it (docs/guides/fetch-v1.md, "Build-level revocation").

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

const notCheckedWarning = "chtypes: revocation status not checked for "

// checkedBuild is an installed build whose one server is handler, and the
// registry that opens it. The build's library is none, so an open whose check
// lets it pass ends at the loader.
func checkedBuild(t *testing.T, handler http.HandlerFunc) (*Registry, revokedBuild) {
	t.Helper()
	t.Cleanup(ocifetch.UseProdV2ForTests())
	ocifetch.ResetRevocationMemoForTests()
	t.Cleanup(ocifetch.ResetRevocationMemoForTests)
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	b := installRevokedBuild(t)
	return b.registry(t, srv.URL+"/chtypes/v2"), b
}

// wantLoaderError fails unless err is the loader's: the check let the open pass.
func wantLoaderError(t *testing.T, err error) {
	t.Helper()
	var ae *ArtifactError
	if err == nil || errors.Is(err, context.Canceled) || errors.As(err, &ae) && (ae.Code == CodeArtifactRevoked || ae.Code == CodeArtifactMissing) {
		t.Errorf("the open ended with %v, want the loader's error", err)
	}
}

// Every open whose check could not be completed prints the warning, in one
// registry and in the next, and asks the server again: for the listing, then for
// the fallback tag.
func TestEveryOpenPrintsThatItsCheckWasNotCompleted(t *testing.T) {
	var asked atomic.Int32
	reg, b := checkedBuild(t, func(w http.ResponseWriter, _ *http.Request) {
		asked.Add(1)
		w.WriteHeader(http.StatusForbidden)
	})
	out := captureOpenWarnings(t)
	another, err := NewRegistry(WithFetchOptions(reg.fetch()), WithAutoFetch(false))
	if err != nil {
		t.Fatal(err)
	}
	for i, r := range []*Registry{reg, reg, another, reg} {
		before := out.Len()
		_, err := r.For("26.13.2.1")
		wantLoaderError(t, err)
		if said := out.String()[before:]; strings.Count(said, notCheckedWarning) != 1 || !strings.Contains(said, b.manifest) {
			t.Errorf("open %d printed %q, want one warning that begins %q and names the build", i, said, notCheckedWarning)
		}
		if n := asked.Load(); n != int32(2*(i+1)) {
			t.Errorf("after open %d the server was asked %d times, want %d", i, n, 2*(i+1))
		}
	}
}

// The last open to leave a check gives it up.
func TestACheckNoOpenWaitsForIsGivenUp(t *testing.T) {
	arrived, gone := make(chan string, 4), make(chan string, 4)
	reg, _ := checkedBuild(t, func(_ http.ResponseWriter, r *http.Request) {
		arrived <- r.URL.Path
		<-r.Context().Done()
		gone <- r.URL.Path
	})
	captureOpenWarnings(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() {
		_, err := reg.ForContext(ctx, "26.13.2.1")
		done <- err
	}()
	receive(t, arrived, "the check's request")
	cancel()
	left := time.Now()
	if err := receive(t, done, "the canceled open"); !errors.Is(err, context.Canceled) {
		t.Errorf("the canceled open ended with %v, want context.Canceled", err)
	}
	receive(t, gone, "the end of the check's request")
	if waited := time.Since(left); waited > 3*time.Second { // the check's own limit is 5 s
		t.Errorf("the check went on for %v with no open waiting for it", waited)
	}
}

// An open whose build is taken away between the lookup and the check is
// CHTYPES_ARTIFACT_MISSING with no request, with autofetch on too, offline or
// not: it installs nothing in its place.
func TestAnOpenDoesNotInstallALostBuildAgain(t *testing.T) {
	var asked atomic.Int32
	reg, b := checkedBuild(t, func(w http.ResponseWriter, _ *http.Request) {
		asked.Add(1)
		w.WriteHeader(http.StatusNotFound)
	})
	out := captureOpenWarnings(t)
	kept, err := os.ReadFile(filepath.Join(b.entry, ocifetch.CacheVerifiedRecord))
	if err != nil {
		t.Fatal(err)
	}
	for _, autofetch := range []bool{true, false} {
		for _, offline := range []bool{false, true} {
			if err := os.MkdirAll(b.entry, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(b.entry, ocifetch.CacheVerifiedRecord), kept, 0o644); err != nil {
				t.Fatal(err)
			}
			o := reg.fetch()
			o.Offline = offline
			r, err := NewRegistry(WithFetchOptions(o), WithAutoFetch(autofetch))
			if err != nil {
				t.Fatal(err)
			}
			checks := 0
			r.onCheck = func(res *Resolved) {
				checks++
				if err := os.RemoveAll(res.Dir); err != nil {
					t.Error(err)
				}
			}
			_, err = r.For("26.13.2.1")
			var ae *ArtifactError
			if !errors.As(err, &ae) || ae.Code != CodeArtifactMissing || !strings.Contains(err.Error(), "is not installed any more") || checks != 1 || asked.Load() != 0 {
				t.Errorf("autofetch %v, offline %v: %v after %d checks and %d requests, want CHTYPES_ARTIFACT_MISSING after one and none", autofetch, offline, err, checks, asked.Load())
			}
		}
	}
	if out.Len() != 0 {
		t.Errorf("the opens printed %q, want nothing", out)
	}
}
