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
//! serving it.** [`find_candidates`] always also tries the fallback tag in
//! that case — not only when the referrers API errors or is unsupported —
//! before the caller is allowed to conclude a referrer is genuinely absent
//! (e.g. `ArtifactUntrusted`): a mirror may answer the referrers API with an
//! incomplete or empty result (it is not guaranteed to proxy it faithfully)
//! while its fallback tag is complete. This is in addition to the existing
//! API/no-API split (a mirror with no Referrers API at all lands on the
//! fallback tag too).

use super::constants;
use super::dsse::{self, BundleCheck, TrustedKey, VerifiedStatement};
use super::error::{Error, Result};
use super::oci::{self, Descriptor, Index, Source};

/// Every referrer descriptor whose `artifactType` is `want`, found via the
/// referrers API, the fallback tag, or both — per the staleness rule above.
pub fn find_candidates(
    source: &Source<'_>,
    subject_digest: &str,
    want_artifact_type: &str,
) -> Result<Vec<Descriptor>> {
    let api = try_referrers_api(source, subject_digest)?;
    let mut candidates = api
        .as_ref()
        .map(|list| filter(list, want_artifact_type))
        .unwrap_or_default();

    // The API answered (even with zero matches) or did not: either way, a
    // zero-candidate result is inconclusive (edge-cache staleness, or no
    // Referrers API support at all), so also check the fallback tag.
    if candidates.is_empty() {
        if let Some(tag_list) = try_fallback_tag(source, subject_digest)? {
            candidates = filter(&tag_list, want_artifact_type);
        }
    }
    Ok(candidates)
}

fn filter(list: &[Descriptor], want: &str) -> Vec<Descriptor> {
    list.iter()
        .filter(|d| d.artifact_type.as_deref() == Some(want))
        .take(constants::MAX_REFERRERS as usize)
        .cloned()
        .collect()
}

/// `GET /v2/<repo>/referrers/<digest>`. `Ok(None)` when every base refuses
/// or lacks the endpoint (a 404 — the production host always has it, but a
/// mirror may not, layout-v2 §7.10 A4); `Ok(Some(index.manifests))` on a
/// 200, even an empty one.
fn try_referrers_api(source: &Source<'_>, subject_digest: &str) -> Result<Option<Vec<Descriptor>>> {
    let suffix = format!("referrers/{subject_digest}");
    for base in source.bases {
        match oci::get_from_base(source, base, &suffix, &[], constants::MANIFEST_MAX_BYTES) {
            Ok((200, bytes)) => {
                let index: Index = serde_json::from_slice(&bytes)
                    .map_err(|e| Error::ArtifactCorrupt(format!("{base}: referrers index: {e}")))?;
                return Ok(Some(index.manifests));
            }
            Ok((404, _)) => continue,
            // A retired repository (a 410, §2) is permanent: never read as
            // "nothing here", and never a reason to try the next base or the
            // fallback tag.
            Err(e) if e.is_gone() => return Err(e),
            Ok(_) | Err(_) => continue,
        }
    }
    Ok(None)
}

/// The tag-schema fallback, `manifests/sha256-<hex>` (no colon): also an OCI
/// image index of referrer descriptors, for a host or mirror with no
/// Referrers API. `Ok(None)` if no base serves it either.
fn try_fallback_tag(source: &Source<'_>, subject_digest: &str) -> Result<Option<Vec<Descriptor>>> {
    let Some(hex) = subject_digest.strip_prefix("sha256:") else {
        return Err(Error::InvalidInput(format!(
            "subject digest {subject_digest:?} is not sha256:<hex>"
        )));
    };
    let suffix = format!("manifests/sha256-{hex}");
    let accept = oci::manifest_accept_header();
    for base in source.bases {
        match oci::get_from_base(
            source,
            base,
            &suffix,
            &accept,
            constants::MANIFEST_MAX_BYTES,
        ) {
            Ok((200, bytes)) => {
                let index: Index = serde_json::from_slice(&bytes).map_err(|e| {
                    Error::ArtifactCorrupt(format!("{base}: fallback-tag index: {e}"))
                })?;
                return Ok(Some(index.manifests));
            }
            Ok((404, _)) => continue,
            // A retired repository (a 410, §2) is permanent: never read as
            // "nothing here", and never a reason to try the next base or the
            // fallback tag.
            Err(e) if e.is_gone() => return Err(e),
            Ok(_) | Err(_) => continue,
        }
    }
    Ok(None)
}

