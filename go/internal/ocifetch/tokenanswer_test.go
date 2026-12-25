package ocifetch

// tokenanswer_test.go: a token server's answer without a usable token, and a
// referrer whose own manifest cannot be read (docs/guides/fetch-v1.md §2, §4).

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

const tokenWord = "s3cr3t-w0rd"

// cutOff is a 200 that promises more than it sends.
const cutOff = -1

// tokenAnswers are answers of a token server that hold no token to use.
var tokenAnswers = []struct {
	name   string
	status int
	body   string
	unread bool // said: a 200 without a usable token
}{
	{"a repeated key", 200, `{"token":"` + tokenWord + `","token":"other"}`, true},
	{"a repeated key with one value", 200, `{"token":"` + tokenWord + `","token":"` + tokenWord + `"}`, true},
	{"a repeated key, spelled two ways", 200, `{"token":"` + tokenWord + `","\u0074oken":"` + tokenWord + `"}`, true},
	{"a repeated key deeper down", 200, `{"token":"` + tokenWord + `","x":[{"a":1,"a":1}]}`, true},
	{"no JSON", 200, tokenWord, true},
	{"nothing", 200, "", true},
	{"an array", 200, `["` + tokenWord + `"]`, true},
	{"null", 200, `null`, true},
	{"over its limit", 200, `{"token":"` + tokenWord + `"}` + strings.Repeat(" ", BundleMaxBytes), true},
	{"no token in it", 200, `{"name":"` + tokenWord + `"}`, true},
	{"a token of another type", 200, `{"token":["` + tokenWord + `"]}`, true},
	{"a token that cannot be sent", 200, `{"token":"` + tokenWord + `\r\nx"}`, true},
	{"a token that is too long", 200, `{"token":"` + strings.Repeat("a", AnonymousTokenMaxBytes+1) + `"}`, true},
	{"a refusal", 403, `{"token":"` + tokenWord + `","token":""}`, false},
	{"a redirect", 302, `{"token":"` + tokenWord + `"}`, false},
	{"cut off", cutOff, `{"token":"` + tokenWord + `"}`, false},
}

