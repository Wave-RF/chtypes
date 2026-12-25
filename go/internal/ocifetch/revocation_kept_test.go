package ocifetch

// revocation_kept_test.go — what a process keeps of an installed-build check,
// where no conformance case reaches (docs/guides/fetch-v1.md, "What a process
// keeps of a check").

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

func init() {
	useCheckRetry = func(d time.Duration) (was time.Duration, restore func()) {
		was = revocationRetryTime
		revocationRetryTime = d
		return was, func() { revocationRetryTime = was }
	}
}

// installedRig is a rig whose build p is installed, with what an installed
// lookup answers for it.
func installedRig(t *testing.T, b rigBuild) (*entryRig, published, *Resolved) {
	t.Helper()
	r := newEntryRig(t)
	p := r.publish("26.8", b.signedBy(r))
	r.plant(r.cache, p, r.trustedID)
	return r, p, r.installed(p)
}

func (r *entryRig) installed(p published) *Resolved {
	r.t.Helper()
	res, err := ResolveInstalled(Request{Spelling: p.version}, rigPlatform, r.opts())
	if err != nil || res == nil || res.Digests.Manifest != p.manifest {
		r.t.Fatalf("ResolveInstalled = %+v, %v; want %s", res, err, p.manifest)
	}
	return res
}

// wantRefusal requires an error of code whose message contains text.
func (r *entryRig) wantRefusal(err error, code ErrorCode, text string) {
	r.t.Helper()
	if got, msg := fetchErrorCode(err); got != code || !strings.Contains(msg, text) {
		r.t.Errorf("error = %v, want %s with %q", err, code, text)
	}
}

// asked is how many requests the rig has had.
func (r *entryRig) asked() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.log)
}

func strictCheck(o *Options) { o.RequireRevocationCheck = true }

var revokedBuild = rigBuild{version: "26.8.1.1", build: "20260801.000001", revoked: true}

// The key of an answer holds everything the answer depends on, and nothing else.
func TestTheKeyOfAnAnswer(t *testing.T) {
	defer UseProdV2ForTests()()
	key := func(n byte) ed25519.PublicKey {
		return ed25519.PublicKey(slices.Repeat([]byte{n}, ed25519.PublicKeySize))
	}
	type input struct {
		ro  resolvedOptions
		sub revocationSubject
	}
	predicate := map[string]any{"abi": float64(2), "abi_fingerprint": "f", "os": "linux", "arch": "arm64", "clickhouse_version": "26.8.1.1", "build": "20260801.000001"}
	base := func() input {
		return input{
			ro:  resolvedOptions{bases: []string{"https://one.example/r", "https://two.example/r"}, trustedKeys: []ed25519.PublicKey{key(1), key(2)}, token: "a-token"},
			sub: revocationSubject{manifest: "sha256:m", layer: "sha256:l", predicate: maps.Clone(predicate)},
		}
	}
	keyWith := func(edit func(*input)) keptKey {
		in := base()
		edit(&in)
		return in.ro.answerKey(in.sub)
	}
	is := keyWith(func(*input) {})
	others := map[string]func(*input){
		"no token":              func(in *input) { in.ro.token = "" },
		"another token":         func(in *input) { in.ro.token = "another" },
		"one base":              func(in *input) { in.ro.bases = in.ro.bases[:1] },
		"the bases in turn":     func(in *input) { slices.Reverse(in.ro.bases) },
		"another repository":    func(in *input) { in.ro.bases[0] = "https://one.example/s" },
		"one key":               func(in *input) { in.ro.trustedKeys = in.ro.trustedKeys[:1] },
		"another key":           func(in *input) { in.ro.trustedKeys[1] = key(3) },
		"another manifest":      func(in *input) { in.sub.manifest = "sha256:n" },
		"another layer":         func(in *input) { in.sub.layer = "sha256:k" },
		"taken as unsigned":     func(in *input) { in.sub.unsigned = true },
		"a part moved to a key": func(in *input) { in.sub.manifest, in.sub.layer = "sha256:ms", "ha256:l" },
	}
	for f := range predicate {
		others["another "+f] = func(in *input) { in.sub.predicate[f] = "another" }
		others["no "+f] = func(in *input) { delete(in.sub.predicate, f) }
		others["a null "+f] = func(in *input) { in.sub.predicate[f] = nil }
	}
	seen := map[keptKey]string{is: "the call itself"}
	for name, edit := range others {
		k := keyWith(edit)
		if was, ok := seen[k]; ok {
			t.Errorf("%s has the key of %s", name, was)
		}
		seen[k] = name
	}
	for name, edit := range map[string]func(*input){
		"strict mode":        func(in *input) { in.ro.requireRevocationCheck = true },
		"the override":       func(in *input) { in.ro.allowRevoked = true },
		"the cache":          func(in *input) { in.ro.cacheDir, in.sub.dir, in.sub.writable = "/elsewhere", "/elsewhere/entry", true },
		"the request":        func(in *input) { in.sub.request, in.sub.platform = "26.8", "linux-arm64" },
		"a field not judged": func(in *input) { in.sub.predicate["channel"] = "lts" },
	} {
		if keyWith(edit) != is {
			t.Errorf("%s changes the key", name)
		}
	}
	unsigned := func(edit func(*input)) keptKey {
		return keyWith(func(in *input) { in.sub.unsigned = true; edit(in) })
	}
	if unsigned(func(*input) {}) != unsigned(func(in *input) { in.sub.predicate = nil }) {
		t.Error("what an unsigned build says of itself changes its key")
	}
}

