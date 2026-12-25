package ocifetch

// revocation.go — build-level revocation (docs/guides/fetch-v1.md, "Build-level
// revocation"; public issue #625). A revocation is a signed referrer of a
// platform manifest, read from the listing its signature lookup reads; one that
// verifies refuses the build with CHTYPES_ARTIFACT_REVOKED and is stored in the
// build's cache entry, and one that does not is ignored with one warning. A 410
// whose body's errors[0].detail.revoked is an object is the same code. A status
// that cannot be read fails open with one warning, or in strict mode is the
// transport's error. Generation 2 only (channel.revocation): the v1 contract
// has none of it.
//
// Four paths check, each with its own budget:
//
//   - an install, of a signed build or an unsigned one, reads its revocation
//     candidates from the trust listing it already made (resolveAndInstall),
//     under the retry table;
//   - --frozen reads one listing, warm or cold, under the retry table;
//   - a build already installed and used without a download (a registry open,
//     preload, an ensure that finds it installed) is checked with one attempt
//     per base, no backoff, and one deadline (revocationCheckDeadline) for the
//     whole check, and the process keeps the answer (revocation_kept.go);
//   - --lock and update refuse a revoked build on every platform they pin.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"unicode/utf8"
)

// Advisory is one advisory a revocation names, every string made safe to
// print (the retired message's rule, §2). A signed revocation's carries its
// RevokedAt; a 410's carries the Build it names, newest first.
type Advisory struct {
	ID           string
	URL          string
	Class        string
	Summary      string
	Build        string
	SupersededBy string
	RevokedAt    string
}

// Revocation is what a CHTYPES_ARTIFACT_REVOKED FetchError carries for
// programs. Signed is true for a verified, signed revocation of Manifest,
// whose one advisory it is, and false for a 410's body, which is unsigned,
// names no manifest, and lists one advisory per revoked build.
type Revocation struct {
	Signed     bool
	Manifest   Digest
	Advisories []Advisory
}

// clone is r for one of the calls that share it.
func (r *Revocation) clone() *Revocation {
	if r == nil {
		return nil
	}
	own := *r
	own.Advisories = slices.Clone(r.Advisories)
	return &own
}

// endsCall reports whether err ends the call, so that every loop over bases or
// candidates returns it at once instead of moving on. It is a 410's
// (CHTYPES_SOURCE_RETIRED or, under generation 2, CHTYPES_ARTIFACT_REVOKED),
// which is permanent (§2), or a file registry's whose link leads out of its folder
// (§3, "Checked names").
func endsCall(err error) bool {
	var fe *FetchError
	return errors.As(err, &fe) && (fe.Code == CodeSourceRetired || fe.Code == CodeArtifactRevoked || fe.endsCall)
}

// goneError is the error for a 410: CHTYPES_ARTIFACT_REVOKED when revocation
// is on and the body's errors[0].detail.revoked is an object, else a retired
// repository's.
func goneError(rawURL string, status int, body []byte, revocation bool) *FetchError {
	if revocation {
		if advisories, more, ok := revoked410(body); ok {
			fe := newError(CodeArtifactRevoked, "", "", rawURL, nil, "%s answered %d Gone: %s", rawURL, status, revoked410Text(advisories, more))
			fe.Revocation = &Revocation{Advisories: advisories}
			return fe
		}
	}
	return retiredError(rawURL, status, body)
}

