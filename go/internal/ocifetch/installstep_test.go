package ocifetch

// installstep_test.go — the install step's one question, asked at three
// moments (installDir, writeVerifiedRecord): may the entry already at the
// destination stay? Another installer can put one there between any two of
// them, so each moment is set up exactly, through installStepObserver.

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// onInstallStep runs do the first time the install step reaches step.
func onInstallStep(t *testing.T, step string, do func(dest string)) (reached *int) {
	t.Helper()
	n := 0
	installStepObserver = func(s, dest string) {
		if s != step {
			return
		}
		if n++; n == 1 {
			do(dest)
		}
	}
	t.Cleanup(func() { installStepObserver = nil })
	return &n
}

// swap puts the entry at from in dest's place, as another installer would.
func swap(t *testing.T, from, dest string) {
	t.Helper()
	if err := os.RemoveAll(dest); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(from, dest); err != nil {
		t.Fatal(err)
	}
}

// anotherInstall makes a whole entry of p outside the cache, its library
// holding otherBytes, for swap.
func (r *entryRig) anotherInstall(p published, signedBy string) string {
	r.t.Helper()
	return r.plant(r.t.TempDir(), p, signedBy)
}

// Before the rename: an untrusted entry that was there all along is replaced
// by a signed build, and a trusted one stays.
func TestInstallStepAsksBeforeTheRename(t *testing.T) {
	for _, existing := range []string{"", "stranger", "trusted"} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		signer := map[string]string{"": "", "stranger": r.strangerID, "trusted": r.trustedID}[existing]
		dest := r.plant(r.cache, p, signer)
		onDisk, already := r.installStep(p, r.trustedID)
		wantLib, wantAlready := string(p.lib), false
		if existing == "trusted" {
			wantLib, wantAlready = otherBytes, true
		}
		r.wantEntry("over an entry by "+existing, dest, onDisk, already, r.trustedID, wantLib, wantAlready)
	}
}

// After a failed rename: an entry another installer put there meanwhile stays
// only when it is at least as trusted as the one being installed.
func TestInstallStepAsksAfterAFailedRename(t *testing.T) {
	for _, tc := range []struct {
		name                      string
		meanwhile, incoming, want string // signers
		kept                      bool
	}{
		{"an untrusted entry, a signed build", "stranger", "trusted", "trusted", false},
		{"a trusted entry, a signed build", "trusted", "trusted", "trusted", true},
		{"a trusted entry, an unsigned build", "trusted", "", "trusted", true},
		{"an unsigned entry, an unsigned build", "", "", "", true},
	} {
		r := newEntryRig(t)
		id := map[string]string{"": "", "stranger": r.strangerID, "trusted": r.trustedID}
		p := r.publish("26.8", olderBuild.signedBy(r))
		other := r.anotherInstall(p, id[tc.meanwhile])
		reached := onInstallStep(t, "rename", func(dest string) { swap(t, other, dest) })
		onDisk, already := r.installStep(p, id[tc.incoming])
		lib := string(p.lib)
		if tc.kept {
			lib = otherBytes
		}
		r.wantEntry(tc.name, r.entryDir(r.cache, p), onDisk, already, id[tc.want], lib, tc.kept)
		if *reached == 0 {
			t.Errorf("%s: the install never reached its rename", tc.name)
		}
	}
}

// After the move aside: what was moved may no longer be what was read. An
// entry that may stay is put back, with its own files.
func TestInstallStepAsksAfterTheMoveAside(t *testing.T) {
	for _, tc := range []struct {
		name                      string
		meanwhile, incoming, want string
		kept                      bool
	}{
		{"a trusted entry, a signed build", "trusted", "trusted", "trusted", true},
		{"an untrusted entry, a signed build", "stranger", "trusted", "trusted", false},
	} {
		r := newEntryRig(t)
		id := map[string]string{"stranger": r.strangerID, "trusted": r.trustedID}
		p := r.publish("26.8", olderBuild.signedBy(r))
		dest := r.plant(r.cache, p, "")
		other := r.anotherInstall(p, id[tc.meanwhile])
		reached := onInstallStep(t, "move-aside", func(dest string) { swap(t, other, dest) })
		onDisk, already := r.installStep(p, id[tc.incoming])
		lib := string(p.lib)
		if tc.kept {
			lib = otherBytes
		}
		r.wantEntry(tc.name, dest, onDisk, already, id[tc.want], lib, tc.kept)
		if *reached == 0 {
			t.Errorf("%s: the install never moved the entry aside", tc.name)
		}
	}
}

