package ocifetch

// The cache-entry rule (docs/guides/fetch-v1.md section 1): an installed
// entry is served to a call only if that call's own trust list holds the
// signer its record names, or the call allows unsigned artifacts, with the
// unsigned warning every time. Each test installs from the shared fetch
// fixtures through the fixture server (scripts/fetch-v1/server.py), once
// under the v1 contract and once under the production generation-2 channel.

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// The shared cases whose trees these tests install from: one build signed by
// the fixtures' test key, one signed by their other key, one with no
// signature.
const (
	entryCaseSigned     = "line-ok"
	entrySpellingSigned = "26.8"

	entryCaseOther     = "untrusted-key"
	entrySpellingOther = "t-untrusted-key"

	entryCaseUnsigned     = "no-bundle-allow-unsigned"
	entrySpellingUnsigned = "t-no-bundle-allow-unsigned"

	entryPlatform = "linux-arm64"
)

type entryRig struct {
	t        *testing.T
	fixtures string
	port     int
	subroot  string
	testKey  string
	otherKey string
}

// forEachEntryChannel runs fn under the v1 contract and under the production
// generation-2 channel, each against its own corpus. Without the corpus or
// python3 (a bare copy of this module) it skips, loudly.
func forEachEntryChannel(t *testing.T, fn func(t *testing.T, r *entryRig)) {
	t.Helper()
	runs := []struct {
		name, corpus, subroot string
		use                   func() func()
	}{
		{"v1", "fetch-v1", "", UseFetchV1ForTests},
		{ProdV2Name, "fetch-v2", ProdV2CacheDir, UseProdV2ForTests},
	}
	for _, run := range runs {
		t.Run(run.name, func(t *testing.T) {
			fixtures, err := filepath.Abs(filepath.Join("..", "..", "..", "tests", "fixtures", run.corpus))
			if err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(filepath.Join(fixtures, "cases.json")); err != nil {
				t.Skipf("SKIPPED: the shared fetch fixtures are not beside this module (%v); the cache-entry tests did not run", err)
			}
			if _, err := exec.LookPath("python3"); err != nil {
				t.Skipf("SKIPPED: python3 is not on PATH (%v); the cache-entry tests did not run", err)
			}
			defer run.use()()
			if ChannelName() != run.name {
				t.Fatalf("channel = %q, want %q", ChannelName(), run.name)
			}
			port, _, stop := startFixtureServer(t, fixtures)
			defer stop()
			other, err := os.ReadFile(filepath.Join(fixtures, "other-key", "public.hex"))
			if err != nil {
				t.Fatal(err)
			}
			fn(t, &entryRig{
				t: t, fixtures: fixtures, port: port, subroot: run.subroot,
				testKey: testKeyHexForConformance(t, fixtures), otherKey: strings.TrimSpace(string(other)),
			})
		})
	}
}

// opts is a call against caseID's tree that trusts the test key alone.
func (r *entryRig) opts(cache, caseID string) *Options {
	return &Options{
		Bases:           []string{"http://127.0.0.1:" + strconv.Itoa(r.port) + "/s-" + caseID + "/chtypes/v1"},
		CacheDir:        cache,
		SystemDirs:      []string{},
		TrustedKeys:     []string{r.testKey},
		ConnectTimeout:  2 * time.Second,
		IdleReadTimeout: 2 * time.Second,
		Clock:           &Clock{Now: time.Now, Sleep: func(context.Context, time.Duration) {}},
	}
}

func (r *entryRig) ensure(spelling string, opts *Options) (*Resolved, error) {
	r.t.Helper()
	ResetRevocationMemoForTests()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	return Ensure(ctx, Request{Spelling: spelling, Platform: entryPlatform}, opts)
}

func (r *entryRig) resolveInstalled(spelling string, opts *Options) (*Resolved, error) {
	r.t.Helper()
	ResetRevocationMemoForTests()
	return ResolveInstalled(Request{Spelling: spelling, Platform: entryPlatform}, entryPlatform, opts)
}

func (r *entryRig) checkInstalled(res *Resolved, opts *Options) ([]string, error) {
	r.t.Helper()
	ResetRevocationMemoForTests()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	return CheckInstalled(ctx, res, opts)
}

