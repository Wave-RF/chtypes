package ocifetch

// oci.go — resolve (docs/guides/fetch-v1.md §3): the OCI index and manifest
// shapes this package reads, base-URL construction per transport, the
// tag/digest 404 policies (§7, constants_gen.go's Digest404Policy and
// Tag404Policy), and the version-spelling rules (§3, constants_gen.go's
// SpellingRegex/SpellingRefuseHintRegex).

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"strings"
	"time"
)

// Digest is a content digest in OCI's "sha256:<64 lowercase hex>" form.
type Digest string

// Valid reports whether d has the exact "sha256:<64 hex>" shape.
func (d Digest) Valid() bool { return digestForm.MatchString(string(d)) }

// Hex returns the 64 hex characters after "sha256:", or "" if d is not Valid.
func (d Digest) Hex() string {
	if !d.Valid() {
		return ""
	}
	return string(d)[len("sha256:"):]
}

func digestOf(b []byte) Digest {
	sum := sha256.Sum256(b)
	return Digest("sha256:" + hex.EncodeToString(sum[:]))
}

// PlatformDescriptor is the OCI image-spec platform object.
type PlatformDescriptor struct {
	OS           string `json:"os"`
	Architecture string `json:"architecture"`
}

// key is the platform's name: its os and architecture joined by a "-".
func (p PlatformDescriptor) key() string { return p.OS + "-" + p.Architecture }

// Descriptor is the subset of an OCI content descriptor this package reads.
type Descriptor struct {
	MediaType    string              `json:"mediaType"`
	Digest       Digest              `json:"digest"`
	Size         int64               `json:"size"`
	ArtifactType string              `json:"artifactType,omitempty"`
	Platform     *PlatformDescriptor `json:"platform,omitempty"`
	Annotations  map[string]string   `json:"annotations,omitempty"`
}

// ImageIndex is the OCI image index this package reads (one manifest per
// platform; docs/guides/fetch-v1.md §3).
type ImageIndex struct {
	SchemaVersion int          `json:"schemaVersion"`
	MediaType     string       `json:"mediaType"`
	Manifests     []Descriptor `json:"manifests"`
}

// ImageManifest is the OCI image manifest this package reads: one platform's
// config and exactly one layer (the library tarball).
type ImageManifest struct {
	SchemaVersion int          `json:"schemaVersion"`
	MediaType     string       `json:"mediaType"`
	ArtifactType  string       `json:"artifactType,omitempty"`
	Config        Descriptor   `json:"config"`
	Layers        []Descriptor `json:"layers"`
	// Subject is the OCI image-spec v1.1 field a referrer manifest carries
	// back to what it refers to. The registry referrers API and the
	// fallback tag both make this redundant for a live host (they already
	// filter by subject), but a purely local OCI layout has neither, so
	// finding a referrer there means scanning every blob for one whose own
	// Subject matches (layout.go's local pre-seed verification).
	Subject *Descriptor `json:"subject,omitempty"`
}

// ReferrersIndex is the shape both the referrers API and the fallback tag
// return: an OCI image index whose entries carry their own artifactType
// (image-spec v1.1 descriptors), never assumed to hold only one kind of
// referrer (docs/guides/fetch-v1.md §4).
type ReferrersIndex = ImageIndex

func platformByKey(key string) (Platform, bool) {
	for _, p := range Platforms {
		if p.Key == key {
			return p, true
		}
	}
	return Platform{}, false
}

var (
	spellingRegex           = regexp.MustCompile(SpellingRegex)
	spellingRefuseHintRegex = regexp.MustCompile(SpellingRefuseHintRegex)
)

// versionWithin reports whether resolved (always four-part, e.g.
// "26.8.15.10") lies within request: equal for a four-part request, a
// component prefix for a floating (two- or three-part) one
// (docs/guides/fetch-v1.md §4, §9).
func versionWithin(request, resolved string) bool {
	reqParts := strings.Split(request, ".")
	fullParts := strings.Split(resolved, ".")
	if len(reqParts) > len(fullParts) {
		return false
	}
	for i, p := range reqParts {
		if p != fullParts[i] {
			return false
		}
	}
	return true
}

