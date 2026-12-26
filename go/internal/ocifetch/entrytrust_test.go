package ocifetch

// entrytrust_test.go — an installed library is used only under the trust
// policy of the call that wants it (entrytrust.go). Each test goes through the
// package's own calls and reads what is on disk afterwards, the library's
// bytes as well as its record: planted entries hold otherBytes, so an entry
// that was kept and one that was installed again are never confused.

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

const (
	textNoSigner      = "an entry installed without a signature was not used, and no other installed artifact satisfies 26.8 for linux-arm64"
	textUnknownSigner = "an entry whose signer this call does not trust was not used, and no other installed artifact satisfies 26.8 for linux-arm64"
	textBothKinds     = "an entry installed without a signature and an entry whose signer this call does not trust were not used, and no other installed artifact satisfies 26.8 for linux-arm64"
	textLock          = "--lock: no trusted signature covers the build for linux-arm64, and a lock never pins an unsigned build (request 26.8)"
)

// untrustedSigners are the two kinds of record a call does not trust.
func (r *entryRig) untrustedSigners() map[string]string {
	return map[string]string{"no signer": "", "unknown signer": r.strangerID}
}

var (
	olderBuild = rigBuild{version: "26.8.1.1", build: "20260801.000001"}
	newerBuild = rigBuild{version: "26.8.2.1", build: "20260802.000001"}
	newestOne  = rigBuild{version: "26.8.3.1", build: "20260803.000001"}
)

func (b rigBuild) signedBy(r *entryRig) rigBuild { b.signer = r.trusted; return b }

// A call that does not allow unsigned artifacts passes over an entry it does
// not trust, wherever it looks: the cache, a system directory, offline, the
// installed lookup and the check before a load.
func TestAnUntrustedEntryIsPassedOver(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	q := r.publish("26.8", newerBuild.signedBy(r))
	texts := map[string]string{"no signer": textNoSigner, "unknown signer": textUnknownSigner}
	for name, signer := range r.untrustedSigners() {
		for _, root := range []string{r.cache, r.sys} {
			dir := r.plant(root, p, signer)
			res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts())
			if res != nil {
				t.Fatalf("%s: ResolveInstalled answered %+v", name, res)
			}
			r.wantError(err, CodeArtifactUntrusted, texts[name])
			_, err = r.ensure("26.8", offline)
			r.wantError(err, CodeArtifactUntrusted, texts[name])
			_, err = CheckInstalled(context.Background(), &Resolved{Request: "26.8", Platform: rigPlatform, Dir: dir, SignedBy: r.trustedID, Digests: Digests{Manifest: p.manifest}}, r.opts(offline))
			r.wantError(err, CodeArtifactUntrusted, texts[name])
			if err := os.RemoveAll(dir); err != nil {
				t.Fatal(err)
			}
		}
	}
	r.plant(r.cache, p, "")
	r.plant(r.sys, q, r.strangerID)
	_, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts())
	r.wantError(err, CodeArtifactUntrusted, textBothKinds)
	if got := len(r.log); got != 0 {
		t.Errorf("the lookups made %d requests, want none", got)
	}
	// Nothing in the cache at all stays a plain miss.
	if res, err := ResolveInstalled(Request{Spelling: "26.3"}, rigPlatform, r.opts()); res != nil || err != nil {
		t.Errorf("a request nothing was installed for = %v, %v; want a miss", res, err)
	}
}

// With the option set the entry answers with no request: the warning once, no
// signer and no bundle in the result, even when its record names them. list
// and verify go on showing the record as it is.
func TestAnUntrustedEntryIsUsedWhenUnsignedIsAllowed(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	for _, signer := range r.untrustedSigners() {
		for _, root := range []string{r.cache, r.sys} {
			dir := r.plant(root, p, signer)
			res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts(allowUnsigned))
			if err != nil || res == nil {
				t.Fatalf("ResolveInstalled = %v, %v", res, err)
			}
			r.wantServedUntrusted(res, dir)
			checked, err := CheckInstalled(context.Background(), res, r.opts(allowUnsigned, offline))
			if err != nil {
				t.Fatal(err)
			}
			r.wantUnsignedWarnings(append(slices.Clone(res.Warnings), checked...), 1)
			res, err = r.ensure("26.8", allowUnsigned, offline)
			if err != nil {
				t.Fatal(err)
			}
			r.wantServedUntrusted(res, dir)
			listed, err := ListInstalled(r.opts())
			if err != nil || len(listed) != 1 || listed[0].SignedBy != signer || listed[0].Digests.Bundle == "" {
				t.Errorf("ListInstalled = %+v, %v; want the record as it is, signed by %q", listed, err, signer)
			}
			if verified, err := VerifyInstalled(r.opts()); err != nil || len(verified) != 1 || verified[0].Dir != dir {
				t.Errorf("VerifyInstalled = %+v, %v; want the one entry", verified, err)
			}
			if err := os.RemoveAll(dir); err != nil {
				t.Fatal(err)
			}
		}
	}
	// A call that has no key, of its own or its channel's, trusts no signer,
	// whoever the record names.
	c := *active()
	c.keys = nil
	defer use(&c)()
	dir := r.plant(r.cache, p, r.trustedID)
	for _, keys := range [][]string{nil, {}} {
		noKey := func(o *Options) { o.TrustedKeys = keys }
		res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts(allowUnsigned, noKey))
		if err != nil || res == nil {
			t.Fatalf("with no key, ResolveInstalled = %v, %v", res, err)
		}
		r.wantServedUntrusted(res, dir)
		if res, err = r.ensure("26.8", allowUnsigned, offline, noKey); err != nil {
			t.Fatal(err)
		}
		r.wantServedUntrusted(res, dir)
	}
	if got := len(r.log); got != 0 {
		t.Errorf("the lookups made %d requests, want none", got)
	}
}

// Online an untrusted entry counts as not installed: the signature is looked
// for, and when it verifies, the signed build is downloaded and takes the
// entry's place, with or without the option.
func TestAFetchReplacesAnUntrustedEntry(t *testing.T) {
	for _, edits := range [][]func(*Options){nil, {allowUnsigned}} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		n := 0
		for name, signer := range r.untrustedSigners() {
			dir := r.plant(r.cache, p, signer)
			res, err := r.ensure("26.8", edits...)
			if err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			n++
			if res.Dir != dir || res.SignedBy != r.trustedID || res.Digests.Bundle != p.bundle || res.AlreadyInstalled {
				t.Errorf("%s: got %s signed by %q with bundle %q, already installed %v; want a new install signed by %s", name, res.Dir, res.SignedBy, res.Digests.Bundle, res.AlreadyInstalled, r.trustedID)
			}
			r.wantLibrary(res, p.lib)
			r.wantUnsignedWarnings(res.Warnings, 0)
			if got := r.requests(p.layerKey()); got != n {
				t.Errorf("%s: %d layer requests over %d fetches", name, got, n)
			}
			// The next fetch finds it installed.
			if res, err = r.ensure("26.8", edits...); err != nil || !res.AlreadyInstalled || r.requests(p.layerKey()) != n {
				t.Errorf("%s: the next fetch = %+v, %v", name, res, err)
			}
		}
	}
}

// When no signature verifies, the entry stays byte for byte as it was: the
// fetch is refused, or with the option the entry answers without a download.
func TestAFetchLeavesAnUntrustedEntryItCannotReplace(t *testing.T) {
	for name, publish := range map[string]func(r *entryRig) rigBuild{
		"published unsigned":             func(*entryRig) rigBuild { return olderBuild },
		"published by an unknown signer": func(r *entryRig) rigBuild { b := olderBuild; b.signer = r.stranger; return b },
	} {
		r := newEntryRig(t)
		p := r.publish("26.8", publish(r))
		for _, signer := range r.untrustedSigners() {
			dir := r.plant(r.cache, p, signer)
			before := r.files(dir)
			_, err := r.ensure("26.8")
			r.wantError(err, CodeArtifactUntrusted)
			res, err := r.ensure("26.8", allowUnsigned)
			if err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			r.wantServedUntrusted(res, dir)
			if got := r.files(dir); len(got) != len(before) || got[res.LibraryPath] != otherBytes {
				t.Errorf("%s: the entry changed: %v, was %v", name, got, before)
			}
			if got := r.requests(p.layerKey()); got != 0 {
				t.Errorf("%s: %d layer requests, want none", name, got)
			}
		}
	}
}

// A trusted install at the manifest the registry resolves to answers as it
// always did, with no look at its signature: no warning when unsigned is
// allowed, and no newer untrusted install kept over it.
func TestATrustedInstallNeedsNoSignatureAgain(t *testing.T) {
	r := newEntryRig(t)
	newer := r.publish("26.8", newerBuild)
	p := r.publish("26.8", olderBuild) // the registry shows no signature for it now
	dir := r.plant(r.cache, p, r.trustedID)
	r.plant(r.cache, newer, r.strangerID)
	for _, edits := range [][]func(*Options){nil, {allowUnsigned}} {
		res, err := r.ensure("26.8", edits...)
		if err != nil {
			t.Fatal(err)
		}
		if res.Dir != dir || res.SignedBy != r.trustedID {
			t.Errorf("got %s signed by %q, want the trusted install at %s", res.Dir, res.SignedBy, dir)
		}
		r.wantUnsignedWarnings(res.Warnings, 0)
	}
	if got := r.requests(p.layerKey()); got != 0 {
		t.Errorf("%d layer requests, want none", got)
	}
}