// with returns a copy of o changed by set.
func with(o *Options, set func(*Options)) *Options {
	c := *o
	set(&c)
	return &c
}

// entryFiles is every file under dir, by relative path, as its sha256.
func entryFiles(t *testing.T, dir string) map[string]string {
	t.Helper()
	out := map[string]string{}
	err := filepath.Walk(dir, func(path string, info os.FileInfo, err error) error {
		if err != nil || info.IsDir() {
			return err
		}
		rel, _ := filepath.Rel(dir, path)
		out[rel] = sha256FileHex(path)
		return nil
	})
	if err != nil || len(out) == 0 {
		t.Fatalf("reading the entry %s: %d file(s), %v", dir, len(out), err)
	}
	return out
}

// rewriteRecord changes the record of the entry at dir in place.
func rewriteRecord(t *testing.T, dir string, change func(*verifiedRecord)) {
	t.Helper()
	rec, err := readVerifiedRecord(dir)
	if err != nil {
		t.Fatal(err)
	}
	change(rec)
	b, err := encodeRecord(*rec)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, CacheVerifiedRecord), b, 0o644); err != nil {
		t.Fatal(err)
	}
}

func recordSigner(t *testing.T, dir string) string {
	t.Helper()
	rec, err := readVerifiedRecord(dir)
	if err != nil {
		t.Fatal(err)
	}
	return rec.SignedBy
}

func keyIDOfHex(t *testing.T, hexKey string) string {
	t.Helper()
	raw, err := hex.DecodeString(hexKey)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:8])
}

// wantUntrusted fails unless err is CHTYPES_ARTIFACT_UNTRUSTED; with detail it
// must also be a passed-over entry's, naming that kind.
func wantUntrusted(t *testing.T, what string, err error, detail string) {
	t.Helper()
	var fe *FetchError
	if !errors.As(err, &fe) || fe.Code != CodeArtifactUntrusted {
		t.Fatalf("%s = %v; want %s", what, err, CodeArtifactUntrusted)
	}
	if detail != "" && (!EntryNotUsed(err) || !strings.Contains(err.Error(), detail)) {
		t.Fatalf("%s = %v; want the entry reported as not used, with %q", what, err, detail)
	}
}

// wantUnsignedServe fails unless res is a serve under the unsigned
// allowance: no signer named, and the unsigned warning exactly once.
func wantUnsignedServe(t *testing.T, what string, res *Resolved, err error) {
	t.Helper()
	if err != nil || res == nil {
		t.Fatalf("%s = %v, %v; want the entry served", what, res, err)
	}
	wantOneUnsignedWarning(t, what, res.Warnings)
	if res.SignedBy != "" {
		t.Fatalf("%s names the signer %q; want none", what, res.SignedBy)
	}
}

func wantOneUnsignedWarning(t *testing.T, what string, warnings []string) {
	t.Helper()
	n := 0
	for _, w := range warnings {
		if w == WarningUnsigned {
			n++
		}
	}
	if n != 1 {
		t.Fatalf("%s carries the unsigned warning %d time(s), want 1: %q", what, n, warnings)
	}
}

