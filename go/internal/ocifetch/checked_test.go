package ocifetch

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type checkedName struct {
	ID          string `json:"id"`
	Text        string `json:"text"`
	Allowed     bool   `json:"allowed"`
	Unreachable bool   `json:"unreachable"`
}

// Every row of the shared table of names, each against the one check of its kind.
func TestCheckedNamesTable(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "fixtures", "checked-names", "cases.json"))
	if errors.Is(err, os.ErrNotExist) {
		t.Skipf("SKIPPED: the shared table of names is not beside this checkout (%v)", err)
	}
	if err != nil {
		t.Fatal(err)
	}
	var doc map[string]json.RawMessage
	if err := json.Unmarshal(b, &doc); err != nil {
		t.Fatal(err)
	}
	checks := map[string]func(string) (allowed, reachable bool){
		"tags":         func(s string) (bool, bool) { return CheckSpelling(s) == nil, true },
		"digests":      func(s string) (bool, bool) { return Digest(s).Valid(), true },
		"platforms":    func(s string) (bool, bool) { return isPlatform(s), true },
		"repositories": func(s string) (bool, bool) { return isRepository(s), true },
		"addresses": func(s string) (bool, bool) {
			_, portUsable, err := checkAddress(s)
			return err == nil, portUsable || err != nil
		},
	}
	read := 0
	for list, raw := range doc {
		if list == "schema" || list == "description" {
			continue
		}
		check := checks[list]
		if check == nil {
			t.Errorf("no check here reads the table's %s", list)
			continue
		}
		delete(checks, list)
		var rows []checkedName
		if err := json.Unmarshal(raw, &rows); err != nil || len(rows) == 0 {
			t.Errorf("%s: %d rows, %v", list, len(rows), err)
		}
		for _, row := range rows {
			if allowed, reachable := check(row.Text); allowed != row.Allowed || reachable == row.Unreachable {
				t.Errorf("%s %s: %q allowed %v, reachable %v; want %v, %v", list, row.ID, row.Text, allowed, reachable, row.Allowed, !row.Unreachable)
			}
			read++
		}
	}
	for list := range checks {
		t.Errorf("the table has no %s", list)
	}
	t.Logf("checked-names: %d rows read", read)
}

// A list of addresses is judged whole: the first that is no URL, or that has
// another scheme, user information or no host, then the first that is malformed in
// another way, and only then where the token may go.
func TestTheOrderOverAListOfAddresses(t *testing.T) {
	prodV2ForTest(t)
	const (
		token, plain, malformed = "t0ken", "http://a.test/r", "https://zz-host.test/zz%20path"
		user, noURL             = "https://zz-user:zz-word@zz-host.test/zz-path", "zz-host.test/zz-path"
		scheme, noHost          = "ftp://zz-host.test/zz-path", "https:///zz-path"
		userText                = "the base https://zz-host.test/zz-path was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead"
		noURLText, schemeText   = "the base (not shown) is not a URL", "the base (not shown) has a scheme that is not https, http or file"
		noHostText              = "the base https://(unreadable host) names no host"
		malformedText           = "the base (not shown) is malformed"
	)
	for _, tc := range []struct {
		bases []string
		want  string
	}{
		{[]string{user, noURL}, userText},
		{[]string{noURL, user}, noURLText},
		{[]string{scheme, noURL}, schemeText},
		{[]string{noHost, scheme, user}, noHostText},
		{[]string{malformed, noHost}, noHostText},
		{[]string{plain, malformed, user}, userText},
		{[]string{plain, malformed}, malformedText},
		{[]string{plain, "https://a.test:0/r"}, "CHTYPES_DOWNLOAD_TOKEN is set, and it is sent only over https or over http to loopback, not to the base " + plain},
	} {
		want := "chtypes: " + tc.want + " [CHTYPES_SOURCE_INCOMPATIBLE]"
		for name, call := range callsWithOptions {
			if err := call(&Options{CacheDir: t.TempDir(), Bases: tc.bases, Token: token}); err == nil || err.Error() != want {
				t.Errorf("%s with %q:\n got %v\nwant %s", name, tc.bases, err, want)
			}
		}
	}
}