// ask makes one request to one configured base, with its retries. An address whose
// port is none is not asked, and that is its failure at once.
func (s *session) ask(ctx context.Context, base, suffix string, opts requestOptions) (*httpResult, error) {
	u, err := buildRequestURL(base, suffix)
	if err != nil {
		return nil, err
	}
	if folder, ok := strings.CutPrefix(u, "file://"); ok {
		opts.folder, _ = filePath(strings.TrimSuffix(folder, "/"+suffix))
	}
	return s.client.doGet(ctx, u, opts)
}

// buildRequestURL joins base and suffix (e.g. "manifests/26.8",
// "blobs/sha256:…") the way each transport requires:
//   - file:// names the repository path directly; suffix is appended as a
//     plain path segment, and no query string is ever added.
//   - http:// and https:// insert "/v2/" right after the authority, then the
//     base's own path, which is the repository, then suffix — the OCI
//     distribution API shape.
func buildRequestURL(base, suffix string) (string, error) {
	address, portUsable, err := checkAddress(base)
	if err != nil {
		return "", err
	}
	if !portUsable {
		return "", unreachable(address)
	}
	if !strings.HasPrefix(address, "file:") {
		scheme, rest := splitScheme(address)
		authority, repository, _ := strings.Cut(rest, "/")
		address = scheme + "://" + authority + "/v2/" + repository
	}
	return address + "/" + suffix, nil
}

func fallbackTag(d Digest) string { return "sha256-" + d.Hex() }

// notFoundPolicy picks what a 404 means for one kind of request
// (docs/guides/fetch-v1.md §7, A5).
type notFoundPolicy int

const (
	// notFoundUnpublished is the tag policy: move to the next base; if every
	// base 404s, CHTYPES_ARTIFACT_UNPUBLISHED.
	notFoundUnpublished notFoundPolicy = iota
	// notFoundRetryOnLast is the digest policy: move to the next base; on
	// the LAST base, retry within the normal budget before giving up — a
	// listed digest that still 404s is a host fault, never "unpublished".
	notFoundRetryOnLast
	// notFoundAlias is the dev channel's alias policy (§3): a 404 moves to
	// the next base, as for a tag, but only a 404 on EVERY base is "not
	// found" (errAliasNotFound, which the caller answers with the tag
	// itself). Any other failure on any base — a 5xx or a transport error
	// once the retries are spent, a 401, a 403 — is returned as that
	// failure, so a transient error can never route a request to the tag,
	// which may be a build of another fingerprint.
	notFoundAlias
)

// errAliasNotFound is notFoundAlias's "every base answered 404".
var errAliasNotFound = errors.New("chtypes: no base has the alias tag")

// overBases calls try with each base in order until one call says done, and
// reports whether one did. The error try returns is its request's, nil when the
// base answered, whatever its status.
//
// A base whose host does not resolve is passed over without waiting. It is
// tried again only when no base answered: after a wait of DNSWaitSeconds
// each time, within DNSTotalSeconds of the call's first such failure and for as
// many waits as they hold. single never waits.
func (s *session) overBases(ctx context.Context, bases []string, single bool, try func(i int, base string) (done bool, err error)) bool {
	order := make([]int, len(bases))
	for i := range bases {
		order[i] = i
	}
	for {
		answered := false
		var again []int
		for _, i := range order {
			done, err := try(i, bases[i])
			if done {
				return true
			}
			if unresolved(err) {
				if s.dnsFailed.IsZero() {
					s.dnsFailed = s.client.clock.Now()
				}
				again = append(again, i)
				continue
			}
			answered = answered || !unanswered(err)
		}
		if answered || len(again) == 0 || single || ctx.Err() != nil || !s.waitForDNS(ctx) {
			return false
		}
		order = again
	}
}

// waitForDNS waits before a host that did not resolve is tried again, or
// reports that the call has spent its time on that.
func (s *session) waitForDNS(ctx context.Context) bool {
	if s.dnsWaits >= int(DNSTotalSeconds/DNSWaitSeconds) ||
		s.client.clock.Now().Sub(s.dnsFailed) >= time.Duration(DNSTotalSeconds*float64(time.Second)) {
		return false
	}
	s.dnsWaits++
	s.client.clock.Sleep(ctx, time.Duration(DNSWaitSeconds*float64(time.Second)))
	return true
}