// A revocation the replaced entry held reaches the entry that ends up there,
// even when that is another installer's. One that entry has already is its own.
func TestInstallStepHandsTheRevocationOver(t *testing.T) {
	for _, own := range []string{"", "theirs"} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		dest := r.plant(r.cache, p, "")
		r.write(filepath.Join(dest, CacheRevocationRecord), p.revocation)
		other := r.anotherInstall(p, r.trustedID)
		want := string(p.revocation)
		if own != "" {
			r.write(filepath.Join(other, CacheRevocationRecord), []byte(own))
			want = own
		}
		renames := 0
		installStepObserver = func(step, dest string) {
			if step != "rename" {
				return
			}
			if renames++; renames == 2 { // the first failed on the untrusted entry, now moved aside
				swap(t, other, dest)
			}
		}
		t.Cleanup(func() { installStepObserver = nil })
		onDisk, already := r.installStep(p, r.trustedID)
		r.wantEntry("another installer's entry", dest, onDisk, already, r.trustedID, otherBytes, true)
		if got, err := os.ReadFile(filepath.Join(dest, CacheRevocationRecord)); err != nil || string(got) != want {
			t.Errorf("its own revocation %q: revocation.json in the entry that stayed = %q, %v; want %q", own, got, err, want)
		}
	}
}

// The same for an entry the install moves aside and puts back: it gets the
// revocation of the one the install moved aside before it.
func TestInstallStepHandsTheRevocationToAnEntryItPutsBack(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	dest := r.plant(r.cache, p, "")
	r.write(filepath.Join(dest, CacheRevocationRecord), p.revocation)
	unsigned, signed := r.anotherInstall(p, ""), r.anotherInstall(p, r.trustedID)
	steps := map[string]int{}
	installStepObserver = func(step, dest string) {
		steps[step]++
		switch {
		case step == "rename" && steps[step] == 2: // the place is free: another untrusted entry takes it
			swap(t, unsigned, dest)
		case step == "move-aside" && steps[step] == 2: // and is replaced before it is moved
			swap(t, signed, dest)
		}
	}
	t.Cleanup(func() { installStepObserver = nil })
	onDisk, already := r.installStep(p, r.trustedID)
	r.wantEntry("an entry put back", dest, onDisk, already, r.trustedID, otherBytes, true)
	if got, err := os.ReadFile(filepath.Join(dest, CacheRevocationRecord)); err != nil || string(got) != string(p.revocation) {
		t.Errorf("revocation.json in the entry put back = %q, %v; want the first entry's", got, err)
	}
	if steps["move-aside"] != 2 {
		t.Errorf("%d entries moved aside, want 2", steps["move-aside"])
	}
}

// A stored revocation moves with the build it names, unread: what this call
// could not read is still there for a reader that can. A directory in its place
// is one no reader can.
func TestInstallStepMovesARevocationItCannotRead(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	dest := r.plant(r.cache, p, "")
	inside := filepath.Join(dest, CacheRevocationRecord, "inside")
	r.write(inside, []byte("stored"))
	onDisk, already := r.installStep(p, r.trustedID)
	r.wantEntry("over an entry whose revocation cannot be read", dest, onDisk, already, r.trustedID, string(p.lib), false)
	if got, err := os.ReadFile(inside); err != nil || string(got) != "stored" {
		t.Errorf("what stood at revocation.json = %q, %v; want it moved along", got, err)
	}
}