// The installed lookup: trusted installs first, then signed builds still
// packed, and only then, with the option, untrusted installs; newest first
// among each.
func TestTheInstalledLookupPrefersTrustedBuilds(t *testing.T) {
	lookup := func(r *entryRig) *Resolved {
		t.Helper()
		res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts(allowUnsigned))
		if err != nil || res == nil {
			t.Fatalf("ResolveInstalled = %v, %v", res, err)
		}
		return res
	}
	r := newEntryRig(t)
	p, q := r.publish("26.8", olderBuild.signedBy(r)), r.publish("26.8", newerBuild.signedBy(r))
	trusted := r.plant(r.sys, p, r.trustedID)
	newer := r.plant(r.cache, q, r.strangerID)
	res := lookup(r)
	if res.Dir != trusted || res.SignedBy != r.trustedID {
		t.Errorf("beside a newer untrusted install: got %s, want %s", res.Dir, trusted)
	}
	r.wantUnsignedWarnings(res.Warnings, 0)

	if err := os.RemoveAll(trusted); err != nil {
		t.Fatal(err)
	}
	oldest := r.publish("26.8", rigBuild{version: "26.8.1.1", build: "20260731.000001"})
	r.plant(r.sys, oldest, "")
	r.wantServedUntrusted(lookup(r), newer) // the newest of the untrusted, from whichever root

	// p packed beside the newer untrusted install: its signature answers.
	r.preseed(r.cache, p)
	res = lookup(r)
	if res.Version != p.version || res.SignedBy != r.trustedID {
		t.Errorf("with a signed build still packed: got %s signed by %q, want %s", res.Version, res.SignedBy, p.version)
	}
	r.wantLibrary(res, p.lib)
}

// A packed build is passed over only for a trusted install of it. With an
// untrusted entry of the same manifest there, its own signature still counts,
// and the install replaces that entry's files.
func TestAPackedBuildReplacesItsUntrustedEntry(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	r.preseed(r.cache, p)
	for name, signer := range r.untrustedSigners() {
		dir := r.plant(r.cache, p, signer)
		res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts())
		if err != nil || res == nil || res.Dir != dir || res.SignedBy != r.trustedID {
			t.Fatalf("%s: ResolveInstalled = %+v, %v; want %s signed by %s", name, res, err, dir, r.trustedID)
		}
		r.wantLibrary(res, p.lib)
	}
	// A packed build in the system directory, over the cache's untrusted entry.
	r = newEntryRig(t)
	p = r.publish("26.8", olderBuild.signedBy(r))
	r.preseed(r.sys, p)
	r.plant(r.cache, p, "")
	res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts())
	if err != nil || res == nil || res.SignedBy != r.trustedID {
		t.Fatalf("ResolveInstalled = %+v, %v", res, err)
	}
	r.wantLibrary(res, p.lib)
}

// An install is kept over what the registry offers only when it is newer and
// at least as trusted; of several, the newest trusted one, else the newest.
func TestKeepingANewerInstallAsksForTrust(t *testing.T) {
	const monotonic = "a newer build is already installed locally"
	for _, tc := range []struct {
		name      string
		candidate string // who signed the registry's build: "trusted" or ""
		installs  map[string]string
		allow     bool
		want      string // the build that answers
		unsigned  int
		kept      bool
	}{
		{name: "a signed candidate beside a newer untrusted install", candidate: "trusted", installs: map[string]string{"newer": ""}, want: "candidate"},
		{name: "the same when unsigned is allowed", candidate: "trusted", installs: map[string]string{"newer": ""}, allow: true, want: "candidate"},
		{name: "a signed candidate beside a newer trusted install", candidate: "trusted", installs: map[string]string{"newer": "trusted"}, want: "newer", kept: true},
		{name: "a signed candidate, the newest install untrusted", candidate: "trusted", installs: map[string]string{"newer": "trusted", "newest": ""}, allow: true, want: "newer", kept: true},
		{name: "an unsigned candidate beside a newer trusted install", installs: map[string]string{"newer": "trusted"}, allow: true, want: "newer", kept: true},
		{name: "an unsigned candidate beside a newer untrusted install", installs: map[string]string{"newer": "stranger"}, allow: true, want: "newer", unsigned: 1, kept: true},
		{name: "an unsigned candidate, the newest install untrusted", installs: map[string]string{"newer": "trusted", "newest": ""}, allow: true, want: "newer", kept: true},
		{name: "an unsigned candidate and two untrusted installs", installs: map[string]string{"newer": "", "newest": ""}, allow: true, want: "newest", unsigned: 1, kept: true},
		{name: "an unsigned candidate beside an older trusted install", installs: map[string]string{"older": "trusted"}, allow: true, want: "candidate", unsigned: 1},
	} {
		for _, warm := range []bool{false, true} {
			r := newEntryRig(t)
			signers := map[string]string{"trusted": r.trustedID, "stranger": r.strangerID}
			builds := map[string]published{
				"older":  r.publish("26.8", rigBuild{version: "26.8.1.1", build: "20260701.000001"}),
				"newer":  r.publish("26.8", newerBuild),
				"newest": r.publish("26.8", newestOne),
			}
			dirs := map[string]string{}
			for which, signer := range tc.installs {
				dirs[which] = r.plant(r.cache, builds[which], signers[signer])
			}
			b := olderBuild
			if tc.candidate == "trusted" {
				b = b.signedBy(r)
			}
			p := r.publish("26.8", b)
			dirs["candidate"] = r.entryDir(r.cache, p)
			if warm { // the candidate is installed already, as trusted as it is published
				r.plant(r.cache, p, signers[tc.candidate])
			}
			res, err := r.ensure("26.8", func(o *Options) { o.AllowUnsigned = tc.allow })
			if err != nil {
				t.Errorf("%s (warm %v): %v", tc.name, warm, err)
				continue
			}
			if res.Dir != dirs[tc.want] {
				t.Errorf("%s (warm %v): %s %s answered from %s, want %s", tc.name, warm, res.Version, res.Build, res.Dir, dirs[tc.want])
			}
			r.wantUnsignedWarnings(res.Warnings, tc.unsigned)
			if kept := strings.Contains(strings.Join(res.Warnings, "\n"), monotonic); kept != tc.kept {
				t.Errorf("%s (warm %v): warnings %q, the newer-build warning wanted: %v", tc.name, warm, res.Warnings, tc.kept)
			}
			if tc.kept && r.requests(p.layerKey()) != 0 {
				t.Errorf("%s (warm %v): the candidate's layer was requested", tc.name, warm)
			}
		}
	}
}

// A build supersedes another only when it is newer and at least as trusted
// under the call's own list.
func TestPruneKeepsWhatOnlyUntrustedBuildsSupersede(t *testing.T) {
	r := newEntryRig(t)
	p, q, s := r.publish("26.8", olderBuild), r.publish("26.8", newerBuild), r.publish("26.8", newestOne)
	prune := func(keep int, edit ...func(*Options)) []string {
		t.Helper()
		out, err := Prune(r.opts(edit...), PruneOptions{Keep: keep, DryRun: true})
		if err != nil {
			t.Fatal(err)
		}
		var got []string
		for _, e := range out {
			got = append(got, e.Version)
		}
		return got
	}
	want := func(what string, got []string, versions ...string) {
		t.Helper()
		if !slices.Equal(got, versions) {
			t.Errorf("%s: prune names %v, want %v", what, got, versions)
		}
	}
	r.plant(r.cache, p, r.trustedID)
	r.plant(r.cache, q, "")
	r.plant(r.cache, s, r.strangerID)
	want("a trusted build under two newer untrusted ones", prune(1), q.version)
	want("the same with the option", prune(1, allowUnsigned), q.version)
	want("the same for a call that trusts the other signer", prune(1, func(o *Options) { o.TrustedKeys = []string{r.strangerHex} }), p.version, q.version)
	r.plant(r.cache, q, r.trustedID)
	want("a newer trusted build", prune(1), p.version)
	want("two are kept", prune(2))
	r.plant(r.cache, s, r.trustedID)
	want("two are kept of three", prune(2), p.version)
	r.plant(r.cache, p, "")
	want("an untrusted build under two trusted ones", prune(1), p.version, q.version)
}

// Several processes that allow unsigned artifacts install one unsigned build
// at once: the first install stays, and each call ends with a usable build.
func TestConcurrentUnsignedInstallsShareOneEntry(t *testing.T) {
	var installed atomic.Int32 // the calls that put their own entry in place
	installStepObserver = func(step, _ string) {
		if step == "renamed" {
			installed.Add(1)
		}
	}
	t.Cleanup(func() { installStepObserver = nil })
	for round := 0; round < 10; round++ {
		installed.Store(0)
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild)
		const racers = 12
		results := make([]*Resolved, racers)
		errs := make([]error, racers)
		start := make(chan struct{})
		var wg sync.WaitGroup
		for i := range racers {
			opts := r.opts(allowUnsigned)
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				results[i], errs[i] = Ensure(context.Background(), Request{Spelling: "26.8", Platform: rigPlatform}, opts)
			}()
		}
		close(start)
		wg.Wait()
		for i, res := range results {
			if errs[i] != nil {
				t.Fatalf("round %d: %v", round, errs[i])
			}
			r.wantServedUntrusted(res, r.entryDir(r.cache, p))
			r.wantLibrary(res, p.lib)
		}
		if n := installed.Load(); n != 1 {
			t.Errorf("round %d: %d calls put their own install in place, want exactly 1", round, n)
		}
	}
}

// Calls that trust the signer and calls that trust no one and allow unsigned
// artifacts install one build at once: each ends with a usable build, a trusting
// one always with the signed one.
func TestConcurrentSignedAndUnsignedInstallsEachEndWithAUsableBuild(t *testing.T) {
	for round := 0; round < 10; round++ {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		const racers = 12
		results := make([]*Resolved, racers)
		errs := make([]error, racers)
		start := make(chan struct{})
		var wg sync.WaitGroup
		for i := range racers {
			opts := r.opts()
			if i%2 == 0 {
				opts = r.opts(allowUnsigned, func(o *Options) { o.TrustedKeys = []string{r.strangerHex} })
			}
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				results[i], errs[i] = Ensure(context.Background(), Request{Spelling: "26.8", Platform: rigPlatform}, opts)
			}()
		}
		close(start)
		wg.Wait()
		for i, res := range results {
			if errs[i] != nil {
				t.Fatalf("round %d, call %d: %v", round, i, errs[i])
			}
			r.wantLibrary(res, p.lib)
			if i%2 == 1 && (res.SignedBy != r.trustedID || len(res.Warnings) != 0) {
				t.Errorf("round %d, call %d: %+v, want the signed build", round, i, res)
			}
		}
	}
}

