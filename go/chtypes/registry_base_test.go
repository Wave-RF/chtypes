package chtypes

import (
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

// A registry names a base that is no URL without its text, wherever it reads the
// base (docs/guides/fetch-v1.md §8).
func TestARegistryDoesNotPrintABaseThatIsNoURL(t *testing.T) {
	defer ocifetch.UseProdV2ForTests()()
	for base, want := range map[string]string{
		"bob:pw@reg.test/r?next=https://x.test/y": "chtypes: the base (not shown) was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead [CHTYPES_SOURCE_INCOMPATIBLE]",
		"//bob:pw@reg.test/r?u=https://x.test":    "chtypes: the base (not shown) is not a URL [CHTYPES_SOURCE_INCOMPATIBLE]",
	} {
		o := FetchOptions{Bases: []string{base}, CacheDir: t.TempDir(), SystemDirs: []string{}}
		calls := map[string]func() error{
			"CacheRoot":  func() error { _, err := CacheRoot(o); return err },
			"SearchDirs": func() error { _, err := SearchDirs(o); return err },
		}
		reg, err := NewRegistry(WithFetchOptions(o), WithAutoFetch(true))
		if err != nil {
			calls["NewRegistry"] = func() error { return err }
		} else {
			calls["For"] = func() error { _, err := reg.For("26.8"); return err }
			calls["Fetch"] = func() error { _, err := reg.Fetch(t.Context(), "26.8"); return err }
			calls["Installed"] = func() error { _, err := reg.Installed(); return err }
		}
		for name, call := range calls {
			if err := call(); err == nil || err.Error() != want {
				t.Errorf("%s with %q:\n got %v\nwant %s", name, base, err, want)
			}
		}
	}
}
