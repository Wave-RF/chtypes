package ocifetch

// entrytrust.go — an installed entry and the trust policy of the call that
// wants it (docs/guides/fetch-v1.md §1, "The cache"). A record in the cache
// says which key signed the build when it was installed; whether that is good
// enough is each call's own question, answered from that call's own trust
// list. An entry is trusted when its record names a key of that list. Every
// other entry is untrusted, whether its record names no signer or a signer the
// call does not know: the two are one case. An untrusted entry is used only by
// a call that allows unsigned artifacts, and then always with the warning
// TextWarningUnsigned and never with a signer's name.

import (
	"slices"
	"strings"
)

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

// pinned is ro for a call a lock pins, asked for before anything else: a lock
// pins a signed build, so the call gives up its unsigned allowance as a whole.
// Every step then uses trusted builds alone, the install step included, which
// may find an entry another process put in place.
func (ro resolvedOptions) pinned() resolvedOptions {
	ro.allowUnsigned = false
	return ro
}

// unsignedHint ends the refusal of a build none of whose signatures verifies:
// how to use it all the same, on a channel where a call can. A call that writes
// or updates a lock gets none, since a lock never pins an unsigned build.
func (ro resolvedOptions) unsignedHint() string {
	if !ro.ch.overridable || ro.lockWrite || ro.update {
		return ""
	}
	return " (" + TextHintAllowUnsigned + ")"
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
		res.Warnings = slices.DeleteFunc(slices.Clone(warnings), isUnsignedWarning)
		return res
	}
	res.SignedBy, res.Digests.Bundle, res.Digests.BundleManifest = "", "", ""
	res.Warnings = withUnsignedWarning(warnings)
	return res
}

// isUnsignedWarning reports whether w says that a build is used unsigned: the
// text alone, or with the listing that a base refused after it.
func isUnsignedWarning(w string) bool { return strings.HasPrefix(w, TextWarningUnsigned) }

// withUnsignedWarning is warnings, in a slice of its own, saying once that the
// build is used unsigned.
func withUnsignedWarning(warnings []string) []string {
	out := slices.Clone(warnings)
	if slices.ContainsFunc(out, isUnsignedWarning) {
		return out
	}
	return append(out, TextWarningUnsigned)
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
	entry := TextEntryUnknownSigner
	switch {
	case p.noSigner && p.unknownSigner:
		entry = TextEntryBothSigners
	case p.noSigner:
		entry = TextEntryNoSigner
	}
	// One pass over the text, so a slot's name inside a value stays as it is.
	text := strings.NewReplacer("{entry}", entry, "{request}", request, "{platform}", platform).Replace(TextEntryNotUsed)
	return newError(CodeArtifactUntrusted, request, platform, "", nil, "%s", text)
}

// checkEntry is the trust step of the installed-build check, made on signedBy,
// the signer that the record now on disk names. A trusted entry gives nothing, an untrusted one this call may
// use gives the unsigned warning unless res carries it already, and any other
// is CHTYPES_ARTIFACT_UNTRUSTED.
func (ro resolvedOptions) checkEntry(res *Resolved, signedBy string) ([]string, error) {
	switch {
	case ro.trusts(signedBy):
		return nil, nil
	case !ro.allowUnsigned:
		var over passedOver
		over.note(signedBy)
		return nil, over.refusal(res.Request, res.Platform)
	case slices.ContainsFunc(res.Warnings, isUnsignedWarning):
		return nil, nil
	}
	return []string{TextWarningUnsigned}, nil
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
