//! Referrer discovery (layout-v2 §4, §7.2; plan §1.1.3 "Trust").
//!
//! Two paths to the same descriptor list: the referrers API
//! (`GET /v2/<repo>/referrers/<digest>`, an OCI image index) and the
//! tag-schema fallback (`GET /v2/<repo>/manifests/sha256-<hex>`, which
//! mirrors without Referrers-API support serve instead, also as an image
//! index). Callers always filter the result by `artifactType` themselves —
//! never rely on server-side `?artifactType=` filtering, which not every
//! host applies.
//!
//! **A 200 with zero matching-`artifactType` entries is not, on its own,
//! evidence the referrer does not exist on every host that could be
//! serving it.** A mirror may answer the referrers API with an incomplete or
//! empty result (it is not guaranteed to proxy it faithfully) while its
//! fallback tag, or the next base, is complete. So a build's signature lookup
//! ([`read_listing`]) asks every base's referrers API until one names a
//! signature, then every base's fallback tag, and the goldens lookup
//! ([`find_candidates`]) always also tries the fallback tag after a listing
//! without a match, before the caller is allowed to conclude a referrer is
//! genuinely absent (e.g. `ArtifactUntrusted`).

use super::constants;
use super::dsse::{self, BundleCheck, VerifiedStatement};
use super::error::{Error, Result};
use super::http::Fault;
use super::json;
use super::oci::{self, Descriptor, Failures, Index, Miss, Search, Source, Step};
use super::printed::shown_digest;
use super::trust::TrustedKey;

/// Every referrer descriptor whose `artifactType` is `want`, found via the
/// referrers API, the fallback tag, or both — per the staleness rule above:
/// the lookup of goldens and of their signatures. A build's signature lookup is
/// [`read_listing`].
pub fn find_candidates(
    source: &Source<'_>,
    subject_digest: &str,
    want_artifact_type: &str,
) -> Result<Vec<Descriptor>> {
    // The API answered (even with zero matches) or did not: either way, a
    // zero-candidate result is inconclusive (edge-cache staleness, or no
    // Referrers API support at all), so also check the fallback tag.
    for (suffix, accept) in &listing_requests(subject_digest)? {
        let listed = first_listing(source, suffix, accept)?.unwrap_or_default();
        let candidates = filter(&listed, want_artifact_type);
        if !candidates.is_empty() {
            return Ok(candidates);
        }
    }
    Ok(Vec::new())
}

fn filter(list: &[Descriptor], want: &str) -> Vec<Descriptor> {
    list.iter()
        .filter(|d| d.artifact_type.as_deref() == Some(want))
        .take(constants::MAX_REFERRERS as usize)
        .cloned()
        .collect()
}

/// The signature referrers a listing names: the entries of the signature's
/// `artifactType` with a sha256 digest. One with a digest of another algorithm,
/// or with none, names nothing this client can ask for, and does not count.
fn named_signatures(list: &[Descriptor]) -> Vec<Descriptor> {
    list.iter()
        .filter(|d| d.artifact_type.as_deref() == Some(constants::MEDIA_TYPE_BUNDLE))
        .filter(|d| super::checked::is_digest(&d.digest))
        .take(constants::MAX_REFERRERS as usize)
        .cloned()
        .collect()
}

/// A request for a listing: its suffix, and its `Accept`.
type ListingRequest = (String, Vec<(String, String)>);

/// The two requests that list a subject's referrers: the referrers API, which is
/// not a `manifests/<ref>` GET and so sends no `Accept`, and the tag-schema
/// fallback, `manifests/sha256-<hex>` (no colon), also an OCI image index of
/// referrer descriptors, for a host or mirror with no Referrers API.
fn listing_requests(subject_digest: &str) -> Result<[ListingRequest; 2]> {
    let hex = subject_digest
        .strip_prefix("sha256:")
        .filter(|_| super::checked::is_digest(subject_digest))
        .ok_or_else(|| {
            Error::InvalidInput(format!(
                "the subject {} is not a digest",
                shown_digest(subject_digest)
            ))
        })?;
    Ok([
        (format!("referrers/{subject_digest}"), Vec::new()),
        (
            format!("manifests/sha256-{hex}"),
            oci::manifest_accept_header(),
        ),
    ])
}

