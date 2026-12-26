package ocifetch

// referrers.go — trust and release-level discovery (docs/guides/fetch-v1.md
// §4, §9 seam's fetch_signed): the OCI referrers API, the `sha256-<hex>`
// fallback tag every binding also implements, and resolving one referrer
// descriptor down to its actual bytes (a referrer is itself a small OCI
// manifest with one layer).
//
// A manifest can carry several referrers of the signature artifactType at
// once (a key rotation adds a second bundle) and a separate goldens referrer
// with its own artifactType, so every lookup here filters by artifactType
// itself — it never assumes a referrers listing holds only one kind of
// object (§4).
//
// PM rule (2026-10-01): a referrers-API response of 200 with no entry of the
// artifactType being searched for — an empty list, or a list that holds only
// (for example) the goldens referrer — is treated exactly like the API not
// being served at all: the fallback tag is tried too, before concluding
// nothing exists. On our own host only an EMPTY listing is served no-store;
// a non-empty one is edge-cached (`public, max-age=300`, 60 s on the dev
// channel; measured by the delivery side on production chtypes/v1, public
// issue #625), and a signed build's listing is never empty. So this is not
// about a cache lagging a just-pushed manifest on our own host — it is for
// mirrors, which may serve only the fallback tag and never the referrers API
// at all (§4 of the guide: "both are implemented in every binding — never
// only one, because which a given host serves is a property of that host, not
// of this fetcher").
//
// The lookup of a build's own signature (readListing, revocation.go) asks every
// base before it concludes that: a listing with no signature in it sends it on
// to the next base, and then to the fallback tag on every base.

import (
	"context"
	"fmt"
	"net/http"
)

// fetchAuxIndex fetches one index-shaped document (the referrers API
// response, or the fallback tag's synthetic index) from the first base that
// serves it with a 200. A 404, an unreachable base, or a body that fails to
// parse are all "this source has nothing to offer" here, never a hard
// error: by the time trust discovery runs, the subject manifest itself has
// already been fetched successfully, so the honest outcome of finding
// nothing at all is CHTYPES_ARTIFACT_UNTRUSTED from the caller, not a fetch
// error blamed on this lookup. The one exception is a retired repository (a
// 410, §2): it is permanent, so it is returned at once, never passed over for
// the next base or the fallback tag.
func (s *session) fetchAuxIndex(ctx context.Context, bases []string, suffix, accept string) (*ReferrersIndex, bool, error) {
	var idx *ReferrersIndex
	var gone error
	s.overBases(ctx, bases, false, func(_ int, base string) (bool, error) {
		result, err := s.ask(ctx, base, suffix, requestOptions{maxBytes: ManifestMaxBytes, accept: accept})
		if endsCall(err) {
			gone = err
			return true, nil
		}
		if err != nil || result.status != http.StatusOK {
			return false, err
		}
		var read ReferrersIndex
		if strictUnmarshal(result.body, &read) != nil {
			return false, nil
		}
		idx = &read
		return true, nil
	})
	if gone != nil {
		return nil, false, gone
	}
	return idx, idx != nil, nil
}

// findReferrers is the lookup of goldens, and of their signatures; readListing
// is a build's own (revocation.go). It returns every referrer descriptor of
// artifactType for subjectDigest: the referrers API's matches, and — whenever
// that set comes up empty, for any reason — also the fallback tag's matches.
// Capped at MaxReferrers. The error is only ever a retired repository's
// (fetchAuxIndex).
func (s *session) findReferrers(ctx context.Context, bases []string, subjectDigest Digest, artifactType string) ([]Descriptor, error) {
	var matches []Descriptor
	// The referrers API is not a manifests/<ref> GET, so it carries no
	// Accept header requirement here.
	idx, ok, err := s.fetchAuxIndex(ctx, bases, "referrers/"+string(subjectDigest), "")
	if err != nil {
		return nil, err
	}
	if ok {
		matches = appendMatchingArtifactType(matches, idx, artifactType)
	}
	if len(matches) == 0 {
		// The fallback tag IS a manifests/<ref> GET (ref being the
		// sha256-<hex> tag), so it sends manifestAccept like every other one.
		idx, ok, err := s.fetchAuxIndex(ctx, bases, "manifests/"+fallbackTag(subjectDigest), manifestAccept)
		if err != nil {
			return nil, err
		}
		if ok {
			matches = appendMatchingArtifactType(matches, idx, artifactType)
		}
	}
	if len(matches) > MaxReferrers {
		matches = matches[:MaxReferrers]
	}
	return matches, nil
}