// lockedRig is r behind a host whose repository "locked" answers 401 to the
// requests whose key begins with lock, and names a token server that answers
// status and body.
func lockedRig(t *testing.T, r *entryRig, lock string, status int, body string) (realm string) {
	t.Helper()
	mux := http.NewServeMux()
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	mux.HandleFunc("/token", func(w http.ResponseWriter, _ *http.Request) {
		if status == cutOff {
			w.Header().Set("Content-Length", "9999")
		} else {
			w.WriteHeader(status)
		}
		_, _ = w.Write([]byte(body))
	})
	mux.HandleFunc("/v2/", func(w http.ResponseWriter, req *http.Request) {
		if strings.HasPrefix(req.URL.Path, "/v2/locked/chtypes/"+lock) {
			w.Header().Set("WWW-Authenticate", `Bearer realm="`+srv.URL+`/token?`+tokenWord+`"`)
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		r.serve(w, req)
	})
	r.origin = srv.URL
	return srv.URL
}

// The 401 stands, and says so when the token server's answer could not be read.
func TestTheRefusalNamesAnUnreadTokenAnswer(t *testing.T) {
	for _, tc := range tokenAnswers {
		r := newEntryRig(t)
		lockedRig(t, r, "manifests/", tc.status, tc.body)
		_, err := r.ensure("26.8", func(o *Options) { o.Bases = []string{r.base("locked"), r.base("main")} })
		want := " returned 401 ["
		if tc.unread {
			want = " returned 401; the token server's answer could not be read ["
		}
		if code, msg := fetchErrorCode(err); code != CodeSourceUnauthorized || !strings.Contains(msg, want) || strings.Contains(msg, tokenWord) {
			t.Errorf("%s: %v, want CHTYPES_SOURCE_UNAUTHORIZED with %q", tc.name, err, want)
		}
	}
}

// A call that goes on without the token says so once, in its warnings.
func TestAnUnreadTokenAnswerIsOneWarning(t *testing.T) {
	for _, tc := range tokenAnswers {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		goldens := r.publish("26.7", rigBuild{version: "26.7.1.1", build: "20260701.000001"}.signedBy(r))
		r.list(goldens.manifest, []Descriptor{r.referrer(goldens.desc, GoldensArtifactType, "application/json", []byte("goldens"))})
		realm := lockedRig(t, r, "referrers/", tc.status, tc.body)
		both := func(o *Options) { o.Bases = []string{r.base("locked"), r.base("main")} }
		dir := r.plant(r.sys, p, r.trustedID)
		ctx := context.Background()
		for name, call := range map[string]func() ([]string, error){
			"a fetch": func() ([]string, error) {
				res, err := r.ensure("26.8", both, func(o *Options) { o.CacheDir = t.TempDir() })
				if err != nil {
					return nil, err
				}
				return res.Warnings, nil
			},
			"a pinned fetch": func() ([]string, error) {
				res, err := r.ensure("26.8", both, frozen(r.lock("26.8", p)), func(o *Options) { o.CacheDir, o.SystemDirs = t.TempDir(), nil })
				if err != nil {
					return nil, err
				}
				return res.Warnings, nil
			},
			"resolve": func() ([]string, error) {
				_, warnings, err := Resolve(ctx, "26.8", r.opts(both))
				return warnings, err
			},
			"goldens": func() ([]string, error) {
				got, err := FetchSigned(ctx, "", string(goldens.manifest), PredicateTypeGoldens, r.opts(both, allowUnsigned))
				if err != nil {
					return nil, err
				}
				return got.Warnings, nil
			},
			"the check of an open": func() ([]string, error) {
				return CheckInstalled(ctx, &Resolved{Request: "26.8", Platform: rigPlatform, Dir: dir, SignedBy: r.trustedID,
					Predicate: p.predicate, Digests: Digests{Manifest: p.manifest, Layer: p.layer}}, r.opts(both))
			},
		} {
			ResetRevocationMemoForTests()
			warnings, err := call()
			if err != nil {
				t.Errorf("%s, %s: %v", name, tc.name, err)
				continue
			}
			warnings = slices.DeleteFunc(slices.Clone(warnings), func(w string) bool { return w == TextWarningUnsigned })
			// Without the token the first base lists nothing, so a call that
			// checks the revocation status says that it was skipped.
			skipped := slices.ContainsFunc(warnings, func(w string) bool { return strings.Contains(w, "revocation status not checked") })
			if checks := name != "resolve" && name != "goldens"; skipped != checks {
				t.Errorf("%s, %s: warnings %q; want the one that the status was not checked: %v", name, tc.name, warnings, checks)
			}
			warnings = slices.DeleteFunc(warnings, func(w string) bool { return strings.Contains(w, "revocation status not checked") })
			var want []string
			if tc.unread {
				want = []string{"chtypes: the token server at " + realm + " sent an answer that could not be read; the request goes on without a token"}
			}
			if !slices.Equal(warnings, want) {
				t.Errorf("%s, %s: warnings %q, want %q", name, tc.name, warnings, want)
			}
		}
	}
}

// rewrite serves d's manifest as edit makes it, and returns the descriptor of
// that.
func (r *entryRig) rewrite(d Descriptor, edit func(body string) string) Descriptor {
	r.t.Helper()
	body := []byte(edit(string(r.routes["manifests/"+string(d.Digest)])))
	d.Digest, d.Size = r.put("manifests", body), int64(len(body))
	return d
}

// noManifests are referrer manifests that cannot be read, and one that can but
// is no signature's.
var noManifests = []struct {
	name   string
	edit   func(body string) string
	unread bool
}{
	{"repeats a key", func(b string) string { return `{"x-` + tokenWord + `":1,"x-` + tokenWord + `":1,` + b[1:] }, true},
	{"is no JSON", func(b string) string { return tokenWord + b }, true},
	{"is an array", func(b string) string { return "[" + b + "]" }, true},
	{"is null", func(string) string { return "null" }, true},
	{"has two layers", func(b string) string { return strings.Replace(b, `"layers":[`, `"layers":[{},`, 1) }, false},
	{"has layers of another type", func(b string) string { return strings.Replace(b, `"layers":[`, `"layers":"`+tokenWord+`","x":[`, 1) }, false},
}

func (r *entryRig) signatureOf(p published) Descriptor {
	return Descriptor{MediaType: MediaTypeManifest, ArtifactType: MediaTypeBundle, Digest: p.bundleManifest,
		Size: int64(len(r.routes["manifests/"+string(p.bundleManifest)]))}
}

// A signature whose own manifest cannot be read is passed over and counted, and
// is a warning of its own in every call that returns.
func TestASignatureManifestThatCannotBeRead(t *testing.T) {
	for _, tc := range noManifests {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		good := r.signatureOf(p)
		bad := r.rewrite(good, tc.edit)
		another := r.rewrite(good, func(b string) string { return tc.edit(b) + " " })
		warning := func(subject Digest, d Descriptor) string {
			return "chtypes: signature " + string(d.Digest) + " for manifest " + string(subject) + " could not be read and is ignored"
		}
		want := []string{warning(p.manifest, bad), warning(p.manifest, another)}
		wantGoldens := []string{}
		goldens := r.publish("26.7", rigBuild{version: "26.7.1.1", build: "20260701.000001"}.signedBy(r))
		doc := r.referrer(goldens.desc, GoldensArtifactType, "application/json", []byte("goldens"))
		r.list(goldens.manifest, []Descriptor{doc})
		r.list(doc.Digest, []Descriptor{bad})
		wantGoldens = append(wantGoldens, warning(doc.Digest, bad))
		if !tc.unread {
			want, wantGoldens = nil, nil
		}
		fresh := func(o *Options) { o.CacheDir = t.TempDir() }
		same := func(what string, got []string, err error, want []string) {
			t.Helper()
			got = slices.DeleteFunc(slices.Clone(got), func(w string) bool { return w == TextWarningUnsigned })
			if err != nil || !slices.Equal(got, want) {
				t.Errorf("%s, %s: warnings %q, %v; want %q", tc.name, what, got, err, want)
			}
		}

		r.list(p.manifest, []Descriptor{bad, another})
		_, err := r.ensure("26.8")
		if code, msg := fetchErrorCode(err); code != CodeArtifactUntrusted || !strings.Contains(msg, "; unreadable referrers skipped: 2") || strings.Contains(msg, tokenWord) {
			t.Errorf("%s, alone: %v, want CHTYPES_ARTIFACT_UNTRUSTED with the count", tc.name, err)
		}
		res, err := r.ensure("26.8", allowUnsigned, fresh)
		if err != nil {
			t.Errorf("%s, alone, with the permission: %v", tc.name, err)
			continue
		}
		r.wantUnsignedWarnings(res.Warnings, 1)
		same("alone, with the permission", res.Warnings, err, want)
		got, err := FetchSigned(context.Background(), "", string(goldens.manifest), PredicateTypeGoldens, r.opts(allowUnsigned))
		if err != nil {
			t.Errorf("%s, goldens: %v", tc.name, err)
			continue
		}
		same("goldens", got.Warnings, err, wantGoldens)

		r.list(p.manifest, []Descriptor{bad, another, good})
		lock := filepath.Join(t.TempDir(), "chtypes.lock")
		res, err = r.ensure("26.8", fresh, func(o *Options) { o.LockWrite, o.LockPath = true, lock })
		if err != nil || res.SignedBy != r.trustedID {
			t.Errorf("%s, before one that verifies: %+v, %v; want it signed", tc.name, res, err)
			continue
		}
		same("before one that verifies", res.Warnings, err, want)
		_, warnings, err := Resolve(context.Background(), "26.8", r.opts())
		same("resolve", warnings, err, want)
	}
}

// A revocation whose own manifest cannot be read is ignored with a warning, and
// the one after it is still read.
func TestARevocationManifestThatCannotBeRead(t *testing.T) {
	for _, tc := range noManifests {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		good := r.referrer(p.desc, RevocationArtifactType, MediaTypeBundle, p.revocation)
		bad := r.rewrite(good, tc.edit)

		r.list(p.manifest, []Descriptor{r.signatureOf(p), bad})
		res, err := r.ensure("26.8", func(o *Options) { o.CacheDir = t.TempDir() })
		want := "chtypes: revocation " + string(bad.Digest) + " for manifest " + string(p.manifest) + " does not verify and is ignored: "
		if tc.unread {
			want += "its manifest could not be read"
		}
		if err != nil || len(res.Warnings) != 1 || !strings.HasPrefix(res.Warnings[0], want) || strings.Contains(res.Warnings[0], tokenWord) {
			t.Errorf("%s, alone: %+v, %v; want one warning that begins %q", tc.name, res, err, want)
		}
		r.list(p.manifest, []Descriptor{r.signatureOf(p), bad, good})
		if _, err := r.ensure("26.8", func(o *Options) { o.CacheDir = t.TempDir() }); fetchErrorOf(err) != CodeArtifactRevoked {
			t.Errorf("%s, before one that verifies: %v, want CHTYPES_ARTIFACT_REVOKED", tc.name, err)
		}
	}
}

// A base that refuses the listing is named where no signature verified: the
// first refused request, and never its query or its answer.
func TestARefusedListingIsNamed(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden, http.StatusTeapot} {
		r := newEntryRig(t)
		signed := r.publish("26.8", olderBuild.signedBy(r))
		unsigned := r.publish("26.7", rigBuild{version: "26.7.1.1", build: "20260701.000001"})
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
			if strings.Contains(req.URL.Path, "/referrers/") || strings.Contains(req.URL.Path, "/manifests/sha256-") {
				w.WriteHeader(status)
				_, _ = w.Write([]byte(tokenWord))
				return
			}
			r.serve(w, req)
		}))
		t.Cleanup(srv.Close)
		main := r.base("main")
		refusing := srv.URL + strings.TrimPrefix(main, r.origin)
		sentence := func(manifest Digest) string {
			u, err := buildRequestURL(refusing, "referrers/"+string(manifest))
			if err != nil {
				t.Fatal(err)
			}
			return fmt.Sprintf("; the signature listing at %s answered %d", u, status)
		}
		said := func(name, text string, manifest Digest) {
			want := status != http.StatusTeapot
			if strings.Contains(text, sentence(manifest)) != want || strings.Count(text, "the signature listing at") > 1 || strings.Contains(text, tokenWord) {
				t.Errorf("%s, %d: %s; want %q there: %v", name, status, text, sentence(manifest), want)
			}
		}
		alone := func(o *Options) { o.Bases = []string{refusing} }
		both := func(o *Options) { o.Bases = []string{refusing, main} }
		_, err := r.ensure("26.8", alone)
		if code, msg := fetchErrorCode(err); code != CodeArtifactUntrusted {
			t.Errorf("%d: %v, want CHTYPES_ARTIFACT_UNTRUSTED", status, err)
		} else {
			said("a fetch", msg, signed.manifest)
		}
		_, warnings, err := Resolve(context.Background(), "26.8", r.opts(alone))
		said("a resolve", strings.Join(append(warnings, fmt.Sprint(err)), "\n"), signed.manifest)
		// The build is downloaded, and then answered from its entry.
		for _, name := range []string{"an unsigned fetch", "an unsigned entry"} {
			res, err := r.ensure("26.7", both, allowUnsigned)
			if err != nil {
				t.Fatal(err)
			}
			text := strings.Join(res.Warnings, "\n")
			said(name, text, unsigned.manifest)
			if n := strings.Count(text, TextWarningUnsigned); n != 1 {
				t.Errorf("%s, %d: %d warnings of an unsigned build, want 1: %q", name, status, n, res.Warnings)
			}
		}
		// A signed document other than a build.
		if _, err = FetchSigned(context.Background(), "", string(unsigned.manifest), PredicateTypeFixtures, r.opts(alone)); fetchErrorOf(err) != CodeArtifactUntrusted {
			t.Errorf("%d: %v, want CHTYPES_ARTIFACT_UNTRUSTED", status, err)
		} else {
			said("a fixtures fetch", err.Error(), unsigned.manifest)
		}
		if got, err := FetchSigned(context.Background(), "", string(unsigned.manifest), PredicateTypeFixtures, r.opts(both, allowUnsigned)); err != nil {
			t.Error(err)
		} else {
			said("an unsigned fixtures fetch", strings.Join(got.Warnings, "\n"), unsigned.manifest)
		}
		// With a signature from the other base there is nothing to say.
		if res, err := r.ensure("26.8", both); err != nil || strings.Contains(strings.Join(res.Warnings, "\n"), "signature listing") {
			t.Errorf("%d: %+v, %v; want the signed build and no word of the listing", status, res, err)
		}
	}
}