// revoked410 reads a 410 body: ok when it is UTF-8 JSON whose
// errors[0].detail.revoked is an object, with that object's first
// GoneAdvisoriesMax advisories and the number after them. Each field is made
// safe, and one that is absent, not a string, empty once made safe or a lone
// surrogate escape, or a URL of another form than advisoryURL's, is left empty.
// An entry that is not an object, or leaves every field empty, is skipped and
// not counted. A repeated key reads as its last value.
// tests/fixtures/revoked-410/cases.json is the table all four bindings answer
// alike.
func revoked410(body []byte) (advisories []Advisory, more int, ok bool) {
	if !utf8.Valid(body) {
		return nil, 0, false
	}
	var doc map[string]json.RawMessage
	if json.Unmarshal(body, &doc) != nil {
		return nil, 0, false
	}
	var errs []json.RawMessage
	if json.Unmarshal(doc["errors"], &errs) != nil || len(errs) == 0 {
		return nil, 0, false
	}
	var first map[string]json.RawMessage
	if json.Unmarshal(errs[0], &first) != nil {
		return nil, 0, false
	}
	var detail map[string]json.RawMessage
	if json.Unmarshal(first["detail"], &detail) != nil {
		return nil, 0, false
	}
	raw := bytes.TrimSpace(detail["revoked"])
	var revoked map[string]json.RawMessage
	if len(raw) == 0 || raw[0] != '{' || json.Unmarshal(raw, &revoked) != nil {
		return nil, 0, false
	}
	advisories = []Advisory{}
	var entries []json.RawMessage
	if json.Unmarshal(revoked["advisories"], &entries) != nil {
		return advisories, 0, true
	}
	for _, e := range entries {
		e = bytes.TrimSpace(e)
		var obj map[string]json.RawMessage
		if len(e) == 0 || e[0] != '{' || json.Unmarshal(e, &obj) != nil {
			continue
		}
		a := Advisory{
			ID: safeField(obj, "id"), URL: advisoryURL(obj), Class: safeField(obj, "class"),
			Summary: safeField(obj, "summary"), Build: safeField(obj, "build"), SupersededBy: safeField(obj, "superseded_by"),
		}
		if a == (Advisory{}) {
			continue
		}
		if len(advisories) == GoneAdvisoriesMax {
			more++
			continue
		}
		advisories = append(advisories, a)
	}
	return advisories, more, true
}

// advisoryURL is a 410 advisory's URL, made safe to print, when it is https,
// names a host, and has no user information and no query; "" otherwise.
func advisoryURL(obj map[string]json.RawMessage) string {
	text, _ := jsonText(bytes.TrimSpace(obj["url"]))
	u, why := parseHTTPURL(text)
	if why != "" || u.Scheme != "https" || u.RawQuery != "" || u.ForceQuery {
		return ""
	}
	return safeField(obj, "url")
}

// safeField is obj[key] when it is a JSON string with no lone surrogate
// escape, made safe to print; "" otherwise.
func safeField(obj map[string]json.RawMessage, key string) string {
	raw := bytes.TrimSpace(obj[key])
	if len(raw) == 0 || raw[0] != '"' || hasLoneSurrogateEscape(raw) {
		return ""
	}
	var s string
	if json.Unmarshal(raw, &s) != nil {
		return ""
	}
	return sanitizeRetiredMessage(s)
}

// revoked410Text is what follows "<url> answered 410 Gone: ".
func revoked410Text(advisories []Advisory, more int) string {
	var parts []string
	for _, a := range advisories {
		if t := advisoryText(a); t != "" {
			parts = append(parts, t)
		}
	}
	if len(parts) == 0 {
		return "revoked, and the registry names no advisory"
	}
	if more > 0 {
		parts = append(parts, fmt.Sprintf("and %d more", more))
	}
	return "revoked: " + strings.Join(parts, "; ")
}

// advisoryText is one 410 advisory: "<id> <url> (<class>) build <build>,
// superseded by build <superseded_by>: <summary>", a part whose field is
// empty left out with the separator before it, and the first part present
// taking none.
func advisoryText(a Advisory) string {
	var s string
	join := func(sep, part string) {
		if s != "" {
			s += sep
		}
		s += part
	}
	for _, p := range []string{a.ID, a.URL} {
		if p != "" {
			join(" ", p)
		}
	}
	if a.Class != "" {
		join(" ", "("+a.Class+")")
	}
	if a.Build != "" {
		join(" ", "build "+a.Build)
	}
	if a.SupersededBy != "" {
		join(", ", "superseded by build "+a.SupersededBy)
	}
	if a.Summary != "" {
		join(": ", a.Summary)
	}
	return s
}

// referrerListing is one platform manifest's referrers listing: the first
// answer that names a signature referrer (the referrers API on the bases in
// order, then the fallback tag), its signature and revocation referrers, and the
// bases that were skipped before it.
type referrerListing struct {
	found       bool
	signatures  []Descriptor
	revocations []Descriptor
	// decided is the base whose listing this is, "" when none is found.
	decided string
	// skipped are the bases, in the order they are configured, that were asked
	// before the listing that decides was found and gave none that can be read:
	// nobody knows what they list. A 404, and an index that names no signature,
	// are answers. failure is why: the first failure that is not temporary, else
	// the last one; nil when no base was skipped.
	skipped []string
	failure error
	// unread is why the signature lookup over this listing, when no signature
	// verified, cannot say that none does: the first thing it asked for that no
	// base answered, a step of the listing (the referrers API stays unread
	// whatever the fallback tag then names) or one of signatures (set by the
	// lookup that fetches them). nil when everything was answered. A 404 is an
	// answer, and so is an index that names no signature, so a mirror that has
	// none to show is one, whatever another base does.
	unread error
	// refused ends the text that says that no signature verified, when a base
	// answered a request for the listing 401 or 403: the first one's URL and
	// status. "" otherwise.
	refused string
}