/// The listing the first base that has one answers, even an empty one. `Ok(None)`
/// when every base refuses or lacks the endpoint (a 404: the production host
/// always has it, but a mirror may not, layout-v2 §7.10 A4), or answers with
/// something that is no listing.
fn first_listing(
    source: &Source<'_>,
    suffix: &str,
    accept: &[(String, String)],
) -> Result<Option<Vec<Descriptor>>> {
    let mut end: Option<Result<Vec<Descriptor>>> = None;
    oci::over_bases(source, |_, base| {
        let max = constants::MANIFEST_MAX_BYTES;
        match oci::ask_base(source, base, suffix, accept, max, false) {
            Ok(answer) if answer.status == 200 => match json::strict::<Index>(&answer.body) {
                Ok(index) => {
                    end = Some(Ok(index.manifests));
                    Step::Done
                }
                Err(_) => Step::Next(None),
            },
            Ok(_) => Step::Next(None),
            // A retired repository (a 410, §2) is permanent: never read as
            // "nothing here", and never a reason to try the next base or the
            // fallback tag.
            // Nor is a request the source's deadline ended.
            Err(fault) if fault.ends_call() || source.budget.passed() => {
                end = Some(Err(fault.error));
                Step::Done
            }
            Err(fault) => Step::Next(fault.class),
        }
    });
    end.transpose()
}

/// Fetch one signature-bundle (or revocation-bundle) referrer descriptor's
/// bundle: GET its manifest, check it has exactly one layer of
/// `constants::MEDIA_TYPE_BUNDLE`, and GET that layer. Returns the layer's
/// bytes and its digest. A referrer with another shape than a bundle's was
/// answered ([`Miss::answered`]), and bytes that are not the document asked for
/// are no answer.
pub fn fetch_bundle(
    source: &Source<'_>,
    descriptor: &Descriptor,
    search: Search,
) -> std::result::Result<(Vec<u8>, String), Miss> {
    let corrupt = |detail: String, unreadable: Option<json::JsonError>| Miss {
        error: Box::new(Error::ArtifactCorrupt(detail)),
        answered: true,
        unreadable,
    };
    let max = constants::MANIFEST_MAX_BYTES;
    let fetched = oci::fetch_by_digest(source, &descriptor.digest, max, search)?;
    // A digest was fetched, so the descriptor's is one.
    let what = format!("signature referrer {}", descriptor.digest);
    let manifest: oci::Manifest = json::strict(&fetched.bytes).map_err(|e| {
        let detail = format!("{what} is not valid JSON: {e}");
        corrupt(detail, Some(e).filter(|e| e.unreadable()))
    })?;
    let [layer] = manifest.layers.as_slice() else {
        let n = manifest.layers.len();
        return Err(corrupt(
            format!("{what} has {n} layers, want exactly 1"),
            None,
        ));
    };
    if layer.media_type != constants::MEDIA_TYPE_BUNDLE {
        let want = constants::MEDIA_TYPE_BUNDLE;
        return Err(corrupt(
            format!("{what} has a layer of another mediaType than {want}"),
            None,
        ));
    }
    let max = constants::BUNDLE_MAX_BYTES;
    let blob = oci::fetch_blob_by_digest(source, &layer.digest, max, search)?;
    Ok((blob.bytes, layer.digest.clone()))
}

/// [`fetch_bundle`] for a signature of `subject`: one whose own manifest cannot
/// be read at all is also one warning of the call, whatever the other
/// signatures say.
pub fn fetch_signature(
    source: &Source<'_>,
    subject: &str,
    descriptor: &Descriptor,
) -> std::result::Result<(Vec<u8>, String), Miss> {
    fetch_bundle(source, descriptor, Search::Signature).inspect_err(|miss| {
        if miss.unreadable.is_some() {
            source.client.warn(format!(
                "chtypes: signature {} for manifest {subject} could not be read and is ignored",
                shown_digest(&descriptor.digest)
            ));
        }
    })
}