// Nothing the process keeps shows the token, or the digest it is part of, to a
// debugger's print.
func TestWhatIsKeptShowsNoToken(t *testing.T) {
	const token = "a-token-nobody-may-see"
	r, _, res := installedRig(t, olderBuild)
	withToken := r.opts(func(o *Options) { o.Token = token })
	if w, err := CheckInstalled(context.Background(), res, withToken); err != nil || len(w) != 0 {
		t.Fatalf("CheckInstalled = %q, %v", w, err)
	}
	ro, err := resolveOptions(withToken)
	if err != nil {
		t.Fatal(err)
	}
	revocationMemo.Lock()
	defer revocationMemo.Unlock()
	if len(revocationMemo.answers) != 1 {
		t.Fatalf("%d answers are kept, want 1", len(revocationMemo.answers))
	}
	revocationMemo.late[ro.serversKey()] = time.Now()
	digests := [][sha256.Size]byte{ro.serversKey().Value(), sha256.Sum256([]byte(token))}
	for k := range revocationMemo.answers {
		digests = append(digests, k.Value())
	}
	for _, verb := range []string{"%v", "%+v", "%#v", "%x"} {
		for _, kept := range []any{&revocationMemo, revocationMemo.answers, revocationMemo.late} {
			text := fmt.Sprintf(verb, kept)
			if strings.Contains(text, token) || strings.Contains(text, fmt.Sprintf("%x", token)) {
				t.Errorf("%s of %T shows the token: %s", verb, kept, text)
			}
			for _, d := range digests {
				if strings.Contains(text, fmt.Sprintf("%x", d)) || strings.Contains(text, strings.Trim(fmt.Sprint(d), "[]")) {
					t.Errorf("%s of %T shows a digest: %s", verb, kept, text)
				}
			}
		}
	}
}

// changedRecords are what may have become of an entry's record between the two
// calls of an open.
func changedRecords(r *entryRig, p, other published) map[string]func() {
	record := filepath.Join(r.entryDir(r.cache, p), CacheVerifiedRecord)
	return map[string]func(){
		"gone":       func() { _ = os.Remove(record) },
		"unreadable": func() { r.write(record, []byte("{")) },
		"of another manifest": func() {
			r.plant(r.cache, p, r.trustedID, func(rec *verifiedRecord) { rec.Digests.Manifest = other.manifest })
		},
	}
}

// An entry whose record is gone, unreadable or of another manifest is no
// installed build, whatever the process remembers: neither a kept answer nor the
// servers that let a check run into its deadline are asked for.
func TestABuildWhoseRecordIsGoneIsMissing(t *testing.T) {
	for _, remembered := range []string{"nothing", "the answer", "the deadline"} {
		for _, change := range []string{"gone", "unreadable", "of another manifest"} {
			r, p, res := installedRig(t, olderBuild)
			other := r.publish("26.9", newerBuild.signedBy(r))
			switch remembered {
			case "the answer":
				if w, err := CheckInstalled(context.Background(), res, r.opts()); err != nil || len(w) != 0 {
					t.Fatalf("CheckInstalled = %q, %v", w, err)
				}
			case "the deadline":
				ro, err := resolveOptions(r.opts())
				if err != nil {
					t.Fatal(err)
				}
				revocationMemo.Lock()
				revocationMemo.late[ro.serversKey()] = time.Now().Add(time.Hour)
				revocationMemo.Unlock()
				if w, err := CheckInstalled(context.Background(), res, r.opts()); err != nil || !notChecked(w, res) || r.asked() != 0 {
					t.Fatalf("within the time: %q, %v and %d requests; want the warning and none", w, err, r.asked())
				}
			}
			before := r.asked()
			changedRecords(r, p, other)[change]()
			for mode, edit := range map[string]func(*Options){
				"by default": func(*Options) {}, "in strict mode": strictCheck, "offline": offline,
				"with both overrides": func(o *Options) { o.AllowUnsigned, o.AllowRevoked = true, true },
			} {
				w, err := CheckInstalled(context.Background(), res, r.opts(edit))
				r.wantRefusal(err, CodeArtifactMissing, "is not installed any more")
				if len(w) != 0 {
					t.Errorf("a record %s, %s: warnings %q, want none", change, mode, w)
				}
			}
			if got := r.asked(); got != before {
				t.Errorf("a record %s, with %s remembered: %d requests, want none", change, remembered, got-before)
			}
		}
	}
}