// missed notes that one of l's signatures could not be had, with err: it is
// unread unless a base answered for it.
func (l *referrerListing) missed(err error) {
	var fe *FetchError
	answered := errors.As(err, &fe) && fe.answered
	if !answered && l.unread == nil {
		l.unread = err
	}
}

// readListing reads subject's listing exactly as the signature lookup does
// (§4): the first one that names a signature (namesSignature), from the
// referrers API of every base in order and then from the fallback tag of every
// base. single makes one attempt per request, with no backoff: the
// installed-build check's budget. Its error is only ever a 410's.
func (s *session) readListing(ctx context.Context, bases []string, subject Digest, single bool) (*referrerListing, error) {
	l := &referrerListing{}
	for _, step := range []struct{ suffix, accept string }{
		// The referrers API is not a manifests/<ref> GET, so it sends no Accept.
		{"referrers/" + string(subject), ""},
		{"manifests/" + fallbackTag(subject), manifestAccept},
	} {
		idx, err := s.listingIndex(ctx, bases, step.suffix, step.accept, single, l)
		if err != nil {
			return nil, err
		}
		if idx == nil {
			continue
		}
		l.found = true
		l.signatures = capReferrers(appendMatchingArtifactType(nil, idx, MediaTypeBundle))
		l.revocations = capReferrers(appendMatchingArtifactType(nil, idx, RevocationArtifactType))
		return l, nil
	}
	return l, nil
}

func capReferrers(d []Descriptor) []Descriptor {
	if len(d) > MaxReferrers {
		return d[:MaxReferrers]
	}
	return d
}

// namesSignature reports whether idx has an entry that can be read as a
// signature: of its artifactType, named by a sha256 digest. Whether what is
// behind the entry verifies is not asked here.
func namesSignature(idx *ReferrersIndex) bool {
	return slices.ContainsFunc(appendMatchingArtifactType(nil, idx, MediaTypeBundle), func(d Descriptor) bool { return d.Digest.Valid() })
}

// firstLasting is the failure to report of two, in the order they came: the
// first that is not temporary, else the last. nil is none.
func firstLasting(kept, next error) error {
	if next == nil || (kept != nil && !temporary(kept)) {
		return kept
	}
	return next
}

// listingIndex is one step of readListing: the first index, over the bases in
// order, that names a signature, or nil when no base's does. One that names
// none is that base's answer and no reason to stop, whatever else it names: the
// next base may serve the signature. It records on l which bases did not answer
// before that, and why, and that none did.
func (s *session) listingIndex(ctx context.Context, bases []string, suffix, accept string, single bool, l *referrerListing) (*ReferrersIndex, error) {
	var (
		idx      *ReferrersIndex
		gone     error
		answered bool                        // by a 404, or by an index that names no signature
		failures = make([]error, len(bases)) // why each base did not
	)
	s.overBases(ctx, bases, single, func(i int, base string) (bool, error) {
		failures[i] = nil
		result, err := s.ask(ctx, base, suffix, requestOptions{maxBytes: ManifestMaxBytes, accept: accept, single: single})
		if endsCall(err) {
			gone = err
			return true, nil
		}
		if err != nil {
			failures[i] = err
			return false, err
		}
		switch result.status {
		case http.StatusOK:
		case http.StatusNotFound:
			answered = true
			return false, nil
		case http.StatusUnauthorized, http.StatusForbidden:
			failures[i] = refusedByHost(result)
			if l.refused == "" {
				l.refused = fmt.Sprintf("; the signature listing at %s answered %d", result.url, result.status)
			}
			return false, nil
		default:
			failures[i] = newError(CodeSourceUnreachable, "", "", result.url, nil, "%s returned unexpected status %d", result.url, result.status)
			return false, nil
		}
		var read *ReferrersIndex
		uerr := strictUnmarshal(result.body, &read)
		if uerr == nil && read == nil {
			uerr = errors.New("null")
		}
		if uerr != nil {
			failures[i] = newError(CodeSourceUnreachable, "", "", result.url, uerr, "%s is not a referrers listing: %v", result.url, uerr)
			return false, nil
		}
		if !namesSignature(read) {
			answered = true
			return false, nil
		}
		idx, l.decided = read, base
		clear(failures[i+1:]) // a base after the one that decides is not skipped
		return true, nil
	})
	if gone != nil {
		return nil, gone
	}
	var failure error
	for _, err := range failures {
		failure = firstLasting(failure, err)
	}
	if err := unresolvedAmong(failures); err != nil {
		failure = err
	}
	l.failure = firstLasting(l.failure, failure)
	l.skip(bases, failures)
	if idx == nil && !answered && l.unread == nil {
		l.unread = failure
	}
	return idx, nil
}

