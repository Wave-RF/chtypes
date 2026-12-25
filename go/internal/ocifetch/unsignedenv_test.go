package ocifetch

// unsignedenv_test.go — what allows an unsigned artifact and what does not
// (docs/guides/fetch-v1.md §4). The option does, on a channel that honors
// overrides, and CHTYPES_ALLOW_UNSIGNED does nowhere: such a channel names it
// once per process, and the dev channel says of it, as of the option, that it
// is ignored.

import (
	"context"
	"strings"
	"testing"
)

// wantNotRead is the whole line, spelled out here and nowhere else in this
// package.
const wantNotRead = "chtypes: WARNING: CHTYPES_ALLOW_UNSIGNED is set, and this channel does not read it; it is ignored\n"

// unsignedCalls publishes something unsigned for every entry point that can be
// asked to take it, and returns the calls: each gives its warnings.
func (r *entryRig) unsignedCalls() map[string]func(...func(*Options)) ([]string, error) {
	r.t.Helper()
	r.publish("26.8", olderBuild)
	doc := r.document()
	goldens := r.publish("26.7", rigBuild{version: "26.7.1.1", build: "20260701.000001"}.signedBy(r))
	r.list(goldens.manifest, []Descriptor{r.referrer(goldens.desc, GoldensArtifactType, "application/json", []byte("goldens"))})
	installed := r.publish("26.9", rigBuild{version: "26.9.1.1", build: "20260901.000001"})
	dir := r.plant(r.cache, installed, "")
	signed := func(ref Digest, predicateType string) func(...func(*Options)) ([]string, error) {
		return func(edit ...func(*Options)) ([]string, error) {
			got, err := FetchSigned(context.Background(), "", string(ref), predicateType, r.opts(edit...))
			if err != nil {
				return nil, err
			}
			return got.Warnings, nil
		}
	}
	return map[string]func(...func(*Options)) ([]string, error){
		"a fetch": func(edit ...func(*Options)) ([]string, error) {
			res, err := r.ensure("26.8", append(edit, func(o *Options) { o.CacheDir = r.t.TempDir() })...)
			if err != nil {
				return nil, err
			}
			return res.Warnings, nil
		},
		"resolve": func(edit ...func(*Options)) ([]string, error) {
			_, warnings, err := Resolve(context.Background(), "26.8", r.opts(edit...))
			return warnings, err
		},
		"fixtures": signed(doc.Digest, PredicateTypeFixtures),
		"goldens":  signed(goldens.manifest, PredicateTypeGoldens),
		"the installed lookup": func(edit ...func(*Options)) ([]string, error) {
			res, err := ResolveInstalled(Request{Spelling: "26.9"}, rigPlatform, r.opts(edit...))
			if err != nil {
				return nil, err
			}
			return res.Warnings, nil
		},
		"the check of an open": func(edit ...func(*Options)) ([]string, error) {
			return CheckInstalled(context.Background(), &Resolved{Request: "26.9", Platform: rigPlatform, Dir: dir, Digests: Digests{Manifest: installed.manifest}}, r.opts(append(edit, offline)...))
		},
	}
}

// Whatever its value, the variable lets nothing through, at any entry point,
// and all of them together print one line. The option beside it does let each
// through, with the one unsigned warning, and the line is no result's warning.
func TestTheUnsignedVariableAllowsNothing(t *testing.T) {
	for _, value := range []string{"1", "true", "0", " "} {
		t.Run("value "+value, func(t *testing.T) {
			r := newEntryRig(t)
			calls := r.unsignedCalls()
			out := captureIgnored(t)
			t.Setenv(EnvAllowUnsignedName, value)
			for name, call := range calls {
				if _, err := call(); err == nil {
					t.Errorf("%s took an unsigned artifact on the variable's word", name)
				} else {
					r.wantError(err, CodeArtifactUntrusted)
					if strings.Contains(err.Error(), EnvAllowUnsignedName) {
						t.Errorf("%s: the refusal names the variable: %v", name, err)
					}
				}
			}
			for name, call := range calls {
				warnings, err := call(allowUnsigned)
				if err != nil {
					t.Errorf("%s with the option: %v", name, err)
				}
				r.wantUnsignedWarnings(warnings, 1)
				if strings.Contains(strings.Join(warnings, "\n"), EnvAllowUnsignedName) {
					t.Errorf("%s: the variable is named in the result's warnings %q", name, warnings)
				}
			}
			if out.String() != wantNotRead {
				t.Errorf("printed %q, want exactly %q", out.String(), wantNotRead)
			}
		})
	}
}

// Unset and empty are the same: nothing to say.
func TestAnEmptyUnsignedVariableIsNotSet(t *testing.T) {
	r := newEntryRig(t)
	out := captureIgnored(t)
	r.publish("26.8", olderBuild.signedBy(r))
	if _, err := r.ensure("26.8"); err != nil {
		t.Fatal(err)
	}
	if out.Len() != 0 {
		t.Errorf("printed %q, want nothing", out.String())
	}
}