// What is known of a revocation outlives the entry it lies in: a replacement
// carries revocation.json over byte for byte, whether or not it verifies.
func TestAReplacementKeepsTheStoredRevocation(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	for name, stored := range map[string][]byte{"one that verifies": p.revocation, "one that does not": []byte("not a bundle")} {
		dir := r.plant(r.cache, p, "")
		r.write(filepath.Join(dir, CacheRevocationRecord), stored)
		res, err := r.ensure("26.8", func(o *Options) { o.AllowRevoked = true })
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		r.wantLibrary(res, p.lib)
		if got, err := os.ReadFile(filepath.Join(dir, CacheRevocationRecord)); err != nil || string(got) != string(stored) {
			t.Errorf("%s: after the replacement revocation.json is %q, %v; want it unchanged", name, got, err)
		}
	}
	// An entry with no acceptable record is replaced too, and its revocation kept.
	dir := r.plant(r.cache, p, "")
	r.write(filepath.Join(dir, CacheVerifiedRecord), []byte("{}"))
	r.write(filepath.Join(dir, CacheRevocationRecord), p.revocation)
	if _, err := r.ensure("26.8", func(o *Options) { o.AllowRevoked = true }); err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(filepath.Join(dir, CacheRevocationRecord)); err != nil || string(got) != string(p.revocation) {
		t.Errorf("after replacing an unreadable entry revocation.json is %q, %v", got, err)
	}
}

// A stored revocation counts wherever it is stored: one that only a system
// directory holds refuses the cache's own trusted entry in every call that
// answers from the cache, even when the record beside it names another build.
func TestAStoredRevocationInAnotherRootCounts(t *testing.T) {
	for _, beside := range []string{"no record", "the same build", "another build"} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		dir := r.plant(r.cache, p, r.trustedID)
		if beside != "no record" {
			r.plant(r.sys, p, "", func(rec *verifiedRecord) {
				if beside == "another build" {
					rec.Build = "20991231.000001"
					rec.Predicate = map[string]any{"abi": float64(2), "clickhouse_version": p.version, "build": rec.Build}
				}
			})
		}
		elsewhere := r.entryDir(r.sys, p)
		r.write(filepath.Join(elsewhere, CacheRevocationRecord), p.revocation)
		before := r.files(r.sys)

		_, err := r.ensure("26.8", offline)
		r.wantError(err, CodeArtifactRevoked)
		_, err = r.ensure("26.8", offline, frozen(r.lock("26.8", p)))
		r.wantError(err, CodeArtifactRevoked)
		_, err = r.ensure("26.8", frozen(r.lock("26.8", p)))
		r.wantError(err, CodeArtifactRevoked)
		_, err = r.ensure("26.8")
		r.wantError(err, CodeArtifactRevoked)
		res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts())
		if err != nil || res.Dir != dir {
			t.Fatalf("beside %s: ResolveInstalled = %+v, %v", beside, res, err)
		}
		_, err = CheckInstalled(context.Background(), res, r.opts())
		r.wantError(err, CodeArtifactRevoked)
		verified, err := VerifyInstalled(r.opts())
		if err != nil || len(verified) == 0 || verified[0].Dir != dir || verified[0].Revocation == nil {
			t.Errorf("beside %s: VerifyInstalled = %+v, %v; want %s reported as revoked", beside, verified, err, dir)
		}
		res, err = r.ensure("26.8", offline, func(o *Options) { o.AllowRevoked = true })
		if err != nil || len(res.Warnings) != 1 || !strings.HasPrefix(res.Warnings[0], "chtypes: allowing a revoked build: ") {
			t.Errorf("beside %s, with the override: %+v, %v; want the one override warning", beside, res, err)
		}
		// The check reads the system directory and copies nothing out of it.
		if _, err := os.Stat(filepath.Join(dir, CacheRevocationRecord)); !os.IsNotExist(err) {
			t.Errorf("beside %s: the cache's entry gained a revocation record (%v)", beside, err)
		}
		if after := r.files(r.sys); len(after) != len(before) {
			t.Errorf("beside %s: the system directory changed: %v", beside, after)
		}

		// A record of the entry's own that does not verify does not end the search.
		own := filepath.Join(dir, CacheRevocationRecord)
		r.write(own, []byte("not a revocation"))
		_, err = r.ensure("26.8", offline)
		r.wantError(err, CodeArtifactRevoked)
		res, err = r.ensure("26.8", offline, func(o *Options) { o.AllowRevoked = true })
		if err != nil || len(res.Warnings) != 2 || !strings.Contains(strings.Join(res.Warnings, "\n"), "revocation record "+own+" for manifest "+string(p.manifest)+" does not verify and is ignored") {
			t.Errorf("beside %s, its own record unreadable: %+v, %v; want the override warning and one naming %s", beside, res, err, own)
		}
	}
}

// A build a searched root knows is revoked is not installed either, pinned or
// not: the stored revocation is judged against the statement just verified,
// before the layer is requested.
func TestAStoredRevocationStopsANewInstall(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	r.write(filepath.Join(r.entryDir(r.sys, p), CacheRevocationRecord), p.revocation)
	lock := r.lock("26.8", p)
	for name, edits := range map[string][]func(*Options){
		"a fetch": nil, "a fetch that allows unsigned": {allowUnsigned}, "a pinned fetch": {frozen(lock)},
		"a fetch that requires the check": {func(o *Options) { o.RequireRevocationCheck = true }},
	} {
		asked := r.requests("referrers/" + string(p.manifest))
		_, err := r.ensure("26.8", edits...)
		if code, _ := fetchErrorCode(err); code != CodeArtifactRevoked {
			t.Errorf("%s: %v, want CHTYPES_ARTIFACT_REVOKED", name, err)
		}
		// A pin needs no listing for its signature, and the stored revocation
		// decides before the listed ones are looked for.
		if asked = r.requests("referrers/"+string(p.manifest)) - asked; name == "a pinned fetch" && asked != 0 {
			t.Errorf("%s asked for the listing %d times, want none", name, asked)
		}
	}
	if got := r.requests(p.layerKey()); got != 0 {
		t.Errorf("%d layer requests, want none", got)
	}
	for name, edits := range map[string][]func(*Options){"a fetch": nil, "a pinned fetch": {frozen(lock)}} {
		res, err := r.ensure("26.8", append(slices.Clone(edits), func(o *Options) { o.AllowRevoked = true })...)
		if err != nil {
			t.Fatalf("%s with the override: %v", name, err)
		}
		r.wantLibrary(res, p.lib)
		if n := strings.Count(strings.Join(res.Warnings, "\n"), "allowing a revoked build"); n != 1 {
			t.Errorf("%s with the override: %q, want the override warning once", name, res.Warnings)
		}
		if err := os.RemoveAll(r.entryDir(r.cache, p)); err != nil {
			t.Fatal(err)
		}
	}
}

// A signature's bundle has one size limit, for a listed one and for the one a
// lock pins: at the limit it verifies, and one byte over it is never read,
// though its bytes are the ones listed.
func TestASignatureBundleHasASizeLimit(t *testing.T) {
	for _, over := range []int{0, 1} {
		r := newEntryRig(t)
		b := olderBuild.signedBy(r)
		b.bundleSize = BundleMaxBytes + over
		p := r.publish("26.8", b)
		lock := r.lock("26.8", p)
		for _, pinned := range []bool{false, true} {
			for _, allow := range []bool{false, true} {
				want := ErrorCode("")
				if over > 0 {
					want = CodeArtifactCorrupt
					if !pinned && !allow {
						want = CodeArtifactUntrusted
					}
				}
				res, err := r.ensure("26.8", func(o *Options) {
					o.AllowUnsigned = allow
					if pinned {
						frozen(lock)(o)
					}
				})
				name := fmt.Sprintf("%d over, pinned %v, unsigned allowed %v", over, pinned, allow)
				if code, _ := fetchErrorCode(err); code != want || (want == "" && err != nil) {
					t.Errorf("%s: %v, want %q", name, err, want)
				} else if err == nil && (res.SignedBy != r.trustedID || len(res.Warnings) != 0) {
					t.Errorf("%s: signed by %q with warnings %q, want the trusted key and none", name, res.SignedBy, res.Warnings)
				}
				if err := os.RemoveAll(r.entryDir(r.cache, p)); err != nil {
					t.Fatal(err)
				}
			}
		}
	}
}

// --lock never pins a host build no trusted signature covers, whether nobody
// signed it or a key this call does not know did: it is refused before the
// layer is requested, and no lock is written. An entry installed already is no
// way around it.
func TestLockRefusesAnUntrustedHostBuild(t *testing.T) {
	for _, signer := range []string{"nobody", "a stranger"} {
		for _, installed := range []bool{false, true} {
			r := newEntryRig(t)
			b := olderBuild
			if signer == "a stranger" {
				b.signer = r.stranger
			}
			p := r.publish("26.8", b)
			if installed {
				r.plant(r.cache, p, r.strangerID)
			}
			lock := filepath.Join(t.TempDir(), "chtypes.lock")
			_, err := r.ensure("26.8", allowUnsigned, func(o *Options) { o.LockWrite, o.LockPath = true, lock })
			r.wantError(err, CodeArtifactUntrusted, textLock)
			if _, err := os.Stat(lock); !os.IsNotExist(err) {
				t.Errorf("signed by %s, installed %v: a lock was written (%v)", signer, installed, err)
			}
			if got := r.requests(p.layerKey()); got != 0 {
				t.Errorf("signed by %s, installed %v: %d layer requests, want none", signer, installed, got)
			}
		}
	}
	// A kept newer install is locked when it is trusted, and only then.
	for signer, want := range map[string]ErrorCode{"trusted": "", "stranger": CodeArtifactUntrusted} {
		r := newEntryRig(t)
		newer := r.publish("26.8", newerBuild.signedBy(r))
		r.publish("26.8", olderBuild)
		id := r.trustedID
		if signer == "stranger" {
			id = r.strangerID
		}
		r.plant(r.cache, newer, id)
		lock := filepath.Join(t.TempDir(), "chtypes.lock")
		_, err := r.ensure("26.8", allowUnsigned, func(o *Options) { o.LockWrite, o.LockPath = true, lock })
		if code, _ := fetchErrorCode(err); code != want || (want == "" && err != nil) {
			t.Errorf("over a newer install by %s: %v, want %q", signer, err, want)
		}
		_, statErr := os.Stat(lock)
		if written := statErr == nil; written != (want == "") {
			t.Errorf("over a newer install by %s: lock written: %v", signer, written)
		}
	}
}