// skip adds the bases that failures says gave no listing to l.skipped, which
// stays in the order of bases.
func (l *referrerListing) skip(bases []string, failures []error) {
	was := l.skipped
	l.skipped = nil
	for i, b := range bases {
		if failures[i] != nil || slices.Contains(was, b) {
			l.skipped = append(l.skipped, b)
		}
	}
}

// notChecked is why l, in which no valid revocation was found, does not say that
// there is none: no listing was found, or a base was skipped before it. nil when
// it does say so. A base that is itself among the skipped, because its referrers
// API gave no listing and its fallback tag decided, can be put in no better
// place, so the failure alone is the cause.
func (l *referrerListing) notChecked() error {
	skipped := printableBases(l.skipped)
	switch {
	case !l.found && l.failure == nil:
		return errors.New("the listing names no signature")
	case !l.found:
		return fmt.Errorf("%s could not be asked for its listing: %w", skipped, l.failure)
	case len(l.skipped) == 0:
		return nil
	case slices.Contains(l.skipped, l.decided):
		return l.failure
	}
	decided := printableURL(l.decided)
	return fmt.Errorf("%s gave no listing, and %s, asked after it, shows no valid revocation; try again, take %s out of the list, or put %s first: %w",
		skipped, decided, skipped, decided, l.failure)
}

// printableBases are bases as a message names them.
func printableBases(bases []string) string {
	shown := make([]string, 0, len(bases))
	for _, b := range bases {
		shown = append(shown, printableURL(b))
	}
	return strings.Join(shown, ", ")
}

// revocationSubject is the build a check concerns: its own digests and signed
// predicate, and its installed entry (dir) when it has one, writable when that
// entry is in the user cache. Of an unsigned build only the two digests count:
// nobody this call trusts signed its document, so no revocation is compared
// with it.
type revocationSubject struct {
	unsigned  bool // no signature this call trusts covers the build
	manifest  Digest
	layer     Digest
	predicate map[string]any
	platform  string
	request   string
	dir       string
	writable  bool
}

// subjectOf is the subject an installed build's Resolved names. Whether it is
// signed is this call's own question: a Resolved made of a record as it is
// (verify) may name a signer the call does not trust.
func subjectOf(ro resolvedOptions, res *Resolved) revocationSubject {
	return revocationSubject{
		unsigned: !ro.trusts(res.SignedBy),
		manifest: res.Digests.Manifest, layer: res.Digests.Layer, predicate: res.Predicate,
		platform: res.Platform, request: res.Request,
		dir: res.Dir, writable: res.Dir != "" && underDir(ro.cacheDir, res.Dir),
	}
}

// subjectOfStatement is the subject of a build not yet installed: the signed
// statement verified for it, nil when none was.
func subjectOfStatement(stmt *verifiedStatement, manifest, layer Digest, platform, request string) revocationSubject {
	if stmt == nil {
		return revocationSubject{unsigned: true, manifest: manifest, layer: layer, platform: platform, request: request}
	}
	return revocationSubject{manifest: manifest, layer: layer, predicate: stmt.Statement.Predicate, platform: platform, request: request}
}

func underDir(root, dir string) bool {
	rel, err := filepath.Rel(root, dir)
	return err == nil && rel != "." && !strings.HasPrefix(rel, "..")
}

// verifyRevocation checks one revocation bundle against sub (the guide's five
// rules): the signature under keys, the statement and predicate types, the
// subject and manifest, the build's identity, and the advisory's shape. For an
// unsigned build the fourth rule asks only that the revocation names an identity
// of the right types. It returns what was found, or nil and why it does not
// verify. A statement a trusted key signed that repeats a key is neither: it is
// err, and no answer (docs/guides/fetch-v1.md §4). So is a check that could not be
// made (cannotVerify).
func verifyRevocation(body []byte, keys []trustedKey, sub revocationSubject) (f *found, reason string, err error) {
	vr, err := verifyBundle(body, keys)
	switch {
	case repeatsKey(err) || cannotVerify(err):
		return nil, "", err
	case err != nil:
		return nil, err.Error(), nil
	case vr.unreadable:
		return nil, "its bundle could not be read", nil
	case !vr.verified:
		return nil, "no signature verifies under a trusted key", nil
	}
	f, reason = readRevocation(body, vr.statement, sub)
	return f, reason, nil
}