// fetchAcrossBases tries suffix against each base in order. A temporary
// failure (a transport error, or a retry-exhausted 5xx), a redirect that is not
// followed and a 404 move on to the next base; a verification failure on
// content successfully fetched is never cause to try another base: that check
// happens after this function returns, in the caller (docs/guides/fetch-v1.md
// §2: "never on a verification failure"). A retired repository (a 410) ends the
// loop with CHTYPES_SOURCE_RETIRED on the base that answered it. So do a 401
// and a 403, each with its own code, except in a signature lookup.
func (s *session) fetchAcrossBases(ctx context.Context, bases []string, suffix string, policy notFoundPolicy, opts requestOptions) (*httpResult, string, error) {
	if len(bases) == 0 {
		return nil, "", errors.New("chtypes: no base URL is configured")
	}
	// A document asked for by digest is asked for by nothing else a server sent.
	if _, ref, _ := strings.Cut(suffix, "/"); policy == notFoundRetryOnLast && !Digest(ref).Valid() {
		return nil, "", newError(CodeArtifactCorrupt, "", "", "", nil, "a document is named by %s, which is not a digest", lengthAndHash(ref))
	}
	var (
		result   *httpResult
		servedBy string
		final    error                       // ends the loop
		failures = make([]error, len(bases)) // each base's last, nil for an alias's 404
		notFound bool
	)
	s.overBases(ctx, bases, opts.single, func(i int, base string) (bool, error) {
		reqOpts := opts
		if policy == notFoundRetryOnLast && i == len(bases)-1 {
			reqOpts.extraRetryStatuses = append(append([]int{}, opts.extraRetryStatuses...), http.StatusNotFound)
		}
		res, err := s.ask(ctx, base, suffix, reqOpts)
		if endsCall(err) || ((opts.signature || opts.described) && errors.Is(err, errBodyTooLarge)) {
			// A retired repository (§2) is permanent, and a file outside its
			// registry's folder is not to be read: it is the answer, never
			// a reason to try the next base, and under the alias policy never
			// a reason to fall back to the tag.
			final = err
			return true, nil
		}
		if err != nil {
			// Its retry schedule is exhausted (on the last base under the
			// digest policy also by a 404 that never cleared), or the failure
			// is one that a retry does not change.
			var status statusError
			notFound = notFound || (errors.As(err, &status) && status == http.StatusNotFound)
			failures[i] = err
			return false, err
		}
		switch res.status {
		case http.StatusOK:
			result, servedBy = res, base
			return true, nil
		case http.StatusNotFound:
			notFound = true
			switch policy {
			case notFoundAlias:
				failures[i] = nil // only a 404 on every base is "not found"
			case notFoundUnpublished:
				failures[i] = newError(CodeArtifactUnpublished, "", "", res.url, nil, "no tag at %s", res.url)
			default:
				failures[i] = newError(CodeSourceUnreachable, "", "", res.url, nil, "digest not found at %s", res.url)
			}
		case http.StatusUnauthorized, http.StatusForbidden:
			failures[i] = refusedByHost(res)
			if !opts.signature {
				final = failures[i]
				return true, nil
			}
		default:
			failures[i] = newError(CodeSourceUnreachable, "", "", res.url, nil, "%s returned unexpected status %d", res.url, res.status)
		}
		return false, nil
	})
	if final != nil {
		return nil, "", final
	}
	if result != nil {
		return result, servedBy, nil
	}
	var lastErr error
	for _, err := range failures {
		if err != nil && (!opts.signature || lastErr == nil || temporary(lastErr)) {
			lastErr = err
		}
	}
	if err := unresolvedAmong(failures); err != nil {
		lastErr = err
	}
	if policy == notFoundAlias && lastErr == nil {
		return nil, "", errAliasNotFound
	}
	if !opts.single && !errors.Is(lastErr, ctx.Err()) {
		// The call ended in between: that, not an earlier base's failure, is why
		// nothing was read.
		if err := callEnded(ctx, "", "", "the request was not answered by %s", printableBases(bases)); err != nil {
			return nil, "", err
		}
	}
	var fe *FetchError
	if notFound && errors.As(lastErr, &fe) {
		fe.answered = true
	}
	return nil, "", lastErr
}