// The lookup by a lock's pin: trust first, then the pin, over every root. The
// unsigned option changes none of it: a lock never pins an unsigned build.
func TestThePinnedLookupAsksForTrustFirst(t *testing.T) {
	otherLayer := func(rec *verifiedRecord) { rec.Digests.Layer = digestOf([]byte("another layer")) }
	for _, tc := range []struct {
		name  string
		plant func(r *entryRig, p published) string
		code  ErrorCode
		text  string
	}{
		{"a trusted match behind an untrusted entry", func(r *entryRig, p published) string {
			r.plant(r.cache, p, "")
			return r.plant(r.sys, p, r.trustedID)
		}, "", ""},
		{"a trusted match behind a trusted mismatch", func(r *entryRig, p published) string {
			r.plant(r.cache, p, r.trustedID, otherLayer)
			return r.plant(r.sys, p, r.trustedID)
		}, "", ""},
		{"a trusted mismatch beside an untrusted match", func(r *entryRig, p published) string {
			r.plant(r.cache, p, "", func(rec *verifiedRecord) { rec.Digests.Bundle = p.bundle })
			return r.plant(r.sys, p, r.trustedID, otherLayer)
		}, CodeArtifactPinned, ""},
		{"an untrusted mismatch", func(r *entryRig, p published) string {
			return r.plant(r.cache, p, r.strangerID, otherLayer)
		}, CodeArtifactUntrusted, textUnknownSigner},
		{"an untrusted match", func(r *entryRig, p published) string {
			return r.plant(r.cache, p, "", func(rec *verifiedRecord) { rec.Digests.Bundle = p.bundle })
		}, CodeArtifactUntrusted, textNoSigner},
		{"nothing", func(*entryRig, published) string { return "" }, CodeArtifactMissing, ""},
	} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		dir := tc.plant(r, p)
		for _, allow := range []bool{false, true} {
			res, err := r.ensure("26.8", offline, frozen(r.lock("26.8", p)), func(o *Options) { o.AllowUnsigned = allow })
			switch {
			case tc.code == "":
				if err != nil || res.Dir != dir || res.SignedBy != r.trustedID || len(res.Warnings) != 0 {
					t.Errorf("%s, unsigned allowed %v: %+v, %v; want %s", tc.name, allow, res, err, dir)
				}
			case tc.text != "":
				r.wantError(err, tc.code, tc.text)
			default:
				if code, _ := fetchErrorCode(err); code != tc.code {
					t.Errorf("%s, unsigned allowed %v: %v, want %s", tc.name, allow, err, tc.code)
				}
			}
		}
	}
	// Online an untrusted entry is no install: the pinned bundle is fetched
	// and verified, and the build replaces it.
	for _, allow := range []bool{false, true} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		r.plant(r.cache, p, "", func(rec *verifiedRecord) { rec.Digests.Bundle = p.bundle })
		res, err := r.ensure("26.8", frozen(r.lock("26.8", p)), func(o *Options) { o.AllowUnsigned = allow })
		if err != nil || res.SignedBy != r.trustedID || len(res.Warnings) != 0 {
			t.Fatalf("a pinned fetch over an untrusted entry, unsigned allowed %v = %+v, %v", allow, res, err)
		}
		r.wantLibrary(res, p.lib)
		if got := r.requests("blobs/" + string(p.bundle)); got != 1 {
			t.Errorf("the pinned bundle was requested %d times, want once", got)
		}
	}
}

// wantPinnedRefusal is the whole refusal, spelled out here and nowhere else in
// this package.
const wantPinnedRefusal = "chtypes: the bundle the lock pins does not verify under a trusted key; re-lock with fetch --lock ("

// A pinned bundle that does not verify is refused, whatever the call allows,
// with nothing installed and no layer requested; so is one that verifies over a
// statement that is wrong, as corrupt.
func TestAPinnedBundleIsNeverTakenUnsigned(t *testing.T) {
	for _, allow := range []bool{false, true} {
		option := func(o *Options) { o.AllowUnsigned = allow }
		r := newEntryRig(t)
		b := olderBuild
		b.signer = r.stranger
		p := r.publish("26.8", b)
		_, err := r.ensure("26.8", frozen(r.lock("26.8", p)), option)
		r.wantError(err, CodeArtifactUntrusted)
		if !strings.HasPrefix(err.Error(), wantPinnedRefusal) || strings.Contains(err.Error(), "allow-unsigned") {
			t.Errorf("unsigned allowed %v: %v, want %q and no hint", allow, err, wantPinnedRefusal)
		}
		if _, serr := os.Stat(r.entryDir(r.cache, p)); r.requests(p.layerKey()) != 0 || !os.IsNotExist(serr) {
			t.Errorf("unsigned allowed %v: %d layer requests and an entry (%v), want none of either", allow, r.requests(p.layerKey()), serr)
		}

		r = newEntryRig(t)
		signed, another := r.publish("26.8", olderBuild.signedBy(r)), r.publish("26.7", newerBuild.signedBy(r))
		signed.bundle = another.bundle // trusted, and about another build's layer
		_, err = r.ensure("26.8", frozen(r.lock("26.8", signed)), option)
		r.wantError(err, CodeArtifactCorrupt)
	}
}

// Offline, resolve leaves out a platform whose only installs this call does
// not trust, and names the first of them only when no platform answers.
func TestOfflineResolveLeavesOutUntrustedPlatforms(t *testing.T) {
	r := newEntryRig(t)
	on := func(platform string, b rigBuild) published {
		b.platform = platform
		return r.publish("26.8", b)
	}
	amd, arm, mac := on("linux-amd64", olderBuild), on("linux-arm64", olderBuild), on("darwin-arm64", olderBuild)
	r.plant(r.cache, amd, "")
	r.plant(r.cache, mac, r.strangerID)
	first := "linux-amd64"
	for _, p := range Platforms {
		if p.Key == amd.platform || p.Key == mac.platform {
			first = p.Key
			break
		}
	}
	resolve := func(edit ...func(*Options)) ([]string, []string, error) {
		out, warnings, err := Resolve(context.Background(), "26.8", r.opts(append(edit, offline)...))
		var got []string
		for _, o := range out {
			got = append(got, o.Platform)
		}
		slices.Sort(got)
		return got, warnings, err
	}
	_, _, err := resolve()
	if code, msg := fetchErrorCode(err); code != CodeArtifactUntrusted || !strings.Contains(msg, "satisfies 26.8 for "+first+" [") {
		t.Errorf("with untrusted platforms alone: %v, want CHTYPES_ARTIFACT_UNTRUSTED for %s", err, first)
	}
	got, warnings, err := resolve(allowUnsigned)
	if err != nil || !slices.Equal(got, []string{"darwin-arm64", "linux-amd64"}) {
		t.Errorf("with the option: %v, %v", got, err)
	}
	r.wantUnsignedWarnings(warnings, 2)

	r.plant(r.cache, arm, r.trustedID)
	got, warnings, err = resolve()
	if err != nil || !slices.Equal(got, []string{"linux-arm64"}) || len(warnings) != 0 {
		t.Errorf("beside a trusted platform: %v, %q, %v; want linux-arm64 alone", got, warnings, err)
	}
	got, warnings, err = resolve(allowUnsigned)
	if err != nil || len(got) != 3 {
		t.Errorf("beside a trusted platform with the option: %v, %v; want all three", got, err)
	}
	r.wantUnsignedWarnings(warnings, 2)
}