// The check a fetch makes of a build it finds installed is the same one: it
// reads the record again before it takes a kept answer.
func TestAFetchJudgesTheRecordInPlace(t *testing.T) {
	for _, change := range []string{"gone", "unreadable", "of another manifest"} {
		r, p, res := installedRig(t, olderBuild)
		other := r.publish("26.9", newerBuild.signedBy(r))
		ro, err := resolveOptions(r.opts())
		if err != nil {
			t.Fatal(err)
		}
		for i := range 2 {
			got, err := r.ensure("26.8")
			if err != nil || !got.AlreadyInstalled || len(got.Warnings) != 0 {
				t.Fatalf("fetch %d = %+v, %v; want the installed build", i+1, got, err)
			}
		}
		if n := r.requests("referrers/" + string(p.manifest)); n != 1 {
			t.Fatalf("two fetches made %d checks, want 1 and its kept answer", n)
		}
		before := r.asked()
		changedRecords(r, p, other)[change]()
		r.wantRefusal(newSession(ro).checkUsedInstalled(context.Background(), ro, res), CodeArtifactMissing, "is not installed any more")
		if got := r.asked(); got != before {
			t.Errorf("a record %s: %d requests, want none", change, got-before)
		}
	}
}

// A check over the same servers that ends before its deadline ends the time in
// which none is made, also when it finds no answer; one that a call goes on
// without does not prolong it.
func TestACheckThatEndsInTimeEndsTheWait(t *testing.T) {
	for name, status := range map[string]int{"503": http.StatusServiceUnavailable, "404": http.StatusNotFound, "410": http.StatusGone} {
		r, p, res := installedRig(t, revokedBuild)
		ro, err := resolveOptions(r.opts())
		if err != nil {
			t.Fatal(err)
		}
		until := time.Now().Add(time.Hour)
		revocationMemo.Lock()
		revocationMemo.late[ro.serversKey()] = until
		revocationMemo.Unlock()
		for range 2 {
			if w, err := CheckInstalled(context.Background(), res, r.opts()); err != nil || !notChecked(w, res) || r.asked() != 0 {
				t.Fatalf("within the time: %q, %v and %d requests; want the warning and none", w, err, r.asked())
			}
		}
		if got := revocationMemo.late[ro.serversKey()]; got != until {
			t.Errorf("the calls that went on moved the time to %s", got)
		}
		r.answer = func(_, key string) int {
			if strings.HasSuffix(key, p.manifest.Hex()) {
				return status
			}
			return 0
		}
		if _, err := CheckInstalled(context.Background(), res, r.opts(strictCheck)); err == nil || r.asked() == 0 {
			t.Fatalf("%s: a strict check = %v with %d requests; want a refusal of its own", name, err, r.asked())
		}
		r.answer = nil
		_, err = CheckInstalled(context.Background(), res, r.opts())
		if code, _ := fetchErrorCode(err); code != CodeArtifactRevoked {
			t.Errorf("after a check that ended in time with %s: %v, want the next call to check and find the revocation", name, err)
		}
	}
}

// A listing whose signature entries name no sha256 digest names no signature:
// that is the first server's answer, and the second one decides.
func TestASignatureEntryWithoutASHA256DigestIsNone(t *testing.T) {
	for name, digest := range map[string]string{
		"sha512": "sha512:" + strings.Repeat("ab", 64), "no digest": "", "short": "sha256:abcd", "upper case": "sha256:" + strings.Repeat("AB", 32),
	} {
		for _, build := range []rigBuild{olderBuild, revokedBuild} {
			for _, how := range []string{"an installed build", "a fetch"} {
				r, p, res := installedRig(t, build)
				r.route("first referrers/"+string(p.manifest), []byte(fmt.Sprintf(
					`{"schemaVersion":2,"manifests":[{"mediaType":%q,"artifactType":%q,"digest":%q,"size":7}]}`, MediaTypeManifest, MediaTypeBundle, digest)))
				both := func(o *Options) { o.Bases = []string{r.base("first"), r.base("second")} }
				var w []string
				var err error
				if how == "a fetch" {
					var got *Resolved
					got, err = r.ensure("26.8", both, strictCheck, func(o *Options) { o.CacheDir = t.TempDir() })
					if err == nil {
						w = got.Warnings
					}
				} else {
					w, err = CheckInstalled(context.Background(), res, r.opts(both, strictCheck))
				}
				want := ErrorCode("")
				if build.revoked {
					want = CodeArtifactRevoked
				}
				if code, _ := fetchErrorCode(err); code != want || len(w) != 0 {
					t.Errorf("%s, %s, revoked %v: %q, %v; want %q and no warning", name, how, build.revoked, w, err, want)
				}
			}
		}
	}
}