/// Fetch one signature-bundle (or revocation-bundle) referrer descriptor's
/// bundle: GET its manifest, check it has exactly one layer of
/// `constants::MEDIA_TYPE_BUNDLE`, and GET that layer. Returns the layer's
/// bytes and its digest.
pub fn fetch_bundle(source: &Source<'_>, descriptor: &Descriptor) -> Result<(Vec<u8>, String)> {
    let manifest_fetched =
        oci::fetch_by_digest(source, &descriptor.digest, constants::MANIFEST_MAX_BYTES)?;
    let manifest: oci::Manifest = serde_json::from_slice(&manifest_fetched.bytes)
        .map_err(|e| Error::ArtifactCorrupt(format!("referrer manifest: {e}")))?;
    let [layer] = manifest.layers.as_slice() else {
        return Err(Error::ArtifactCorrupt(format!(
            "signature referrer {} has {} layers, want exactly 1",
            descriptor.digest,
            manifest.layers.len()
        )));
    };
    if layer.media_type != constants::MEDIA_TYPE_BUNDLE {
        return Err(Error::ArtifactCorrupt(format!(
            "signature referrer {} layer mediaType {:?}, want {:?}",
            descriptor.digest,
            layer.media_type,
            constants::MEDIA_TYPE_BUNDLE
        )));
    }
    let blob = oci::fetch_blob_by_digest(source, &layer.digest, constants::BUNDLE_MAX_BYTES)?;
    Ok((blob.bytes, layer.digest.clone()))
}

