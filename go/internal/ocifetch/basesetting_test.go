package ocifetch

// basesetting_test.go: how a value of CHTYPES_ARTIFACTS_URL gives its bases
// (docs/guides/fetch-v1.md §2).

import (
	"slices"
	"strings"
	"testing"
)

// The table's base_settings, each through the options a call reads: a value that
// gives no base counts as not set, so the default base is used, and a channel
// that ignores the variable says so of a value that gives one alone.
func TestBaseSettingsTable(t *testing.T) {
	rows := readRedirectRules(t).BaseSettings
	t.Run("read", func(t *testing.T) {
		prodV2ForTest(t)
		for _, row := range rows {
			t.Setenv(EnvBasesName, row.Setting)
			want := row.Bases
			if len(want) == 0 {
				want = active().bases
			}
			// The options come back with a refusal too: what the bases are is
			// read before one is judged.
			if ro, err := resolveOptions(&Options{CacheDir: t.TempDir()}); !slices.Equal(ro.bases, want) {
				t.Errorf("%s: %q, %v; want %q", row.Name, ro.bases, err, want)
			}
			given := []string{"https://option.test/r"}
			if ro, err := resolveOptions(&Options{CacheDir: t.TempDir(), Bases: given}); err != nil || !slices.Equal(ro.bases, given) {
				t.Errorf("%s beside the option: %q, %v; want %q", row.Name, ro.bases, err, given)
			}
		}
	})
	t.Run("ignored", func(t *testing.T) {
		devChannelForTest(t)
		for _, row := range rows {
			said := captureIgnored(t) // forgets what was said before
			t.Setenv(EnvBasesName, row.Setting)
			ro, err := resolveOptions(&Options{CacheDir: t.TempDir()})
			if err != nil || !slices.Equal(ro.bases, active().bases) {
				t.Errorf("%s: %q, %v; want the channel's own", row.Name, ro.bases, err)
			}
			if named := strings.Contains(said.String(), EnvBasesName); named != (len(row.Bases) > 0) {
				t.Errorf("%s gives %q: %q", row.Name, row.Bases, said)
			}
		}
	})
}