// A fetch past a first server that refuses the connection says so, and is
// refused in strict mode; a revocation the second server lists refuses it.
func TestAFetchPastADeadServer(t *testing.T) {
	l, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	dead := "http://" + l.Addr().String() + "/chtypes"
	l.Close()
	r := newEntryRig(t)
	r.publish("26.8", olderBuild.signedBy(r))
	past := func(o *Options) { o.Bases, o.CacheDir = []string{dead, r.base("main")}, t.TempDir() }
	want := dead + " gave no listing, and " + r.base("main") + ", asked after it, shows no valid revocation; try again, take " +
		dead + " out of the list, or put " + r.base("main") + " first: "
	res, err := r.ensure("26.8", past)
	if err != nil || len(res.Warnings) != 1 || !strings.Contains(res.Warnings[0], want) {
		t.Errorf("a fetch = %+v, %v; want one warning with %q", res, err, want)
	}
	_, err = r.ensure("26.8", past, strictCheck)
	r.wantRefusal(err, CodeSourceUnreachable, want)
	r.publish("26.8", revokedBuild.signedBy(r))
	_, err = r.ensure("26.8", past)
	r.wantError(err, CodeArtifactRevoked)
}

// A verified revocation of a build no signature covers is what the call says,
// before that nobody trusted signed it. Whatever else is found of one leaves the
// refusal as it is, to the letter.
func TestARevokedUntrustedBuildIsRevoked(t *testing.T) {
	stranger := func(r *entryRig, revoked bool) published {
		b := olderBuild
		b.signer, b.revoked = r.stranger, revoked
		return r.publish("26.8", b)
	}
	r := newEntryRig(t)
	stranger(r, false)
	_, err := r.ensure("26.8")
	r.wantError(err, CodeArtifactUntrusted)
	untrusted := err.Error()

	p := stranger(r, true)
	_, err = r.ensure("26.8")
	r.wantRefusal(err, CodeArtifactRevoked, "GHSA-fx01-test-0001")
	if r.requests(p.layerKey()) != 0 {
		t.Error("the layer of a revoked build was requested")
	}
	before := r.asked()
	_, err = r.ensure("26.8", func(o *Options) { o.AllowRevoked = true })
	if err == nil || err.Error() != untrusted {
		t.Errorf("with the revocation allowed: %v, want %s", err, untrusted)
	}
	revocation := "blobs/" + string(digestOf(p.revocation))
	if slices.Contains(r.log[before:], "main "+revocation) {
		t.Error("a call that allows a revoked build asked for the revocation")
	}

	// Not read, or not one that verifies.
	for name, change := range map[string]func(){
		"not served":  func() { r.answer = func(_, key string) int { return map[bool]int{true: 503}[key == revocation] } },
		"gone":        func() { r.answer = func(_, key string) int { return map[bool]int{true: 410}[key == revocation] } },
		"other bytes": func() { r.route(revocation, []byte("other bytes")) },
	} {
		body := r.routes[revocation]
		change()
		if _, err := r.ensure("26.8"); err == nil || err.Error() != untrusted {
			t.Errorf("a revocation that is %s: %v, want %s", name, err, untrusted)
		}
		r.answer = nil
		r.route(revocation, body)
	}

	// A stored one counts the same, whatever the registry lists.
	stranger(r, false)
	r.write(filepath.Join(r.entryDir(r.sys, p), CacheRevocationRecord), p.revocation)
	_, err = r.ensure("26.8")
	r.wantError(err, CodeArtifactRevoked)
	if err := os.RemoveAll(r.entryDir(r.sys, p)); err != nil {
		t.Fatal(err)
	}

	// So does one beside a signature that could not be read.
	stranger(r, true)
	r.answer = func(_, key string) int {
		if key == "manifests/"+string(p.bundleManifest) {
			return http.StatusServiceUnavailable
		}
		return 0
	}
	_, err = r.ensure("26.8", allowUnsigned)
	r.wantError(err, CodeArtifactRevoked)
}