// A signed fetch takes a digest, and what it adds to each address is a "/" and a
// repository name or nothing. Either is refused before anything is asked.
func TestWhatASignedFetchTakes(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	sent := 0
	call := func(suffix, ref string) error {
		sent = 0
		_, err := FetchSigned(context.Background(), suffix, ref, PredicateTypeArtifact, r.opts(func(o *Options) { o.OnRequest = func(*http.Request) { sent++ } }))
		return err
	}
	if err := call("", string(p.manifest)); err != nil || sent == 0 {
		t.Fatalf("the control: %v after %d requests", err, sent)
	}
	for _, ref := range []string{"", "26.8", "sha256:x", string(p.manifest) + "\n", strings.ToUpper(string(p.manifest)), "../" + string(p.manifest)} {
		var spelling *SpellingError
		if err := call("", ref); !errors.As(err, &spelling) || !strings.Contains(err.Error(), "is not a digest (") || sent != 0 {
			t.Errorf("the reference %q: %v after %d requests, want a usage error after none", ref, err, sent)
		}
	}
	for _, suffix := range []string{"/", "x", "x/y", "/../x", "/x/", "//x", "/x?y", "/x%2fy", "/X", "/x\n"} {
		if err := call(suffix, string(p.manifest)); fetchErrorOf(err) != CodeSourceIncompatible || sent != 0 {
			t.Errorf("the repository %q: %v after %d requests, want %s after none", suffix, err, sent, CodeSourceIncompatible)
		}
	}
	if err := call("/fixtures/x_y", string(p.manifest)); fetchErrorOf(err) == CodeSourceIncompatible || sent == 0 {
		t.Errorf("a well-formed repository: %v after %d requests, want it asked for", err, sent)
	}
}

// An address whose port is none is not asked and not waited for: the next one is
// used at once, by every request of a call. Alone it is the call's failure.
func TestAnAddressWithoutAUsablePortIsPassedOver(t *testing.T) {
	const alone = "the base http://(unreadable host) cannot be reached: the port is no number from 1 to 65535"
	for _, port := range []string{"0", "65536", "99999", "", "000080", "zz-word"} {
		bad := "http://127.0.0.1:" + port + "/main/chtypes/v2"
		for name, call := range endingCalls {
			r := newEntryRig(t)
			p := r.publish("26.8", olderBuild.signedBy(r))
			o := r.opts(func(o *Options) { o.Bases, o.Clock = []string{bad, r.base("main"), bad}, nil })
			began := time.Now()
			err := call(context.Background(), p, o)
			took := time.Since(began)
			if err != nil || took > 2*time.Second {
				t.Errorf("%s, port %q before a good address: %v after %s", name, port, err, took)
			}
			o.Bases, o.CacheDir = []string{bad}, t.TempDir()
			began = time.Now()
			err = call(context.Background(), p, o)
			if took := time.Since(began); fetchErrorOf(err) != CodeSourceUnreachable || !strings.Contains(err.Error(), alone) || strings.Contains(err.Error(), "zz-word") || took > 2*time.Second {
				t.Errorf("%s, port %q alone: %v after %s, want %q", name, port, err, took, alone)
			}
		}
	}
}

// A lock that cannot be used is not written over, and nothing is asked for; what
// it holds for a platform this SDK does not know stays in what is written.
func TestAWrittenLockKeepsWhatWasThere(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	path := r.lock("26.7", p)
	good, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	sent := 0
	write := func(o *Options) { o.LockWrite, o.LockPath, o.OnRequest = true, path, func(*http.Request) { sent++ } }
	for name, text := range map[string]string{
		"no JSON": "{", "a malformed digest": strings.Replace(string(good), "sha256:", "sha256:..", 1), "another schema": `{"schema":2}`,
	} {
		r.write(path, []byte(text))
		sent = 0
		_, err := r.ensure("26.8", write)
		if after, _ := os.ReadFile(path); fetchErrorOf(err) != CodeArtifactPinned || sent != 0 || string(after) != text {
			t.Errorf("%s: %v after %d requests, the lock is now %q; want %s and the lock as it was", name, err, sent, after, CodeArtifactPinned)
		}
	}
	lock, err := readLock(r.lock("26.7", p))
	if err != nil {
		t.Fatal(err)
	}
	pin := lock.Requests["26.7"][p.platform]
	lock.Platforms = append(lock.Platforms, "plan9-mips")
	lock.Requests["26.7"]["plan9-mips"] = pin
	if err := writeLock(path, lock); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ensure("26.8", write); err != nil {
		t.Fatal(err)
	}
	if lock, err = readLock(path); err != nil || lock.Requests["26.7"]["plan9-mips"] != pin || lock.Requests["26.8"][p.platform].Manifest != p.manifest {
		t.Errorf("the lock written is %+v, %v; want both requests and the unknown platform's pin", lock, err)
	}
}

