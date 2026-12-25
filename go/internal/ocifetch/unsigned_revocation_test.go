package ocifetch

// unsigned_revocation_test.go — a revocation reaches a build no trusted
// signature covers (docs/guides/fetch-v1.md, "Build-level revocation"). Such a
// build is its two digests, the platform manifest's and the layer's: what its
// own document says of its version and build is nobody's word, so a revocation
// is neither compared with it nor described by it.

import (
	"context"
	"crypto/ed25519"
	"maps"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// revocationWith is a trusted revocation of p, its predicate changed by edit.
func (r *entryRig) revocationWith(p published, signer ed25519.PrivateKey, edit func(pred map[string]any)) []byte {
	pred := map[string]any{
		"manifest": string(p.manifest), "class": "crash", "summary": "a test's revocation", "superseded_by": "", "revoked_at": "2026-10-19T00:00:00Z",
		"advisory": map[string]any{"id": "GHSA-fx01-test-0001", "url": "https://example.com/GHSA-fx01-test-0001"},
		"abi":      float64(active().abi), "abi_fingerprint": rigFingerprint, "os": "linux", "arch": "arm64",
		"clickhouse_version": "26.8.7.7", "build": "20260807.000007",
	}
	if edit != nil {
		edit(pred)
	}
	return signBundle(r.t, signer, map[string]any{
		"_type": StatementType, "predicateType": PredicateTypeRevocation, "predicate": pred,
		"subject": []map[string]any{{"name": "chtypes.tar.zst", "digest": map[string]string{"sha256": p.layer.Hex()}}},
	})
}

// revoke lists revocation beside whatever p's listing names already.
func (r *entryRig) revoke(p published, revocation []byte) {
	r.t.Helper()
	referrers := []Descriptor{r.referrer(p.desc, RevocationArtifactType, MediaTypeBundle, revocation)}
	if p.bundleManifest != "" {
		referrers = append(referrers, Descriptor{MediaType: MediaTypeManifest, ArtifactType: MediaTypeBundle,
			Digest: p.bundleManifest, Size: int64(len(r.routes["manifests/"+string(p.bundleManifest)]))})
	}
	r.list(p.manifest, referrers)
}

func (r *entryRig) strangers(tag string, b rigBuild) published {
	b.signer = r.stranger
	return r.publish(tag, b)
}

// wantUnsignedRevoked is the whole refusal of a build revoked by
// revocationWith's document: the version and the build are the revocation's.
func wantUnsignedRevoked(p published) string {
	return "26.8.7.7 linux-arm64 build 20260807.000007 (manifest " + string(p.manifest) + ") is revoked: " +
		"GHSA-fx01-test-0001 https://example.com/GHSA-fx01-test-0001 (crash): a test's revocation"
}

// The first install of an unsigned build is refused by the revocation in the
// listing its signature lookup read, with no second listing request and before
// its layer, whatever version and build its own document names.
func TestARevokedUnsignedBuildIsNotInstalled(t *testing.T) {
	r := newEntryRig(t)
	p := r.strangers("26.8", olderBuild)
	r.revoke(p, r.revocationWith(p, r.trusted, nil))
	_, err := r.ensure("26.8", allowUnsigned)
	if code, msg := fetchErrorCode(err); code != CodeArtifactRevoked || !strings.HasPrefix(msg, "chtypes: "+wantUnsignedRevoked(p)+" (source ") {
		t.Fatalf("error = %v, want CHTYPES_ARTIFACT_REVOKED: %s", err, wantUnsignedRevoked(p))
	}
	if n := r.requests("referrers/" + string(p.manifest)); n != 1 || r.requests(p.layerKey()) != 0 {
		t.Errorf("%d listing requests and %d for the layer, want one and none", n, r.requests(p.layerKey()))
	}
	// A newer build already installed does not hide it: the check comes first.
	r.plant(r.cache, r.publish("26.8.2", newerBuild.signedBy(r)), r.trustedID)
	if _, err := r.ensure("26.8", allowUnsigned); fetchErrorOf(err) != CodeArtifactRevoked {
		t.Errorf("beside a newer install: %v, want CHTYPES_ARTIFACT_REVOKED", err)
	}
	// The override lets it through, saying both things, and what was read is
	// stored beside the build: it refuses the build from then on, offline too.
	r2 := newEntryRig(t)
	p = r2.strangers("26.8", olderBuild)
	r2.revoke(p, r2.revocationWith(p, r2.trusted, nil))
	res, err := r2.ensure("26.8", allowUnsigned, func(o *Options) { o.AllowRevoked = true })
	if err != nil {
		t.Fatal(err)
	}
	if want := []string{TextWarningUnsigned, "chtypes: allowing a revoked build: " + wantUnsignedRevoked(p)}; !slices.Equal(res.Warnings, want) {
		t.Errorf("warnings %q, want %q", res.Warnings, want)
	}
	if _, err := r2.ensure("26.8", allowUnsigned, offline); fetchErrorOf(err) != CodeArtifactRevoked {
		t.Errorf("offline afterwards: %v, want CHTYPES_ARTIFACT_REVOKED", err)
	}
}

func fetchErrorOf(err error) ErrorCode {
	code, _ := fetchErrorCode(err)
	return code
}

// A listing that names no signature leaves the status unread, on the first
// install of an unsigned build as on every later use: one warning, or a refusal
// where the call requires the check, before the layer. It costs no request more
// than the signature lookup.
func TestAnUnsignedInstallSaysItsRevocationWasNotChecked(t *testing.T) {
	const notChecked = "chtypes: revocation status not checked for manifest "
	for _, listed := range []bool{false, true} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild)
		if listed { // a revocation beside no signature is not one a listing vouches for
			r.revoke(p, r.revocationWith(p, r.trusted, nil))
		}
		_, err := r.ensure("26.8", allowUnsigned, func(o *Options) { o.RequireRevocationCheck = true })
		if code, msg := fetchErrorCode(err); code != CodeSourceUnreachable || !strings.HasPrefix(msg, notChecked+string(p.manifest)) {
			t.Errorf("listed %v, where the check is required: %v, want CHTYPES_SOURCE_UNREACHABLE", listed, err)
		}
		if n := r.requests(p.layerKey()); n != 0 {
			t.Errorf("listed %v: the refused call made %d layer requests", listed, n)
		}
		before := r.requests("referrers/" + string(p.manifest))
		res, err := r.ensure("26.8", allowUnsigned)
		if err != nil {
			t.Fatal(err)
		}
		if len(res.Warnings) != 2 || res.Warnings[0] != TextWarningUnsigned || !strings.HasPrefix(res.Warnings[1], notChecked+string(p.manifest)) {
			t.Errorf("listed %v: warnings %q, want the unsigned one and one that the status was not checked", listed, res.Warnings)
		}
		if n := r.requests("referrers/"+string(p.manifest)) - before; n != 1 {
			t.Errorf("listed %v: %d listing requests, want the signature lookup's one", listed, n)
		}
	}
}