// TestEntryWithNoSigner: an entry installed without a signature is refused by
// a call that does not allow unsigned artifacts, online, offline, in
// resolve_installed and in check_installed, and is left as it was; a call
// that allows them is served it with the unsigned warning every time.
func TestEntryWithNoSigner(t *testing.T) {
	forEachEntryChannel(t, func(t *testing.T, r *entryRig) {
		cache := t.TempDir()
		strict := r.opts(cache, entryCaseUnsigned)
		allowing := with(strict, func(o *Options) { o.AllowUnsigned = true })

		installed, err := r.ensure(entrySpellingUnsigned, allowing)
		wantUnsignedServe(t, "the unsigned install", installed, err)
		if got := recordSigner(t, installed.Dir); got != "" {
			t.Fatalf("the unsigned install recorded the signer %q", got)
		}
		version := installed.Version
		before := entryFiles(t, installed.Dir)

		_, err = r.ensure(entrySpellingUnsigned, strict)
		wantUntrusted(t, "online, unsigned not allowed", err, "")
		_, err = r.ensure(version, with(strict, func(o *Options) { o.Offline = true }))
		wantUntrusted(t, "offline, unsigned not allowed", err, "an entry installed without a signature was not used")
		_, err = r.resolveInstalled(version, strict)
		wantUntrusted(t, "resolve_installed, unsigned not allowed", err, "an entry installed without a signature was not used")
		_, err = r.checkInstalled(installed, strict)
		wantUntrusted(t, "check_installed, unsigned not allowed", err, "an entry installed without a signature was not used")
		_, _, err = Resolve(context.Background(), version, with(strict, func(o *Options) { o.Offline = true }))
		wantUntrusted(t, "resolve offline, unsigned not allowed", err, "an entry installed without a signature was not used")
		if after := entryFiles(t, installed.Dir); !reflect.DeepEqual(after, before) {
			t.Fatalf("the refused entry changed on disk:\nbefore %v\nafter  %v", before, after)
		}

		// Served under the allowance, with the warning on every serve.
		for i := 1; i <= 2; i++ {
			res, err := r.ensure(entrySpellingUnsigned, allowing)
			wantUnsignedServe(t, "online serve "+strconv.Itoa(i), res, err)
			if !res.AlreadyInstalled || res.Dir != installed.Dir {
				t.Fatalf("online serve %d = %+v; want the installed entry", i, res)
			}
			res, err = r.ensure(version, with(allowing, func(o *Options) { o.Offline = true }))
			wantUnsignedServe(t, "offline serve "+strconv.Itoa(i), res, err)
			res, err = r.resolveInstalled(version, allowing)
			wantUnsignedServe(t, "resolve_installed serve "+strconv.Itoa(i), res, err)
			w, err := r.checkInstalled(res, allowing)
			if err != nil {
				t.Fatalf("check_installed serve %d: %v", i, err)
			}
			wantOneUnsignedWarning(t, "check_installed serve "+strconv.Itoa(i), w)
			_, w, err = Resolve(context.Background(), version, with(allowing, func(o *Options) { o.Offline = true }))
			if err != nil {
				t.Fatalf("resolve offline serve %d: %v", i, err)
			}
			wantOneUnsignedWarning(t, "resolve offline serve "+strconv.Itoa(i), w)
		}
		if after := entryFiles(t, installed.Dir); !reflect.DeepEqual(after, before) {
			t.Fatalf("the entry served under the allowance changed on disk:\nbefore %v\nafter  %v", before, after)
		}
	})
}