// revocationIdentity are the strings of a signed build's predicate, beside its
// abi, that a revocation must repeat. The key a check's answer is kept under
// holds each of them (answerKey).
var revocationIdentity = []string{"abi_fingerprint", "os", "arch", "clickhouse_version", "build"}

// readRevocation is verifyRevocation once a trusted key's signature over st is
// known: its rules two to five.
func readRevocation(body []byte, st *Statement, sub revocationSubject) (*found, string) {
	if st.Type != StatementType {
		return nil, fmt.Sprintf("statement _type is %s, expected %q", printableSigned("_type", st.Type), StatementType)
	}
	if st.PredicateType != PredicateTypeRevocation {
		return nil, fmt.Sprintf("predicateType is %s, expected %q", printableSigned("predicateType", st.PredicateType), PredicateTypeRevocation)
	}
	if !subjectMatchesLayer(st.Subject, sub.layer) {
		return nil, fmt.Sprintf("no subject digest is the build's layer %s", sub.layer)
	}
	pred := st.Predicate
	if m, _ := pred["manifest"].(string); Digest(m) != sub.manifest {
		return nil, fmt.Sprintf("predicate manifest is %s, not the build's %s", printableSigned("manifest", pred["manifest"]), sub.manifest)
	}
	got, okGot := asInt(pred["abi"])
	if want, okWant := asInt(sub.predicate["abi"]); !sub.unsigned && (!okGot || !okWant || got != want) {
		return nil, fmt.Sprintf("predicate abi is %s, not the build's %s", printableSigned("abi", pred["abi"]), printableSigned("abi", sub.predicate["abi"]))
	}
	if !okGot {
		return nil, "predicate abi is not an integer"
	}
	for _, f := range revocationIdentity {
		g, gok := pred[f].(string)
		if w, wok := sub.predicate[f].(string); !sub.unsigned && (!gok || !wok || g != w) {
			return nil, fmt.Sprintf("predicate %s is %s, not the build's %s", f, printableSigned(f, pred[f]), printableSigned(f, sub.predicate[f]))
		}
		if !gok {
			return nil, fmt.Sprintf("predicate %s is not a string", f)
		}
	}
	adv, _ := pred["advisory"].(map[string]any)
	id, _ := adv["id"].(string)
	u, _ := adv["url"].(string)
	if id == "" || u == "" {
		return nil, "predicate advisory does not name an id and a URL"
	}
	strs := map[string]string{}
	for _, f := range []string{"class", "summary", "superseded_by", "revoked_at"} {
		v, ok := pred[f].(string)
		if !ok {
			return nil, fmt.Sprintf("predicate %s is not a string", f)
		}
		strs[f] = v
	}
	rev := &Revocation{Signed: true, Manifest: sub.manifest, Advisories: []Advisory{{
		ID: sanitizeRetiredMessage(id), URL: sanitizeRetiredMessage(u), Class: sanitizeRetiredMessage(strs["class"]),
		Summary: sanitizeRetiredMessage(strs["summary"]), Build: sanitizeRetiredMessage(stringPredicate(pred, "build")),
		SupersededBy: sanitizeRetiredMessage(strs["superseded_by"]), RevokedAt: sanitizeRetiredMessage(strs["revoked_at"]),
	}}}
	return &found{bundle: body, rev: rev, version: sanitizeRetiredMessage(stringPredicate(pred, "clickhouse_version"))}, ""
}

// revokedText is the guide's message for a verified revocation: "<version>
// <platform> build <build> (manifest <digest>) is revoked: <id> <url>
// (<class>); superseded by build <superseded_by>: <summary>", a part whose
// field is empty left out. The version and the build are the revocation's own:
// a signed build's are the same, and an unsigned build's are nobody's word.
func revokedText(sub revocationSubject, f *found) string {
	a := f.rev.Advisories[0]
	msg := fmt.Sprintf("%s %s build %s (manifest %s) is revoked: %s %s", f.version, sub.platform, a.Build, sub.manifest, a.ID, a.URL)
	if a.Class != "" {
		msg += " (" + a.Class + ")"
	}
	if a.SupersededBy != "" {
		msg += "; superseded by build " + a.SupersededBy
	}
	if a.Summary != "" {
		msg += ": " + a.Summary
	}
	return msg
}

