package ocifetch

// otherrecord_test.go: an entry whose record names another manifest than its
// directory does not hold the build it stands for (docs/guides/fetch-v1.md §1).

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

// swapped are the ways an entry can come to hold another build's record.
var swapped = map[string]func(t *testing.T, dir, other string){
	"the record alone": func(t *testing.T, dir, other string) {
		b, err := os.ReadFile(filepath.Join(other, CacheVerifiedRecord))
		if err == nil {
			err = os.WriteFile(filepath.Join(dir, CacheVerifiedRecord), b, 0o644)
		}
		if err != nil {
			t.Fatal(err)
		}
	},
	"the whole entry": func(t *testing.T, dir, other string) {
		if err := os.RemoveAll(dir); err != nil {
			t.Fatal(err)
		}
		if err := os.CopyFS(dir, os.DirFS(other)); err != nil {
			t.Fatal(err)
		}
	},
	"a link": func(t *testing.T, dir, other string) {
		if err := os.RemoveAll(dir); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(other, dir); err != nil {
			t.Fatal(err)
		}
	},
}

// Whatever way the build is asked for, the other build's record is no answer:
// online the build is installed anew, and offline it is not installed. The other
// build is one of the same line, and a newer one, so a lookup by line meets it.
func TestAnEntryWithAnotherBuildsRecordIsNotInstalled(t *testing.T) {
	const exact = "26.8.1.1"
	for how, swap := range swapped {
		for _, revoked := range []bool{false, true} {
			rig := func(root func(*entryRig) string) (r *entryRig, p published, dir string) {
				r = newEntryRig(t)
				p = r.publish("26.8", olderBuild.signedBy(r))
				r.publish(exact, olderBuild.signedBy(r))
				b := newerBuild.signedBy(r)
				b.revoked = revoked
				other := r.publish("26.8.2.1", b)
				dir = r.plant(root(r), p, r.trustedID)
				at := r.plant(r.sys, other, r.trustedID)
				swap(t, dir, at)
				if how != "a link" { // the other build is nowhere under its own name
					if err := os.RemoveAll(at); err != nil {
						t.Fatal(err)
					}
				}
				return r, p, dir
			}
			cache := func(r *entryRig) string { return r.cache }
			for name, ask := range map[string]func(r *entryRig, p published) (*Resolved, error){
				"by its version": func(r *entryRig, _ published) (*Resolved, error) { return r.ensure(exact) },
				"by its line":    func(r *entryRig, _ published) (*Resolved, error) { return r.ensure("26.8") },
				"by a pin":       func(r *entryRig, p published) (*Resolved, error) { return r.ensure("26.8", frozen(r.lock("26.8", p))) },
			} {
				if how == "a link" && name == "by its line" {
					continue // the newer build is installed itself, and kept
				}
				r, p, dir := rig(cache)
				res, err := ask(r, p)
				if err != nil {
					t.Errorf("%s, revoked %v, %s: %v", how, revoked, name, err)
					continue
				}
				if res.Version != p.version || res.Digests.Manifest != p.manifest || res.Dir != dir || res.AlreadyInstalled || len(res.Warnings) != 0 {
					t.Errorf("%s, revoked %v, %s: %+v; want %s installed anew at %s", how, revoked, name, res, p.version, dir)
				}
				r.wantLibrary(res, p.lib)
				if info, err := os.Lstat(dir); err != nil || !info.IsDir() {
					t.Errorf("%s, %s: the entry is %v, %v; want a directory of its own", how, name, info, err)
				}
				if w, err := CheckInstalled(context.Background(), res, r.opts()); err != nil || len(w) != 0 {
					t.Errorf("%s, %s: an open of what the fetch installed: %q, %v", how, name, w, err)
				}
			}
			for _, root := range []func(*entryRig) string{cache, func(r *entryRig) string { return r.sys }} {
				for name, edit := range map[string]func(r *entryRig, p published) (string, func(*Options)){
					"by its version": func(*entryRig, published) (string, func(*Options)) { return exact, offline },
					"by the other's": func(*entryRig, published) (string, func(*Options)) { return "26.8.2.1", offline },
					"by its line":    func(*entryRig, published) (string, func(*Options)) { return "26.8", offline },
					"by a pin": func(r *entryRig, p published) (string, func(*Options)) {
						path := r.lock("26.8", p)
						return "26.8", func(o *Options) { o.Offline, o.Frozen, o.LockPath = true, true, path }
					},
				} {
					if how == "a link" && name != "by its version" && name != "by a pin" {
						continue // that build is installed under its own name
					}
					r, p, _ := rig(root)
					request, o := edit(r, p)
					res, err := r.ensure(request, o)
					if fetchErrorOf(err) != CodeArtifactMissing {
						t.Errorf("%s, offline %s: %+v, %v; want %s", how, name, res, err, CodeArtifactMissing)
					}
					if name != "by a pin" {
						if res, err := ResolveInstalled(Request{Spelling: request}, rigPlatform, r.opts()); res != nil || err != nil {
							t.Errorf("%s, an open %s: %+v, %v; want nothing installed", how, name, res, err)
						}
					}
				}
			}
		}
	}
}
