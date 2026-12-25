package ocifetch

// callend_test.go: a call whose own context ends while a signature or a
// revocation is asked for reports that end, never a finding about the build
// (docs/guides/fetch-v1.md §4 and §8).

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// stallFront serves r, and holds each request whose key held names: plainly, or,
// with exchange, by a 401 whose realm holds the token request. It points r at
// itself. held tells the test of each request it holds.
func (r *entryRig) stallFront(exchange bool, holds func(repo, key string) bool) (held chan struct{}) {
	r.t.Helper()
	held = make(chan struct{}, 1000)
	over := make(chan struct{})
	var srv *httptest.Server
	hold := func(req *http.Request) {
		held <- struct{}{}
		select {
		case <-req.Context().Done():
		case <-over:
		}
	}
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		repo, key, _ := strings.Cut(strings.TrimPrefix(req.URL.Path, "/v2/"), "/chtypes/")
		switch {
		case req.URL.Path == "/token":
			hold(req)
		case !holds(repo, key):
			r.serve(w, req)
		case exchange:
			w.Header().Set("WWW-Authenticate", `Bearer realm="`+srv.URL+`/token"`)
			w.WriteHeader(http.StatusUnauthorized)
		default:
			hold(req)
		}
	}))
	r.t.Cleanup(func() { close(over); srv.Close() })
	r.origin = srv.URL
	return held
}

// endedCall runs call under a context that ends while a request is held: by a
// cancel, or by a deadline.
func endedCall(t *testing.T, how string, held <-chan struct{}, call func(context.Context) error) (err, ctxErr error) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	if how == "a deadline" {
		cancel()
		ctx, cancel = context.WithTimeout(context.Background(), 80*time.Millisecond)
	}
	defer cancel()
	inTime(t, 10*time.Second, func() {
		if how == "a cancel" {
			go func() { <-held; cancel() }()
		}
		err = call(ctx)
	})
	return err, ctx.Err()
}

// wantEnded checks that err is the one shape a fetch that ended has.
func wantEnded(t *testing.T, name string, err, ctxErr error) {
	t.Helper()
	if ctxErr == nil {
		t.Errorf("%s: the call ended before its context did: %v", name, err)
		return
	}
	if fetchErrorOf(err) != CodeSourceUnreachable || !errors.Is(err, ctxErr) || !strings.Contains(err.Error(), ctxErr.Error()) || strings.Contains(err.Error(), "allow-unsigned") {
		t.Errorf("%s: %v; want %s that wraps %v and names it", name, err, CodeSourceUnreachable, ctxErr)
	}
}

// endingCalls are the calls that look for a signature.
var endingCalls = map[string]func(context.Context, published, *Options) error{
	"a fetch": func(ctx context.Context, _ published, o *Options) error {
		_, err := Ensure(ctx, Request{Spelling: "26.8", Platform: rigPlatform}, o)
		return err
	},
	"a resolve": func(ctx context.Context, _ published, o *Options) error {
		_, _, err := Resolve(ctx, "26.8", o)
		return err
	},
	"a signed document": func(ctx context.Context, p published, o *Options) error {
		_, err := FetchSigned(ctx, "", string(p.manifest), PredicateTypeArtifact, o)
		return err
	},
}

// At each request of the signature lookup, held as it is or in the token exchange
// its 401 asks for, with and without unsigned artifacts allowed, and after a first
// base whose answer to it is another failure.
func TestACallThatEndsWhileASignatureIsAskedFor(t *testing.T) {
	requests := map[string]func(p published) string{
		"the listing":              func(p published) string { return "referrers/" + string(p.manifest) },
		"the fallback listing":     func(p published) string { return "manifests/" + fallbackTag(p.manifest) },
		"the signature's manifest": func(p published) string { return "manifests/" + string(p.bundleManifest) },
		"the signature's bundle":   func(p published) string { return "blobs/" + string(p.bundle) },
	}
	type way struct {
		exchange bool
		first    int
	}
	ways := []way{{}, {exchange: true}, {first: http.StatusUnauthorized}, {first: http.StatusServiceUnavailable}}
	for request, key := range requests {
		for name, call := range endingCalls {
			for _, unsigned := range []bool{false, true} {
				for _, w := range ways {
					for _, how := range []string{"a cancel", "a deadline"} {
						r := newEntryRig(t)
						p := r.publish("26.8", olderBuild.signedBy(r))
						held := key(p)
						if request == "the fallback listing" {
							delete(r.routes, "referrers/"+string(p.manifest))
						}
						r.answer = func(repo, key string) int {
							if repo == "first" && key == held {
								return w.first
							}
							return 0
						}
						reached := r.stallFront(w.exchange, func(repo, key string) bool { return repo != "first" && key == held })
						o := r.opts(func(o *Options) { o.AllowUnsigned = unsigned })
						if w.first != 0 {
							o.Bases = []string{r.base("first"), r.base("main")}
						}
						err, ctxErr := endedCall(t, how, reached, func(ctx context.Context) error { return call(ctx, p, o) })
						wantEnded(t, fmt.Sprintf("%s, unsigned %v, %s at %s, exchange %v, a first base's %d", name, unsigned, how, request, w.exchange, w.first), err, ctxErr)
					}
				}
			}
		}
	}
}