// revokedError is CHTYPES_ARTIFACT_REVOKED for sub, with a copy of what f says.
func revokedError(sub revocationSubject, f *found, source string) error {
	fe := newError(CodeArtifactRevoked, sub.request, sub.platform, source, nil, "%s", revokedText(sub, f))
	fe.Revocation = f.rev.clone()
	return fe
}

// found is one verified revocation: the bundle, for the stored record, what it
// says, and the version it names, made safe to print.
type found struct {
	bundle  []byte
	rev     *Revocation
	version string
}

// revocationOutcome is what one check learned: a verified revocation, or one no
// call goes past, the warnings for the candidates it ignored, and, when it could
// not read the status, why. Calls may share one, so it names no request.
type revocationOutcome struct {
	verified *found
	corrupt  *corruptStatement
	warnings []string
	unread   error
}

// corruptStatement is a revocation, named by where it was read, that a trusted
// key signed and that repeats a key.
type corruptStatement struct {
	name  string
	cause error
}

// errorFor is the error of the call that asked for sub.
func (c *corruptStatement) errorFor(sub revocationSubject) error {
	return newError(CodeArtifactCorrupt, sub.request, sub.platform, "", c.cause, "revocation %s for manifest %s: %v", c.name, sub.manifest, c.cause)
}

// checkCandidates fetches and verifies each revocation candidate in turn; the
// first that verifies, or that no call goes past, is the answer. One is ignored,
// with a warning, only when its bytes are those its digests name and are no
// revocation of sub: any other could not be read, and what it says is unknown.
// The error is a 410's, or that no signature can be checked.
func (s *session) checkCandidates(ctx context.Context, bases []string, cands []Descriptor, sub revocationSubject, keys []trustedKey, single bool) (revocationOutcome, error) {
	var out revocationOutcome
	var failure error
	for _, cand := range cands {
		body, _, _, err := s.fetchReferrerContentWith(ctx, bases, cand, "", requestOptions{maxBytes: BundleMaxBytes, single: single, signature: true})
		if endsCall(err) {
			return out, err
		}
		var fe *FetchError
		if err != nil && !(errors.As(err, &fe) && fe.Code == CodeArtifactCorrupt && fe.answered) {
			if failure == nil || temporary(failure) {
				failure = err
				out.unread = fmt.Errorf("revocation %s could not be read: %w", printableDigest(cand.Digest), err)
			}
			continue
		}
		var reason string
		if unread := noObject(err); unread != nil {
			reason = fmt.Sprintf("its manifest could not be read: %v", unread)
		} else if err != nil {
			reason = err.Error()
		} else {
			if out.verified, reason, err = verifyRevocation(body, keys, sub); cannotVerify(err) {
				return out, err
			} else if err != nil {
				out.corrupt = &corruptStatement{name: string(cand.Digest), cause: err}
				return out, nil
			}
		}
		if out.verified != nil {
			return out, nil
		}
		out.warnings = append(out.warnings, fmt.Sprintf("chtypes: revocation %s for manifest %s does not verify and is ignored: %s", printableDigest(cand.Digest), sub.manifest, reason))
	}
	return out, nil
}

// checkListing is one network check of sub: its listing, then its
// candidates.
func (s *session) checkListing(ctx context.Context, ro resolvedOptions, sub revocationSubject, single bool) (revocationOutcome, error) {
	l, err := s.readListing(ctx, ro.bases, sub.manifest, single)
	if err != nil {
		return revocationOutcome{}, err
	}
	return s.checkReadListing(ctx, ro, l, sub, single)
}

// checkReadListing is checkListing over the listing of sub already read, l. With
// no revocation that verifies, the status is unread when a candidate could not
// be read, or when l does not say that there is none (notChecked). single is the
// installed-build check, whose context is its own: its deadline leaves the status
// unread. Any other caller's context is the call's, and its end the call's error.
func (s *session) checkReadListing(ctx context.Context, ro resolvedOptions, l *referrerListing, sub revocationSubject, single bool) (revocationOutcome, error) {
	out, err := s.checkCandidates(ctx, ro.bases, l.revocations, sub, ro.trustedKeys, single)
	if err != nil || out.verified != nil || out.corrupt != nil {
		return out, err
	}
	if !single {
		if err := revocationUnread(ctx, sub); err != nil {
			return out, err
		}
	}
	if out.unread == nil {
		out.unread = l.notChecked()
	}
	return out, nil
}