// An install that cannot take the stored revocation over fails, and the entry
// is back where it was, revocation and all.
func TestInstallStepPutsTheEntryBackWhenItsRevocationCannotMove(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	dest := r.plant(r.cache, p, "")
	r.write(filepath.Join(dest, CacheRevocationRecord), []byte("stored"))
	before := r.files(dest)
	src := filepath.Join(filepath.Dir(dest), "unpack-test")
	r.write(filepath.Join(src, "libchtypes.so"), p.lib)
	onInstallStep(t, "move-aside", func(string) {
		// A link to itself: nothing can be moved into it, whoever is asking.
		if err := os.RemoveAll(src); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(src, src); err != nil {
			t.Fatal(err)
		}
	})
	kept, err := installDir(src, dest, func(*verifiedRecord) bool { return false })
	if err == nil || kept {
		t.Errorf("installDir = %v, %v; want an error", kept, err)
	}
	if after := r.files(dest); !reflect.DeepEqual(after, before) {
		t.Errorf("the entry holds %v, want %v", after, before)
	}
	if left, err := os.ReadDir(filepath.Dir(dest)); err != nil || len(left) != 1 {
		t.Errorf("%v, %v beside the entry; want it alone", left, err)
	}
}

// A plain file where the entry belongs is no entry and holds no revocation: the
// install takes its place.
func TestInstallStepReplacesAPlainFile(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	dest := r.entryDir(r.cache, p)
	r.write(dest, []byte("not a directory"))
	onDisk, already := r.installStep(p, r.trustedID)
	r.wantEntry("over a plain file", dest, onDisk, already, r.trustedID, string(p.lib), false)
}

// Two calls that trust the signer, and an unsigned installer. The slow call looks
// at an untrusted entry; before it moves that entry, the quick one replaces it, so
// what the slow one moves is the quick one's signed build. The unsigned installer
// takes the free place before the slow one can put that back, and the quick one
// reads its entry back at that moment. Each call still ends with the signed build,
// from the one layer it downloaded.
func TestASignedBuildAnotherInstallerMovedAwayGoesInAgain(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	dest := r.plant(r.cache, p, "")
	other := r.anotherInstall(p, "")
	type answer struct {
		res *Resolved
		err error
	}
	quick := make(chan answer, 1)
	placed, taken, wentOn := make(chan struct{}), make(chan struct{}), make(chan struct{})
	goOn := sync.OnceFunc(func() { close(wentOn) })
	wait := func(what string, happened <-chan struct{}) {
		select {
		case <-happened:
		case <-time.After(10 * time.Second):
			t.Errorf("the interleaving did not happen: %s", what)
		}
	}
	var mu sync.Mutex
	steps := map[string]int{}
	installStepObserver = func(step, dest string) {
		mu.Lock()
		steps[step]++
		n := steps[step]
		held := step == "rename" && steps["put-back"] == 1 // only the quick call is running
		mu.Unlock()
		switch {
		case step == "move-aside" && n == 1: // the slow call
			go func() {
				res, err := r.ensure("26.8")
				quick <- answer{res, err}
				goOn()
			}()
			wait("the quick call installs", placed)
		case step == "renamed" && n == 1: // the quick call
			close(placed)
			wait("the slow call puts an entry back", taken)
		case step == "put-back" && n == 1: // the slow call: the place is free
			if err := os.Rename(other, dest); err != nil {
				t.Error(err)
			}
			close(taken)
			wait("the quick call goes on", wentOn)
		case held: // the quick call has read the unsigned entry, and goes in again
			goOn()
		}
	}
	t.Cleanup(func() { installStepObserver = nil })
	res, err := r.ensure("26.8")
	answers := map[string]answer{"slow": {res, err}}
	select {
	case answers["quick"] = <-quick:
	case <-time.After(10 * time.Second):
		t.Fatal("the interleaving did not happen: the quick call is not over")
	}
	for name, got := range answers {
		if got.err != nil {
			t.Errorf("the %s call: %v", name, got.err)
			continue
		}
		if got.res.SignedBy != r.trustedID || len(got.res.Warnings) != 0 || got.res.AlreadyInstalled {
			t.Errorf("the %s call: %+v, want the signed build, downloaded", name, got.res)
		}
		r.wantLibrary(got.res, p.lib)
	}
	if steps["put-back"] == 0 { // once both calls go on, there may be another
		t.Error("no entry was put back: the interleaving did not happen")
	}
	if got := r.requests(p.layerKey()); got != 2 {
		t.Errorf("%d layer requests, want one for each call", got)
	}
	r.wantAlone(dest, r.trustedID)
}