// What a server names is checked whole before anything is asked for under it: an
// index with every entry it has, whichever platform it is for, and a manifest's
// config beside its layer.
func TestWhatAServerNamesIsCheckedWhole(t *testing.T) {
	const malformed = Digest("sha256:../../x")
	calls := map[string]func(r *entryRig) error{
		"a fetch":   func(r *entryRig) error { _, err := r.ensure("26.8"); return err },
		"a resolve": func(r *entryRig) error { _, _, err := Resolve(context.Background(), "26.8", r.opts()); return err },
	}
	for name, call := range calls {
		r := newEntryRig(t)
		r.publish("26.8", olderBuild.signedBy(r))
		if err := call(r); err != nil {
			t.Fatalf("the control, %s: %v", name, err)
		}
		for _, platform := range []*PlatformDescriptor{nil, {OS: "linux", Architecture: "amd64"}, {OS: "plan9", Architecture: "mips"}} {
			r = newEntryRig(t)
			p := r.publish("26.8", olderBuild.signedBy(r))
			other := Descriptor{MediaType: MediaTypeManifest, Digest: malformed, Size: 2, Platform: platform}
			r.route("manifests/26.8", r.json(ImageIndex{MediaType: MediaTypeIndex, Manifests: []Descriptor{p.desc, other}}))
			if err := call(r); fetchErrorOf(err) != CodeArtifactCorrupt || r.requests("manifests/"+string(p.manifest)) != 0 {
				t.Errorf("%s, an index with a malformed digest for %+v: %v, want %s before the manifest is asked for", name, platform, err, CodeArtifactCorrupt)
			}
		}
		for _, part := range []string{"config", "layer"} {
			r = newEntryRig(t)
			p := r.publish("26.8", olderBuild.signedBy(r))
			m := ImageManifest{
				MediaType: MediaTypeManifest, ArtifactType: ArtifactType,
				Config: Descriptor{MediaType: MediaTypeConfig, Digest: p.config, Size: 2},
				Layers: []Descriptor{{MediaType: MediaTypeLayer, Digest: p.layer, Size: 2}},
			}
			if part == "config" {
				m.Config.Digest = malformed
			} else {
				m.Layers[0].Digest = malformed
			}
			body := r.json(m)
			desc := p.desc
			desc.Digest, desc.Size = r.put("manifests", body), int64(len(body))
			r.route("manifests/26.8", r.json(ImageIndex{MediaType: MediaTypeIndex, Manifests: []Descriptor{desc}}))
			if err := call(r); fetchErrorOf(err) != CodeArtifactCorrupt || r.requests("referrers/"+string(desc.Digest)) != 0 {
				t.Errorf("%s, a manifest with a malformed %s digest: %v, want %s before a signature is asked for", name, part, err, CodeArtifactCorrupt)
			}
		}
	}
}

// What was asked for is checked before the addresses, and those before the lock.
func TestTheOrderOfTheChecks(t *testing.T) {
	r := newEntryRig(t)
	path := filepath.Join(t.TempDir(), "chtypes.lock")
	r.write(path, []byte("{"))
	o := r.opts(frozen(path), func(o *Options) { o.Bases = []string{"https://a.test"} })
	for _, req := range []Request{{Spelling: "../26.8", Platform: rigPlatform}, {Spelling: "26.8", Platform: "../linux"}} {
		var spelling *SpellingError
		if _, err := Ensure(context.Background(), req, o); !errors.As(err, &spelling) {
			t.Errorf("a fetch of %+v: %v, want a usage error", req, err)
		}
		if _, err := ResolveInstalled(req, req.Platform, o); !errors.As(err, &spelling) {
			t.Errorf("an open of %+v: %v, want a usage error", req, err)
		}
	}
	if _, _, err := Resolve(context.Background(), "../26.8", o); !errors.As(err, new(*SpellingError)) {
		t.Errorf("a resolve: %v, want a usage error", err)
	}
	if _, err := r.ensure("26.8", frozen(path), func(o *Options) { o.Bases = []string{"https://a.test"} }); fetchErrorOf(err) != CodeSourceIncompatible {
		t.Errorf("a malformed address beside an unusable lock: %v, want %s", err, CodeSourceIncompatible)
	}
}
