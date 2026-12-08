package ocifetch

import (
	"errors"
	"slices"
)

// An installed entry and the trust policy of the call that wants it
// (docs/guides/fetch-v1.md section 1, "The cache"). An entry is served to a
// call only if that call's own trust list holds the signer its record names,
// or the call allows unsigned artifacts, which carries the unsigned warning
// every time. A record that names no signer and a record that names a signer
// the call does not trust are one case.

// entryStanding is how a call's trust policy stands toward one installed entry.
type entryStanding int

const (
	// entryTrusted: the record names a signer in the call's trust list.
	entryTrusted entryStanding = iota
	// entryUnverified: it does not, and the call allows unsigned artifacts,
	// so the entry is served with the unsigned warning.
	entryUnverified
	// entryRefused: it does not, and the call does not allow unsigned
	// artifacts, so the entry is not used.
	entryRefused
)

// standing judges an entry whose record names signedBy ("" for no signer).
// pinned is ro for a frozen or locked install. A lock pins a signed bundle,
// so the unsigned allowance never applies to one: a pinned bundle that does
// not verify under the call's trust list is refused, and so is an installed
// entry of the pin whose recorded signer the call does not trust.
func (ro resolvedOptions) pinned() resolvedOptions {
	ro.allowUnsigned = false
	return ro
}

func (ro resolvedOptions) standing(signedBy string) entryStanding {
	if signedBy != "" {
		for _, k := range ro.trustedKeys {
			if keyIDFor(k) == signedBy {
				return entryTrusted
			}
		}
	}
	if ro.allowUnsigned {
		return entryUnverified
	}
	return entryRefused
}

// admit applies the call's policy to res, a result made from an installed
// entry's record. A trusted entry's result is returned as it is. An entry
// served only because the call allows unsigned artifacts names no signer and
// carries the unsigned warning, once. A refused entry gives false.
func (ro resolvedOptions) admit(res *Resolved) (*Resolved, bool) {
	switch ro.standing(res.SignedBy) {
	case entryTrusted:
		return res, true
	case entryUnverified:
		res.SignedBy = ""
		res.Warnings = withUnsignedWarning(res.Warnings)
		return res, true
	}
	return nil, false
}

// withUnsignedWarning is warnings with the unsigned warning in it exactly
// once, in a slice of its own.
func withUnsignedWarning(warnings []string) []string {
	if slices.Contains(warnings, WarningUnsigned) {
		return warnings
	}
	return append(slices.Clone(warnings), WarningUnsigned)
}

// servable is the entries the call's policy serves. Each refused entry that
// satisfies request for platform is noted in over, when over is not nil.
func (ro resolvedOptions) servable(entries []installedEntry, platform, request string, over *passedOver) []installedEntry {
	var out []installedEntry
	for _, e := range entries {
		if ro.standing(e.rec.SignedBy) != entryRefused {
			out = append(out, e)
			continue
		}
		if over != nil && entryMatches(e, platform, request, ro.ch) {
			over.note(e.rec.SignedBy)
		}
	}
	return out
}

// passedOver remembers which kinds of installed entry a call's policy
// refused while the call looked for its answer.
type passedOver struct {
	unsigned  bool // an entry whose record names no signer
	untrusted bool // an entry whose record names a signer the call does not trust
}

func (p *passedOver) note(signedBy string) {
	if signedBy == "" {
		p.unsigned = true
	} else {
		p.untrusted = true
	}
}

func (p passedOver) any() bool { return p.unsigned || p.untrusted }

// detail says which kind of entry was not used.
func (p passedOver) detail() string {
	switch {
	case p.unsigned && p.untrusted:
		return "an entry installed without a signature and an entry whose signer this call does not trust were not used"
	case p.unsigned:
		return "an entry installed without a signature was not used"
	default:
		return "an entry whose signer this call does not trust was not used"
	}
}

// err is the CHTYPES_ARTIFACT_UNTRUSTED a call answers with when the only
// installed entries that satisfy it are ones its policy refused.
func (p passedOver) err(request, platform string) *FetchError {
	e := newError(CodeArtifactUntrusted, request, platform, "", nil,
		"%s, and no other installed artifact satisfies %s for %s", p.detail(), request, platform)
	e.entryNotUsed = true
	return e
}

// checkEntry is check_installed's policy step: the call's trust policy over
// the record of the entry res names. A trusted entry gives nothing; an entry
// served only because the call allows unsigned artifacts gives the unsigned
// warning; a refused entry is CHTYPES_ARTIFACT_UNTRUSTED. An entry whose
// record cannot be read is left to the load that follows.
func (ro resolvedOptions) checkEntry(res *Resolved) ([]string, error) {
	if res == nil || res.Dir == "" {
		return nil, nil
	}
	rec, err := readVerifiedRecord(res.Dir)
	if err != nil {
		return nil, nil
	}
	switch ro.standing(rec.SignedBy) {
	case entryTrusted:
		return nil, nil
	case entryUnverified:
		return []string{WarningUnsigned}, nil
	}
	var over passedOver
	over.note(rec.SignedBy)
	e := newError(CodeArtifactUntrusted, res.Request, res.Platform, "", nil, "%s: %s", over.detail(), res.Dir)
	e.entryNotUsed = true
	return nil, e
}

// EntryNotUsed reports whether err is the CHTYPES_ARTIFACT_UNTRUSTED of a
// cache-only lookup that passed over an installed entry: one installed
// without a signature, or one whose signer the call does not trust. A fetch
// may still answer such a request.
func EntryNotUsed(err error) bool {
	var fe *FetchError
	return errors.As(err, &fe) && fe.entryNotUsed
}