// revocationUnread is the error of a call that ended while it asked for sub's
// revocation status, nil while it has not ended.
func revocationUnread(ctx context.Context, sub revocationSubject) error {
	return callEnded(ctx, sub.request, sub.platform, "the revocation status of manifest %s was not read", sub.manifest)
}

// notCheckedText is the guide's fail-open warning, without the "chtypes: "
// every warning starts with: "revocation status not checked for manifest
// <digest> (bases: <base>, <base>): <cause>".
func notCheckedText(sub revocationSubject, bases []string, cause error) string {
	return fmt.Sprintf("revocation status not checked for manifest %s (bases: %s): %v", sub.manifest, printableBases(bases), cause)
}

// settle turns an outcome into the call's own answer: a verified revocation is
// stored in an installed, writable entry (unless store is false) and refuses
// the build, or with AllowRevoked becomes one warning; an unread status is one
// warning, or in strict mode the transport's error; a corrupt statement is the
// call's error in every mode.
func (ro resolvedOptions) settle(sub revocationSubject, out revocationOutcome, source string, store bool) ([]string, error) {
	warnings := slices.Clone(out.warnings)
	if out.corrupt != nil {
		return warnings, out.corrupt.errorFor(sub)
	}
	if out.verified != nil {
		if store && sub.writable {
			_ = writeRevocationRecord(sub.dir, out.verified.bundle) // a read-only cache still refuses, for this call and those the kept answer serves
		}
		text := revokedText(sub, out.verified)
		if ro.allowRevoked {
			return append(warnings, "chtypes: allowing a revoked build: "+text), nil
		}
		return warnings, revokedError(sub, out.verified, source)
	}
	if out.unread != nil {
		text := notCheckedText(sub, ro.bases, out.unread)
		if ro.requireRevocationCheck {
			code := CodeSourceUnreachable
			var fe *FetchError
			if errors.As(out.unread, &fe) && (fe.Code == CodeSourceUnauthorized || fe.Code == CodeSourceForbidden) {
				code = fe.Code
			}
			return warnings, newError(code, sub.request, sub.platform, "", out.unread, "%s", text)
		}
		return append(warnings, "chtypes: "+text), nil
	}
	return warnings, nil
}

// writeRevocationRecord stores a verified revocation's bundle, byte for byte,
// in an installed build's entry: a temporary file, then a rename.
func writeRevocationRecord(dir string, bundle []byte) error {
	dest := filepath.Join(dir, CacheRevocationRecord)
	if b, err := os.ReadFile(dest); err == nil && bytes.Equal(b, bundle) {
		return nil
	}
	return writeFileAtomic(dir, dest, bundle)
}

// storedRevocation is the one reader of stored revocations: it looks for
// sub's, a revocation.json at sub's manifest, in the entry that answers, then
// in every other root searched, in order, and the first that verifies is the
// answer. A revocation another root holds counts as much as the entry's own: a
// system directory may know that a build the cache holds is revoked. Each is
// verified against sub, the answering build's own statement, never against the
// record that lies beside the revocation, which may name another build.
// ignored holds one warning for each that does not verify, and err is that of a
// statement no call goes past (verifyRevocation).
func (ro resolvedOptions) storedRevocation(sub revocationSubject) (stored *found, ignored []string, err error) {
	dirs := []string{sub.dir}
	for _, root := range ro.searchDirs() {
		dirs = append(dirs, newLayout(root, true).unpackedDir(sub.manifest))
	}
	seen := map[string]bool{"": true} // a build not installed yet has no entry of its own
	for _, dir := range dirs {
		if seen[dir] {
			continue
		}
		seen[dir] = true
		path := filepath.Join(dir, CacheRevocationRecord)
		body, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		f, reason, err := verifyRevocation(body, ro.trustedKeys, sub)
		if cannotVerify(err) {
			return nil, ignored, err
		}
		if err != nil {
			return nil, ignored, (&corruptStatement{name: "record " + path, cause: err}).errorFor(sub)
		}
		if f != nil {
			return f, ignored, nil
		}
		ignored = append(ignored, fmt.Sprintf("chtypes: revocation record %s for manifest %s does not verify and is ignored: %s", path, sub.manifest, reason))
	}
	return nil, ignored, nil
}

// checkStored judges sub by its stored revocation: one that verifies decides
// the call (decided true); each that does not is a warning, and the call goes
// on.
func (ro resolvedOptions) checkStored(sub revocationSubject) (warnings []string, decided bool, err error) {
	stored, ignored, err := ro.storedRevocation(sub)
	if err != nil || stored == nil {
		return ignored, err != nil, err
	}
	warnings, err = ro.settle(sub, revocationOutcome{verified: stored, warnings: ignored}, "", false)
	return warnings, true, err
}