/// Fetch and check one signature-bundle referrer descriptor: its bundle
/// ([`fetch_bundle`]), then the DSSE envelope ([`dsse::check_bundle`]).
///
/// A referrer that cannot be fetched, or is not one layer of
/// `constants::MEDIA_TYPE_BUNDLE`, is [`BundleCheck::Unreadable`] like a bundle
/// this fetcher does not read: the caller moves on to the next candidate
/// (docs/guides/fetch-v1.md §4). One no base answered for, or one a base
/// answered for with other bytes, is also noted in `unread`, which keeps the
/// first such failure. An `Err` ends the search: a `410` (§2), or a bundle whose
/// signature verified under a trusted key over a payload that is not a
/// statement.
fn check_one(
    source: &Source<'_>,
    subject: &str,
    descriptor: &Descriptor,
    trust: &[TrustedKey],
    unread: &mut Option<Error>,
) -> Result<BundleCheck> {
    let (bytes, layer_digest) = match fetch_signature(source, subject, descriptor) {
        Ok(fetched) => fetched,
        Err(miss) if miss.ends_call() => return Err(*miss.error),
        Err(miss) => {
            let detail = miss.error.to_string();
            if !miss.answered {
                unread.get_or_insert(*miss.error);
            }
            return Ok(BundleCheck::Unreadable(detail));
        }
    };
    let mut checked = dsse::check_bundle(&bytes, trust, constants::STATEMENT_TYPE)?;
    if let BundleCheck::Verified(stmt) = &mut checked {
        stmt.bundle_manifest_digest = descriptor.digest.clone();
        stmt.bundle_layer_digest = layer_digest;
    }
    Ok(checked)
}

/// One platform manifest's referrers listing, as the signature lookup reads
/// it (docs/guides/fetch-v1.md §4, "Build-level revocation"): the first answer
/// that names a signature referrer (the referrers API on every base in order,
/// then the fallback tag on every base), the base that gave it, its signature
/// and revocation referrers, each capped at `constants::MAX_REFERRERS`, and the
/// bases that were asked before it and gave no answer.
pub struct Listing {
    /// The base whose listing names a signature referrer. `None` when no answer
    /// does.
    pub decided: Option<String>,
    /// The signature referrers (`constants::MEDIA_TYPE_BUNDLE`).
    pub signatures: Vec<Descriptor>,
    /// The revocation referrers (`constants::REVOCATION_ARTIFACT_TYPE`).
    pub revocations: Vec<Descriptor>,
    /// The bases that could not be asked for the listing, or whose answer could
    /// not be read, in the order they were asked, each once and with why: its
    /// first failure that is not temporary, else its first. Nobody knows what
    /// such a base lists. A 404 and a listing that names no signature are
    /// answers.
    pub skipped: Vec<(String, Error)>,
    /// The failure of the first of the two requests (the referrers API, then
    /// the fallback tag) that no base answered. A 404 and a listing are
    /// answers; a 200 that is not a listing is a failure.
    pub unread: Option<Error>,
    /// What a text that says that no signature verified ends with, when a base
    /// answered a request for the listing with a 401 or a 403: the first such
    /// request's URL and status. Empty otherwise.
    pub refused: String,
}

impl Listing {
    /// Notes that `base` gave no answer to one of the two requests.
    fn skip(&mut self, base: &str, failure: &Error) {
        match self.skipped.iter_mut().find(|(known, _)| known == base) {
            Some((_, first)) => {
                if temporary(first) && !temporary(failure) {
                    first.clone_from(failure);
                }
            }
            None => self.skipped.push((base.to_string(), failure.clone())),
        }
    }

    /// The failure that stands for all of the skipped bases: the first that is
    /// not temporary, else the first.
    pub fn failure(&self) -> Option<&Error> {
        let failures = || self.skipped.iter().map(|(_, failure)| failure);
        failures()
            .find(|e| !temporary(e))
            .or_else(|| failures().next())
    }
}

/// Whether a later request may do better than this failure: every one but a
/// refusal of the caller.
fn temporary(failure: &Error) -> bool {
    matches!(failure, Error::SourceUnreachable(_))
}

/// Read `subject_digest`'s listing exactly as the signature lookup does. Its
/// error is only ever a 410's ([`Error::is_gone`]): every other failure is
/// recorded on the listing. The source's budget is the call's: the retry
/// table, or the installed-build check's single attempt.
pub fn read_listing(source: &Source<'_>, subject_digest: &str) -> Result<Listing> {
    let mut listing = Listing {
        decided: None,
        signatures: Vec::new(),
        revocations: Vec::new(),
        skipped: Vec::new(),
        unread: None,
        refused: String::new(),
    };
    for (suffix, accept) in &listing_requests(subject_digest)? {
        match listing_index(source, suffix, accept, &mut listing)? {
            ListingAnswer::Signed { base, index } => {
                listing.decided = Some(base);
                listing.signatures = named_signatures(&index);
                listing.revocations = filter(&index, constants::REVOCATION_ARTIFACT_TYPE);
                break;
            }
            ListingAnswer::None => {}
            ListingAnswer::Unread(failure) => {
                listing.unread.get_or_insert(failure);
            }
        }
    }
    Ok(listing)
}