// TestEntryWithASignerTheCallDoesNotTrust: an entry whose record names a
// signer outside the call's trust list is the same case as one with no
// signer. The same entry is served, with no warning, to a call that trusts
// that signer.
func TestEntryWithASignerTheCallDoesNotTrust(t *testing.T) {
	forEachEntryChannel(t, func(t *testing.T, r *entryRig) {
		cache := t.TempDir()
		trustsTest := r.opts(cache, entryCaseOther)
		trustsOther := with(trustsTest, func(o *Options) { o.TrustedKeys = []string{r.otherKey} })
		otherID := keyIDOfHex(t, r.otherKey)

		installed, err := r.ensure(entrySpellingOther, trustsOther)
		if err != nil || installed.SignedBy != otherID || len(installed.Warnings) != 0 {
			t.Fatalf("install under the other key = %+v, %v; want signer %s and no warning", installed, err, otherID)
		}
		version := installed.Version
		before := entryFiles(t, installed.Dir)
		const detail = "an entry whose signer this call does not trust was not used"

		_, err = r.ensure(entrySpellingOther, trustsTest)
		wantUntrusted(t, "online, signer not trusted", err, "")
		_, err = r.ensure(version, with(trustsTest, func(o *Options) { o.Offline = true }))
		wantUntrusted(t, "offline, signer not trusted", err, detail)
		_, err = r.resolveInstalled(version, trustsTest)
		wantUntrusted(t, "resolve_installed, signer not trusted", err, detail)
		_, err = r.checkInstalled(installed, trustsTest)
		wantUntrusted(t, "check_installed, signer not trusted", err, detail)
		if after := entryFiles(t, installed.Dir); !reflect.DeepEqual(after, before) {
			t.Fatalf("the refused entry changed on disk:\nbefore %v\nafter  %v", before, after)
		}

		// The control: a call that trusts the recorded signer is served it.
		for what, call := range map[string]func() (*Resolved, error){
			"online": func() (*Resolved, error) { return r.ensure(entrySpellingOther, trustsOther) },
			"offline": func() (*Resolved, error) {
				return r.ensure(version, with(trustsOther, func(o *Options) { o.Offline = true }))
			},
			"resolve_installed": func() (*Resolved, error) { return r.resolveInstalled(version, trustsOther) },
		} {
			res, err := call()
			if err != nil || res == nil || !res.AlreadyInstalled || res.Dir != installed.Dir || res.SignedBy != otherID || len(res.Warnings) != 0 {
				t.Fatalf("%s, signer trusted = %+v, %v; want the installed entry, signer %s, no warning", what, res, err, otherID)
			}
		}
		if w, err := r.checkInstalled(installed, trustsOther); err != nil || slices.Contains(w, WarningUnsigned) {
			t.Fatalf("check_installed, signer trusted = %q, %v; want no unsigned warning", w, err)
		}

		// A call that allows unsigned artifacts is served it as an unsigned one.
		allowing := with(trustsTest, func(o *Options) { o.AllowUnsigned = true })
		res, err := r.ensure(entrySpellingOther, allowing)
		wantUnsignedServe(t, "online, signer not trusted, unsigned allowed", res, err)
		res, err = r.resolveInstalled(version, allowing)
		wantUnsignedServe(t, "resolve_installed, signer not trusted, unsigned allowed", res, err)
		if after := entryFiles(t, installed.Dir); !reflect.DeepEqual(after, before) {
			t.Fatalf("the entry served under the allowance changed on disk:\nbefore %v\nafter  %v", before, after)
		}
	})
}

// TestASignerIsRecordedOnlyForCheckedContent: online, an entry with no signer
// counts as not installed. When a signature verifies under the call's trust
// list, the build is installed again from a layer checked against the signed
// subject, so the record names the signer for exactly that content. The entry
// planted here holds other library bytes: they must never end up recorded as
// signed.
func TestASignerIsRecordedOnlyForCheckedContent(t *testing.T) {
	forEachEntryChannel(t, func(t *testing.T, r *entryRig) {
		cache := t.TempDir()
		opts := r.opts(cache, entryCaseSigned)
		testID := keyIDOfHex(t, r.testKey)

		first, err := r.ensure(entrySpellingSigned, opts)
		if err != nil || first.SignedBy != testID {
			t.Fatalf("the signed install = %+v, %v", first, err)
		}
		signedSHA := sha256FileHex(first.LibraryPath)
		signedBundle := first.Digests.Bundle

		// Plant: the same entry, with no signer and other library bytes.
		planted := []byte("library bytes the signed statement does not cover")
		plantedSum := sha256.Sum256(planted)
		plantedSHA := hex.EncodeToString(plantedSum[:])
		if err := os.WriteFile(first.LibraryPath, planted, 0o644); err != nil {
			t.Fatal(err)
		}
		rewriteRecord(t, first.Dir, func(rec *verifiedRecord) {
			rec.SignedBy = ""
			rec.Digests.Bundle, rec.Digests.BundleManifest = "", ""
			rec.LibrarySHA256, rec.LibraryBytes = plantedSHA, int64(len(planted))
		})
		if plantedSHA == signedSHA || sha256FileHex(first.LibraryPath) != plantedSHA || recordSigner(t, first.Dir) != "" {
			t.Fatal("the plant did not change the entry")
		}

		res, err := r.ensure(entrySpellingSigned, opts)
		if err != nil {
			t.Fatalf("online, a signature verifies for an entry with no signer: %v", err)
		}
		if res.SignedBy != testID || res.Digests.Bundle != signedBundle || len(res.Warnings) != 0 {
			t.Fatalf("the result = signer %q, bundle %s, warnings %q; want %s, %s and none", res.SignedBy, res.Digests.Bundle, res.Warnings, testID, signedBundle)
		}
		rec, err := readVerifiedRecord(res.Dir)
		if err != nil {
			t.Fatal(err)
		}
		onDisk := sha256FileHex(res.LibraryPath)
		t.Logf("after the call: record signed_by %q, record library_sha256 %s, library on disk %s (signed %s, planted %s)", rec.SignedBy, rec.LibrarySHA256, onDisk, signedSHA, plantedSHA)
		if rec.SignedBy != testID {
			t.Fatalf("the record names the signer %q, want %s", rec.SignedBy, testID)
		}
		if onDisk != signedSHA || rec.LibrarySHA256 != signedSHA {
			t.Fatalf("the record names a signer for content that is not the signed library: on disk %s, recorded %s, signed %s", onDisk, rec.LibrarySHA256, signedSHA)
		}

		// The entry is now one the call trusts: served offline with no warning.
		again, err := r.ensure(first.Version, with(opts, func(o *Options) { o.Offline = true }))
		if err != nil || again.SignedBy != testID || len(again.Warnings) != 0 || sha256FileHex(again.LibraryPath) != signedSHA {
			t.Fatalf("offline after the reinstall = %+v, %v", again, err)
		}
	})
}