// wantAlone checks that the entry at dest names signer and that nothing else was
// left beside it.
func (r *entryRig) wantAlone(dest, signer string) {
	r.t.Helper()
	if rec, err := readVerifiedRecord(dest); err != nil || rec.SignedBy != signer {
		r.t.Errorf("the record on disk is %+v, %v; want signer %q", rec, err, signer)
	}
	if left, err := os.ReadDir(filepath.Dir(dest)); err != nil || len(left) != 1 {
		r.t.Errorf("%v, %v beside the entry; want it alone", left, err)
	}
}

// wantContended checks the error of a call whose entry other installers kept
// taking the place of.
func wantContended(t *testing.T, what string, err error, entry string) {
	t.Helper()
	want := "chtypes: " + entry + " is unusable as a cache: contended. Other processes kept putting their own build in its place; " +
		"try again, or use another cache directory (CHTYPES_CACHE). [CHTYPES_CACHE_UNUSABLE]"
	var fe *FetchError
	if !errors.As(err, &fe) || fe.Code != CodeCacheUnusable || fe.Reason != ReasonContended || fe.Path != entry || fe.OSError != "" || fe.Msg != want {
		t.Errorf("%s: %v, want %s", what, err, want)
	}
}

// Untrusted builds take the place of a signed one after its install, up to seven
// times, and it goes in again from the one layer the call downloaded. The eighth
// time is an error of its own, and the untrusted build is never the answer.
func TestASignedBuildAnUntrustedOneReplacedGoesInAgain(t *testing.T) {
	const lookup, allowing = "a lookup that installs a pre-seeded build", "the same lookup, allowing unsigned builds"
	for _, kind := range []string{"a fetch", "a pinned fetch", lookup, allowing} {
		for _, signer := range []string{"", "stranger"} {
			for _, times := range []int{1, 7, 8} {
				r := newEntryRig(t)
				p := r.publish("26.8", olderBuild.signedBy(r))
				what := fmt.Sprintf("%s, replaced %d times by %q", kind, times, signer)
				theirs := map[string]string{"": "", "stranger": r.strangerID}[signer]
				renamed := 0
				installStepObserver = func(step, dest string) {
					if step != "renamed" {
						return
					}
					if renamed++; renamed <= times {
						swap(t, r.anotherInstall(p, theirs), dest)
					}
				}
				var res *Resolved
				var err error
				layers := 1
				switch kind {
				case "a fetch":
					res, err = r.ensure("26.8")
				case "a pinned fetch":
					res, err = r.ensure("26.8", frozen(r.lock("26.8", p)))
				default:
					layers = 0
					r.preseed(r.cache, p)
					opts := r.opts()
					if kind == allowing {
						opts = r.opts(allowUnsigned)
					}
					res, err = ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, opts)
				}
				installStepObserver = nil
				entry := r.entryDir(r.cache, p)
				if got := r.requests(p.layerKey()); got != layers {
					t.Errorf("%s: %d layer requests, want %d", what, got, layers)
				}
				switch {
				case times == 8 && layers == 0: // the lookup goes on, as past any blobs it cannot install
					if res != nil {
						t.Errorf("%s: %+v, %v, want no answer", what, res, err)
					}
				case times == 8:
					wantContended(t, what, err, entry)
					r.wantAlone(entry, theirs)
				case err != nil || res == nil || res.SignedBy != r.trustedID || len(res.Warnings) != 0:
					t.Errorf("%s: %+v, %v, want the signed build", what, res, err)
				default:
					r.wantLibrary(res, p.lib)
					r.wantAlone(entry, r.trustedID)
				}
			}
		}
	}
}

// A build removed before its call reads it back goes in again too.
func TestASignedBuildRemovedBeforeItIsReadBackGoesInAgain(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	onInstallStep(t, "renamed", func(dest string) {
		if err := os.RemoveAll(dest); err != nil {
			t.Error(err)
		}
	})
	res, err := r.ensure("26.8")
	if err != nil || res.SignedBy != r.trustedID {
		t.Fatalf("%+v, %v; want the signed build", res, err)
	}
	r.wantLibrary(res, p.lib)
	if got := r.requests(p.layerKey()); got != 1 {
		t.Errorf("%d layer requests, want one", got)
	}
}