// A signature lookup that could not be made is not a lookup that found
// nothing: with unsigned allowed, a listing or a listed signature no base
// answered fails the call as that read failed, installed entry or not. A 404
// is an answer, so a mirror with no signature to show still serves the build.
func TestAllowUnsignedNeedsTheSignatureLookupAnswered(t *testing.T) {
	const down, ok = http.StatusServiceUnavailable, 0
	type answers = func(p published, repo, key string) int
	listing := func(p published, key string) string {
		switch key {
		case "referrers/" + string(p.manifest):
			return "api"
		case "manifests/" + fallbackTag(p.manifest):
			return "tag"
		}
		return ""
	}
	both := []string{"main", "mirror"}
	for _, tc := range []struct {
		name   string
		signed bool // by a key the call does not trust; else unsigned
		tagged bool // the fallback tag holds the listing the API gives; else it is a 404
		repos  []string
		answer answers
		want   ErrorCode // "" is served unsigned
	}{
		{name: "everything answers", answer: func(published, string, string) int { return ok }},
		{name: "the API is down and the tag is 404", answer: func(p published, _, key string) int {
			if listing(p, key) == "api" {
				return down
			}
			return ok
		}, want: CodeSourceUnreachable},
		{name: "the API is down and the tag lists a signature by another key", signed: true, tagged: true, answer: func(p published, _, key string) int {
			if listing(p, key) == "api" {
				return down
			}
			return ok
		}, want: CodeSourceUnreachable},
		{name: "the API is 404 and the tag is down", answer: func(p published, _, key string) int {
			if listing(p, key) == "tag" {
				return down
			}
			return ok
		}, want: CodeSourceUnreachable},
		{name: "the listing is unauthorized", answer: func(p published, _, key string) int {
			if listing(p, key) != "" {
				return http.StatusUnauthorized
			}
			return ok
		}, want: CodeSourceUnauthorized},
		{name: "the listing is forbidden on both bases", repos: both, answer: func(p published, _, key string) int {
			if listing(p, key) != "" {
				return http.StatusForbidden
			}
			return ok
		}, want: CodeSourceForbidden},
		{name: "one base answers none, the other is down", repos: both, answer: func(p published, repo, key string) int {
			if repo == "mirror" && listing(p, key) != "" {
				return down
			}
			return ok
		}},
		{name: "a listed signature is down", signed: true, answer: func(p published, _, key string) int {
			if key == "manifests/"+string(p.bundleManifest) {
				return down
			}
			return ok
		}, want: CodeSourceUnreachable},
		{name: "a listed bundle is forbidden", signed: true, answer: func(p published, _, key string) int {
			if key == "blobs/"+string(p.bundle) {
				return http.StatusForbidden
			}
			return ok
		}, want: CodeSourceForbidden},
		{name: "a listed signature is 404 on one base and down on the other", signed: true, repos: both, answer: func(p published, repo, key string) int {
			if key != "manifests/"+string(p.bundleManifest) {
				return ok
			}
			if repo == "main" {
				return http.StatusNotFound
			}
			return down
		}},
	} {
		for _, installed := range []bool{false, true} {
			r := newEntryRig(t)
			b := olderBuild
			if tc.signed {
				b.signer = r.stranger
			}
			p := r.publish("26.8", b)
			r.answer = func(repo, key string) int { return tc.answer(p, repo, key) }
			if tc.tagged {
				r.route("manifests/"+fallbackTag(p.manifest), r.routes["referrers/"+string(p.manifest)])
			}
			if installed {
				r.plant(r.cache, p, "")
			}
			bases := func(o *Options) {
				if tc.repos != nil {
					o.Bases = []string{r.base(tc.repos[0]), r.base(tc.repos[1])}
				}
			}
			check := func(call string, err error, warnings []string) {
				t.Helper()
				if code, _ := fetchErrorCode(err); code != tc.want || (tc.want == "" && err != nil) {
					t.Errorf("%s, installed %v, %s: %v, want %q", tc.name, installed, call, err, tc.want)
				} else if err == nil {
					r.wantUnsignedWarnings(warnings, 1)
				}
			}
			_, warnings, err := Resolve(context.Background(), "26.8", r.opts(allowUnsigned, bases))
			check("resolve", err, warnings)
			res, err := r.ensure("26.8", allowUnsigned, bases)
			if err != nil {
				res = &Resolved{}
			}
			check("fetch", err, res.Warnings)
			if tc.want != "" && r.requests(p.layerKey()) != 0 {
				t.Errorf("%s, installed %v: the layer was requested", tc.name, installed)
			}
			// Without the option the lookup is refused as before, whatever answered.
			_, err = r.ensure("26.8", bases)
			r.wantError(err, CodeArtifactUntrusted)
		}
	}

	// A listing one base does not have, or has with no signature in it, was
	// answered, whatever the other base does and whichever is asked first. When
	// neither answers, the error is the first that is not temporary.
	const none, html = `{"schemaVersion":2,"manifests":[]}`, "<html>"
	oversize := strings.Repeat(" ", ManifestMaxBytes+1)
	for _, tc := range []struct {
		name         string
		main, mirror any          // a status or a body
		want         [2]ErrorCode // in the order main, mirror, and the other way around
	}{
		{"404, 503", http.StatusNotFound, down, [2]ErrorCode{}},
		{"404, oversize", http.StatusNotFound, oversize, [2]ErrorCode{}},
		{"404, no listing", http.StatusNotFound, html, [2]ErrorCode{}},
		{"no signature, 503", none, down, [2]ErrorCode{}},
		{"no signature, 403", none, http.StatusForbidden, [2]ErrorCode{}},
		{"no signature, oversize", none, oversize, [2]ErrorCode{}},
		{"403, 503", http.StatusForbidden, down, [2]ErrorCode{CodeSourceForbidden, CodeSourceForbidden}},
		{"401, 503", http.StatusUnauthorized, down, [2]ErrorCode{CodeSourceUnauthorized, CodeSourceUnauthorized}},
		{"oversize, 503", oversize, down, [2]ErrorCode{CodeArtifactCorrupt, CodeArtifactCorrupt}},
		{"401, no listing", http.StatusUnauthorized, html, [2]ErrorCode{CodeSourceUnauthorized, CodeSourceUnauthorized}},
		{"401, 403", http.StatusUnauthorized, http.StatusForbidden, [2]ErrorCode{CodeSourceUnauthorized, CodeSourceForbidden}},
		{"403, oversize", http.StatusForbidden, oversize, [2]ErrorCode{CodeSourceForbidden, CodeArtifactCorrupt}},
		{"503, no listing", down, html, [2]ErrorCode{CodeSourceUnreachable, CodeSourceUnreachable}},
	} {
		for i, order := range [][]string{{"main", "mirror"}, {"mirror", "main"}} {
			r := newEntryRig(t)
			p := r.publish("26.8", olderBuild)
			api := "referrers/" + string(p.manifest)
			statuses := map[string]int{}
			for repo, a := range map[string]any{"main": tc.main, "mirror": tc.mirror} {
				switch a := a.(type) {
				case int:
					statuses[repo+" "+api] = a
				case string:
					r.route(repo+" "+api, []byte(a))
				}
			}
			r.answer = func(repo, key string) int { return statuses[repo+" "+key] }
			res, err := r.ensure("26.8", allowUnsigned, func(o *Options) { o.Bases = []string{r.base(order[0]), r.base(order[1])} })
			if code, _ := fetchErrorCode(err); code != tc.want[i] || (tc.want[i] == "" && err != nil) {
				t.Errorf("the listing %s, asked in the order %v: %v, want %q", tc.name, order, err, tc.want[i])
			} else if err == nil {
				r.wantUnsignedWarnings(res.Warnings, 1)
			}
		}
	}

	// A 200 that is no listing is a failed read too, and so is another
	// platform's while a lock is written.
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild)
	r.route("referrers/"+string(p.manifest), []byte("<html>"))
	_, err := r.ensure("26.8", allowUnsigned)
	r.wantError(err, CodeSourceUnreachable)
	r.route("referrers/"+string(p.manifest), make([]byte, ManifestMaxBytes+1))
	_, err = r.ensure("26.8", allowUnsigned)
	r.wantError(err, CodeArtifactCorrupt)
	_, err = r.ensure("26.8")
	r.wantError(err, CodeArtifactUntrusted)
	if got := r.requests(p.layerKey()); got != 0 {
		t.Errorf("no readable listing: %d layer requests, want none", got)
	}

	r = newEntryRig(t)
	r.publish("26.8", olderBuild.signedBy(r))
	other := olderBuild
	other.platform = "linux-amd64"
	q := r.publish("26.8", other)
	r.answer = func(_, key string) int {
		if key == "referrers/"+string(q.manifest) {
			return down
		}
		return ok
	}
	lock := filepath.Join(t.TempDir(), "chtypes.lock")
	_, err = r.ensure("26.8", allowUnsigned, func(o *Options) { o.LockWrite, o.LockPath = true, lock })
	r.wantError(err, CodeSourceUnreachable)
	if _, err := os.Stat(lock); !os.IsNotExist(err) {
		t.Errorf("a lock was written although another platform's signature could not be looked up (%v)", err)
	}
}

// The hint that a cached build of this SDK's own fingerprint is still usable
// names only a build the call would use.
func TestTheOwnBuildHintNamesOnlyAUsableEntry(t *testing.T) {
	r := newEntryRig(t)
	t.Cleanup(UseOwnFingerprintForTests(strings.TrimPrefix(rigFingerprint, "sha256:")))
	foreign := newerBuild.signedBy(r)
	foreign.fingerprint = "sha256:" + strings.Repeat("2", 64)
	own := r.publish("26.8", olderBuild.signedBy(r))
	r.publish("26.8", foreign)
	const hint = "a cached build for this fingerprint"
	for signer, want := range map[string]bool{"": false, r.strangerID: false, r.trustedID: true} {
		r.plant(r.cache, own, signer)
		_, err := r.ensure("26.8")
		if code, msg := fetchErrorCode(err); code != CodeArtifactUnpublished || strings.Contains(msg, hint) != want {
			t.Errorf("beside an entry signed by %q: %v; want the hint: %v", signer, err, want)
		}
		_, _, err = Resolve(context.Background(), "26.8", r.opts())
		if code, msg := fetchErrorCode(err); code != CodeArtifactUnpublished || strings.Contains(msg, hint) != want {
			t.Errorf("resolve beside an entry signed by %q: %v; want the hint: %v", signer, err, want)
		}
	}
}

// A goldens document a trusted key signed something else about is never
// returned as an unsigned one, in whatever order the documents are listed.
func TestGoldensAVerifiedMismatchIsCorrupt(t *testing.T) {
	type doc struct {
		body    string
		signers []string // one bundle each: "trusted" fits, "mismatch" is trusted and names other bytes, "stranger"
	}
	for _, tc := range []struct {
		name  string
		docs  []doc
		allow bool
		want  string // the document returned, or an error code
	}{
		{"a mismatch alone", []doc{{"a", []string{"mismatch"}}}, false, string(CodeArtifactCorrupt)},
		{"a mismatch alone, unsigned allowed", []doc{{"a", []string{"mismatch"}}}, true, string(CodeArtifactCorrupt)},
		{"a mismatch before an unsigned document", []doc{{"a", []string{"mismatch"}}, {"b", nil}}, true, string(CodeArtifactCorrupt)},
		{"a mismatch after an unsigned document", []doc{{"b", nil}, {"a", []string{"mismatch"}}}, true, string(CodeArtifactCorrupt)},
		{"a mismatch after a stranger's", []doc{{"b", []string{"stranger"}}, {"a", []string{"mismatch"}}}, false, string(CodeArtifactCorrupt)},
		{"a match beside a mismatch", []doc{{"a", []string{"mismatch"}}, {"b", []string{"trusted"}}}, true, "b"},
		{"one document with both", []doc{{"a", []string{"mismatch", "trusted"}}}, false, "a"},
		{"an unsigned document alone", []doc{{"a", nil}}, true, "a"},
	} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		var listed []Descriptor
		for _, d := range tc.docs {
			doc := r.referrer(p.desc, GoldensArtifactType, "application/json", []byte(d.body))
			listed = append(listed, doc)
			var sigs []Descriptor
			for _, s := range d.signers {
				key, subject := r.trusted, digestOf([]byte(d.body))
				switch s {
				case "stranger":
					key = r.stranger
				case "mismatch":
					subject = digestOf([]byte("other goldens"))
				}
				sigs = append(sigs, r.referrer(doc, MediaTypeBundle, MediaTypeBundle, signBundle(t, key, map[string]any{
					"_type": StatementType, "predicateType": PredicateTypeGoldens, "predicate": map[string]any{"revision": 1},
					"subject": []map[string]any{{"name": "goldens.json", "digest": map[string]string{"sha256": subject.Hex()}}},
				})))
			}
			if sigs != nil {
				r.list(doc.Digest, sigs)
			}
		}
		r.list(p.manifest, listed)
		got, err := FetchSigned(context.Background(), "", string(p.manifest), PredicateTypeGoldens, r.opts(func(o *Options) { o.AllowUnsigned = tc.allow }))
		var outcome string
		if err != nil {
			code, _ := fetchErrorCode(err)
			outcome = string(code)
		} else {
			outcome = string(got.Bytes)
		}
		if outcome != tc.want {
			t.Errorf("%s: %s (%v), want %s", tc.name, outcome, err, tc.want)
		}
	}
}

