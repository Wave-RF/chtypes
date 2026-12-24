package ocifetch

// entrytrust.go — an installed entry and the trust policy of the call that
// wants it (docs/guides/fetch-v1.md §1, "The cache"). A record in the cache
// says which key signed the build when it was installed; whether that is good
// enough is each call's own question, answered from that call's own trust
// list. An entry is trusted when its record names a key of that list. Every
// other entry is untrusted, whether its record names no signer or a signer the
// call does not know: the two are one case. An untrusted entry is used only by
// a call that allows unsigned artifacts, and then always with warning
// warnUnsignedReferrer and never with a signer's name.

import "slices"

// trusts reports whether signedBy, the signer a record names ("" for none), is
// a key of this call's trust list.
func (ro resolvedOptions) trusts(signedBy string) bool {
	if signedBy == "" {
		return false
	}
	for _, k := range ro.trustedKeys {
		if keyIDFor(k) == signedBy {
			return true
		}
	}
	return false
}

// admits reports whether this call may use an entry whose record names
// signedBy: a trusted one always, any other only when the call allows unsigned
// artifacts.
func (ro resolvedOptions) admits(signedBy string) bool {
	return ro.trusts(signedBy) || ro.allowUnsigned
}

// splitByTrust sorts entries into those this call trusts and the others.
func (ro resolvedOptions) splitByTrust(entries []installedEntry) (trusted, untrusted []installedEntry) {
	for _, e := range entries {
		if ro.trusts(e.rec.SignedBy) {
			trusted = append(trusted, e)
		} else {
			untrusted = append(untrusted, e)
		}
	}
	return trusted, untrusted
}

// atLeastAsTrusted reports whether a build signed by a may stand in the place
// of one signed by b: a is trusted, or b is not. It is the one comparison
// behind keeping a newer install over the registry's build, behind a build
// superseding another in a prune, and behind the install step keeping the
// entry already in place.
func (ro resolvedOptions) atLeastAsTrusted(a, b string) bool {
	return ro.trusts(a) || !ro.trusts(b)
}

// serve is the Resolved an installed entry answers this call with. A trusted
// entry answers as its record says. An untrusted one, which only a call that
// allows unsigned artifacts gets, names no signer and no bundle, even if its
// record does, and carries the unsigned warning exactly once. list and verify
// report records as they are and use recordToResolved.
func (ro resolvedOptions) serve(rec *verifiedRecord, dir, platform, request string, indexDigest Digest, already bool, source string, warnings []string) *Resolved {
	res := recordToResolved(rec, dir, platform, request, indexDigest, already, source, nil)
	if ro.trusts(rec.SignedBy) {
		// Nothing unsigned is used, whatever the registry's own build was.
		res.Warnings = slices.DeleteFunc(slices.Clone(warnings), func(w string) bool { return w == warnUnsignedReferrer })
		return res
	}
	res.SignedBy, res.Digests.Bundle, res.Digests.BundleManifest = "", "", ""
	res.Warnings = withUnsignedWarning(warnings)
	return res
}

// withUnsignedWarning is warnings, in a slice of its own, saying once that the
// build is used unsigned. An unsigned install of a locked build says so in its
// own words (warnUnsignedLocked), which stand.
func withUnsignedWarning(warnings []string) []string {
	out := slices.Clone(warnings)
	if slices.Contains(out, warnUnsignedReferrer) || slices.Contains(out, warnUnsignedLocked) {
		return out
	}
	return append(out, warnUnsignedReferrer)
}

// passedOver remembers which kinds of installed entry a call found for its
// request and did not use.
type passedOver struct {
	noSigner      bool // a record that names no signer
	unknownSigner bool // a record that names a signer the call does not trust
}

func (p *passedOver) note(signedBy string) {
	if signedBy == "" {
		p.noSigner = true
	} else {
		p.unknownSigner = true
	}
}

func (p passedOver) any() bool { return p.noSigner || p.unknownSigner }

// refusal is the CHTYPES_ARTIFACT_UNTRUSTED of a call whose request only
// entries it does not use could have answered.
func (p passedOver) refusal(request, platform string) *FetchError {
	what := "an entry whose signer this call does not trust was not used"
	switch {
	case p.noSigner && p.unknownSigner:
		what = "an entry installed without a signature and an entry whose signer this call does not trust were not used"
	case p.noSigner:
		what = "an entry installed without a signature was not used"
	}
	return newError(CodeArtifactUntrusted, request, platform, "", nil,
		"%s, and no other installed artifact satisfies %s for %s", what, request, platform)
}

// checkEntry is the trust step of CheckInstalled, made on the record now on
// disk where res says the build is (a record that cannot be read leaves res's
// own signer). A trusted entry gives nothing, an untrusted one this call may
// use gives the unsigned warning unless res carries it already, and any other
// is CHTYPES_ARTIFACT_UNTRUSTED.
func (ro resolvedOptions) checkEntry(res *Resolved) ([]string, error) {
	signedBy := res.SignedBy
	if res.Dir != "" {
		if rec, err := readVerifiedRecord(res.Dir); err == nil {
			signedBy = rec.SignedBy
		}
	}
	switch {
	case ro.trusts(signedBy):
		return nil, nil
	case !ro.allowUnsigned:
		var over passedOver
		over.note(signedBy)
		return nil, over.refusal(res.Request, res.Platform)
	case slices.Contains(res.Warnings, warnUnsignedReferrer):
		return nil, nil
	}
	return []string{warnUnsignedReferrer}, nil
}

// checkLockable is --lock's refusal, on the platform the call resolves, of a
// build no trusted signature covers. It asks whether signedBy is trusted, not
// whether a bundle is there to pin: a build signed by a key this call does not
// know has a bundle too. It is asked before the layer is requested, and no
// lock is written after it refuses.
func (ro resolvedOptions) checkLockable(signedBy string, req Request, platform Platform) error {
	if !ro.lockWrite || ro.trusts(signedBy) {
		return nil
	}
	return newError(CodeArtifactUntrusted, req.Spelling, platform.Key, "", nil,
		"--lock: no trusted signature covers the build for %s, and a lock never pins an unsigned build", platform.Key)
}