// An untrusted entry is there before each rename of a signed build: the install
// tries eight times, and then says that the entry is contended.
func TestAnUntrustedEntryThatKeepsTakingThePlaceFirst(t *testing.T) {
	for _, times := range []int{7, 8} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		renames := 0
		installStepObserver = func(step, dest string) {
			if step != "rename" {
				return
			}
			if renames++; renames <= times {
				swap(t, r.anotherInstall(p, r.strangerID), dest)
			}
		}
		res, err := r.ensure("26.8")
		installStepObserver = nil
		if times == 8 {
			wantContended(t, "eight times", err, r.entryDir(r.cache, p))
			continue
		}
		if err != nil || res.SignedBy != r.trustedID {
			t.Errorf("seven times: %+v, %v; want the signed build", res, err)
		}
	}
}

// denyMoves takes away the right to move the directory dir, and gives it back
// when the test ends.
func denyMoves(t *testing.T, dir string) {
	t.Helper()
	if os.Geteuid() == 0 {
		t.Skip("SKIPPED: running as root, which a mode cannot deny")
	}
	if err := os.Chmod(dir, 0o555); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(dir, 0o755) })
}

// An entry that must be replaced and cannot be moved is a cache that cannot be
// written, with no other process about: the error says so, and why.
func TestAnEntryThatCannotBeMovedIsUnwritable(t *testing.T) {
	for _, record := range []string{"an untrusted record", "no readable record"} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		dest := r.plant(r.cache, p, "")
		if record == "no readable record" {
			r.write(filepath.Join(dest, CacheVerifiedRecord), []byte("{"))
		}
		before := r.files(dest)
		denyMoves(t, dest)
		_, err := r.ensure("26.8")
		var fe *FetchError
		if !errors.As(err, &fe) || fe.Code != CodeCacheUnusable || fe.Reason != ReasonUnwritable || fe.Path != dest || fe.OSError != "EACCES" {
			t.Errorf("%s: %v, want unwritable (EACCES) at %s", record, err, dest)
		}
		if after := r.files(dest); !reflect.DeepEqual(after, before) {
			t.Errorf("%s: the entry holds %v, want %v", record, after, before)
		}
		if left, err := os.ReadDir(filepath.Dir(dest)); err != nil || len(left) != 1 {
			t.Errorf("%s: %v, %v beside the entry; want it alone", record, left, err)
		}
	}
}

// The last attempt decides which of the two errors it is: an entry that could
// not be moved at first, or that another process moved first at the end, is still
// contended when others kept taking its place.
func TestTheLastAttemptSaysWhetherAnEntryIsContended(t *testing.T) {
	for _, tc := range []string{"cannot be moved at first", "moved by another process at last"} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		dest := r.plant(r.cache, p, "")
		if tc == "cannot be moved at first" {
			denyMoves(t, dest)
		}
		moves := 0
		installStepObserver = func(step, dest string) {
			switch {
			case step == "move-aside":
				if moves++; moves == installDirAttempts && tc != "cannot be moved at first" {
					if err := os.RemoveAll(dest); err != nil {
						t.Error(err)
					}
				}
			case step == "rename" && moves > 0:
				_ = os.Chmod(dest, 0o755)
				swap(t, r.anotherInstall(p, r.strangerID), dest)
			}
		}
		_, err := r.ensure("26.8")
		installStepObserver = nil
		if moves != installDirAttempts {
			t.Errorf("%s: %d moves aside, want %d", tc, moves, installDirAttempts)
		}
		wantContended(t, tc, err, dest)
	}
}

// A call reports the entry that is on disk, under its own policy: one another
// installer left there, which this call does not trust, is refused, or with
// the option served with the unsigned warning, never reported as signed.
func TestAFetchReportsTheEntryOnDisk(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild) // unsigned: any entry is at least as trusted
	other := r.anotherInstall(p, r.strangerID)
	onInstallStep(t, "rename", func(dest string) { swap(t, other, dest) })
	res, err := r.ensure("26.8", allowUnsigned)
	if err != nil {
		t.Fatal(err)
	}
	r.wantServedUntrusted(res, r.entryDir(r.cache, p))
	if b, err := os.ReadFile(res.LibraryPath); err != nil || string(b) != otherBytes {
		t.Errorf("the library is %q, %v; want the other install's", b, err)
	}
}