/// What the bases answered to one listing request.
enum ListingAnswer {
    /// The first listing that names a signature referrer, and its base.
    Signed {
        base: String,
        index: Vec<Descriptor>,
    },
    /// No base has such a listing, and at least one said so: with a 404, or
    /// with a listing that names no signature.
    None,
    /// Every base failed: the failure [`Failures`] picks.
    Unread(Error),
}

/// The first base's listing that names a signature referrer, recording on
/// `listing` which bases before it did not answer. Any other answer goes on to the next
/// base, a listing without a signature included: a mirror that has the build and
/// not its signature says nothing about the bases after it.
fn listing_index(
    source: &Source<'_>,
    suffix: &str,
    accept: &[(String, String)],
    listing: &mut Listing,
) -> Result<ListingAnswer> {
    let mut answered = false;
    let mut failures = Failures::default();
    let mut end: Option<Result<ListingAnswer>> = None;
    let refused = &mut listing.refused;
    oci::over_bases(source, |i, base| {
        let max = constants::MANIFEST_MAX_BYTES;
        let answer = match oci::ask_base(source, base, suffix, accept, max, false) {
            Ok(answer) => answer,
            Err(fault) if fault.ends_call() => {
                end = Some(Err(fault.error));
                return Step::Done;
            }
            Err(fault) => return failures.note(i, fault),
        };
        let (url, status) = (&answer.url, answer.status);
        match status {
            200 => match json::strict::<Index>(&answer.body) {
                Ok(index) if named_signatures(&index.manifests).is_empty() => {
                    failures.answered(i);
                    answered = true;
                    Step::Next(None)
                }
                Ok(index) => {
                    failures.answered(i);
                    end = Some(Ok(ListingAnswer::Signed {
                        base: base.to_string(),
                        index: index.manifests,
                    }));
                    Step::Done
                }
                Err(e) => {
                    let detail = format!("{url} is not a referrers listing: {e}");
                    failures.note(i, Fault::answered(Error::SourceUnreachable(detail)))
                }
            },
            404 => {
                failures.answered(i);
                answered = true;
                Step::Next(None)
            }
            _ => {
                if matches!(status, 401 | 403) && refused.is_empty() {
                    *refused = format!("; the signature listing at {url} answered {status}");
                }
                failures.note(i, Fault::answered(oci::status_error(&answer)))
            }
        }
    });
    for (i, failure) in failures.each() {
        listing.skip(&source.bases[i], failure);
    }
    if let Some(end) = end {
        return end;
    }
    let Some(failure) = failures.verdict(source.bases.len(), true) else {
        return Ok(ListingAnswer::None);
    };
    Ok(if answered {
        ListingAnswer::None
    } else {
        ListingAnswer::Unread(failure)
    })
}

/// What a `CHTYPES_ARTIFACT_UNTRUSTED` message ends with after `n` referrers of
/// the signature artifactType were skipped as unreadable: ones that could not
/// be fetched, are not one layer of the bundle media type, or hold no bundle
/// this fetcher reads (docs/guides/fetch-v1.md §4). Empty for 0.
fn skipped_detail(n: usize) -> String {
    if n == 0 {
        String::new()
    } else {
        format!("; unreadable referrers skipped: {n}")
    }
}

/// A subject none of whose signatures verifies under a trusted key, everything
/// that was asked for having been read.
pub struct Unverified {
    subject: String,
    /// The signature referrers skipped as unreadable ([`skipped_detail`]).
    skipped: usize,
    /// [`Listing::refused`].
    refused: String,
}

impl Unverified {
    /// The warning of a call that takes the subject unsigned.
    pub fn warning(&self) -> String {
        format!("{}{}", constants::TEXT_WARNING_UNSIGNED, self.refused)
    }