// TestANewerInstalledEntryCountsOnlyWhenServed: the newer-installed
// substitution keeps only an entry the call's policy serves.
func TestANewerInstalledEntryCountsOnlyWhenServed(t *testing.T) {
	forEachEntryChannel(t, func(t *testing.T, r *entryRig) {
		cache := t.TempDir()
		opts := r.opts(cache, entryCaseSigned)
		first, err := r.ensure(entrySpellingSigned, opts)
		if err != nil {
			t.Fatal(err)
		}
		// A newer build of the same line, installed without a signature.
		newer := digestOf([]byte("a newer build of the line, installed without a signature"))
		newerDir := filepath.Join(filepath.Dir(first.Dir), newer.Hex())
		if err := copyDir(first.Dir, newerDir); err != nil {
			t.Fatal(err)
		}
		rewriteRecord(t, newerDir, func(rec *verifiedRecord) {
			rec.SignedBy = ""
			rec.Digests.Manifest, rec.Digests.Bundle, rec.Digests.BundleManifest = newer, "", ""
			rec.Build = "99990101.000000"
			rec.Predicate = cloneWith(rec.Predicate, "build", "99990101.000000")
		})

		res, err := r.ensure(entrySpellingSigned, opts)
		if err != nil || res.Dir != first.Dir || len(res.Warnings) != 0 {
			t.Fatalf("unsigned not allowed = %+v, %v; want the registry's build and no warning", res, err)
		}
		res, err = r.ensure(entrySpellingSigned, with(opts, func(o *Options) { o.AllowUnsigned = true }))
		if err != nil || res.Dir != newerDir {
			t.Fatalf("unsigned allowed = %+v, %v; want the newer installed build", res, err)
		}
		wantOneUnsignedWarning(t, "the newer build kept under the allowance", res.Warnings)
	})
}

func cloneWith(m map[string]any, key string, value any) map[string]any {
	out := make(map[string]any, len(m)+1)
	for k, v := range m {
		out[k] = v
	}
	out[key] = value
	return out
}

