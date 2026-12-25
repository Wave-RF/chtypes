package ocifetch

// defaultchannel_test.go — the fetch contract of a build of this version, with
// no test seam selected. The version decides which one is right, so the same
// test holds in a development version (x.y.z-dev.N) and in a released one
// (x.y.z), fails in a released version that still speaks the dev channel, and
// fails on any other version. python/tests/ocifetch/test_defaultchannel.py,
// ts/test/ocifetch/defaultchannel.test.ts and rust/tests/defaultchannel.rs are
// the same test.

import (
	"os"
	"regexp"
	"slices"
	"testing"
)

func TestTheDefaultChannelIsTheOneOfThisVersion(t *testing.T) {
	prev := current.Swap(nil)
	t.Cleanup(func() { current.Store(prev) })
	for _, k := range []string{EnvBasesName, EnvTokenName, EnvTrustedKeysName, EnvAllowUnsignedName, EnvCacheName, EnvCacheStrictName, EnvOfflineName} {
		t.Setenv(k, "")
	}
	spelled := regexp.MustCompile(`^\d+\.\d+\.\d+(-dev\.\d+)?$`).FindStringSubmatch(bindingVersion)
	if spelled == nil {
		t.Fatalf("%s is neither a released nor a development version", bindingVersion)
	}
	dev := spelled[1] != ""
	source, name, base := "prodV2Channel", "v2", "https://registry.wavehouse.dev/chtypes/v2"
	own, other := ProdV2Keys, DevV2Keys
	if dev {
		source, name, base = "devChannel", "v2-dev", "https://registry-staging.wavehouse.dev/chtypes/v2-dev"
		own, other = DevV2Keys, ProdV2Keys
	}
	if len(own) == 0 {
		t.Fatalf("version %s fetches from %s, which has no key", bindingVersion, name)
	}
	c := active()
	if c.name != name || c.overridable == dev || c.pinnable == dev || (c.ownFingerprint != "") != dev {
		t.Errorf("version %s: channel %q, overridable %v, pinnable %v, own fingerprint %q; want %q",
			bindingVersion, c.name, c.overridable, c.pinnable, c.ownFingerprint, name)
	}
	ro, err := resolveSettings(nil)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(ro.bases, []string{base}) {
		t.Errorf("version %s: default bases %v, want only %s", bindingVersion, ro.bases, base)
	}
	var trusted, want []string
	for _, k := range ro.trustedKeys {
		trusted = append(trusted, hexString(k.raw))
	}
	for _, k := range own {
		want = append(want, k.PublicKeyHex)
	}
	if !slices.Equal(trusted, want) {
		t.Errorf("version %s: default trust %v, want exactly %v", bindingVersion, trusted, want)
	}
	for _, k := range other {
		if slices.Contains(trusted, k.PublicKeyHex) {
			t.Errorf("version %s trusts %s, a key of the other channel", bindingVersion, k.KeyID)
		}
	}
	// This test's build has the seams (seams.go). A consumer's has the other
	// file, which no test build compiles, so both are read.
	for _, file := range []string{"active_default.go", "seams.go"} {
		text, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		found := regexp.MustCompile(`return &(\w+Channel)\b`).FindAllSubmatch(text, -1)
		if len(found) != 1 || string(found[0][1]) != source {
			t.Errorf("%s returns %q by default, want only %s for version %s", file, found, source, bindingVersion)
		}
	}
}