    /// The refusal of the subject, `CHTYPES_ARTIFACT_UNTRUSTED`. `hint` (which
    /// may be empty) follows what was found, then the count of the referrers
    /// skipped as unreadable, then a listing a base refused to give.
    pub fn refusal(&self, hint: &str) -> Error {
        Error::ArtifactUntrusted(format!(
            "no referrer of {} (checked the referrers API and the fallback tag) \
             carries a {} signature that verifies under a trusted key{hint}{}{}",
            self.subject,
            constants::MEDIA_TYPE_BUNDLE,
            skipped_detail(self.skipped),
            self.refused
        ))
    }
}

/// What a signature lookup found: the first signature that verifies under a
/// trusted key, or that none does, and the listing it was looked for in. An
/// install, a lock and an update read their revocation candidates from that
/// listing at no extra request, whether or not the build is signed.
pub struct Lookup {
    pub signature: std::result::Result<VerifiedStatement, Unverified>,
    pub listing: Listing,
}

/// The first signature of `listing` whose bundle verifies under a trusted key. A
/// candidate that does not verify is passed over, whatever the reason
/// ([`check_one`]); only what `check_one` returns as an `Err` ends the search.
/// When none verifies, `unread` holds the first failure of one no base answered
/// for.
fn first_verified(
    source: &Source<'_>,
    subject_digest: &str,
    listing: &Listing,
    trust: &[TrustedKey],
    unread: &mut Option<Error>,
) -> Result<std::result::Result<VerifiedStatement, Unverified>> {
    let mut skipped = 0;
    for d in &listing.signatures {
        match check_one(source, subject_digest, d, trust, unread)? {
            BundleCheck::Verified(stmt) => return Ok(Ok(stmt)),
            BundleCheck::Unreadable(_) => skipped += 1,
            BundleCheck::NotVerified => {}
        }
    }
    Ok(Err(Unverified {
        subject: subject_digest.to_string(),
        skipped,
        refused: listing.refused.clone(),
    }))
}

/// The signature lookup of a build or a signed document: a referrer of
/// `subject_digest` whose bundle verifies under a trusted key, every candidate
/// tried (a key rotation adds a second bundle, never a second signature in one
/// envelope) before giving up ([`first_verified`]). The listing is read once
/// ([`read_listing`]).
///
/// For a call that may go on unsigned (`allow_unsigned`), a signature that could
/// not be read is never taken for one that is not there. When nothing verified
/// and no base answered one of the listing's two requests, or for a signature a
/// listing names (bytes that are not that signature are no answer), the first
/// such failure is returned as itself, and only a lookup every part of which was
/// answered finds the subject unverified. Any other call is refused either way,
/// except that a failure after the source's deadline is always returned as itself.
pub fn artifact_statement(
    source: &Source<'_>,
    subject_digest: &str,
    trust: &[TrustedKey],
    allow_unsigned: bool,
) -> Result<Lookup> {
    let mut listing = read_listing(source, subject_digest)?;
    let mut unread = listing.unread.take();
    let signature = first_verified(source, subject_digest, &listing, trust, &mut unread)?;
    match unread {
        Some(e) if signature.is_err() && (allow_unsigned || source.budget.passed()) => Err(e),
        _ => Ok(Lookup { signature, listing }),
    }
}

/// Find the single referrer of `subject_digest` whose `artifactType` is
/// `content_artifact_type` (e.g. the goldens referrer, layout-v2 D7) —
/// unsigned on its own; its *own* digest becomes the `ref` for
/// [`crate::ocifetch::ensure::fetch_signed`] to verify and fetch.
pub fn find_content_referrer(
    source: &Source<'_>,
    subject_digest: &str,
    content_artifact_type: &str,
) -> Result<Descriptor> {
    let candidates = find_candidates(source, subject_digest, content_artifact_type)?;
    match candidates.len() {
        0 => Err(Error::ArtifactMissing(format!(
            "no referrer of {subject_digest} has artifactType {content_artifact_type}"
        ))),
        1 => Ok(candidates.into_iter().next().unwrap()),
        _ => Err(Error::ArtifactCorrupt(format!(
            "{subject_digest} has {} referrers of artifactType {content_artifact_type}, want 1",
            candidates.len()
        ))),
    }
}

// Trusted signature referrers are found **entirely from local blobs** — no
// referrers API, no fallback tag, no network at all. A plain OCI image
// layout's `index.json` lists only the artifact manifest itself
// (docs/guides/fetch-v1.md §10, "Cache fixtures and `installed.json`": "it
// never carries a pre-populated... record" — nor does it list the referrer).
// The referrer manifest is still present as an ordinary content-addressed
// blob, so it is found by scanning the blobs under
// `layout_root/blobs/sha256/`, parsing each as an OCI manifest, and keeping
// the ones whose own `subject.digest` names the artifact manifest — exactly
// how a real OCI 1.1 client reconstructs referrers from a layout with no
// referrers index.