// TestAFrozenInstallUnderPolicy: an entry the lock pins is served to a frozen
// call only under that call's policy. Offline it is refused; online the
// pinned bundle is verified and the build installed again. A lock pins a
// signed bundle, so the unsigned allowance never applies: offline the entry
// is still refused, and online a pinned bundle that does not verify under
// the call's trust list is CHTYPES_ARTIFACT_UNTRUSTED.
func TestAFrozenInstallUnderPolicy(t *testing.T) {
	forEachEntryChannel(t, func(t *testing.T, r *entryRig) {
		cache := t.TempDir()
		lock := filepath.Join(t.TempDir(), "chtypes.lock")
		opts := with(r.opts(cache, entryCaseSigned), func(o *Options) { o.LockPath = lock })
		testID, otherID := keyIDOfHex(t, r.testKey), keyIDOfHex(t, r.otherKey)

		first, err := r.ensure(entrySpellingSigned, with(opts, func(o *Options) { o.LockWrite = true }))
		if err != nil {
			t.Fatalf("writing the lock: %v", err)
		}
		signedSHA := sha256FileHex(first.LibraryPath)
		frozen := with(opts, func(o *Options) { o.Frozen = true })

		// Online, a call that trusts only the other key: the pinned bundle
		// does not verify, and allowing unsigned artifacts does not help.
		signed := entryFiles(t, first.Dir)
		_, err = r.ensure(entrySpellingSigned, with(frozen, func(o *Options) { o.AllowUnsigned = true; o.TrustedKeys = []string{r.otherKey} }))
		wantUntrusted(t, "frozen online, the pinned bundle not verifying, unsigned allowed", err, "")
		if after := entryFiles(t, first.Dir); !reflect.DeepEqual(after, signed) {
			t.Fatalf("the pinned entry changed on disk:\nbefore %v\nafter  %v", signed, after)
		}
		// The same call into an empty cache, which fetches the pinned bundle.
		_, err = r.ensure(entrySpellingSigned, with(frozen, func(o *Options) {
			o.CacheDir, o.AllowUnsigned, o.TrustedKeys = t.TempDir(), true, []string{r.otherKey}
		}))
		wantUntrusted(t, "frozen online into an empty cache, the pinned bundle not verifying, unsigned allowed", err, "")

		// The pinned entry, as a call that trusted another key left it.
		rewriteRecord(t, first.Dir, func(rec *verifiedRecord) { rec.SignedBy = otherID })
		before := entryFiles(t, first.Dir)

		_, err = r.ensure(entrySpellingSigned, with(frozen, func(o *Options) { o.Offline = true }))
		wantUntrusted(t, "frozen and offline, signer not trusted", err, "an entry whose signer this call does not trust was not used")
		if after := entryFiles(t, first.Dir); !reflect.DeepEqual(after, before) {
			t.Fatalf("the refused entry changed on disk:\nbefore %v\nafter  %v", before, after)
		}
		_, err = r.ensure(entrySpellingSigned, with(frozen, func(o *Options) { o.AllowUnsigned = true; o.Offline = true }))
		wantUntrusted(t, "frozen and offline, unsigned allowed", err, "an entry whose signer this call does not trust was not used")

		res, err := r.ensure(entrySpellingSigned, frozen)
		if err != nil || res.SignedBy != testID || res.AlreadyInstalled || recordSigner(t, res.Dir) != testID || sha256FileHex(res.LibraryPath) != signedSHA {
			t.Fatalf("frozen online = %+v, %v; want the build installed again under the test key", res, err)
		}
	})
}

// TestASystemDirEntryUnderPolicy: a read-only system directory's records are
// under the same rule, and are never written to.
func TestASystemDirEntryUnderPolicy(t *testing.T) {
	forEachEntryChannel(t, func(t *testing.T, r *entryRig) {
		seed := t.TempDir()
		installed, err := r.ensure(entrySpellingUnsigned, with(r.opts(seed, entryCaseUnsigned), func(o *Options) { o.AllowUnsigned = true }))
		if err != nil {
			t.Fatal(err)
		}
		system := filepath.Join(seed, r.subroot)
		before := entryFiles(t, installed.Dir)
		opts := with(r.opts(t.TempDir(), entryCaseUnsigned), func(o *Options) { o.SystemDirs = []string{system} })

		_, err = r.resolveInstalled(installed.Version, opts)
		wantUntrusted(t, "resolve_installed over a system directory", err, "an entry installed without a signature was not used")
		_, err = r.ensure(installed.Version, with(opts, func(o *Options) { o.Offline = true }))
		wantUntrusted(t, "offline over a system directory", err, "an entry installed without a signature was not used")
		res, err := r.resolveInstalled(installed.Version, with(opts, func(o *Options) { o.AllowUnsigned = true }))
		wantUnsignedServe(t, "resolve_installed over a system directory, unsigned allowed", res, err)
		if after := entryFiles(t, installed.Dir); !reflect.DeepEqual(after, before) {
			t.Fatalf("the system directory's entry changed on disk:\nbefore %v\nafter  %v", before, after)
		}
	})
}
