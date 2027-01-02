//! DSSE + in-toto verification (layout-v2 spec §4.1-4.3, plan §1.1.3 "Trust").
//!
//! A key-based Sigstore bundle v0.3: no certificate, no transparency log —
//! `verificationMaterial` carries only a public-key `hint`, which this module
//! never trusts on its own (a hint is an optimization, not an identity). The
//! cryptographic decision is always "does this signature verify against one
//! of OUR pinned key bytes", tried over every signature in the envelope.

use std::collections::HashMap;

use serde::Deserialize;

use super::constants;
use super::error::{Error, Result};
use super::json;
use super::printed::signed_text;
use super::trust::TrustedKey;

/// A Sigstore bundle v0.3, reduced to the key-based shape layout-v2 §4.2
/// produces: `{"verificationMaterial":{"publicKey":{"hint":...}},
/// "dsseEnvelope":{"payload":...,"payloadType":...,"signatures":[...]}}`.
#[derive(Deserialize)]
struct Bundle {
    #[serde(rename = "dsseEnvelope")]
    dsse_envelope: DsseEnvelope,
}

#[derive(Deserialize)]
struct DsseEnvelope {
    /// Base64-encoded statement bytes.
    payload: String,
    #[serde(rename = "payloadType")]
    payload_type: String,
    signatures: Vec<DsseSignature>,
}

#[derive(Deserialize)]
struct DsseSignature {
    /// Base64-encoded raw signature.
    sig: String,
}

/// The in-toto Statement v1, after the subject/predicateType/abi checks.
/// `predicate` is the verified object verbatim (seam `Resolved.predicate`).
pub struct VerifiedStatement {
    pub subject_sha256: String,
    pub predicate_type: String,
    pub predicate: serde_json::Value,
    /// The keyid of the trusted key that verified this bundle.
    pub signed_by: String,
    /// The digest of the referrer manifest that carried this bundle, and of
    /// its one layer (the bundle bytes this function verified). Filled in
    /// by the caller (`referrers.rs`), which is the one that fetched them;
    /// empty here because [`verify_bundle`] only ever sees the layer bytes.
    pub bundle_manifest_digest: String,
    pub bundle_layer_digest: String,
}

/// DSSE's Pre-Authentication Encoding (the DSSE spec):
/// `"DSSEv1" SP LEN(type) SP type SP LEN(body) SP body`.
fn pae(payload_type: &str, payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(payload.len() + payload_type.len() + 32);
    out.extend_from_slice(b"DSSEv1");
    out.push(b' ');
    out.extend_from_slice(payload_type.len().to_string().as_bytes());
    out.push(b' ');
    out.extend_from_slice(payload_type.as_bytes());
    out.push(b' ');
    out.extend_from_slice(payload.len().to_string().as_bytes());
    out.push(b' ');
    out.extend_from_slice(payload);
    out
}

/// What reading one signature bundle found ([`check_bundle`]).
pub enum BundleCheck {
    /// A signature verified under a trusted key, over a payload that is a
    /// statement of the expected type.
    Verified(VerifiedStatement),
    /// A bundle this fetcher reads, none of whose signatures verifies under a
    /// trusted key.
    NotVerified,
    /// Not a signature bundle this fetcher reads, and why.
    Unreadable(String),
}

/// A trusted key signed the bundle, over a payload that is no statement of the
/// type asked for.
#[derive(Debug)]
pub struct BadStatement {
    pub detail: String,
    /// Whether the statement repeats a key: what it says depends on the reader,
    /// so no call goes past it.
    pub repeats_key: bool,
}

/// Why [`check_bundle`] has no answer.
#[derive(Debug)]
pub enum CheckError {
    Statement(BadStatement),
    /// This build cannot tell whether the signature verifies: the error of the
    /// call, never a bundle to pass over.
    CannotVerify(Error),
}

impl From<BadStatement> for CheckError {
    fn from(bad: BadStatement) -> CheckError {
        CheckError::Statement(bad)
    }
}

impl From<CheckError> for Error {
    fn from(e: CheckError) -> Error {
        match e {
            CheckError::Statement(bad) => Error::ArtifactCorrupt(bad.detail),
            CheckError::CannotVerify(e) => e,
        }
    }
}

/// The envelope of a signature bundle and its decoded payload, or why the
/// bytes are not a bundle this fetcher reads.
fn read_envelope(bundle_bytes: &[u8]) -> std::result::Result<(DsseEnvelope, Vec<u8>), String> {
    if bundle_bytes.len() as u64 > constants::BUNDLE_MAX_BYTES {
        return Err(format!(
            "signature bundle is {} bytes, over the {}-byte cap",
            bundle_bytes.len(),
            constants::BUNDLE_MAX_BYTES
        ));
    }
    let bundle: Bundle = json::strict(bundle_bytes)
        .map_err(|e| format!("signature bundle is not valid JSON: {e}"))?;
    let env = bundle.dsse_envelope;
    if env.payload_type != constants::DSSE_PAYLOAD_TYPE {
        return Err(format!(
            "the bundle has another DSSE payloadType than {}",
            constants::DSSE_PAYLOAD_TYPE
        ));
    }
    if env.signatures.is_empty() {
        return Err("DSSE envelope carries no signatures".to_string());
    }
    if env.signatures.len() as u32 > constants::DSSE_MAX_SIGNATURES {
        return Err(format!(
            "DSSE envelope carries {} signatures, over the {} cap",
            env.signatures.len(),
            constants::DSSE_MAX_SIGNATURES
        ));
    }
    let payload =
        b64_decode(&env.payload).map_err(|_| "the DSSE payload is not base64".to_string())?;
    Ok((env, payload))
}

