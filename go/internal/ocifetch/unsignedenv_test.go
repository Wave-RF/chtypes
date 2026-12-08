package ocifetch

// CHTYPES_ALLOW_UNSIGNED by channel (docs/guides/fetch-v1.md, "Generation 2
// after the lock"): the v1 contract reads it, exactly "1"; the production
// generation-2 channel does not, and names it once with the shared warning;
// the AllowUnsigned option allows unsigned artifacts on both. An untrusted
// message names the CLI flag and the option where they get past the check,
// and never the variable.

import (
	"errors"
	"slices"
	"strings"
	"testing"
)

func wantUntrustedNoVariable(t *testing.T, what string, err error, wantHint bool) {
	t.Helper()
	var fe *FetchError
	if !errors.As(err, &fe) || fe.Code != CodeArtifactUntrusted {
		t.Fatalf("%s = %v; want %s", what, err, CodeArtifactUntrusted)
	}
	if strings.Contains(err.Error(), EnvAllowUnsignedName) {
		t.Errorf("%s names %s: %v", what, EnvAllowUnsignedName, err)
	}
	if got := strings.Contains(err.Error(), HintAllowUnsigned); got != wantHint {
		t.Errorf("%s carries the hint %v, want %v: %v", what, got, wantHint, err)
	}
}

func notReadWarning(name string) string {
	return strings.Replace(WarningVariableNotRead, WarningNameSlot, name, 1)
}

func TestProdV2IgnoresTheUnsignedVariableWithOneWarning(t *testing.T) {
	forEachEntryChannel(t, func(t *testing.T, r *entryRig) {
		if ChannelName() != ProdV2Name {
			t.Skip("the v1 contract reads the variable: TestTheV1ContractReadsTheUnsignedVariableExactlyOne")
		}
		out := captureIgnored(t)
		t.Setenv(EnvAllowUnsignedName, "1")
		o := r.opts(t.TempDir(), entryCaseUnsigned)
		for i := 0; i < 2; i++ {
			_, err := r.ensure(entrySpellingUnsigned, o)
			wantUntrustedNoVariable(t, "a fetch of an unsigned artifact with the variable set", err, true)
		}
		want := notReadWarning(EnvAllowUnsignedName) + "\n"
		if out.String() != want {
			t.Errorf("warnings printed = %q, want exactly one %q", out.String(), want)
		}
		// Any non-empty value is named, and still ignored.
		out.Reset()
		ignoredMu.Lock()
		ignoredWarned = map[string]bool{}
		ignoredMu.Unlock()
		t.Setenv(EnvAllowUnsignedName, "yes")
		_, err := r.ensure(entrySpellingUnsigned, o)
		wantUntrustedNoVariable(t, "a fetch with the variable set to yes", err, true)
		if out.String() != want {
			t.Errorf("warnings printed = %q, want exactly one %q", out.String(), want)
		}
		// The option still allows the unsigned artifact.
		res, err := r.ensure(entrySpellingUnsigned, with(o, func(o *Options) { o.AllowUnsigned = true }))
		if err != nil || !slices.Contains(res.Warnings, WarningUnsigned) {
			t.Fatalf("a fetch with the option = %v, %v; want it served with the unsigned warning", res, err)
		}
	})
}

func TestTheV1ContractReadsTheUnsignedVariableExactlyOne(t *testing.T) {
	forEachEntryChannel(t, func(t *testing.T, r *entryRig) {
		if ChannelName() != "v1" {
			t.Skip("only the v1 contract reads the variable")
		}
		out := captureIgnored(t)
		o := r.opts(t.TempDir(), entryCaseUnsigned)
		for _, v := range []string{"true", "yes", "on", "0"} {
			t.Setenv(EnvAllowUnsignedName, v)
			_, err := r.ensure(entrySpellingUnsigned, o)
			wantUntrustedNoVariable(t, EnvAllowUnsignedName+"="+v, err, true)
		}
		t.Setenv(EnvAllowUnsignedName, "1")
		res, err := r.ensure(entrySpellingUnsigned, o)
		if err != nil || !slices.Contains(res.Warnings, WarningUnsigned) {
			t.Fatalf("%s=1 = %v, %v; want it served with the unsigned warning", EnvAllowUnsignedName, res, err)
		}
		if out.Len() != 0 {
			t.Errorf("the v1 contract printed %q; it reads the variable", out.String())
		}
	})
}

// The dev channel's untrusted message suggests nothing: no setting there gets
// past the check.
func TestDevChannelUntrustedMessageSuggestsNothing(t *testing.T) {
	devChannelForTest(t)
	captureIgnored(t)
	if got := untrustedHint(); got != "" {
		t.Errorf("the dev channel's hint = %q, want none", got)
	}
	restore := UseProdV2ForTests()
	hint := untrustedHint()
	restore()
	if !strings.Contains(hint, "--allow-unsigned") || strings.Contains(hint, EnvAllowUnsignedName) {
		t.Errorf("the production channel's hint = %q; want the flag and no variable", hint)
	}
}
