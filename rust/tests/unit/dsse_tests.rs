//! The unit tests of `src/ocifetch/dsse.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::dsse::tests`). They live outside the published crate.

use super::*;

#[test]
fn pae_matches_dsse_spec_example() {
    // https://github.com/secure-systems-lab/dsse/blob/master/protocol.md
    let got = pae("http://example.com/HelloWorld", b"hello world");
    assert_eq!(
        got,
        b"DSSEv1 29 http://example.com/HelloWorld 11 hello world".to_vec()
    );
}

use base64::Engine as _;
use ed25519_dalek::{Signer, SigningKey};

fn key(seed: u8) -> SigningKey {
    SigningKey::from_bytes(&[seed; 32])
}

fn trust(signer: &SigningKey) -> Vec<TrustedKey> {
    let hex: String = signer
        .verifying_key()
        .to_bytes()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    vec![TrustedKey {
        keyid: "the-key".to_string(),
        ..TrustedKey::from_hex(&hex).unwrap()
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
fn bundle(signer: &SigningKey, payload: &[u8]) -> serde_json::Value {
    let b64 = base64::engine::general_purpose::STANDARD;
    let sig = signer.sign(&pae(constants::DSSE_PAYLOAD_TYPE, payload));
    serde_json::json!({
        "mediaType": constants::MEDIA_TYPE_BUNDLE,
        "verificationMaterial": {"publicKey": {"hint": "hint"}},
        "dsseEnvelope": {
            "payload": b64.encode(payload),
            "payloadType": constants::DSSE_PAYLOAD_TYPE,
            "signatures": [{"sig": b64.encode(sig.to_bytes()), "keyid": "hint"}],
        },
    })
}

fn bytes(doc: &serde_json::Value) -> Vec<u8> {
    serde_json::to_vec(doc).unwrap()
}

/// Documents that are not a signature bundle this fetcher reads.
fn unreadable_bundles(signer: &SigningKey) -> Vec<(&'static str, Vec<u8>)> {
    let good = bundle(signer, &statement());
    let mut other_payload_type = good.clone();
    other_payload_type["dsseEnvelope"]["payloadType"] =
        "application/vnd.example.payload+json".into();
    let mut payload_not_base64 = good.clone();
    payload_not_base64["dsseEnvelope"]["payload"] = "not base64 !".into();
    let mut no_signatures = good.clone();
    no_signatures["dsseEnvelope"]["signatures"] = serde_json::json!([]);
    let duplicate_key = String::from_utf8(bytes(&good)).unwrap().replacen(
        '{',
        r#"{"mediaType":"application/vnd.example+json","#,
        1,
    );
    vec![
        ("not JSON", b"not json\n".to_vec()),
        ("empty", Vec::new()),
        ("a JSON array", b"[]\n".to_vec()),
        ("a JSON string", b"\"text\"\n".to_vec()),
        (
            "no envelope",
            bytes(&serde_json::json!({"mediaType": "application/vnd.example.bundle+json"})),
        ),
        ("another payloadType", bytes(&other_payload_type)),
        ("a payload that is not base64", bytes(&payload_not_base64)),
        ("no signatures", bytes(&no_signatures)),
        ("a duplicate key", duplicate_key.into_bytes()),
    ]
}

#[test]
fn a_signed_bundle_verifies() {
    let signer = key(7);
    let good = bytes(&bundle(&signer, &statement()));
    let stmt = verify_bundle(&good, &trust(&signer), constants::STATEMENT_TYPE).unwrap();
    assert_eq!(stmt.signed_by, "the-key");
    assert_eq!(stmt.subject_sha256, "ab".repeat(32));
    assert!(matches!(
        check_bundle(&good, &trust(&signer), constants::STATEMENT_TYPE),
        Ok(BundleCheck::Verified(_))
    ));
}

#[test]
fn a_bundle_no_trusted_key_signed_is_not_verified() {
    let good = bytes(&bundle(&key(7), &statement()));
    let other = trust(&key(8));
    assert!(matches!(
        check_bundle(&good, &other, constants::STATEMENT_TYPE),
        Ok(BundleCheck::NotVerified)
    ));
    assert!(matches!(
        verify_bundle(&good, &other, constants::STATEMENT_TYPE),
        Err(Error::ArtifactUntrusted(_))
    ));
}

#[test]
fn an_unreadable_bundle_does_not_verify_and_is_not_corrupt() {
    let signer = key(7);
    for (what, doc) in unreadable_bundles(&signer) {
        match check_bundle(&doc, &trust(&signer), constants::STATEMENT_TYPE) {
            Ok(BundleCheck::Unreadable(reason)) => assert!(!reason.is_empty(), "{what}"),
            Ok(BundleCheck::Verified(_)) => panic!("{what}: verified"),
            Ok(BundleCheck::NotVerified) => panic!("{what}: read as a bundle"),
            Err(e) => panic!("{what}: {e:?}"),
        }
        match verify_bundle(&doc, &trust(&signer), constants::STATEMENT_TYPE) {
            Err(Error::ArtifactUntrusted(_)) => {}
            Err(e) => panic!("{what}: {e}"),
            Ok(_) => panic!("{what}: verified"),
        }
    }
}

/// At the signature cap a bundle is read; with one signature more, a
/// valid one first, it is not, so it does not verify.
#[test]
fn an_envelope_over_the_signature_cap_is_unreadable() {
    let signer = key(7);
    let mut doc = bundle(&signer, &statement());
    let one = doc["dsseEnvelope"]["signatures"][0].clone();
    let cap = constants::DSSE_MAX_SIGNATURES as usize;
    doc["dsseEnvelope"]["signatures"] = serde_json::Value::Array(vec![one.clone(); cap]);
    assert!(matches!(
        check_bundle(&bytes(&doc), &trust(&signer), constants::STATEMENT_TYPE),
        Ok(BundleCheck::Verified(_))
    ));
    doc["dsseEnvelope"]["signatures"] = serde_json::Value::Array(vec![one; cap + 1]);
    assert!(matches!(
        check_bundle(&bytes(&doc), &trust(&signer), constants::STATEMENT_TYPE),
        Ok(BundleCheck::Unreadable(_))
    ));
}

#[test]
fn a_signed_payload_that_is_not_a_statement_is_corrupt() {
    let signer = key(7);
    let payloads: [&[u8]; 4] = [
        br#"{"note":"not a statement"}"#,
        br#"{"_type":"x","_type":"y"}"#,
        b"not json",
        br#"{"_type":"https://example.com/Other/v1","subject":[],"predicateType":"p","predicate":{}}"#,
    ];
    for payload in payloads {
        let doc = bytes(&bundle(&signer, payload));
        let what = String::from_utf8_lossy(payload);
        assert!(
            matches!(
                check_bundle(&doc, &trust(&signer), constants::STATEMENT_TYPE).map_err(Error::from),
                Err(Error::ArtifactCorrupt(_))
            ),
            "{what}"
        );
        assert!(
            matches!(
                verify_bundle(&doc, &trust(&signer), constants::STATEMENT_TYPE),
                Err(Error::ArtifactCorrupt(_))
            ),
            "{what}"
        );
        // Under a key that did not sign it the payload is never parsed.
        assert!(
            matches!(
                check_bundle(&doc, &trust(&key(8)), constants::STATEMENT_TYPE),
                Ok(BundleCheck::NotVerified)
            ),
            "{what}"
        );
    }
}