/// Check one bundle's DSSE envelope against the trust list. Does **not** check
/// the predicate against the request; `ensure.rs` does that (plan §1.3's
/// guarantees).
///
/// Bytes that are not a bundle this fetcher reads are
/// [`BundleCheck::Unreadable`], and a bundle no signature of which verifies
/// under a trusted key is [`BundleCheck::NotVerified`]: neither is an error,
/// and a caller trying several referrers moves on to the next
/// (docs/guides/fetch-v1.md §4). An `Err` is a bundle whose signature verified
/// under a trusted key over a payload that is not a statement of
/// `expected_statement_type` (`ArtifactCorrupt` as an [`Error`]), or a signature
/// this build cannot check.
///
/// A signature counts only under the algorithm of the key it is tried with
/// ([`TrustedKey::verifies`]), and every key of a call's list is of its channel's
/// one algorithm.
///
/// `bundle_bytes` is the raw layer blob (already size/digest verified by the
/// caller, the same byte-order rule as the artifact layer itself).
pub fn check_bundle(
    bundle_bytes: &[u8],
    trust: &[TrustedKey],
    expected_statement_type: &str,
) -> std::result::Result<BundleCheck, CheckError> {
    let bad = |detail: String| BadStatement {
        detail,
        repeats_key: false,
    };
    let (env, payload) = match read_envelope(bundle_bytes) {
        Ok(read) => read,
        Err(reason) => return Ok(BundleCheck::Unreadable(reason)),
    };
    let pae_bytes = pae(&env.payload_type, &payload);

    let mut signed_by: Option<String> = None;
    'keys: for tk in trust {
        for sig in &env.signatures {
            let Ok(signature) = b64_decode(&sig.sig) else {
                continue;
            };
            let verifies = tk.verifies(&pae_bytes, &signature);
            if verifies.map_err(CheckError::CannotVerify)? {
                signed_by = Some(tk.keyid.clone());
                break 'keys;
            }
        }
    }
    let Some(signed_by) = signed_by else {
        return Ok(BundleCheck::NotVerified);
    };

    let statement: Statement = json::strict(&payload).map_err(|e| BadStatement {
        detail: format!("in-toto statement is not valid JSON: {e}"),
        repeats_key: e.class == json::Class::RepeatedKey,
    })?;
    if statement.statement_type != expected_statement_type {
        return Err(bad(format!(
            "statement _type is {}, want {expected_statement_type:?}",
            signed_text("_type", &statement.statement_type)
        ))
        .into());
    }
    // Whether `predicate_type` is the one the caller actually wanted (an
    // artifact vs. a goldens vs. a fixtures statement) is the caller's
    // check, not this function's: `fetch_signed` and the platform-manifest
    // path each know which predicate type they asked for.
    let Some(subject) = statement.subject.first() else {
        return Err(bad("statement has no subject".to_string()).into());
    };
    let Some(subject_sha256) = subject.digest.get("sha256") else {
        return Err(bad("statement subject has no sha256 digest".to_string()).into());
    };

    Ok(BundleCheck::Verified(VerifiedStatement {
        subject_sha256: subject_sha256.clone(),
        predicate_type: statement.predicate_type,
        predicate: statement.predicate,
        signed_by,
        bundle_manifest_digest: String::new(),
        bundle_layer_digest: String::new(),
    }))
}

/// [`check_bundle`], for a caller that verifies the one bundle it holds: a
/// bundle that is unreadable, or that no trusted key signed, is
/// `Err(ArtifactUntrusted)`.
pub fn verify_bundle(
    bundle_bytes: &[u8],
    trust: &[TrustedKey],
    expected_statement_type: &str,
) -> Result<VerifiedStatement> {
    match check_bundle(bundle_bytes, trust, expected_statement_type)? {
        BundleCheck::Verified(stmt) => Ok(stmt),
        BundleCheck::NotVerified => Err(Error::ArtifactUntrusted(
            "no signature in the bundle verifies under a trusted key".to_string(),
        )),
        BundleCheck::Unreadable(reason) => Err(Error::ArtifactUntrusted(reason)),
    }
}

#[derive(Deserialize)]
struct Statement {
    #[serde(rename = "_type")]
    statement_type: String,
    subject: Vec<Subject>,
    #[serde(rename = "predicateType")]
    predicate_type: String,
    predicate: serde_json::Value,
}

#[derive(Deserialize)]
struct Subject {
    digest: HashMap<String, String>,
}

fn b64_decode(s: &str) -> std::result::Result<Vec<u8>, base64::DecodeError> {
    use base64::Engine as _;
    base64::engine::general_purpose::STANDARD.decode(s.trim())
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/dsse_tests.rs"]
    mod tests;
}
