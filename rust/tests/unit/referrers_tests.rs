//! The unit tests of `src/ocifetch/referrers.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::referrers::tests`). They live outside the published crate.

use super::*;
use base64::Engine as _;
use ed25519_dalek::{Signer, SigningKey};
use std::path::{Path, PathBuf};

const OTHER_LAYER_TYPE: &str = "application/vnd.example.layer+json";

fn key(seed: u8) -> SigningKey {
    SigningKey::from_bytes(&[seed; 32])
}

fn hex_of(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn trust(signer: &SigningKey) -> Vec<TrustedKey> {
    vec![TrustedKey {
        keyid: "the-key".to_string(),
        ..TrustedKey::from_hex(&hex_of(&signer.verifying_key().to_bytes())).unwrap()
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

    /// The lookup's answer for the subject.
    fn search(&self, trust: &[TrustedKey]) -> Result<VerifiedStatement> {
        let bases = [format!("file://{}", self.root.display())];
        let client = super::super::http::Client::new();
        let auth = super::super::http::AuthConfig { static_token: None };
        let source = Source {
            bases: &bases,
            client: &client,
            auth: &auth,
            budget: super::super::http::Budget::default(),
        };
        artifact_statement(&source, &self.subject, trust, false)?
            .signature
            .map_err(|unverified| unverified.refusal(""))
    }
}

impl Drop for Tree {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn assert_verified(tree: &Tree, signer: &SigningKey, bundle_layer: &str, what: &str) {
    match tree.search(&trust(signer)) {
        Ok(stmt) => assert_eq!(stmt.bundle_layer_digest, bundle_layer, "{what}"),
        Err(e) => panic!("{what}: {e}"),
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
        match tree.search(&trust(&signer)) {
            Err(Error::ArtifactUntrusted(_)) => {}
            Err(e) => panic!("{what}: {e}"),
            Ok(_) => panic!("{what}: verified"),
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
    match tree.search(&trust(&signer)) {
        Err(Error::ArtifactUntrusted(detail)) => assert!(
            detail.ends_with("; unreadable referrers skipped: 2"),
            "{detail}"
        ),
        Err(e) => panic!("{e}"),
        Ok(_) => panic!("verified"),
    }

    let mut tree = Tree::new("skipped-none");
    tree.refer_bundle(&bundle(&key(8), &statement()));
    match tree.search(&trust(&signer)) {
        Err(Error::ArtifactUntrusted(detail)) => {
            assert!(!detail.contains("skipped"), "{detail}")
        }
        Err(e) => panic!("{e}"),
        Ok(_) => panic!("verified"),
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
    match tree.search(&trust(&signer)) {
        Err(Error::ArtifactCorrupt(_)) => {}
        Err(e) => panic!("{e}"),
        Ok(_) => panic!("verified"),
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