// `chtypes verify` reports a record as it is, the signer it names included, and
// a record can name anyone. Whether the build is signed is asked of the trust
// list: a stored revocation reaches an entry by an unknown signer whatever its
// record says of the build.
func TestVerifyAsksTheTrustListWhetherABuildIsSigned(t *testing.T) {
	for _, signer := range []string{"", "stranger", "trusted"} {
		r := newEntryRig(t)
		p := r.publish("26.8", olderBuild.signedBy(r))
		id := map[string]string{"": "", "stranger": r.strangerID, "trusted": r.trustedID}[signer]
		dir := r.plant(r.cache, p, id)
		r.write(filepath.Join(dir, CacheRevocationRecord), r.revocationWith(p, r.trusted, nil)) // of another version and build
		got, err := VerifyInstalled(r.opts())
		if err != nil || len(got) != 1 {
			t.Fatalf("VerifyInstalled = %+v, %v; want one entry", got, err)
		}
		if signer == "trusted" {
			// The signed document names another build than the revocation does.
			if got[0].Revocation != nil {
				t.Errorf("a signed build is reported revoked by another build's revocation: %+v", got[0])
			}
			continue
		}
		if got[0].Revocation == nil || got[0].Detail != wantUnsignedRevoked(p) || got[0].Revocation.Advisories[0].Build != "20260807.000007" {
			t.Errorf("signer %q: %+v, want it revoked: %s", signer, got[0], wantUnsignedRevoked(p))
		}
	}
}