// The revocation of a build no signature covers, the check of a warm pin, the
// status of another platform a lock takes in, and a goldens document: what the
// call did not get to read is no answer to any of them.
func TestACallThatEndsWhileARevocationOrGoldensAreAskedFor(t *testing.T) {
	for _, exchange := range []bool{false, true} {
		for _, how := range []string{"a cancel", "a deadline"} {
			run := func(name string, r *entryRig, holds string, o func(*Options), call func(context.Context, *Options) error) {
				t.Helper()
				reached := r.stallFront(exchange, func(_, key string) bool { return key == holds })
				opts := r.opts(o)
				err, ctxErr := endedCall(t, how, reached, func(ctx context.Context) error { return call(ctx, opts) })
				wantEnded(t, fmt.Sprintf("%s, %s, exchange %v", name, how, exchange), err, ctxErr)
			}
			fetch := func(ctx context.Context, o *Options) error { return endingCalls["a fetch"](ctx, published{}, o) }
			nothing := func(*Options) {}

			// An open's check has the context's own error, bare.
			r, p, res := installedRig(t, olderBuild)
			listing := "referrers/" + string(p.manifest) // a request that ends late still reads it
			reached := r.stallFront(exchange, func(_, key string) bool { return key == listing })
			opts := r.opts(strictCheck)
			if err, ctxErr := endedCall(t, how, reached, func(ctx context.Context) error {
				_, err := CheckInstalled(ctx, res, opts)
				return err
			}); ctxErr == nil || err != ctxErr { //nolint:errorlint // the very error
				t.Errorf("an open's check, %s, exchange %v: %v; want %v", how, exchange, err, ctxErr)
			}

			r = newEntryRig(t)
			b := olderBuild
			b.signer, b.revoked = r.stranger, true
			p = r.publish("26.8", b)
			revocation := r.referrer(p.desc, RevocationArtifactType, MediaTypeBundle, p.revocation)
			run("an untrusted build's revocation", r, "manifests/"+string(revocation.Digest), nothing, fetch)

			r = newEntryRig(t)
			p = r.publish("26.8", olderBuild.signedBy(r))
			r.plant(r.cache, p, r.trustedID)
			run("a warm pin's check", r, "referrers/"+string(p.manifest), frozen(r.lock("26.8", p)), fetch)

			r = newEntryRig(t)
			p = r.publish("26.8", olderBuild.signedBy(r))
			r.plant(r.cache, p, r.trustedID)
			run("an installed build's check", r, "referrers/"+string(p.manifest), nothing, fetch)

			r = newEntryRig(t)
			r.publish("26.8", olderBuild.signedBy(r))
			b = olderBuild.signedBy(r)
			b.platform, b.revoked = "linux-amd64", true
			p = r.publish("26.8", b)
			revocation = r.referrer(p.desc, RevocationArtifactType, MediaTypeBundle, p.revocation)
			path := filepath.Join(t.TempDir(), "chtypes.lock")
			run("another platform of a lock", r, "manifests/"+string(revocation.Digest),
				func(o *Options) { o.LockWrite, o.LockPath = true, path }, fetch)
			if _, err := os.Stat(path); !os.IsNotExist(err) {
				t.Errorf("a call that ended wrote the lock (%v)", err)
			}

			// An update asks for the same of each platform it locks again.
			for _, held := range []string{"this platform's listing", "another platform's listing", "another platform's revocation"} {
				r = newEntryRig(t)
				p = r.publish("26.8", olderBuild.signedBy(r))
				b = olderBuild.signedBy(r)
				b.platform, b.revoked = "linux-amd64", true
				other := r.publish("26.8", b)
				revocation = r.referrer(other.desc, RevocationArtifactType, MediaTypeBundle, other.revocation)
				key := map[string]string{
					"this platform's listing":       "referrers/" + string(p.manifest),
					"another platform's listing":    "referrers/" + string(other.manifest),
					"another platform's revocation": "manifests/" + string(revocation.Digest),
				}[held]
				path := r.lock("26.8", p)
				before, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				run("an update, "+held, r, key, func(o *Options) { o.Update, o.LockWrite, o.LockPath = true, true, path }, fetch)
				if after, err := os.ReadFile(path); err != nil || string(after) != string(before) {
					t.Errorf("an update that ended at %s changed the lock: %s, %v", held, after, err)
				}
			}

			for _, held := range []string{"the listing", "the document's signature"} {
				r = newEntryRig(t)
				p = r.publish("26.8", olderBuild.signedBy(r))
				doc := r.referrer(p.desc, GoldensArtifactType, "application/json", []byte("{}"))
				r.list(p.manifest, []Descriptor{doc})
				key := "referrers/" + string(p.manifest)
				if held != "the listing" {
					key = "referrers/" + string(doc.Digest)
				}
				run("goldens, "+held, r, key, allowUnsigned, func(ctx context.Context, o *Options) error {
					_, err := FetchSigned(ctx, "", string(p.manifest), PredicateTypeGoldens, o)
					return err
				})
			}
		}
	}
}