func appendMatchingArtifactType(into []Descriptor, idx *ReferrersIndex, artifactType string) []Descriptor {
	for _, m := range idx.Manifests {
		if m.ArtifactType == artifactType {
			into = append(into, m)
		}
	}
	return into
}

// fetchReferrerContent resolves one signature referrer descriptor (from
// readListing) to its bundle bytes. A referrer is itself a one-layer OCI
// manifest; this fetches that manifest by digest, verifies it against desc,
// then fetches and verifies its single layer, which must be of the bundle
// media type. It returns the layer bytes, the layer's own digest ("bundle" in
// Resolved.Digests) and the referrer manifest's digest ("bundle_manifest"). A
// referrer manifest that cannot be read at all is also one warning, which names
// subject, the manifest it is a signature of.
func (s *session) fetchReferrerContent(ctx context.Context, bases []string, subject Digest, desc Descriptor) (body []byte, layerDigest, manifestDigest Digest, err error) {
	body, layerDigest, manifestDigest, err = s.fetchReferrerContentWith(ctx, bases, desc, MediaTypeBundle, requestOptions{maxBytes: BundleMaxBytes, signature: true})
	if noObject(err) != nil {
		s.client.warn(fmt.Sprintf("chtypes: signature %s for manifest %s could not be read and is ignored", desc.Digest, subject))
	}
	return body, layerDigest, manifestDigest, err
}

// fetchReferrerContentMax is fetchReferrerContent for a referrer that is not
// a signature: a layer of any media type, not requested when its descriptor
// states more than maxBytes.
func (s *session) fetchReferrerContentMax(ctx context.Context, bases []string, desc Descriptor, maxBytes int64) (body []byte, layerDigest, manifestDigest Digest, err error) {
	return s.fetchReferrerContentWith(ctx, bases, desc, "", requestOptions{maxBytes: maxBytes})
}

// fetchReferrerContentWith fetches one referrer's single layer. layerType,
// when not empty, is the media type that layer must have. opts are the layer's
// request; the referrer manifest's differs only in its cap and Accept header.
func (s *session) fetchReferrerContentWith(ctx context.Context, bases []string, desc Descriptor, layerType string, opts requestOptions) (body []byte, layerDigest, manifestDigest Digest, err error) {
	manifestOpts := opts
	manifestOpts.maxBytes, manifestOpts.accept = ManifestMaxBytes, manifestAccept
	result, _, err := s.fetchAcrossBases(ctx, bases, "manifests/"+string(desc.Digest), notFoundRetryOnLast, manifestOpts)
	if err != nil {
		return nil, "", "", err
	}
	if verr := verifyDescriptor(result.body, desc); verr != nil {
		return nil, "", "", newError(CodeArtifactCorrupt, "", "", result.url, verr, "referrer manifest at %s: %v", result.url, verr)
	}
	var m ImageManifest
	if uerr := strictUnmarshalObject(result.body, &m); uerr != nil {
		return nil, "", "", notTheDocument(result.url, uerr, "referrer manifest at %s is not valid JSON: %v", result.url, uerr)
	}
	if len(m.Layers) != 1 {
		return nil, "", "", notTheDocument(result.url, nil,
			"referrer manifest at %s carries %d layers, expected exactly 1", result.url, len(m.Layers))
	}
	layerDesc := m.Layers[0]
	if layerType != "" && layerDesc.MediaType != layerType {
		return nil, "", "", notTheDocument(result.url, nil,
			"referrer manifest at %s has a layer of another media type than %s", result.url, layerType)
	}
	if !opts.signature {
		if layerDesc.Size > opts.maxBytes {
			return nil, "", "", newError(CodeArtifactCorrupt, "", "", result.url, nil,
				"referrer manifest at %s names a layer of %d bytes, over the %d-byte limit", result.url, layerDesc.Size, opts.maxBytes)
		}
		opts = opts.describedBy(layerDesc)
	}
	blobResult, _, err := s.fetchAcrossBases(ctx, bases, "blobs/"+string(layerDesc.Digest), notFoundRetryOnLast, opts)
	if err != nil {
		return nil, "", "", err
	}
	if verr := verifyDescriptor(blobResult.body, layerDesc); verr != nil {
		return nil, "", "", newError(CodeArtifactCorrupt, "", "", blobResult.url, verr, "referrer blob at %s: %v", blobResult.url, verr)
	}
	return blobResult.body, layerDesc.Digest, desc.Digest, nil
}