// Calls that share a check each have an error of their own: it names the call's
// own request, and what one does to its revocation is not in another's.
func TestCallsThatShareACheckShareNoError(t *testing.T) {
	r, p, exact := installedRig(t, olderBuild)
	line := *exact
	exact.Request, line.Request = p.version, "26.8"
	repeated := slices.Concat([]byte(`{"a":1,"a":2,`), r.json(map[string]any{
		"_type": StatementType, "predicateType": PredicateTypeRevocation, "predicate": map[string]any{}, "subject": []any{},
	})[1:])
	listing := func(bundle []byte) {
		signature := Descriptor{MediaType: MediaTypeManifest, ArtifactType: MediaTypeBundle, Digest: p.bundleManifest, Size: 1}
		r.list(p.manifest, []Descriptor{signature, r.referrer(p.desc, RevocationArtifactType, MediaTypeBundle, bundle)})
	}
	for name, tc := range map[string]struct {
		change func()
		code   ErrorCode
		own    bool // the error names the request
	}{
		"a statement that repeats a key": {func() { listing(signBundle(t, r.trusted, json.RawMessage(repeated))) }, CodeArtifactCorrupt, true},
		"a revocation":                   {func() { listing(p.revocation) }, CodeArtifactRevoked, false},
		"a 410": {func() {
			r.answer = func(_, key string) int { return map[bool]int{true: 410}[strings.HasPrefix(key, "referrers/")] }
		}, CodeSourceRetired, false},
	} {
		ResetRevocationMemoForTests()
		r.answer = nil
		_ = os.Remove(filepath.Join(exact.Dir, CacheRevocationRecord))
		tc.change()
		begun, letGo := make(chan struct{}), make(chan struct{})
		var once sync.Once
		held := r.opts(func(o *Options) { o.OnRequest = func(*http.Request) { once.Do(func() { close(begun); <-letGo }) } })
		errs := [2]chan error{make(chan error, 1), make(chan error, 1)}
		go func() { _, err := CheckInstalled(context.Background(), exact, held); errs[0] <- err }()
		<-begun
		go func() { _, err := CheckInstalled(context.Background(), &line, r.opts()); errs[1] <- err }()
		waitForWaiters(t, 2)
		close(letGo)
		var got [2]*FetchError
		for i := range errs {
			if err := <-errs[i]; !errors.As(err, &got[i]) || got[i].Code != tc.code {
				t.Fatalf("%s: call %d = %v, want %s", name, i+1, err, tc.code)
			}
		}
		if got[0] == got[1] || got[0].Revocation != nil && got[0].Revocation == got[1].Revocation {
			t.Errorf("%s: the two calls have one error", name)
		}
		if tc.own && (!strings.Contains(got[0].Msg, "request "+p.version) || !strings.Contains(got[1].Msg, "request 26.8,")) {
			t.Errorf("%s: %q and %q, want each to name its own request", name, got[0].Msg, got[1].Msg)
		}
		if got[0].Revocation != nil {
			got[0].Revocation.Advisories[0].ID = "changed"
			if _, err := CheckInstalled(context.Background(), exact, r.opts()); strings.Contains(fmt.Sprint(err), "changed") || got[1].Revocation.Advisories[0].ID == "changed" {
				t.Errorf("%s: one call's change is in another's error", name)
			}
		}
	}
}

// waitForWaiters returns once want calls wait for the running checks.
func waitForWaiters(t *testing.T, want int) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(time.Millisecond) {
		waiting := 0
		revocationMemo.Lock()
		for _, c := range revocationMemo.running {
			waiting += c.waiters
		}
		revocationMemo.Unlock()
		if waiting == want {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%d calls wait for a check, want %d", waiting, want)
		}
	}
}

// Many calls at once, with other keys and other modes, some of them ending
// early: each has its own answer. The race detector watches.
func TestManyChecksAtOnce(t *testing.T) {
	r, _, clean := installedRig(t, olderBuild)
	q := r.publish("26.9", rigBuild{version: "26.9.1.1", build: "20260901.000001", revoked: true}.signedBy(r))
	r.plant(r.cache, q, r.trustedID)
	revoked := r.installed(q)
	var wg sync.WaitGroup
	for i := range 96 {
		wg.Go(func() {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			if i%5 == 0 {
				go cancel()
			}
			res, want := *clean, ErrorCode("")
			if i%2 == 0 {
				res, want = *revoked, CodeArtifactRevoked
			}
			w, err := CheckInstalled(ctx, &res, r.opts(func(o *Options) {
				o.RequireRevocationCheck = i%3 == 0
				o.Token = []string{"", "one", "two"}[i%7%3]
			}))
			if i%5 == 0 && errors.Is(err, context.Canceled) {
				return
			}
			if code, _ := fetchErrorCode(err); code != want || want == "" && err != nil || len(w) != 0 {
				t.Errorf("call %d = %q, %v; want %q", i, w, err, want)
			}
		})
	}
	wg.Wait()
	if len(revocationMemo.running) != 0 {
		t.Errorf("%d checks are still running", len(revocationMemo.running))
	}
}

// A fetch whose installed build another process takes away before the check
// installs it again: what is not installed any more is what a fetch is for.
func TestAFetchInstallsABuildThatWasTakenAway(t *testing.T) {
	r, p, res := installedRig(t, olderBuild)
	taken := 0
	got, err := r.ensure("26.8", func(o *Options) {
		o.HookBeforeIndexRename = func() {
			if taken++; taken == 1 {
				if err := os.RemoveAll(res.Dir); err != nil {
					t.Error(err)
				}
			}
		}
	})
	if err != nil || got.AlreadyInstalled || got.Dir != res.Dir || len(got.Warnings) != 0 {
		t.Fatalf("the fetch = %+v, %v; want the build installed again", got, err)
	}
	r.wantLibrary(got, p.lib)
}