// The v1 contract has no exception: the variable is not read there either.
func TestTheV1ContractDoesNotReadTheUnsignedVariable(t *testing.T) {
	t.Cleanup(UseFetchV1ForTests())
	out := captureIgnored(t)
	t.Setenv(EnvAllowUnsignedName, "1")
	for range 2 {
		ro, err := resolveOptions(&Options{CacheDir: t.TempDir()})
		if err != nil || ro.allowUnsigned {
			t.Fatalf("allowUnsigned = %v, %v; want false", ro.allowUnsigned, err)
		}
	}
	if ro, err := resolveOptions(&Options{CacheDir: t.TempDir(), AllowUnsigned: true}); err != nil || !ro.allowUnsigned {
		t.Errorf("with the option: allowUnsigned = %v, %v; want true", ro.allowUnsigned, err)
	}
	if out.String() != wantNotRead {
		t.Errorf("printed %q, want exactly %q", out.String(), wantNotRead)
	}
}

// The dev channel keeps its own line for the option and for the variable, and
// neither allows anything.
func TestTheDevChannelSaysItIgnoresTheUnsignedSettings(t *testing.T) {
	devChannelForTest(t)
	for setting, set := range map[string]func(t *testing.T, o *Options){
		"the AllowUnsigned option": func(_ *testing.T, o *Options) { o.AllowUnsigned = true },
		EnvAllowUnsignedName:       func(t *testing.T, _ *Options) { t.Setenv(EnvAllowUnsignedName, " ") },
	} {
		t.Run(setting, func(t *testing.T) {
			out := captureIgnored(t)
			o := &Options{CacheDir: t.TempDir()}
			set(t, o)
			for range 2 {
				if ro, err := resolveOptions(o); err != nil || ro.allowUnsigned {
					t.Fatalf("allowUnsigned = %v, %v; want false", ro.allowUnsigned, err)
				}
			}
			if got := out.String(); !strings.HasPrefix(got, "chtypes: WARNING: "+setting+" is set and IGNORED: this is a 2.0.0-dev SDK, ") || strings.Count(got, "\n") != 1 {
				t.Errorf("printed %q, want the dev channel's one line for %s", got, setting)
			}
		})
	}
}

// wantHint is the hint as a message carries it, spelled out here and nowhere
// else in this package.
const wantHint = " (to use it unsigned anyway, pass --allow-unsigned or set the allow-unsigned option of the call)"

// The refusal of a build none of whose signatures verifies says how to use it
// all the same, before the count of unreadable referrers, wherever a call could.
// It says nothing of it where no call could: one that writes or updates a lock,
// an installed entry, a document that is not a build, and the dev channel.
func TestTheUnsignedHintIsOnlyWhereItWorks(t *testing.T) {
	r := newEntryRig(t)
	calls := r.unsignedCalls()
	hinted := map[string]bool{"a fetch": true, "resolve": true}
	for name, call := range calls {
		_, err := call()
		r.wantError(err, CodeArtifactUntrusted)
		want := 0
		if hinted[name] {
			want = 1
		}
		if got := strings.Count(err.Error(), wantHint); got != want || strings.Contains(err.Error(), "--allow-unsigned") != hinted[name] {
			t.Errorf("%s: %q holds the hint %d times, want %d", name, err, got, want)
		}
	}

	// Before the count, and nothing between the two.
	p := r.publish("26.6", rigBuild{version: "26.6.1.1", build: "20260601.000001"})
	r.list(p.manifest, []Descriptor{r.referrer(p.desc, MediaTypeBundle, MediaTypeBundle, []byte("not a bundle"))})
	_, err := r.ensure("26.6")
	whole := "no referrer signature for manifest " + string(p.manifest) + " verifies under a trusted key"
	if err == nil || !strings.HasPrefix(err.Error(), "chtypes: "+whole+wantHint+"; unreadable referrers skipped: 1 (") {
		t.Errorf("beside an unreadable referrer: %v, want %q, the hint, then the count", err, whole)
	}

	noHint := func(what string, err error) {
		t.Helper()
		r.wantError(err, CodeArtifactUntrusted)
		if !strings.Contains(err.Error(), " verifies under a trusted key") || strings.Contains(err.Error(), "unsigned") {
			t.Errorf("%s: %q, want the refusal of the signature with no hint", what, err)
		}
	}
	locked := r.publish("26.5", rigBuild{version: "26.5.1.1", build: "20260501.000001"}.signedBy(r))
	path := r.lock("26.5", locked)
	write := func(o *Options) { o.LockWrite, o.LockPath = true, path }
	update := func(o *Options) { o.Update, o.LockPath = true, path }
	_, err = r.ensure("26.8", write)
	noHint("a fetch that writes a lock", err)
	_, err = r.ensure("26.8", update)
	noHint("a fetch that updates a lock", err)
	// The same for a platform the call only pins.
	r.publish("26.5", rigBuild{version: "26.5.1.1", build: "20260501.000001", platform: "linux-amd64"})
	_, err = r.ensure("26.5", write)
	noHint("a lock over an unsigned other platform", err)

	devChannelForTest(t)
	captureIgnored(t)
	ro, err := resolveOptions(&Options{CacheDir: t.TempDir(), AllowUnsigned: true})
	if err != nil {
		t.Fatal(err)
	}
	ro.bases = []string{r.base("main")}
	_, _, err = resolveBuilds(context.Background(), ro, "26.8")
	noHint("the dev channel", err)
}