// unresolvedAmong is the error to report when no base answered and a host did
// not resolve: that host's, the last one's when there are several, because it is
// what the call waited for. It is nil when a base answered (its failure is nil
// or no transport error) or when every host resolved.
func unresolvedAmong(failures []error) error {
	var last error
	for _, err := range failures {
		if !unanswered(err) {
			return nil
		}
		if unresolved(err) {
			last = err
		}
	}
	return last
}

// refusedByHost is the error of a 401 or a 403.
func refusedByHost(res *httpResult) *FetchError {
	code := CodeSourceUnauthorized
	if res.status == http.StatusForbidden {
		code = CodeSourceForbidden
	}
	if res.why != "" {
		return newError(code, "", "", res.url, nil, "%s returned %d; %s", res.url, res.status, res.why)
	}
	return newError(code, "", "", res.url, nil, "%s returned %d", res.url, res.status)
}

// temporary reports whether a failed request may succeed later: it is none of a
// 401, a 403 and an oversize body. The error of a signature lookup that no base
// answered is the first failure that is not temporary, else the last one.
func temporary(err error) bool {
	var fe *FetchError
	return errors.As(err, &fe) && fe.Code == CodeSourceUnreachable
}

// fetchTag fetches manifests/<tag> across bases under the tag policy. Under a
// contract with an alias fingerprint (the dev channel) and for a version
// spelling, it first fetches manifests/<tag>--fp-<fingerprint> under the alias
// policy, and falls back to the tag only when every base answered the alias
// 404 (docs/guides/fetch-v1.md §3). What it returns is then trusted exactly as
// the tag's own answer would be: nothing about an alias is a credential.
// aliasAbsent reports that fallback: the alias was asked for and every base
// answered it 404, so the registry has no build at this SDK's fingerprint and
// whatever the tag names is checked against it (channel.aheadOfRegistry).
func (s *session) fetchTag(ctx context.Context, bases []string, tag string, opts requestOptions) (result *httpResult, base string, aliasAbsent bool, err error) {
	if alias := s.ch.aliasTag(tag); alias != "" {
		aliasResult, aliasBase, aliasErr := s.fetchAcrossBases(ctx, bases, "manifests/"+alias, notFoundAlias, opts)
		if !errors.Is(aliasErr, errAliasNotFound) {
			return aliasResult, aliasBase, false, aliasErr
		}
		aliasAbsent = true
	}
	result, base, err = s.fetchAcrossBases(ctx, bases, "manifests/"+tag, notFoundUnpublished, opts)
	return result, base, aliasAbsent, err
}

// resolveIndex fetches the OCI image index for spelling, trying bases in
// order under the tag-404 policy, through the dev channel's alias first
// (fetchTag). The returned digest is computed from the
// bytes received: the index itself is informational only (§7.4; it is
// computed by the host, not stored, so there is no descriptor to verify it
// against). aliasAbsent is fetchTag's: the index is the tag's, reached after
// every base answered this SDK's own alias 404.
func (s *session) resolveIndex(ctx context.Context, bases []string, spelling string) (idx *ImageIndex, indexDigest Digest, base string, aliasAbsent bool, err error) {
	result, base, aliasAbsent, err := s.fetchTag(ctx, bases, spelling, requestOptions{maxBytes: ManifestMaxBytes, accept: manifestAccept})
	if err != nil {
		return nil, "", "", false, err
	}
	idx = &ImageIndex{}
	if uerr := strictUnmarshal(result.body, idx); uerr != nil {
		return nil, "", "", false, newError(CodeArtifactCorrupt, spelling, "", result.url, uerr, "index at %s is not valid JSON: %v", result.url, uerr)
	}
	if idx.MediaType != MediaTypeIndex {
		return nil, "", "", false, newError(CodeSourceIncompatible, spelling, "", result.url, nil,
			"index at %s has another mediaType than %s", result.url, MediaTypeIndex)
	}
	if err := checkIndex(idx, spelling, result.url); err != nil {
		return nil, "", "", false, err
	}
	return idx, digestOf(result.body), base, aliasAbsent, nil
}