// notTheDocument is CHTYPES_ARTIFACT_CORRUPT for the bytes a descriptor names,
// read whole and intact, that are not a referrer of the kind asked for.
func notTheDocument(url string, cause error, format string, args ...any) error {
	err := newError(CodeArtifactCorrupt, "", "", url, cause, format, args...)
	err.answered = true
	return err
}

// verifyManifestTrust finds and verifies the signature for a platform
// manifest: discovery via readListing, then a signature and content check
// on each candidate until one verifies (docs/guides/fetch-v1.md §4). It
// returns the accepted statement, or warnings and a nil statement when
// allowUnsigned let it through unsigned: everything asked for was read, and no
// signature verifies. With allowUnsigned, a listing or a listed signature that
// no base answered, or answered with other bytes, is that failure's own error.
// hint is what the refusal says of using the build unsigned (unsignedHint), ""
// for nothing.
func (s *session) verifyManifestTrust(ctx context.Context, bases []string, manifestDigest, layerDigest Digest, platform Platform, request string, trustedKeys []trustedKey, allowUnsigned bool, hint string) (*verifiedStatement, []string, error) {
	stmt, _, warnings, err := s.verifyManifestTrustListing(ctx, bases, manifestDigest, layerDigest, platform, request, trustedKeys, allowUnsigned, hint)
	return stmt, warnings, err
}

// verifyManifestTrustListing is verifyManifestTrust that also returns the
// listing it read, whose revocation candidates an install, a lock and an
// update check at no extra listing request (revocation.go). The listing comes
// with the error too when no signature verified, or that could not be read.
func (s *session) verifyManifestTrustListing(ctx context.Context, bases []string, manifestDigest, layerDigest Digest, platform Platform, request string, trustedKeys []trustedKey, allowUnsigned bool, hint string) (*verifiedStatement, *referrerListing, []string, error) {
	listing, err := s.readListing(ctx, bases, manifestDigest, false)
	if err != nil {
		return nil, nil, nil, err
	}
	if err := signaturesUnread(ctx, request, platform.Key, manifestDigest); err != nil {
		return nil, listing, nil, err
	}

	skipped := 0
	for _, cand := range listing.signatures {
		body, bundleDigest, bundleManifestDigest, ferr := s.fetchReferrerContent(ctx, bases, manifestDigest, cand)
		if endsCall(ferr) {
			return nil, nil, nil, ferr
		}
		if ferr != nil {
			if err := signaturesUnread(ctx, request, platform.Key, manifestDigest); err != nil {
				return nil, listing, nil, err
			}
			listing.missed(ferr)
			skipped++
			continue
		}
		vr, verr := verifyBundle(body, trustedKeys)
		if cannotVerify(verr) {
			return nil, nil, nil, verr
		}
		if verr != nil {
			return nil, nil, nil, newError(CodeArtifactCorrupt, request, platform.Key, "", verr, "signed statement is corrupt: %v", verr)
		}
		if !vr.verified {
			if vr.unreadable {
				skipped++
			}
			continue
		}
		if cerr := validateStatement(vr.statement, PredicateTypeArtifact, layerDigest, &platform, request); cerr != nil {
			return nil, nil, nil, newError(CodeArtifactCorrupt, request, platform.Key, "", cerr, "%v", cerr)
		}
		return &verifiedStatement{
			KeyID:                vr.keyID,
			Statement:            *vr.statement,
			BundleDigest:         bundleDigest,
			BundleManifestDigest: bundleManifestDigest,
		}, listing, nil, nil
	}
	if allowUnsigned {
		// "No signature verified" is a finding only over what could be read:
		// when something could not be, the call fails as that read did.
		if listing.unread != nil {
			return nil, listing, nil, listing.unread
		}
		return nil, listing, []string{TextWarningUnsigned + listing.refused}, nil
	}
	return nil, listing, nil, newError(CodeArtifactUntrusted, request, platform.Key, "", nil,
		"no referrer signature for manifest %s verifies under a trusted key%s%s%s", manifestDigest, hint, skippedDetail(skipped), listing.refused)
}

// signaturesUnread is the error of a call that ended while it asked for the
// signatures of manifest, nil while it has not ended.
func signaturesUnread(ctx context.Context, request, platform string, manifest Digest) error {
	return callEnded(ctx, request, platform, "the signatures of manifest %s were not read", manifest)
}

// verifiedStatement is the accepted signature for one signed object.
type verifiedStatement struct {
	KeyID                string
	Statement            Statement
	BundleDigest         Digest // the layer digest of the bundle blob itself
	BundleManifestDigest Digest // the referrer's own wrapping manifest digest
}