// checkInstall judges a build, signed or not, whose layer is not requested yet:
// by its stored revocation, so a build the cache or a system directory knows is
// revoked is not installed because the registry does not say so, and with none
// by what look reads of the registry's listing. pending is the listing's
// revocation an override let the call go past, to be stored beside the build.
func (ro resolvedOptions) checkInstall(sub revocationSubject, source string, look func() (revocationOutcome, error)) (pending *found, warnings []string, err error) {
	warnings, decided, err := ro.checkStored(sub)
	if decided || err != nil {
		return nil, warnings, err
	}
	out, err := look()
	if err != nil {
		return nil, warnings, err
	}
	w, err := ro.settle(sub, out, source, false)
	return out.verified, append(warnings, w...), err
}

// revokedUntrusted is CHTYPES_ARTIFACT_REVOKED for a build the call refuses,
// because no signature covers it or because that could not be read, when a stored
// revocation of it, or one in the listing already read, l, verifies: that a
// trusted key revoked the build is what its user needs to know. nil for every
// other build, whose refusal stays as it is, whatever kept a revocation from
// being read; and nil with AllowRevoked, which says nothing of trust. A call that
// ends while the revocation is asked for has that end for its error: what it was
// about to learn is unknown.
func (s *session) revokedUntrusted(ctx context.Context, ro resolvedOptions, l *referrerListing, sub revocationSubject, source string) error {
	if l == nil || !ro.ch.revocation || ro.allowRevoked || ctx.Err() != nil {
		return nil
	}
	f, _, err := ro.storedRevocation(sub)
	if cannotVerify(err) {
		return err
	}
	if err != nil {
		return nil
	}
	if f == nil {
		out, err := s.checkCandidates(ctx, ro.bases, l.revocations, sub, ro.trustedKeys, false)
		if cannotVerify(err) {
			return err
		}
		if err != nil {
			return nil
		}
		if out.verified == nil {
			return revocationUnread(ctx, sub)
		}
		f = out.verified
	}
	return revokedError(sub, f, source)
}

// checkInstalledStored is the check every call that answers from the cache
// with no request makes (--offline, --frozen --offline): the stored record.
func checkInstalledStored(ro resolvedOptions, res *Resolved) error {
	if !ro.ch.revocation || res == nil {
		return nil
	}
	w, _, err := ro.checkStored(subjectOf(ro, res))
	res.Warnings = append(res.Warnings, w...)
	return err
}

// checkFrozenInstalled is --frozen's check of the build installed under its
// pin: the stored record, then one listing under the retry table. A build that is
// not there when they have been read is CHTYPES_ARTIFACT_MISSING.
func (s *session) checkFrozenInstalled(ctx context.Context, ro resolvedOptions, res *Resolved) error {
	if !ro.ch.revocation {
		return nil
	}
	sub := subjectOf(ro, res)
	w, decided, err := ro.checkStored(sub)
	res.addWarnings(w)
	if decided || err != nil {
		return err
	}
	out, err := s.checkListing(ctx, ro, sub, false)
	if err != nil {
		return err
	}
	w, err = ro.settle(sub, out, "", true)
	res.addWarnings(w)
	if err != nil {
		return err
	}
	_, err = installedRecord(res)
	return err
}

// CheckInstalled is the check a registry makes after ResolveInstalled answers
// and before it loads the build (docs/guides/fetch-v1.md §9,
// "check_installed"). It judges the build by the record its entry holds now: one
// that is gone, unreadable or of another manifest is CHTYPES_ARTIFACT_MISSING.
// First the trust policy (checkEntry): an entry this call does not use is
// CHTYPES_ARTIFACT_UNTRUSTED. Then the revocation: the stored record and, unless
// offline, the answer the process keeps or a check of the registry
// (revocation_kept.go). It returns the warnings the open prints beside
// res.Warnings, or CHTYPES_ARTIFACT_REVOKED, or in strict mode the transport's
// error. The v1 contract has the trust policy alone.
func CheckInstalled(ctx context.Context, res *Resolved, opts *Options) ([]string, error) {
	ro, err := resolveOptions(opts)
	if err != nil {
		return nil, err
	}
	s := newSession(ro)
	warnings, err := s.checkInstalled(ctx, ro, res)
	return append(warnings, s.client.warnings...), cacheIOError(err, ro.cacheDir)
}