// selectPlatformDescriptor finds the single descriptor in idx for
// platformKey. More than one match is CHTYPES_ARTIFACT_CORRUPT
// ("index-duplicate-platform"); no match is CHTYPES_ARTIFACT_UNPUBLISHED,
// naming what the index does offer.
func selectPlatformDescriptor(idx *ImageIndex, platformKey string) (*Descriptor, error) {
	plat, ok := platformByKey(platformKey)
	if !ok {
		return nil, fmt.Errorf("chtypes: %q is not a known v1 platform", platformKey)
	}
	var found *Descriptor
	var offered []string // the platforms this SDK knows; others are counted
	others := 0
	for i := range idx.Manifests {
		m := &idx.Manifests[i]
		if m.Platform == nil {
			continue
		}
		if known, ok := platformByKey(m.Platform.key()); ok {
			offered = append(offered, known.Key)
		} else {
			others++
		}
		if m.Platform.OS != plat.OS || m.Platform.Architecture != plat.Architecture {
			continue
		}
		if found != nil {
			return nil, newError(CodeArtifactCorrupt, "", platformKey, "", nil,
				"index lists the %s platform more than once", platformKey)
		}
		found = m
	}
	if found == nil {
		if others > 0 {
			offered = append(offered, fmt.Sprintf("%d this SDK does not know", others))
		}
		return nil, newError(CodeArtifactUnpublished, "", platformKey, "", nil,
			"index offers no %s manifest (it offers: %s)", platformKey, strings.Join(offered, ", "))
	}
	return found, nil
}

// fetchManifestByDigest fetches the platform manifest by digest, verifying
// the received bytes' sha256 and size against desc before parsing anything
// inside them (docs/guides/fetch-v1.md §3 step 2).
func (s *session) fetchManifestByDigest(ctx context.Context, bases []string, desc Descriptor) (*ImageManifest, []byte, string, error) {
	result, base, err := s.fetchAcrossBases(ctx, bases, "manifests/"+string(desc.Digest), notFoundRetryOnLast,
		requestOptions{maxBytes: ManifestMaxBytes, accept: manifestAccept})
	if err != nil {
		return nil, nil, "", err
	}
	if err := verifyDescriptor(result.body, desc); err != nil {
		return nil, nil, "", newError(CodeArtifactCorrupt, "", "", result.url, err, "manifest at %s: %v", result.url, err)
	}
	var m ImageManifest
	if uerr := strictUnmarshal(result.body, &m); uerr != nil {
		return nil, nil, "", newError(CodeArtifactCorrupt, "", "", result.url, uerr, "manifest at %s is not valid JSON: %v", result.url, uerr)
	}
	if m.MediaType != MediaTypeManifest {
		return nil, nil, "", newError(CodeSourceIncompatible, "", "", result.url, nil,
			"manifest at %s has another mediaType than %s", result.url, MediaTypeManifest)
	}
	if len(m.Layers) != 1 {
		return nil, nil, "", newError(CodeArtifactCorrupt, "", "", result.url, nil,
			"manifest at %s carries %d layers, expected exactly 1", result.url, len(m.Layers))
	}
	if m.Layers[0].MediaType != MediaTypeLayer {
		return nil, nil, "", newError(CodeSourceIncompatible, "", "", result.url, nil,
			"manifest at %s has a layer of another mediaType than %s", result.url, MediaTypeLayer)
	}
	if err := checkManifest(&m, "", result.url); err != nil {
		return nil, nil, "", err
	}
	return &m, result.body, base, nil
}

// verifyDescriptor checks body's size and sha256 against desc.
func verifyDescriptor(body []byte, desc Descriptor) error {
	if int64(len(body)) != desc.Size {
		return fmt.Errorf("size %d does not match the descriptor's %d", len(body), desc.Size)
	}
	got := digestOf(body)
	if got != desc.Digest {
		return fmt.Errorf("sha256 %s does not match the descriptor's %s", got, printableDigest(desc.Digest))
	}
	return nil
}