// A pinned call answers with a trusted entry even when another process puts one
// that is not in its place during the install, and even when the call allows
// unsigned artifacts: the option is no part of a pinned call. Without a pin, the
// same call may answer with that entry.
func TestAPinnedInstallNeverAnswersWithAnotherUntrustedEntry(t *testing.T) {
	for _, theirs := range []string{"no signer", "an unknown signer"} {
		for _, step := range []string{"rename", "renamed"} {
			r := newEntryRig(t)
			signer := map[string]string{"no signer": "", "an unknown signer": r.strangerID}[theirs]
			p := r.publish("26.8", olderBuild.signedBy(r))
			other := r.anotherInstall(p, signer)
			reached := onInstallStep(t, step, func(dest string) { swap(t, other, dest) })
			res, err := r.ensure("26.8", allowUnsigned, frozen(r.lock("26.8", p)))
			if err != nil || res.SignedBy != r.trustedID || res.Digests.Bundle != p.bundle || len(res.Warnings) != 0 {
				t.Fatalf("%s at %q: %+v, %v; want the pinned build signed by %s and no warning", theirs, step, res, err, r.trustedID)
			}
			r.wantLibrary(res, p.lib)
			if got := r.requests(p.layerKey()); got != 1 || *reached == 0 {
				t.Errorf("%s at %q: %d layer requests and the step reached %d times, want one and at least one", theirs, step, got, *reached)
			}
		}
	}
	// The control: the entry does get there, and an unpinned call uses it.
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	other := r.anotherInstall(p, "")
	onInstallStep(t, "renamed", func(dest string) { swap(t, other, dest) })
	res, err := r.ensure("26.8", allowUnsigned)
	if err != nil {
		t.Fatal(err)
	}
	r.wantServedUntrusted(res, r.entryDir(r.cache, p))
}

// AlreadyInstalled is true when the call downloaded no layer, because the build
// was installed or pre-seeded, and false when it downloaded one, whichever
// entry its install ends on.
func TestAlreadyInstalledMeansNoLayerWasDownloaded(t *testing.T) {
	setUp := func(b rigBuild) (*entryRig, published) {
		r := newEntryRig(t)
		return r, r.publish("26.8", b.signedBy(r))
	}
	want := func(call string, res *Resolved, err error, already bool) {
		t.Helper()
		if err != nil || res == nil || res.AlreadyInstalled != already {
			t.Errorf("%s: %+v, %v; want already installed %v", call, res, err, already)
		}
	}
	installed := func(r *entryRig) (*Resolved, error) {
		return ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, r.opts())
	}

	r, p := setUp(olderBuild)
	res, err := r.ensure("26.8")
	want("a first fetch", res, err, false)
	res, err = r.ensure("26.8")
	want("the same fetch again", res, err, true)
	res, err = r.ensure("26.8", frozen(r.lock("26.8", p)))
	want("a pinned fetch of an installed build", res, err, true)
	res, err = r.ensure("26.8", offline)
	want("an offline fetch", res, err, true)
	if got := r.requests(p.layerKey()); got != 1 {
		t.Errorf("%d layer requests, want the first fetch's one", got)
	}
	r, p = setUp(olderBuild)
	res, err = r.ensure("26.8", frozen(r.lock("26.8", p)))
	want("a first pinned fetch", res, err, false)
	r, p = setUp(olderBuild)
	r.plant(r.cache, p, r.strangerID)
	res, err = r.ensure("26.8")
	want("a fetch that replaces an untrusted entry", res, err, false)
	r, p = setUp(newerBuild)
	r.plant(r.cache, p, r.trustedID)
	r.publish("26.8", olderBuild.signedBy(r))
	res, err = r.ensure("26.8")
	want("a fetch that keeps a newer installed build", res, err, true)
	r, p = setUp(olderBuild)
	r.preseed(r.cache, p)
	res, err = installed(r)
	want("a lookup that installs a pre-seeded build", res, err, true)
	r, p = setUp(olderBuild)
	r.preseed(r.sys, p)
	res, err = r.ensure("26.8", offline)
	want("an offline fetch of a build pre-seeded in the system directory", res, err, true)
	if got := r.requests(p.layerKey()); got != 0 {
		t.Errorf("a pre-seeded build: %d layer requests, want none", got)
	}

	// Another process's entry is in place after the install step.
	for _, step := range []string{"rename", "renamed"} {
		for _, kind := range []string{"a fetch", "a pinned fetch", "a lookup that installs a pre-seeded build"} {
			r, p := setUp(olderBuild)
			other := r.anotherInstall(p, r.trustedID)
			onInstallStep(t, step, func(dest string) { swap(t, other, dest) })
			var res *Resolved
			var err error
			downloaded := true
			switch kind {
			case "a fetch":
				res, err = r.ensure("26.8")
			case "a pinned fetch":
				res, err = r.ensure("26.8", frozen(r.lock("26.8", p)))
			default:
				downloaded = false
				r.preseed(r.cache, p)
				res, err = installed(r)
			}
			want(kind+" that ends on another process's entry, put there at "+step, res, err, !downloaded)
			if err == nil {
				if b, rerr := os.ReadFile(res.LibraryPath); rerr != nil || string(b) != otherBytes {
					t.Errorf("%s at %s: the library is %q, %v; want the other install's", kind, step, b, rerr)
				}
			}
		}
	}
}