// An unsigned build's config is never requested when its descriptor names more
// bytes than the manifest cap; a descriptor with no size is still read under
// that cap.
func TestAnUnsignedConfigIsJudgedByItsDescriptorFirst(t *testing.T) {
	publish := func(r *entryRig, config []byte, edit func(config map[string]any)) (published, Digest) {
		t.Helper()
		p := r.publish("26.8", olderBuild)
		var m map[string]any
		if err := json.Unmarshal(r.routes["manifests/"+string(p.manifest)], &m); err != nil {
			t.Fatal(err)
		}
		desc := m["config"].(map[string]any)
		desc["digest"] = string(r.put("blobs", config))
		edit(desc)
		body := r.json(m)
		d := p.desc
		d.Digest, d.Size = r.put("manifests", body), int64(len(body))
		r.route("manifests/26.8", r.json(ImageIndex{MediaType: MediaTypeIndex, Manifests: []Descriptor{d}}))
		return p, Digest(desc["digest"].(string))
	}
	r := newEntryRig(t)
	p, config := publish(r, []byte("{}"), func(d map[string]any) { d["size"] = ManifestMaxBytes + 1 })
	_, err := r.ensure("26.8", allowUnsigned)
	r.wantError(err, CodeArtifactCorrupt, "config blob "+string(config)+"'s descriptor names 4194305 bytes, over the 4194304-byte cap (request 26.8, platform linux-arm64)")
	if r.requests("blobs/"+string(config)) != 0 || r.requests(p.layerKey()) != 0 {
		t.Errorf("the config was requested %d times and the layer %d, want neither", r.requests("blobs/"+string(config)), r.requests(p.layerKey()))
	}

	r = newEntryRig(t)
	_, config = publish(r, []byte("{}"), func(d map[string]any) { d["size"] = ManifestMaxBytes })
	if _, err = r.ensure("26.8", allowUnsigned); err == nil || strings.Contains(err.Error(), "descriptor names") {
		t.Errorf("a descriptor that names the cap itself: %v, want the served blob judged", err)
	}
	if r.requests("blobs/"+string(config)) == 0 {
		t.Error("a config whose descriptor names the cap itself was not requested")
	}

	r = newEntryRig(t)
	p, config = publish(r, []byte(strings.Repeat(" ", ManifestMaxBytes+1)), func(d map[string]any) { delete(d, "size") })
	_, err = r.ensure("26.8", allowUnsigned)
	if code, _ := fetchErrorCode(err); code != CodeArtifactCorrupt || strings.Contains(err.Error(), "descriptor names") || !strings.Contains(err.Error(), "over its limit of 4194304 bytes") {
		t.Errorf("a descriptor with no size, over the cap: %v; want CHTYPES_ARTIFACT_CORRUPT from the capped read", err)
	}
	if r.requests("blobs/"+string(config)) == 0 || r.requests(p.layerKey()) != 0 {
		t.Errorf("the config was requested %d times and the layer %d, want a config request and no layer", r.requests("blobs/"+string(config)), r.requests(p.layerKey()))
	}
}

// The dev channel has no way to allow an unsigned build: its installed entries
// must be signed by its own key, whatever the option says.
func TestTheDevChannelRefusesAnUntrustedEntry(t *testing.T) {
	devChannelForTest(t)
	captureIgnored(t)
	for signer, text := range map[string]string{"": textNoSigner, "0123456789abcdef": textUnknownSigner} {
		cache := t.TempDir()
		entry := writeDevRecordRoot(t, filepath.Join(cache, DevCacheDir), "26.8.1.1", "20260801.000001")
		path := filepath.Join(entry, CacheVerifiedRecord)
		rec, err := readVerifiedRecord(entry)
		if err != nil {
			t.Fatal(err)
		}
		rec.SignedBy = signer
		b, err := encodeRecord(*rec)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, b, 0o644); err != nil {
			t.Fatal(err)
		}
		opts := &Options{CacheDir: cache, SystemDirs: []string{}, AllowUnsigned: true, Offline: true}
		want := "chtypes: " + text + " [" + string(CodeArtifactUntrusted) + "]"
		if _, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, opts); err == nil || err.Error() != want {
			t.Errorf("signed by %q: ResolveInstalled = %v, want %s", signer, err, want)
		}
		if _, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: rigPlatform}, opts); err == nil || err.Error() != want {
			t.Errorf("signed by %q: an offline fetch = %v, want %s", signer, err, want)
		}
		if _, err := CheckInstalled(context.Background(), &Resolved{Request: "26.8", Platform: rigPlatform, Dir: entry, Digests: rec.Digests}, opts); err == nil || err.Error() != want {
			t.Errorf("signed by %q: CheckInstalled = %v, want %s", signer, err, want)
		}
	}
}

// A signature lookup asks every base: the referrers API of each in order, then
// the fallback tag of each, until a listing names a signature. A listing that
// names none is passed over like one a base does not serve, whoever asks and
// whether or not the call allows an unsigned build. A fetch says that the
// revocation status was not checked when the first base gave no answer at all.
func TestASignatureLookupAsksEveryBase(t *testing.T) {
	const main, mirror = "main", "mirror"
	// What the first base answers for the listing: a body, or a status.
	type answer struct {
		name    string
		body    string
		status  int
		skipped bool // it is no answer, so nobody knows what the first base lists
	}
	answers := []answer{
		{name: "an empty listing", body: `{"schemaVersion":2,"manifests":[]}`},
		{name: "a listing of something else", body: `{"schemaVersion":2,"manifests":[{"mediaType":"` + MediaTypeManifest + `","artifactType":"` +
			GoldensArtifactType + `","digest":"` + string(digestOf([]byte("goldens"))) + `","size":7}]}`},
		{name: "no listing", body: "<html>", skipped: true},
		{name: "a body over the cap", body: strings.Repeat(" ", ManifestMaxBytes+1), skipped: true},
		{name: "404", status: http.StatusNotFound},
		{name: "401", status: http.StatusUnauthorized, skipped: true},
		{name: "403", status: http.StatusForbidden, skipped: true},
		{name: "503", status: http.StatusServiceUnavailable, skipped: true},
	}
	for _, a := range answers {
		for _, servedBy := range []string{"the API", "the fallback tag"} {
			// A rig whose second base alone serves p's listing, from one of the two.
			setUp := func(b rigBuild) (*entryRig, published, func(*Options)) {
				r := newEntryRig(t)
				b.signer = r.trusted
				p := r.publish("26.8", b)
				api, tag := "referrers/"+string(p.manifest), "manifests/"+fallbackTag(p.manifest)
				listing := r.routes[api]
				delete(r.routes, api)
				if servedBy == "the API" {
					r.route(mirror+" "+api, listing)
				} else {
					r.route(mirror+" "+tag, listing)
					r.route(mirror+" "+api, []byte(answers[0].body))
				}
				if a.status == 0 {
					r.route(main+" "+api, []byte(a.body))
					r.route(main+" "+tag, []byte(a.body))
				}
				r.answer = func(repo, key string) int {
					if repo == main && (key == api || key == tag) {
						return a.status
					}
					return 0
				}
				return r, p, func(o *Options) { o.Bases = []string{r.base(main), r.base(mirror)} }
			}
			name := a.name + " on the first base, the signature from " + servedBy + " of the second"

			for _, allow := range []bool{false, true} {
				option := func(o *Options) { o.AllowUnsigned = allow }
				r, p, bases := setUp(olderBuild)
				res, err := r.ensure("26.8", bases, option)
				if err != nil || res.SignedBy != r.trustedID {
					t.Errorf("%s, unsigned allowed %v, fetch: %+v, %v; want the signed build", name, allow, res, err)
				} else {
					r.wantSkippedWarning(name, res.Warnings, a.skipped)
				}
				r.wantListingOrder(p, name, servedBy == "the API", main, mirror)

				r, p, bases = setUp(olderBuild)
				got, warnings, err := Resolve(context.Background(), "26.8", r.opts(bases, option))
				if err != nil || len(got) != 1 || len(warnings) != 0 {
					t.Errorf("%s, unsigned allowed %v, resolve: %+v, %q, %v; want the signed build", name, allow, got, warnings, err)
				}
				r.wantListingOrder(p, name+", resolve", servedBy == "the API", main, mirror)

				r, _, bases = setUp(olderBuild)
				lock := filepath.Join(t.TempDir(), "chtypes.lock")
				if _, err := r.ensure("26.8", bases, option, func(o *Options) { o.LockWrite, o.LockPath = true, lock }); err != nil {
					t.Errorf("%s, unsigned allowed %v, lock: %v", name, allow, err)
				}

				// The revocation beside the signature is found with it, by a
				// fetch, by a pinned fetch and for an installed build.
				revoked := olderBuild
				revoked.revoked = true
				r, _, bases = setUp(revoked)
				_, err = r.ensure("26.8", bases, option)
				r.wantError(err, CodeArtifactRevoked)
				r, p, bases = setUp(revoked)
				_, err = r.ensure("26.8", bases, option, frozen(r.lock("26.8", p)))
				r.wantError(err, CodeArtifactRevoked)
				r, p, bases = setUp(revoked)
				r.plant(r.cache, p, r.trustedID)
				_, err = r.ensure("26.8", bases, option)
				r.wantError(err, CodeArtifactRevoked)
			}
		}
	}

	// The listing that names a signature is the one read, even when nothing in
	// it verifies: the next base is not asked.
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	api := "referrers/" + string(p.manifest)
	stranger := r.referrer(p.desc, MediaTypeBundle, MediaTypeBundle, signBundle(t, r.stranger, map[string]any{
		"_type": StatementType, "predicateType": PredicateTypeArtifact, "predicate": p.predicate,
		"subject": []map[string]any{{"name": "chtypes.tar.zst", "digest": map[string]string{"sha256": p.layer.Hex()}}},
	}))
	r.route(main+" "+api, r.json(ImageIndex{MediaType: MediaTypeIndex, Manifests: []Descriptor{stranger}}))
	_, err := r.ensure("26.8", func(o *Options) { o.Bases = []string{r.base(main), r.base(mirror)} })
	r.wantError(err, CodeArtifactUntrusted)
	if got := r.requests(api); got != 1 {
		t.Errorf("a listing that names a signature: %d listings read, want 1", got)
	}

	// So is the signature of a document that is not a build.
	r = newEntryRig(t)
	document := r.document(r.trusted)
	r.route(main+" referrers/"+string(document.Digest), []byte(answers[0].body))
	signed, err := FetchSigned(context.Background(), "", string(document.Digest), PredicateTypeFixtures,
		r.opts(func(o *Options) { o.Bases = []string{r.base(main), r.base(mirror)} }))
	if err != nil || signed.SignedBy != r.trustedID {
		t.Errorf("a signed document: %+v, %v; want it signed", signed, err)
	}

	// A retired repository ends the lookup at the base that says so.
	for _, allow := range []bool{false, true} {
		r = newEntryRig(t)
		p = r.publish("26.8", olderBuild.signedBy(r))
		api = "referrers/" + string(p.manifest)
		r.answer = func(repo, key string) int {
			if repo == main && key == api {
				return http.StatusGone
			}
			return 0
		}
		_, err = r.ensure("26.8", func(o *Options) { o.AllowUnsigned, o.Bases = allow, []string{r.base(main), r.base(mirror)} })
		r.wantError(err, CodeSourceRetired)
		if got := r.requests(api); got != 1 {
			t.Errorf("a retired repository: %d listings read, want 1", got)
		}
	}
}