func mustRead(t *testing.T, path string) []byte {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// takenAway removes dir each time a fetch has found the build there and is about
// to check it, and counts those times.
func takenAway(t *testing.T, dir string, times *int) func(*Options) {
	return func(o *Options) {
		o.HookBeforeIndexRename = func() {
			*times++
			if err := os.RemoveAll(dir); err != nil {
				t.Error(err)
			}
		}
	}
}

// A fetch that installs a lost build again verifies it as on a first install:
// the signature and the listing are read again, whatever the lost record said
// and whatever answer is kept, and the record is written anew.
func TestAFetchTakesNothingFromALostRecord(t *testing.T) {
	kept := func(t *testing.T) (*entryRig, published, *Resolved) {
		r, p, res := installedRig(t, olderBuild)
		if w, err := CheckInstalled(context.Background(), res, r.opts()); err != nil || len(w) != 0 {
			t.Fatalf("CheckInstalled = %q, %v", w, err)
		}
		r.log = nil
		return r, p, res
	}
	t.Run("the build is as it was", func(t *testing.T) {
		r, p, res := kept(t)
		lost, times := mustRead(t, filepath.Join(res.Dir, CacheVerifiedRecord)), 0
		got, err := r.ensure("26.8", takenAway(t, res.Dir, &times))
		if err != nil || got.AlreadyInstalled || got.SignedBy != r.trustedID || len(got.Warnings) != 0 || times != 2 {
			t.Fatalf("the fetch = %+v, %v after %d index writes; want the build installed again", got, err, times)
		}
		r.wantLibrary(got, p.lib) // the lost record named another library
		if string(mustRead(t, filepath.Join(res.Dir, CacheVerifiedRecord))) == string(lost) {
			t.Error("the record is the lost one")
		}
		for _, key := range []string{"referrers/" + string(p.manifest), "blobs/" + string(p.bundle), p.layerKey()} {
			if r.requests(key) != 1 {
				t.Errorf("%s was requested %d times, want once", key, r.requests(key))
			}
		}
	})
	for name, tc := range map[string]struct {
		change func(r *entryRig, p published)
		code   ErrorCode
	}{
		"revoked since the kept answer": {func(r *entryRig, p published) { r.revoke(p, p.revocation) }, CodeArtifactRevoked},
		"no signature any more":         {func(r *entryRig, p published) { r.list(p.manifest, nil) }, CodeArtifactUntrusted},
	} {
		t.Run(name, func(t *testing.T) {
			r, p, res := kept(t)
			tc.change(r, p)
			times := 0
			_, err := r.ensure("26.8", takenAway(t, res.Dir, &times))
			if code, _ := fetchErrorCode(err); code != tc.code || times != 1 || r.requests(p.layerKey()) != 0 {
				t.Errorf("the fetch = %v after %d index writes and %d layer requests, want %s and no layer", err, times, r.requests(p.layerKey()), tc.code)
			}
			if _, err := os.Stat(res.Dir); !os.IsNotExist(err) {
				t.Errorf("the entry: %v, want none", err)
			}
		})
	}
}

// A fetch starts over once: a build that is lost a second time in the call is
// CHTYPES_ARTIFACT_MISSING.
func TestAFetchStartsOverOnce(t *testing.T) {
	r, p, res := installedRig(t, olderBuild)
	times, resolved := 0, 0
	_, err := r.ensure("26.8", takenAway(t, res.Dir, &times), func(o *Options) {
		o.OnRequest = func(req *http.Request) {
			if strings.HasSuffix(req.URL.Path, "/manifests/"+string(p.manifest)) {
				resolved++
				r.plant(r.cache, p, r.trustedID) // another process installs it again
			}
		}
	})
	r.wantRefusal(err, CodeArtifactMissing, "is not installed any more")
	if times != 2 || resolved != 2 || r.requests(p.layerKey()) != 0 {
		t.Errorf("the build was lost %d times, looked for %d times and downloaded %d times; want 2, 2 and none", times, resolved, r.requests(p.layerKey()))
	}
}

// A frozen fetch whose pinned build is lost before its check installs the pin
// again, once, by the locked digests and with every check.
func TestAFrozenFetchInstallsALostPinAgainOnce(t *testing.T) {
	for name, tc := range map[string]struct {
		change  func(r *entryRig, p published) // once the build is lost
		replant bool                           // another process installs it again, and it is lost again
		code    ErrorCode
	}{
		"lost once":                {},
		"lost twice":               {replant: true, code: CodeArtifactMissing},
		"revoked since":            {change: func(r *entryRig, p published) { r.revoke(p, p.revocation) }, code: CodeArtifactRevoked},
		"another bundle is served": {change: func(r *entryRig, p published) { r.route("blobs/"+string(p.bundle), []byte("{}")) }, code: CodeArtifactCorrupt},
	} {
		r, p, res := installedRig(t, olderBuild)
		lock := r.lock("26.8", p)
		r.publish("26.8", newerBuild.signedBy(r)) // the tag has moved on, and the pin has not
		lost := 0
		got, err := r.ensure("26.8", frozen(lock), func(o *Options) {
			o.OnRequest = func(req *http.Request) {
				switch {
				case strings.HasSuffix(req.URL.Path, "/referrers/"+string(p.manifest)):
					if _, err := os.Stat(res.Dir); err != nil {
						return
					}
					lost++
					if err := os.RemoveAll(res.Dir); err != nil {
						t.Error(err)
					}
				case strings.HasSuffix(req.URL.Path, "/manifests/"+string(p.manifest)) && tc.change != nil:
					tc.change(r, p)
				case strings.HasSuffix(req.URL.Path, "/"+p.layerKey()) && tc.replant && lost < 3: // a third loss is one too many, and ends
					r.plant(r.cache, p, r.trustedID)
				}
			}
		})
		wantLost, layers := 1, 1
		if tc.replant {
			wantLost = 2
		} else if tc.code != "" {
			layers = 0
		}
		if code, _ := fetchErrorCode(err); code != tc.code || lost != wantLost || r.requests(p.layerKey()) != layers || r.requests("manifests/26.8") != 0 {
			t.Errorf("%s: %v; lost %d times, %d layer and %d tag requests; want %q, %d, %d and none", name, err, lost, r.requests(p.layerKey()), r.requests("manifests/26.8"), tc.code, wantLost, layers)
			continue
		}
		if tc.code != "" {
			continue
		}
		if got.AlreadyInstalled || got.Digests.Manifest != p.manifest || got.SignedBy != r.trustedID || len(got.Warnings) != 0 || r.requests("blobs/"+string(p.bundle)) != 1 {
			t.Errorf("%s: %+v, want the pinned build installed and its bundle read", name, got)
		}
		r.wantLibrary(got, p.lib)
	}
}

// Offline, frozen or not, a build that is not in the cache is
// CHTYPES_ARTIFACT_MISSING, with no request.
func TestALostBuildIsMissingOffline(t *testing.T) {
	r, p, res := installedRig(t, olderBuild)
	lock := r.lock("26.8", p)
	if err := os.RemoveAll(res.Dir); err != nil {
		t.Fatal(err)
	}
	for name, edit := range map[string][]func(*Options){"offline": {offline}, "offline and frozen": {offline, frozen(lock)}} {
		_, err := r.ensure("26.8", edit...)
		if code, _ := fetchErrorCode(err); code != CodeArtifactMissing || r.asked() != 0 {
			t.Errorf("%s: %v after %d requests, want CHTYPES_ARTIFACT_MISSING after none", name, err, r.asked())
		}
	}
	if _, err := CheckInstalled(context.Background(), res, r.opts(offline)); !errors.Is(err, ErrArtifactMissing) {
		t.Errorf("offline: the check of a lost build = %v, want CHTYPES_ARTIFACT_MISSING", err)
	}
}

// In strict mode a check a server refused has that refusal's code, for an
// installed build and for a fetch that finds it installed, on every call.
func TestAStrictCheckHasTheCodeOfARefusal(t *testing.T) {
	for status, want := range map[int]ErrorCode{
		http.StatusUnauthorized: CodeSourceUnauthorized, http.StatusForbidden: CodeSourceForbidden, http.StatusServiceUnavailable: CodeSourceUnreachable,
	} {
		r, p, res := installedRig(t, olderBuild)
		r.answer = func(_, key string) int {
			if strings.HasPrefix(key, "referrers/") {
				return status
			}
			return 0
		}
		for range 2 {
			_, err := CheckInstalled(context.Background(), res, r.opts(strictCheck))
			r.wantRefusal(err, want, "revocation status not checked for manifest "+string(p.manifest))
			_, err = r.ensure("26.8", strictCheck)
			r.wantRefusal(err, want, "revocation status not checked for manifest "+string(p.manifest))
		}
	}
}

// A revocation a trusted key signed whose statement repeats a key refuses the
// build on every call: it is no answer to keep.
func TestAStatementThatRepeatsAKeyRefusesEveryCall(t *testing.T) {
	r, p, res := installedRig(t, olderBuild)
	repeated := slices.Concat([]byte(`{"a":1,"a":2,`), r.json(map[string]any{
		"_type": StatementType, "predicateType": PredicateTypeRevocation, "predicate": map[string]any{}, "subject": []any{},
	})[1:])
	signature := Descriptor{MediaType: MediaTypeManifest, ArtifactType: MediaTypeBundle, Digest: p.bundleManifest, Size: 1}
	r.list(p.manifest, []Descriptor{signature, r.referrer(p.desc, RevocationArtifactType, MediaTypeBundle, signBundle(t, r.trusted, json.RawMessage(repeated)))})
	for i := range 3 {
		before := r.asked()
		_, err := CheckInstalled(context.Background(), res, r.opts())
		if code, _ := fetchErrorCode(err); code != CodeArtifactCorrupt || r.asked() == before {
			t.Errorf("call %d: %v after %d requests, want CHTYPES_ARTIFACT_CORRUPT from a check of its own", i, err, r.asked()-before)
		}
	}
}

// Two calls that share a check's 410 each hold a revocation of their own.
func TestCallsThatShareA410ShareNoRevocation(t *testing.T) {
	shared := &FetchError{Code: CodeArtifactRevoked, Msg: "revoked", Revocation: &Revocation{Advisories: []Advisory{{ID: "one"}}}}
	var first, second *FetchError
	if !errors.As(ownGone(shared), &first) || !errors.As(ownGone(shared), &second) {
		t.Fatal("the copies are no FetchErrors")
	}
	first.Msg, first.Revocation.Signed, first.Revocation.Advisories[0].ID = "changed", true, "changed"
	for name, got := range map[string]*FetchError{"the second call's": second, "the check's own": shared} {
		if got.Msg != "revoked" || got.Revocation.Signed || got.Revocation.Advisories[0].ID != "one" {
			t.Errorf("%s error is changed by the first call's: %+v, %+v", name, got, got.Revocation)
		}
	}
}

// A check that no call waits for any more keeps nothing, and takes nothing from
// the newer check of the same build.
func TestAnAbandonedCheckChangesNothing(t *testing.T) {
	ResetRevocationMemoForTests()
	t.Cleanup(ResetRevocationMemoForTests)
	answer, servers := keyOf([]string{"a build"}), keyOf([]string{"its servers"})
	check := func() *runningCheck {
		return &runningCheck{answer: answer, servers: servers, waiters: 1, cancel: func() {}, done: make(chan struct{})}
	}
	m := &revocationMemo
	until := time.Now().Add(time.Hour)
	m.late[servers] = until
	abandoned, newer := check(), check()
	m.running[answer] = abandoned
	abandoned.leave()
	m.running[answer] = newer
	for name, land := range map[string]func(c *runningCheck){
		"not revoked":     func(c *runningCheck) { c.land(revocationOutcome{}, nil, true, false) },
		"revoked":         func(c *runningCheck) { c.land(revocationOutcome{verified: &found{}}, nil, true, false) },
		"past a deadline": func(c *runningCheck) { c.land(revocationOutcome{unread: errCheckEnded}, nil, true, true) },
	} {
		abandoned.done = make(chan struct{})
		land(abandoned)
		if _, kept := m.answers[answer]; kept || m.running[answer] != newer || !m.late[servers].Equal(until) {
			t.Errorf("%s: kept %v, the newer check is there: %v, no check until %v", name, kept, m.running[answer] == newer, m.late[servers])
		}
	}
	newer.land(revocationOutcome{}, nil, true, false)
	if _, kept := m.answers[answer]; !kept || len(m.running) != 0 {
		t.Errorf("the newer check: kept %v, %d running; want it kept and over", kept, len(m.running))
	}
}

// A call says once that a token server's answer could not be read, with the
// server it met itself, whatever a check it shared met.
func TestACallWithATokenWarningTakesNoSecondOne(t *testing.T) {
	const own, others = "the token server at a", "the token server at b"
	shared := &client{warnings: []string{others}, tokenWarned: true}
	c := &client{warnings: []string{own}, tokenWarned: true}
	c.adoptWarnings(shared)
	if !slices.Equal(c.warnings, []string{own}) {
		t.Errorf("a call that has its own warning says %q", c.warnings)
	}
	c = &client{}
	c.adoptWarnings(shared)
	c.adoptWarnings(&client{warnings: []string{own}, tokenWarned: true})
	if !slices.Equal(c.warnings, []string{others}) {
		t.Errorf("a call that has none says %q, want the first check's alone", c.warnings)
	}
}

// endedContext is a context that has ended, and tells when a check that a call
// began is waited for.
type endedContext struct {
	context.Context
	waited func()
}

func (c endedContext) Done() <-chan struct{} { c.waited(); return c.Context.Done() }

// A call that has ended starts no check.
func TestAnEndedCallStartsNoCheck(t *testing.T) {
	r, _, res := installedRig(t, olderBuild)
	ro, err := resolveOptions(r.opts())
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	started := false
	_, err = newSession(ro).sharedCheck(endedContext{ctx, func() { started = true }}, ro, subjectOf(ro, res))
	if !errors.Is(err, context.Canceled) || started {
		t.Errorf("%v, a check started: %v; want context.Canceled and none", err, started)
	}
}