// An entry in place that is not the one this call wrote, because another
// installer's landed first or replaced it just after the rename, is a build
// used without a download: it gets the installed-build revocation check before
// the call returns it, and before a lock is written. Its signer and its stored
// revocation are news to the call.
func TestAnInstallThatEndsOnAnotherEntryChecksItForARevocation(t *testing.T) {
	allowRevoked := func(o *Options) { o.AllowRevoked = true }
	lock := filepath.Join(t.TempDir(), "chtypes.lock")
	for _, step := range []string{"rename", "renamed"} {
		for _, kind := range []string{"an unsigned build", "a signed build", "a pinned build", "a build to lock"} {
			setUp := func() (*entryRig, published, []func(*Options)) {
				r := newEntryRig(t)
				build := olderBuild.signedBy(r)
				if kind == "an unsigned build" {
					build = olderBuild
				}
				p := r.publish("26.8", build)
				edits := map[string][]func(*Options){
					"an unsigned build": {allowUnsigned},
					"a pinned build":    {frozen(r.lock("26.8", p))},
					"a build to lock":   {func(o *Options) { o.LockWrite, o.LockPath = true, lock }},
				}[kind]
				other := r.anotherInstall(p, r.trustedID)
				r.write(filepath.Join(other, CacheRevocationRecord), p.revocation)
				onInstallStep(t, step, func(dest string) { swap(t, other, dest) })
				return r, p, edits
			}
			name := kind + ", another entry at " + step
			r, _, edits := setUp()
			_, err := r.ensure("26.8", edits...)
			if code, _ := fetchErrorCode(err); code != CodeArtifactRevoked {
				t.Errorf("%s: %v, want CHTYPES_ARTIFACT_REVOKED", name, err)
			}
			if kind == "a build to lock" {
				if _, err := os.Stat(lock); !os.IsNotExist(err) {
					t.Errorf("%s: a lock was written (%v)", name, err)
				}
				continue // the override never applies to a lock
			}

			r, p, edits := setUp()
			res, err := r.ensure("26.8", append(edits, allowRevoked)...)
			if err != nil {
				t.Errorf("%s with the override: %v", name, err)
				continue
			}
			if res.Dir != r.entryDir(r.cache, p) || res.SignedBy != r.trustedID {
				t.Errorf("%s with the override: %+v, want the other install", name, res)
			}
			want := []string{"chtypes: allowing a revoked build: "}
			if kind == "an unsigned build" {
				// Its own listing names no signature: that much was said of it first.
				want = []string{"chtypes: revocation status not checked for manifest ", want[0]}
			}
			if !slices.EqualFunc(res.Warnings, want, strings.HasPrefix) {
				t.Errorf("%s with the override: warnings %q, want %q", name, res.Warnings, want)
			}
		}
	}
	// What the call said of its own candidate is not said again of the entry.
	for _, pinned := range []bool{false, true} {
		r := newEntryRig(t)
		build := olderBuild.signedBy(r)
		build.revoked = true
		p := r.publish("26.8", build)
		edits := []func(*Options){allowRevoked}
		if pinned {
			edits = append(edits, frozen(r.lock("26.8", p)))
		}
		other := r.anotherInstall(p, r.trustedID)
		onInstallStep(t, "rename", func(dest string) { swap(t, other, dest) })
		res, err := r.ensure("26.8", edits...)
		if err != nil || len(res.Warnings) != 1 || !strings.HasPrefix(res.Warnings[0], "chtypes: allowing a revoked build: ") {
			t.Errorf("a build its listing revokes, pinned %v: %+v, %v; want the one override warning", pinned, res, err)
		}
	}
}