/// Fetch and check one signature-bundle referrer descriptor: its bundle
/// ([`fetch_bundle`]), then the DSSE envelope ([`dsse::check_bundle`]).
///
/// A referrer that cannot be fetched, or is not one layer of
/// `constants::MEDIA_TYPE_BUNDLE`, is [`BundleCheck::Unreadable`] like a bundle
/// this fetcher does not read: the caller moves on to the next candidate
/// (docs/guides/fetch-v1.md §4). An `Err` ends the search: a `410` (§2), or a
/// bundle whose signature verified under a trusted key over a payload that is
/// not a statement.
pub fn check_one(
    source: &Source<'_>,
    descriptor: &Descriptor,
    trust: &[TrustedKey],
) -> Result<BundleCheck> {
    let (bytes, layer_digest) = match fetch_bundle(source, descriptor) {
        Ok(fetched) => fetched,
        Err(e) if e.is_gone() => return Err(e),
        Err(e) => return Ok(BundleCheck::Unreadable(e.to_string())),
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
/// that names a signature referrer (the referrers API on the bases in order,
/// then the fallback tag), its signature and revocation referrers, each capped
/// at `constants::MAX_REFERRERS`, and, when no answer named a signature, the
/// last failure that kept a base from answering (`None` when every base
/// answered 404, or with a listing that names none).
pub struct Listing {
    /// Whether an answer named a signature referrer.
    pub found: bool,
    /// The signature referrers (`constants::MEDIA_TYPE_BUNDLE`).
    pub signatures: Vec<Descriptor>,
    /// The revocation referrers (`constants::REVOCATION_ARTIFACT_TYPE`).
    pub revocations: Vec<Descriptor>,
    /// Why a base did not answer, when none did.
    pub failure: Option<Error>,
}

/// Read `subject_digest`'s listing exactly as the signature lookup does. Its
/// error is only ever a 410's ([`Error::is_gone`]): every other failure is
/// recorded on the listing. The source's budget is the call's: the retry
/// table, or the installed-build check's single attempt.
pub fn read_listing(source: &Source<'_>, subject_digest: &str) -> Result<Listing> {
    let mut listing = Listing {
        found: false,
        signatures: Vec::new(),
        revocations: Vec::new(),
        failure: None,
    };
    let Some(hex) = subject_digest.strip_prefix("sha256:") else {
        return Err(Error::InvalidInput(format!(
            "subject digest {subject_digest:?} is not sha256:<hex>"
        )));
    };
    // The referrers API is not a manifests/<ref> GET, so it sends no Accept.
    let steps = [
        (format!("referrers/{subject_digest}"), Vec::new()),
        (
            format!("manifests/sha256-{hex}"),
            oci::manifest_accept_header(),
        ),
    ];
    for (suffix, accept) in &steps {
        let Some(index) = listing_index(source, suffix, accept, &mut listing.failure)? else {
            continue;
        };
        let signatures = filter(&index, constants::MEDIA_TYPE_BUNDLE);
        if signatures.is_empty() {
            // Not a listing of this manifest's signature: try the fallback tag.
            continue;
        }
        listing.found = true;
        listing.signatures = signatures;
        listing.revocations = filter(&index, constants::REVOCATION_ARTIFACT_TYPE);
        return Ok(listing);
    }
    Ok(listing)
}

/// The first base that serves a 200 with a parsable index, recording on
/// `failure` why a base did not answer.
fn listing_index(
    source: &Source<'_>,
    suffix: &str,
    accept: &[(String, String)],
    failure: &mut Option<Error>,
) -> Result<Option<Vec<Descriptor>>> {
    for base in source.bases {
        let Ok(url) = oci::wire_url(base, suffix) else {
            continue;
        };
        match oci::get_from_base(source, base, suffix, accept, constants::MANIFEST_MAX_BYTES) {
            Ok((200, bytes)) => match serde_json::from_slice::<Index>(&bytes) {
                Ok(index) => return Ok(Some(index.manifests)),
                Err(e) => {
                    *failure = Some(Error::SourceUnreachable(format!(
                        "{url} is not a referrers listing: {e}"
                    )));
                }
            },
            Ok((404, _)) => {}
            Ok((401, _)) => {
                *failure = Some(Error::SourceUnauthorized(format!("{url} returned 401")));
            }
            Ok((403, _)) => {
                *failure = Some(Error::SourceForbidden(format!("{url} returned 403")));
            }
            Ok((status, _)) => {
                *failure = Some(Error::SourceUnreachable(format!(
                    "{url} returned unexpected status {status}"
                )));
            }
            Err(e) if e.is_gone() => return Err(e),
            Err(e) => *failure = Some(e),
        }
    }
    Ok(None)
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

/// The first of `candidates` whose bundle verifies under a trusted key. A
/// candidate that does not verify is passed over, whatever the reason
/// ([`check_one`]); only what `check_one` returns as an `Err` ends the search.
/// When none verifies, the error says how many were skipped as unreadable.
fn first_verified(
    source: &Source<'_>,
    subject_digest: &str,
    candidates: &[Descriptor],
    trust: &[TrustedKey],
) -> Result<VerifiedStatement> {
    let mut skipped = 0;
    for d in candidates {
        match check_one(source, d, trust)? {
            BundleCheck::Verified(stmt) => return Ok(stmt),
            BundleCheck::Unreadable(_) => skipped += 1,
            BundleCheck::NotVerified => {}
        }
    }
    Err(Error::ArtifactUntrusted(format!(
        "no referrer of {subject_digest} (checked the referrers API and the fallback tag) \
         carries a {} signature that verifies under a trusted key{}",
        constants::MEDIA_TYPE_BUNDLE,
        skipped_detail(skipped)
    )))
}

/// [`find_trusted_statement`] over a listing read once ([`read_listing`]),
/// which it returns beside the statement: an install, a lock and an update read
/// their revocation candidates from it at no extra listing request.
pub fn trusted_statement_with_listing(
    source: &Source<'_>,
    subject_digest: &str,
    trust: &[TrustedKey],
) -> Result<(VerifiedStatement, Listing)> {
    let listing = read_listing(source, subject_digest)?;
    let stmt = first_verified(source, subject_digest, &listing.signatures, trust)?;
    Ok((stmt, listing))
}

/// Find a referrer of `subject_digest` whose bundle verifies under a
/// trusted key, trying every candidate (a key rotation adds a second
/// bundle, never a second signature in one envelope) before giving up
/// ([`first_verified`]).
pub fn find_trusted_statement(
    source: &Source<'_>,
    subject_digest: &str,
    trust: &[TrustedKey],
) -> Result<VerifiedStatement> {
    let candidates = find_candidates(source, subject_digest, constants::MEDIA_TYPE_BUNDLE)?;
    first_verified(source, subject_digest, &candidates, trust)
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
        let Ok(manifest) = serde_json::from_slice::<oci::Manifest>(&bytes) else {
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

#[cfg(test)]
mod tests {
    use super::*;
    use base64::Engine as _;
    use ed25519_dalek::{Signer, SigningKey};
    use std::path::{Path, PathBuf};

    const OTHER_LAYER_TYPE: &str = "application/vnd.example.layer+json";

    fn key(seed: u8) -> SigningKey {
        SigningKey::from_bytes(&[seed; 32])
    }

    fn trust(signer: &SigningKey) -> Vec<TrustedKey> {
        vec![TrustedKey {
            keyid: "the-key".to_string(),
            key: signer.verifying_key().to_bytes(),
        }]
    }

    fn statement() -> Vec<u8> {
        serde_json::to_vec(&serde_json::json!({
            "_type": constants::STATEMENT_TYPE,
            "subject": [{"name": "artifact", "digest": {"sha256": "ab".repeat(32)}}],
            "predicateType": "https://example.com/predicate/v1",
            "predicate": {"k": "v"},
        }))
        .unwrap()
    }

    /// A bundle of `payload`, signed by `signer`.
    fn bundle(signer: &SigningKey, payload: &[u8]) -> Vec<u8> {
        let b64 = base64::engine::general_purpose::STANDARD;
        let mut pae = format!(
            "DSSEv1 {} {} {} ",
            constants::DSSE_PAYLOAD_TYPE.len(),
            constants::DSSE_PAYLOAD_TYPE,
            payload.len()
        )
        .into_bytes();
        pae.extend_from_slice(payload);
        let sig = signer.sign(&pae);
        serde_json::to_vec(&serde_json::json!({
            "mediaType": constants::MEDIA_TYPE_BUNDLE,
            "verificationMaterial": {"publicKey": {"hint": "hint"}},
            "dsseEnvelope": {
                "payload": b64.encode(payload),
                "payloadType": constants::DSSE_PAYLOAD_TYPE,
                "signatures": [{"sig": b64.encode(sig.to_bytes()), "keyid": "hint"}],
            },
        }))
        .unwrap()
    }

    /// Documents that are not a signature bundle this fetcher reads.
    fn unreadable_bundles() -> Vec<(&'static str, Vec<u8>)> {
        let envelope = |payload_type: &str, payload: &str, signatures: serde_json::Value| {
            serde_json::to_vec(&serde_json::json!({
                "mediaType": constants::MEDIA_TYPE_BUNDLE,
                "dsseEnvelope": {
                    "payload": payload,
                    "payloadType": payload_type,
                    "signatures": signatures,
                },
            }))
            .unwrap()
        };
        let one = serde_json::json!([{"sig": "AAAA"}]);
        vec![
            ("not JSON", b"not json\n".to_vec()),
            ("a JSON array", b"[]\n".to_vec()),
            (
                "no envelope",
                br#"{"mediaType":"application/vnd.example.bundle+json"}"#.to_vec(),
            ),
            (
                "another payloadType",
                envelope("application/vnd.example.payload+json", "e30=", one.clone()),
            ),
            (
                "a payload that is not base64",
                envelope(constants::DSSE_PAYLOAD_TYPE, "not base64 !", one),
            ),
            (
                "no signatures",
                envelope(constants::DSSE_PAYLOAD_TYPE, "e30=", serde_json::json!([])),
            ),
        ]
    }

    /// A `file://` route tree of one subject and the signature referrers listed
    /// for it, in the order they are added.
    struct Tree {
        root: PathBuf,
        subject: String,
        listed: Vec<serde_json::Value>,
    }

    impl Tree {
        fn new(name: &str) -> Tree {
            use std::time::{SystemTime, UNIX_EPOCH};
            let nanos = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            let root = std::env::temp_dir().join(format!(
                "ocifetch-referrers-{name}-{}-{nanos:x}",
                std::process::id()
            ));
            for dir in ["manifests", "blobs", "referrers"] {
                std::fs::create_dir_all(root.join(dir)).unwrap();
            }
            let tree = Tree {
                root,
                subject: format!("sha256:{}", oci::sha256_hex(name.as_bytes())),
                listed: Vec::new(),
            };
            tree.write_listing();
            tree
        }

        fn write_listing(&self) {
            let index = serde_json::to_vec(&serde_json::json!({
                "schemaVersion": 2,
                "mediaType": constants::MEDIA_TYPE_INDEX,
                "manifests": self.listed,
            }))
            .unwrap();
            std::fs::write(self.root.join("referrers").join(&self.subject), index).unwrap();
        }

        /// Store `bytes` as a blob and return its layer descriptor.
        fn blob(&self, bytes: &[u8], media_type: &str) -> serde_json::Value {
            let digest = format!("sha256:{}", oci::sha256_hex(bytes));
            std::fs::write(self.root.join("blobs").join(&digest), bytes).unwrap();
            serde_json::json!({"mediaType": media_type, "digest": digest, "size": bytes.len()})
        }

        /// List one more signature referrer: a manifest over `layers`. Returns
        /// its digest.
        fn refer(&mut self, layers: Vec<serde_json::Value>) -> String {
            let manifest = serde_json::to_vec(&serde_json::json!({
                "schemaVersion": 2,
                "mediaType": constants::MEDIA_TYPE_MANIFEST,
                "artifactType": constants::MEDIA_TYPE_BUNDLE,
                "layers": layers,
                "subject": {
                    "mediaType": constants::MEDIA_TYPE_MANIFEST,
                    "digest": self.subject,
                    "size": 2,
                },
            }))
            .unwrap();
            let digest = format!("sha256:{}", oci::sha256_hex(&manifest));
            std::fs::write(self.root.join("manifests").join(&digest), &manifest).unwrap();
            self.listed.push(serde_json::json!({
                "mediaType": constants::MEDIA_TYPE_MANIFEST,
                "digest": digest,
                "size": manifest.len(),
                "artifactType": constants::MEDIA_TYPE_BUNDLE,
            }));
            self.write_listing();
            digest
        }

        /// List a referrer whose one bundle layer is `bytes`. Returns the
        /// layer's digest.
        fn refer_bundle(&mut self, bytes: &[u8]) -> String {
            let layer = self.blob(bytes, constants::MEDIA_TYPE_BUNDLE);
            let digest = layer["digest"].as_str().unwrap().to_string();
            self.refer(vec![layer]);
            digest
        }

        /// Both walkers' answers for the subject.
        fn search(&self, trust: &[TrustedKey]) -> [Result<VerifiedStatement>; 2] {
            let bases = [format!("file://{}", self.root.display())];
            let client = super::super::http::Client::new();
            let auth = super::super::http::AuthConfig { static_token: None };
            let source = Source {
                bases: &bases,
                client: &client,
                auth: &auth,
                budget: super::super::http::Budget::default(),
            };
            [
                find_trusted_statement(&source, &self.subject, trust),
                trusted_statement_with_listing(&source, &self.subject, trust).map(|(s, _)| s),
            ]
        }
    }

    impl Drop for Tree {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    fn assert_verified(tree: &Tree, signer: &SigningKey, bundle_layer: &str, what: &str) {
        for found in tree.search(&trust(signer)) {
            match found {
                Ok(stmt) => assert_eq!(stmt.bundle_layer_digest, bundle_layer, "{what}"),
                Err(e) => panic!("{what}: {e}"),
            }
        }
    }

    #[test]
    fn an_unreadable_bundle_is_skipped_before_and_after_the_valid_one() {
        let signer = key(7);
        for (i, (what, doc)) in unreadable_bundles().into_iter().enumerate() {
            let mut first = Tree::new(&format!("unreadable-first-{i}"));
            first.refer_bundle(&doc);
            let valid = first.refer_bundle(&bundle(&signer, &statement()));
            assert_verified(&first, &signer, &valid, what);

            let mut last = Tree::new(&format!("unreadable-last-{i}"));
            let valid = last.refer_bundle(&bundle(&signer, &statement()));
            last.refer_bundle(&doc);
            assert_verified(&last, &signer, &valid, what);
        }
    }

    #[test]
    fn a_referrer_that_is_not_one_bundle_layer_is_skipped() {
        let signer = key(7);
        let mut tree = Tree::new("not-one-bundle-layer");
        let other = bundle(&key(8), &statement());
        let two = vec![
            tree.blob(&other, constants::MEDIA_TYPE_BUNDLE),
            tree.blob(b"second layer\n", constants::MEDIA_TYPE_BUNDLE),
        ];
        tree.refer(two);
        tree.refer(Vec::new());
        let other_type = vec![tree.blob(&other, OTHER_LAYER_TYPE)];
        tree.refer(other_type);
        let valid = tree.refer_bundle(&bundle(&signer, &statement()));
        assert_verified(
            &tree,
            &signer,
            &valid,
            "two layers, no layer, another layer type",
        );
    }

    #[test]
    fn a_referrer_whose_bytes_do_not_match_their_digest_is_skipped() {
        let signer = key(7);
        let mut tree = Tree::new("digest-mismatch");
        // A layer whose blob holds other bytes than its descriptor names.
        let layer = tree.refer_bundle(&bundle(&key(8), &statement()));
        std::fs::write(tree.root.join("blobs").join(&layer), b"other bytes\n").unwrap();
        // A referrer manifest whose bytes are not the listed digest's.
        let layer = tree.blob(&bundle(&key(9), &statement()), constants::MEDIA_TYPE_BUNDLE);
        let manifest = tree.refer(vec![layer]);
        std::fs::write(tree.root.join("manifests").join(&manifest), b"{}").unwrap();
        let valid = tree.refer_bundle(&bundle(&signer, &statement()));
        assert_verified(&tree, &signer, &valid, "digest mismatch");
    }

    #[test]
    fn no_bundle_verifying_beside_an_unreadable_one_is_untrusted() {
        let signer = key(7);
        for (i, (what, doc)) in unreadable_bundles().into_iter().enumerate() {
            let mut tree = Tree::new(&format!("none-valid-{i}"));
            tree.refer_bundle(&doc);
            tree.refer_bundle(&bundle(&key(8), &statement()));
            for found in tree.search(&trust(&signer)) {
                match found {
                    Err(Error::ArtifactUntrusted(_)) => {}
                    Err(e) => panic!("{what}: {e}"),
                    Ok(_) => panic!("{what}: verified"),
                }
            }
        }
    }

    /// Two unreadable referrers and a readable bundle no trusted key signed:
    /// the message counts the two, and counts nothing when none was skipped.
    #[test]
    fn untrusted_says_how_many_unreadable_referrers_were_skipped() {
        let signer = key(7);
        let mut tree = Tree::new("skipped-count");
        tree.refer_bundle(b"not json");
        tree.refer_bundle(&bundle(&key(8), &statement()));
        let one = tree.blob(b"one", constants::MEDIA_TYPE_BUNDLE);
        let two = tree.blob(b"two", constants::MEDIA_TYPE_BUNDLE);
        tree.refer(vec![one, two]);
        for found in tree.search(&trust(&signer)) {
            match found {
                Err(Error::ArtifactUntrusted(detail)) => assert!(
                    detail.ends_with("; unreadable referrers skipped: 2"),
                    "{detail}"
                ),
                Err(e) => panic!("{e}"),
                Ok(_) => panic!("verified"),
            }
        }

        let mut tree = Tree::new("skipped-none");
        tree.refer_bundle(&bundle(&key(8), &statement()));
        for found in tree.search(&trust(&signer)) {
            match found {
                Err(Error::ArtifactUntrusted(detail)) => {
                    assert!(!detail.contains("skipped"), "{detail}")
                }
                Err(e) => panic!("{e}"),
                Ok(_) => panic!("verified"),
            }
        }
    }

    #[test]
    fn skipped_detail_counts_and_is_empty_for_none() {
        assert_eq!(skipped_detail(0), "");
        assert_eq!(skipped_detail(1), "; unreadable referrers skipped: 1");
        assert_eq!(skipped_detail(3), "; unreadable referrers skipped: 3");
    }

    #[test]
    fn a_signed_payload_that_is_not_a_statement_is_corrupt_before_a_valid_bundle() {
        let signer = key(7);
        let mut tree = Tree::new("signed-not-a-statement");
        tree.refer_bundle(&bundle(&signer, br#"{"note":"not a statement"}"#));
        tree.refer_bundle(&bundle(&signer, &statement()));
        for found in tree.search(&trust(&signer)) {
            match found {
                Err(Error::ArtifactCorrupt(_)) => {}
                Err(e) => panic!("{e}"),
                Ok(_) => panic!("verified"),
            }
        }
    }

    /// An OCI image layout holding `blobs`; returns its root.
    fn layout(name: &str, blobs: &[&[u8]]) -> PathBuf {
        let tree = Tree::new(name);
        let root = tree.root.join("layout");
        let dir = root.join("blobs").join("sha256");
        std::fs::create_dir_all(&dir).unwrap();
        for blob in blobs {
            std::fs::write(dir.join(oci::sha256_hex(blob)), blob).unwrap();
        }
        std::mem::forget(tree);
        root
    }

    fn local(bundle_bytes: &[u8]) -> LocalReferrer {
        let manifest = serde_json::json!({
            "schemaVersion": 2,
            "mediaType": constants::MEDIA_TYPE_MANIFEST,
            "artifactType": constants::MEDIA_TYPE_BUNDLE,
            "layers": [{
                "mediaType": constants::MEDIA_TYPE_BUNDLE,
                "digest": format!("sha256:{}", oci::sha256_hex(bundle_bytes)),
                "size": bundle_bytes.len(),
            }],
        });
        LocalReferrer {
            digest: format!(
                "sha256:{}",
                oci::sha256_hex(&serde_json::to_vec(&manifest).unwrap())
            ),
            manifest: serde_json::from_value(manifest).unwrap(),
        }
    }

    fn remove(root: &Path) {
        let _ = std::fs::remove_dir_all(root.parent().unwrap());
    }

    #[test]
    fn a_local_unreadable_bundle_is_skipped() {
        let signer = key(7);
        let valid = bundle(&signer, &statement());
        for (i, (what, doc)) in unreadable_bundles().into_iter().enumerate() {
            let root = layout(&format!("local-{i}"), &[&doc, &valid]);
            let refs = [local(&doc), local(&valid)];
            let subject = format!("sha256:{}", "cd".repeat(32));
            match verify_local_referrer(&root, &refs, &subject, &trust(&signer)) {
                Ok(stmt) => assert_eq!(
                    stmt.bundle_layer_digest,
                    format!("sha256:{}", oci::sha256_hex(&valid)),
                    "{what}"
                ),
                Err(e) => panic!("{what}: {e}"),
            }
            // Alone, it is the reason nothing verified.
            match verify_local_referrer(&root, &refs[..1], &subject, &trust(&signer)) {
                Err(Error::ArtifactUntrusted(_)) => {}
                Err(e) => panic!("{what}: {e}"),
                Ok(_) => panic!("{what}: verified"),
            }
            remove(&root);
        }
    }
}