// What a revocation of an unsigned build must still be: signed by a trusted key,
// about this layer and this manifest, with an identity of the right types.
func TestARevocationOfAnUnsignedBuildIsStillVerified(t *testing.T) {
	r := newEntryRig(t)
	p, other := r.strangers("26.8", olderBuild), r.strangers("26.9", newerBuild)
	keys, err := parseHexKeys([]string{r.trustedHex})
	if err != nil {
		t.Fatal(err)
	}
	sub := subjectOfStatement(nil, p.manifest, p.layer, rigPlatform, "26.8")
	set := func(key string, value any) func(map[string]any) {
		return func(pred map[string]any) { pred[key] = value }
	}
	drop := func(key string) func(map[string]any) { return func(pred map[string]any) { delete(pred, key) } }
	for _, tc := range []struct {
		name   string
		signer ed25519.PrivateKey
		edit   func(map[string]any)
		reason string // "" when it verifies
	}{
		{"as it is", r.trusted, nil, ""},
		{"another fingerprint, os and arch", r.trusted, func(pred map[string]any) {
			maps.Copy(pred, map[string]any{"abi_fingerprint": "sha256:22", "os": "darwin", "arch": "amd64", "abi": float64(1)})
		}, ""},
		{"by an unknown key", r.stranger, nil, "no signature verifies under a trusted key"},
		{"another manifest", r.trusted, set("manifest", string(other.manifest)), "predicate manifest "},
		{"no manifest", r.trusted, drop("manifest"), "predicate manifest "},
		{"an abi that is a string", r.trusted, set("abi", "2"), "predicate abi is not an integer"},
		{"an abi that is a fraction", r.trusted, set("abi", 2.5), "predicate abi is not an integer"},
		{"no abi", r.trusted, drop("abi"), "predicate abi is not an integer"},
		{"a fingerprint that is null", r.trusted, set("abi_fingerprint", nil), "predicate abi_fingerprint is not a string"},
		{"no os", r.trusted, drop("os"), "predicate os is not a string"},
		{"an arch that is a list", r.trusted, set("arch", []string{"arm64"}), "predicate arch is not a string"},
		{"a version that is a number", r.trusted, set("clickhouse_version", 26.8), "predicate clickhouse_version is not a string"},
		{"no build", r.trusted, drop("build"), "predicate build is not a string"},
		{"no advisory", r.trusted, drop("advisory"), "predicate advisory does not name an id and a URL"},
		{"no class", r.trusted, drop("class"), "predicate class is not a string"},
	} {
		got, reason, _ := verifyRevocation(r.revocationWith(p, tc.signer, tc.edit), keys, sub)
		if (got != nil) != (tc.reason == "") || !strings.HasPrefix(reason, tc.reason) {
			t.Errorf("%s: %+v, %q; want %q", tc.name, got, reason, tc.reason)
		}
	}
	// Its subject is the layer the manifest names.
	otherLayer := p
	otherLayer.layer = other.layer
	if got, reason, _ := verifyRevocation(r.revocationWith(otherLayer, r.trusted, nil), keys, sub); got != nil || !strings.HasPrefix(reason, "no subject digest is the build's layer ") {
		t.Errorf("another layer: %+v, %q; want it not to verify", got, reason)
	}
	// Against a signed build the same document still has to name it.
	if got, _, _ := verifyRevocation(r.revocationWith(p, r.trusted, nil), keys, revocationSubject{manifest: p.manifest, layer: p.layer, predicate: p.predicate}); got != nil {
		t.Error("a revocation that names another build verifies against a signed one")
	}
}