// An install that ends on its own entry makes no such check: its listing was
// read before the download.
func TestAnInstallThatEndsOnItsOwnEntryListsOnce(t *testing.T) {
	for _, pinned := range []bool{false, true} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		var edits []func(*Options)
		if pinned {
			edits = append(edits, frozen(r.lock("26.8", p)))
		}
		if _, err := r.ensure("26.8", edits...); err != nil {
			t.Fatal(err)
		}
		if got := r.requests("referrers/" + string(p.manifest)); got != 1 {
			t.Errorf("pinned %v: the signature listing was requested %d times, want once", pinned, got)
		}
	}
}

// installStep installs p, its library p.lib and its record naming signedBy,
// for a call that trusts the rig's trusted key.
func (r *entryRig) installStep(p published, signedBy string) (*installedEntry, bool) {
	r.t.Helper()
	ro, err := resolveOptions(r.opts())
	if err != nil {
		r.t.Fatal(err)
	}
	l := newLayout(ro.cacheDir, false)
	if err := l.ensureSkeleton(); err != nil {
		r.t.Fatal(err)
	}
	src := filepath.Join(l.dir, UnpackedDirName(), "unpack-test")
	r.write(filepath.Join(src, "libchtypes.so"), p.lib)
	onDisk, already, err := l.writeVerifiedRecord(p.manifest, src, verifiedRecord{
		Schema: active().recordSchema, Platform: p.platform, Version: p.version, Channel: "lts", Build: p.build,
		LibraryPath: "libchtypes.so", LibrarySHA256: digestOf(p.lib).Hex(), LibraryBytes: int64(len(p.lib)),
		Digests: Digests{Manifest: p.manifest, Layer: p.layer}, Predicate: p.predicate, SignedBy: signedBy,
	}, ro.atLeastAsTrusted)
	if err != nil {
		r.t.Fatalf("writeVerifiedRecord: %v", err)
	}
	return onDisk, already
}

// wantEntry checks the entry at dest: its bytes, its signer, what the install
// step reported, and that nothing else was left beside it.
func (r *entryRig) wantEntry(name, dest string, onDisk *installedEntry, already bool, signer, lib string, wantAlready bool) {
	r.t.Helper()
	b, err := os.ReadFile(filepath.Join(dest, "libchtypes.so"))
	if err != nil || string(b) != lib {
		r.t.Errorf("%s: the library on disk is %q, %v; want %q", name, b, err, lib)
	}
	rec, err := readVerifiedRecord(dest)
	if err != nil || rec.SignedBy != signer {
		r.t.Errorf("%s: the record on disk is %+v, %v; want signer %q", name, rec, err, signer)
	}
	if onDisk.dir != dest || onDisk.rec.SignedBy != signer || onDisk.rec.LibrarySHA256 != digestOf([]byte(lib)).Hex() || already != wantAlready {
		r.t.Errorf("%s: the step reported %+v, already %v; want the entry on disk, already %v", name, onDisk, already, wantAlready)
	}
	left, err := os.ReadDir(filepath.Dir(dest))
	if err != nil || len(left) != 1 {
		r.t.Errorf("%s: %v, %v beside the entry; want it alone", name, left, err)
	}
}
