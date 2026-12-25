package ocifetch

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

// The path of a file base is percent-decoded once, and any other character of it
// stands for itself (docs/guides/fetch-v1.md §2).
func TestAFileBasesPathIsPercentDecoded(t *testing.T) {
	prodV2ForTest(t)
	root := t.TempDir()
	for written, folder := range map[string]string{
		"a%2Cb": "a,b", "a%2cb": "a,b", "a%20b": "a b", "a b": "a b", "a%C3%A9": "aé", "aé": "aé",
		"a%2Db": "a-b", "a%252Cb": "a%2Cb", "a+b@c..d": "a+b@c..d",
	} {
		dir := filepath.Join(root, folder)
		if err := os.MkdirAll(filepath.Join(dir, "tags"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "tags", "list"), []byte(`{"name":"r","tags":["26.8"]}`), 0o644); err != nil {
			t.Fatal(err)
		}
		tags, err := ListTags(context.Background(), &Options{Bases: []string{"file://" + root + "/" + written}, CacheDir: t.TempDir()})
		if err != nil || !slices.Equal(tags, []string{"26.8"}) {
			t.Errorf("%s: %q, %v; want the tag of the folder %q", written, tags, err, folder)
		}
		if err := os.RemoveAll(dir); err != nil {
			t.Fatal(err)
		}
	}
}