// document serves a document that is not a build, with a signature by each of
// signers beside it.
func (r *entryRig) document(signers ...testSigner) Descriptor {
	r.t.Helper()
	body := []byte("a document")
	m := r.json(ImageManifest{
		MediaType: MediaTypeManifest, Config: Descriptor{MediaType: MediaTypeEmptyConfig, Digest: r.put("blobs", []byte("{}")), Size: 2},
		Layers: []Descriptor{{MediaType: MediaTypeLayer, Digest: r.put("blobs", body), Size: int64(len(body))}},
	})
	d := Descriptor{MediaType: MediaTypeManifest, Digest: r.put("manifests", m), Size: int64(len(m))}
	var referrers []Descriptor
	for _, key := range signers {
		referrers = append(referrers, r.referrer(d, MediaTypeBundle, MediaTypeBundle, signBundle(r.t, key, map[string]any{
			"_type": StatementType, "predicateType": PredicateTypeFixtures, "predicate": map[string]any{},
			"subject": []map[string]any{{"name": "document", "digest": map[string]string{"sha256": digestOf(body).Hex()}}},
		})))
	}
	r.list(d.Digest, referrers)
	return d
}

// A document that is not a build is taken unsigned on the same terms as one:
// only when the lookup of its signature was answered.
func TestAnUnsignedDocumentNeedsTheSignatureLookupAnswered(t *testing.T) {
	oversize := strings.Repeat(" ", max(ManifestMaxBytes, BundleMaxBytes)+1)
	for _, tc := range []struct {
		name    string
		signers string // "stranger", "trusted" or both, in the order listed; "" lists none
		// What the one base answers, a status or a body; nil is the route's own.
		// The fallback tag is a 404 of its own, and true is the API's listing.
		api, tag, manifest, bundle any
		want                       ErrorCode // "" is served unsigned, with the one warning
		signed                     bool
	}{
		{name: "no signature listed"},
		{name: "no listing", api: http.StatusNotFound},
		{name: "a signature by another key", signers: "stranger"},
		{name: "no signature listed, the fallback tag forbidden", tag: http.StatusForbidden, want: CodeSourceForbidden},
		{name: "the API down", api: http.StatusServiceUnavailable, want: CodeSourceUnreachable},
		{name: "the API no listing", api: "<html>", want: CodeSourceUnreachable},
		{name: "the API null", api: "null", want: CodeSourceUnreachable},
		{name: "the API oversize", api: oversize, want: CodeArtifactCorrupt},
		{name: "the API forbidden, the fallback tag listing a signature by another key", signers: "stranger", api: http.StatusForbidden, tag: true, want: CodeSourceForbidden},
		{name: "the signature's manifest forbidden", signers: "trusted", manifest: http.StatusForbidden, want: CodeSourceForbidden},
		{name: "the signature's manifest other bytes", signers: "trusted", manifest: "other bytes", want: CodeArtifactCorrupt},
		{name: "the bundle down", signers: "trusted", bundle: http.StatusServiceUnavailable, want: CodeSourceUnreachable},
		{name: "the bundle other bytes", signers: "trusted", bundle: "other bytes", want: CodeArtifactCorrupt},
		{name: "the bundle oversize", signers: "trusted", bundle: oversize, want: CodeArtifactCorrupt},
		{name: "the bundle 404", signers: "trusted", bundle: http.StatusNotFound},
		{name: "an unread signature beside one that verifies", signers: "stranger trusted", bundle: http.StatusForbidden, signed: true},
	} {
		r := newEntryRig(t)
		var keys []testSigner
		for _, s := range strings.Fields(tc.signers) {
			keys = append(keys, map[string]testSigner{"stranger": r.stranger, "trusted": r.trusted}[s])
		}
		d := r.document(keys...)
		answers := map[string]any{"referrers/" + string(d.Digest): tc.api, "manifests/" + fallbackTag(d.Digest): tc.tag}
		var listing ImageIndex
		if err := json.Unmarshal(r.routes["referrers/"+string(d.Digest)], &listing); err != nil {
			t.Fatal(err)
		}
		if len(listing.Manifests) > 0 {
			first := listing.Manifests[0].Digest
			var m ImageManifest
			if err := json.Unmarshal(r.routes["manifests/"+string(first)], &m); err != nil {
				t.Fatal(err)
			}
			answers["manifests/"+string(first)], answers["blobs/"+string(m.Layers[0].Digest)] = tc.manifest, tc.bundle
		}
		for key, a := range answers {
			switch body := a.(type) {
			case string:
				r.route(key, []byte(body))
			case bool:
				r.route(key, r.routes["referrers/"+string(d.Digest)])
			}
		}
		r.answer = func(_, key string) int { status, _ := answers[key].(int); return status }

		for _, allow := range []bool{true, false} {
			got, err := FetchSigned(context.Background(), "", string(d.Digest), PredicateTypeFixtures, r.opts(func(o *Options) { o.AllowUnsigned = allow }))
			want := tc.want
			if !allow && !tc.signed {
				want = CodeArtifactUntrusted
			}
			if code, _ := fetchErrorCode(err); code != want || (want == "" && err != nil) {
				t.Errorf("%s, unsigned allowed %v: %v, want %q", tc.name, allow, err, want)
				continue
			}
			if err != nil {
				continue
			}
			signer, warnings := "", []string{TextWarningUnsigned}
			if tc.signed {
				signer, warnings = r.trustedID, nil
			}
			if string(got.Bytes) != "a document" || got.SignedBy != signer || !slices.Equal(got.Warnings, warnings) {
				t.Errorf("%s, unsigned allowed %v: %+v; want the document signed by %q with warnings %q", tc.name, allow, got, signer, warnings)
			}
		}
	}
}

// wantListingOrder fails unless the lookup of p's listing read the API of each
// repository in order and, when the API did not answer it, then the fallback
// tag of each.
func (r *entryRig) wantListingOrder(p published, what string, fromAPI bool, repos ...string) {
	r.t.Helper()
	var want, got []string
	for _, key := range []string{"referrers/" + string(p.manifest), "manifests/" + fallbackTag(p.manifest)} {
		for _, repo := range repos {
			want = append(want, repo+" "+key)
		}
		if fromAPI {
			break
		}
	}
	for _, l := range r.log {
		if slices.Contains(got, l) { // a retry
			continue
		}
		if strings.HasSuffix(l, " referrers/"+string(p.manifest)) || strings.HasSuffix(l, " manifests/"+fallbackTag(p.manifest)) {
			got = append(got, l)
		}
	}
	if !slices.Equal(got, want) {
		r.t.Errorf("%s: the listing was read from %q, want %q", what, got, want)
	}
}

// wantSkippedWarning requires of a fetch over the bases main and mirror, the
// second of which decides, the one warning that main was skipped, or none.
func (r *entryRig) wantSkippedWarning(what string, warnings []string, skipped bool) {
	r.t.Helper()
	main, mirror := r.base("main"), r.base("mirror")
	want := main + " gave no listing, and " + mirror + ", asked after it, shows no valid revocation; try again, take " +
		main + " out of the list, or put " + mirror + " first: "
	if skipped && (len(warnings) != 1 || !strings.Contains(warnings[0], want)) || !skipped && len(warnings) != 0 {
		r.t.Errorf("%s: warnings %q; want the one that the first base was skipped: %v", what, warnings, skipped)
	}
}