// The version and the build a message takes from the revocation are made safe
// to print, as its other strings are, and so is the advisory's build.
func TestARevocationsNamesAreMadeSafeToPrint(t *testing.T) {
	r := newEntryRig(t)
	p := r.strangers("26.8", olderBuild)
	r.revoke(p, r.revocationWith(p, r.trusted, func(pred map[string]any) {
		pred["clickhouse_version"], pred["build"] = "26.8\x1b[31m.7.7", "2026\u202e0807\n"+strings.Repeat("7", 300)
	}))
	_, err := r.ensure("26.8", allowUnsigned)
	build := "20260807" + strings.Repeat("7", GoneFieldMaxBytes-len("20260807")) + "…"
	want := "chtypes: 26.8[31m.7.7 linux-arm64 build " + build + " (manifest "
	var fe *FetchError
	if err == nil || !strings.HasPrefix(err.Error(), want) {
		t.Fatalf("error = %q, want it to start %q", err, want)
	}
	if fe = err.(*FetchError); fe.Revocation == nil || fe.Revocation.Advisories[0].Build != build {
		t.Errorf("the advisory is %+v, want build %q", fe.Revocation, build)
	}
}

// The answer kept for the process is filed by the manifest and by how the call
// judged the build. Both calls are made in one process, in both orders.
func TestSignedAndUnsignedCallsKeepTheirOwnRevocationAnswer(t *testing.T) {
	for _, order := range [][]string{{"signed", "unsigned"}, {"unsigned", "signed"}} {
		r := newEntryRig(t) // forgets every kept outcome, as a new process has none
		p := r.publish("26.8", olderBuild.signedBy(r))
		r.revoke(p, r.revocationWith(p, r.trusted, nil)) // 26.8.7.7 build 20260807.000007, not p's own
		// A cache each, so that no revocation one call stores answers the other.
		caches := map[string]string{"signed": t.TempDir(), "unsigned": t.TempDir()}
		for kind, signer := range map[string]string{"signed": r.trustedID, "unsigned": r.strangerID} {
			r.cache = caches[kind]
			r.plant(r.cache, p, signer)
		}
		for i, kind := range slices.Concat(order, order) {
			r.cache = caches[kind]
			opts := r.opts(func(o *Options) { o.AllowUnsigned = kind == "unsigned" })
			// As a registry open does.
			res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, opts)
			if err != nil || res == nil {
				t.Fatalf("%v, call %d (%s): %+v, %v; want the installed build", order, i+1, kind, res, err)
			}
			warnings, err := CheckInstalled(context.Background(), res, opts)
			switch kind {
			case "unsigned":
				if code, msg := fetchErrorCode(err); code != CodeArtifactRevoked || !strings.Contains(msg, wantUnsignedRevoked(p)) {
					t.Errorf("%v, call %d (unsigned): %v, want CHTYPES_ARTIFACT_REVOKED: %s", order, i+1, err, wantUnsignedRevoked(p))
				}
			case "signed":
				want := []string{"chtypes: revocation "} // the ignored one, said by the check that read it
				if i >= 2 {
					want = nil
				}
				if err != nil || !slices.EqualFunc(warnings, want, strings.HasPrefix) {
					t.Errorf("%v, call %d (signed): %v, %q; want no error and warnings %q", order, i+1, err, warnings, want)
				}
			}
			if got, want := r.requests("referrers/"+string(p.manifest)), min(i+1, 2); got != want {
				t.Errorf("%v, call %d (%s): %d listing requests so far, want %d", order, i+1, kind, got, want)
			}
		}
	}
}