/// One signature referrer manifest found among a layout's blobs: its own
/// digest and its parsed manifest.
pub struct LocalReferrer {
    pub digest: String,
    pub manifest: oci::Manifest,
}

/// Each subject manifest digest's signature referrers among a layout's
/// blobs, in directory-listing order.
pub type LocalReferrers = std::collections::HashMap<String, Vec<LocalReferrer>>;

/// Every blob of `layout_root` that is an OCI manifest of the signature
/// bundle's `artifactType` naming a `subject`, keyed by that subject's
/// digest. A referrer need not be listed in `index.json`, so every blob
/// that could be one is read, once per lookup rather than once per entry. A
/// digest in `skip` (the caller's candidate layers) and a blob larger than
/// `limits.manifest_bytes`, which cannot be a manifest, are never read, so
/// no layer is read here; a digest in `known` (bytes the caller already
/// read) is not read again (public issue #690).
pub fn local_referrers(
    layout_root: &std::path::Path,
    skip: &std::collections::HashSet<String>,
    known: &std::collections::HashMap<String, Vec<u8>>,
) -> Result<LocalReferrers> {
    let blobs_dir = layout_root.join("blobs").join("sha256");
    let entries = std::fs::read_dir(&blobs_dir)
        .map_err(|e| Error::SourceUnreachable(format!("{}: {e}", blobs_dir.display())))?;
    let mut out = LocalReferrers::new();
    for entry in entries {
        let entry = entry?;
        let digest = format!("sha256:{}", entry.file_name().to_string_lossy());
        if skip.contains(&digest) {
            continue;
        }
        let bytes = match known.get(&digest) {
            Some(b) => b.clone(),
            None => {
                let Ok(meta) = entry.metadata() else {
                    continue;
                };
                if !meta.is_file() || meta.len() > constants::MANIFEST_MAX_BYTES {
                    continue;
                }
                let Ok(Some(b)) = super::layout::read_blob(layout_root, &digest) else {
                    continue;
                };
                b
            }
        };
        let Ok(manifest) = json::strict::<oci::Manifest>(&bytes) else {
            continue;
        };
        let Some(subject) = &manifest.subject else {
            continue;
        };
        if manifest.artifact_type.as_deref() != Some(constants::MEDIA_TYPE_BUNDLE) {
            continue;
        }
        let subject = subject.digest.clone();
        out.entry(subject)
            .or_default()
            .push(LocalReferrer { digest, manifest });
    }
    Ok(out)
}

/// The first of `refs` (signature referrers of `subject_digest`) whose
/// bundle verifies under `trust`.
pub fn verify_local_referrer(
    layout_root: &std::path::Path,
    refs: &[LocalReferrer],
    subject_digest: &str,
    trust: &[TrustedKey],
) -> Result<VerifiedStatement> {
    let mut last_untrusted: Option<Error> = None;
    for LocalReferrer {
        digest: referrer_digest,
        manifest,
    } in refs
    {
        let [layer] = manifest.layers.as_slice() else {
            continue;
        };
        if layer.media_type != constants::MEDIA_TYPE_BUNDLE {
            continue;
        }
        let Some(blob) = super::layout::read_blob(layout_root, &layer.digest)? else {
            continue;
        };
        match dsse::verify_bundle(&blob, trust, constants::STATEMENT_TYPE) {
            Ok(mut stmt) => {
                stmt.bundle_manifest_digest = referrer_digest.clone();
                stmt.bundle_layer_digest = layer.digest.clone();
                return Ok(stmt);
            }
            Err(Error::ArtifactUntrusted(e)) => last_untrusted = Some(Error::ArtifactUntrusted(e)),
            Err(e) => return Err(e),
        }
    }
    Err(last_untrusted.unwrap_or_else(|| {
        Error::ArtifactUntrusted(format!(
            "no local blob is a referrer of {subject_digest} with a {} signature that verifies under a trusted key",
            constants::MEDIA_TYPE_BUNDLE
        ))
    }))
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/referrers_tests.rs"]
    mod tests;
}