// Each document of a listed signature, and the bundle a lock pins, is asked of
// the next base when one does not serve it, but never because a base served
// other bytes: such a signature is passed over, and a call that allows an
// unsigned build fails as corrupt when no other verifies, before the layer.
func TestAListedSignatureIsAskedOfEveryBase(t *testing.T) {
	const main, mirror = "main", "mirror"
	setUp := func(document string) (*entryRig, published, string, []func(*Options)) {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		edits := []func(*Options){func(o *Options) { o.Bases = []string{r.base(main), r.base(mirror)} }}
		key := "blobs/" + string(p.bundle)
		switch document {
		case "manifest":
			key = "manifests/" + string(p.bundleManifest)
		case "pinned bundle":
			edits = append(edits, frozen(r.lock("26.8", p)))
		}
		return r, p, key, edits
	}
	for _, document := range []string{"manifest", "bundle", "pinned bundle"} {
		for _, allow := range []bool{false, true} {
			option := func(o *Options) { o.AllowUnsigned = allow }
			for _, status := range []int{http.StatusNotFound, http.StatusUnauthorized, http.StatusForbidden, http.StatusServiceUnavailable} {
				r, _, key, edits := setUp(document)
				r.answer = func(repo, k string) int {
					if repo == main && k == key {
						return status
					}
					return 0
				}
				res, err := r.ensure("26.8", append(edits, option)...)
				if err != nil || res.SignedBy != r.trustedID || len(res.Warnings) != 0 {
					t.Errorf("%s, %d on the first base, unsigned allowed %v: %+v, %v; want the signed build", document, status, allow, res, err)
				}
			}

			for name, change := range map[string]func([]byte) []byte{
				"a changed byte": func(b []byte) []byte { b = slices.Clone(b); b[len(b)/2] ^= 1; return b },
				"a shorter body": func(b []byte) []byte { return b[:len(b)-1] },
				"a body over the cap": func([]byte) []byte {
					return make([]byte, max(ManifestMaxBytes, BundleMaxBytes)+1)
				},
			} {
				r, p, key, edits := setUp(document)
				r.route(main+" "+key, change(r.routes[key]))
				_, err := r.ensure("26.8", append(edits, option)...)
				want := CodeArtifactUntrusted
				if allow || document == "pinned bundle" {
					want = CodeArtifactCorrupt
				}
				r.wantError(err, want)
				if r.requests(key) != 1 {
					t.Errorf("%s, %s, unsigned allowed %v: requested %d times, want once", document, name, allow, r.requests(key))
				}
				if got := r.requests(p.layerKey()); got != 0 {
					t.Errorf("%s, %s, unsigned allowed %v: %d layer requests, want none", document, name, allow, got)
				}
			}
		}
	}

	// Wrong bytes are the call's error whatever the other base answered and
	// whichever is asked first. When no base answers, the error is the first that
	// is not temporary.
	for _, document := range []string{"manifest", "bundle", "pinned bundle"} {
		for _, tc := range []struct {
			name         string
			main, mirror any          // a status or a body
			want         [2]ErrorCode // in the order main, mirror, and the other way around
		}{
			{"404, other bytes", http.StatusNotFound, "other bytes", [2]ErrorCode{CodeArtifactCorrupt, CodeArtifactCorrupt}},
			{"404, oversize", http.StatusNotFound, strings.Repeat(" ", BundleMaxBytes+ManifestMaxBytes), [2]ErrorCode{CodeArtifactCorrupt, CodeArtifactCorrupt}},
			{"503, other bytes", http.StatusServiceUnavailable, "other bytes", [2]ErrorCode{CodeArtifactCorrupt, CodeArtifactCorrupt}},
			{"403, other bytes", http.StatusForbidden, "other bytes", [2]ErrorCode{CodeArtifactCorrupt, CodeArtifactCorrupt}},
			{"401, oversize", http.StatusUnauthorized, strings.Repeat(" ", BundleMaxBytes+ManifestMaxBytes), [2]ErrorCode{CodeArtifactCorrupt, CodeArtifactCorrupt}},
			{"403, 503", http.StatusForbidden, http.StatusServiceUnavailable, [2]ErrorCode{CodeSourceForbidden, CodeSourceForbidden}},
			{"401, 503", http.StatusUnauthorized, http.StatusServiceUnavailable, [2]ErrorCode{CodeSourceUnauthorized, CodeSourceUnauthorized}},
			{"401, 403", http.StatusUnauthorized, http.StatusForbidden, [2]ErrorCode{CodeSourceUnauthorized, CodeSourceForbidden}},
		} {
			for i, order := range [][]string{{main, mirror}, {mirror, main}} {
				r, p, key, edits := setUp(document)
				statuses := map[string]int{}
				for repo, a := range map[string]any{main: tc.main, mirror: tc.mirror} {
					switch a := a.(type) {
					case int:
						statuses[repo+" "+key] = a
					case string:
						r.route(repo+" "+key, []byte(a))
					}
				}
				r.answer = func(repo, key string) int { return statuses[repo+" "+key] }
				_, err := r.ensure("26.8", append(edits, allowUnsigned, func(o *Options) { o.Bases = []string{r.base(order[0]), r.base(order[1])} })...)
				if code, _ := fetchErrorCode(err); code != tc.want[i] {
					t.Errorf("%s, %s, asked in the order %v: %v, want %q", document, tc.name, order, err, tc.want[i])
				}
				if got := r.requests(p.layerKey()); got != 0 {
					t.Errorf("%s, %s, asked in the order %v: %d layer requests, want none", document, tc.name, order, got)
				}
			}
		}
	}

	// The build's own documents are no signature: a 403 is the answer, whichever
	// base gives it, and ends the call; an oversize body is asked of the next
	// base.
	for i := range 2 {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		statuses := map[string]int{main: http.StatusForbidden, mirror: http.StatusServiceUnavailable}
		r.answer = func(repo, key string) int {
			if key == p.layerKey() {
				return statuses[repo]
			}
			return 0
		}
		order := [][]string{{main, mirror}, {mirror, main}}[i]
		_, err := r.ensure("26.8", func(o *Options) { o.Bases = []string{r.base(order[0]), r.base(order[1])} })
		r.wantError(err, CodeSourceForbidden)
		if asked := slices.Contains(r.log, mirror+" "+p.layerKey()); asked != (i == 1) {
			t.Errorf("asked in the order %v: %s was asked for the layer: %v", order, mirror, asked)
		}
	}
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	r.route(main+" manifests/"+string(p.manifest), make([]byte, ManifestMaxBytes+1))
	res, err := r.ensure("26.8", func(o *Options) { o.Bases = []string{r.base(main), r.base(mirror)} })
	if err != nil || res.SignedBy != r.trustedID {
		t.Errorf("an oversize build manifest on the first base: %+v, %v; want the second's build", res, err)
	}

	// A revocation's documents are read the same way: one the first base does not
	// serve is asked of the next. One it serves with other bytes than the listed
	// ones could not be read, so the status is not checked, which is a warning.
	for _, tc := range []struct {
		name   string
		status int
		body   []byte
		want   ErrorCode
	}{
		{name: "404", status: http.StatusNotFound, want: CodeArtifactRevoked},
		{name: "503", status: http.StatusServiceUnavailable, want: CodeArtifactRevoked},
		{name: "a body over the cap", body: make([]byte, BundleMaxBytes+1)},
	} {
		r := newEntryRig(t)
		build := olderBuild.signedBy(r)
		build.revoked = true
		p := r.publish("26.8", build)
		key := "blobs/" + string(digestOf(p.revocation))
		if tc.body != nil {
			r.route(main+" "+key, tc.body)
		}
		r.answer = func(repo, k string) int {
			if repo == main && k == key {
				return tc.status
			}
			return 0
		}
		res, err := r.ensure("26.8", func(o *Options) { o.Bases = []string{r.base(main), r.base(mirror)} })
		if code, _ := fetchErrorCode(err); code != tc.want || (tc.want == "" && err != nil) {
			t.Errorf("a revocation's bundle, %s on the first base: %v, want %q", tc.name, err, tc.want)
		} else if err == nil && (len(res.Warnings) != 1 || !strings.Contains(res.Warnings[0], "revocation status not checked for manifest "+string(p.manifest)) || strings.Contains(res.Warnings[0], "ignored")) {
			t.Errorf("a revocation's bundle, %s on the first base: warnings %q, want the one that the status was not checked", tc.name, res.Warnings)
		}
	}

	// Another signature that verifies still answers, and one read whole that is
	// not a signature is no reason to fail the call.
	r = newEntryRig(t)
	p = r.publish("26.8", olderBuild.signedBy(r))
	var listing ImageIndex
	if err := json.Unmarshal(r.routes["referrers/"+string(p.manifest)], &listing); err != nil {
		t.Fatal(err)
	}
	damaged := r.referrer(p.desc, MediaTypeBundle, MediaTypeBundle, []byte("a signature"))
	r.route("manifests/"+string(damaged.Digest), []byte("other bytes"))
	r.list(p.manifest, append([]Descriptor{damaged}, listing.Manifests...))
	res, err = r.ensure("26.8", allowUnsigned)
	if err != nil || res.SignedBy != r.trustedID {
		t.Errorf("beside a signature that verifies: %+v, %v; want the signed build", res, err)
	}
	for _, layerType := range []string{MediaTypeBundle, MediaTypeEmptyConfig} {
		r = newEntryRig(t)
		p = r.publish("26.8", olderBuild)
		r.list(p.manifest, []Descriptor{r.referrer(p.desc, MediaTypeBundle, layerType, []byte("no signature"))})
		res, err = r.ensure("26.8", allowUnsigned)
		if err != nil || res.SignedBy != "" {
			t.Errorf("a listed document of type %s that is no signature: %+v, %v; want the unsigned build", layerType, res, err)
			continue
		}
		r.wantUnsignedWarnings(res.Warnings, 1)
	}
}

// The bundle a lock pins holds a statement of the artifact predicate type, with
// everything else in it as the lock says.
func TestAPinnedStatementHasTheArtifactPredicateType(t *testing.T) {
	for _, predicateType := range []string{PredicateTypeArtifact, PredicateTypeRevocation, PredicateTypeGoldens, ""} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		p.bundle = r.put("blobs", signBundle(t, r.trusted, map[string]any{
			"_type": StatementType, "predicateType": predicateType, "predicate": p.predicate,
			"subject": []map[string]any{{"name": "chtypes.tar.zst", "digest": map[string]string{"sha256": p.layer.Hex()}}},
		}))
		res, err := r.ensure("26.8", frozen(r.lock("26.8", p)))
		if predicateType == PredicateTypeArtifact {
			if err != nil {
				t.Fatalf("positive control: %v", err)
			}
			r.wantLibrary(res, p.lib)
			continue
		}
		r.wantError(err, CodeArtifactCorrupt)
		if n := r.requests(p.layerKey()); n != 0 {
			t.Errorf("predicate type %q: %d layer requests, want none", predicateType, n)
		}
	}
}

// Resolve warns once for each platform it takes unsigned.
func TestResolveWarnsForEachUnsignedPlatform(t *testing.T) {
	r := newEntryRig(t)
	for _, platform := range []string{"linux-amd64", "linux-arm64", "darwin-arm64"} {
		b := olderBuild
		if platform == "linux-arm64" {
			b = b.signedBy(r)
		}
		b.platform = platform
		r.publish("26.8", b)
	}
	out, warnings, err := Resolve(context.Background(), "26.8", r.opts(allowUnsigned))
	if err != nil || len(out) != 3 {
		t.Fatalf("Resolve = %v, %v; want three platforms", out, err)
	}
	r.wantUnsignedWarnings(warnings, 2)
}
