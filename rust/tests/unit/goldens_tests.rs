//! The unit tests of `src/ocifetch/goldens.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::goldens::tests`). They live outside the published crate.

use super::*;
use serde_json::json;

fn cand(manifest: &str, blob: &str, revision: u64, bundle: &str) -> Candidate {
    Candidate {
        manifest: manifest.into(),
        blob: blob.into(),
        revision,
        bytes: Vec::new(),
        predicate: json!({}),
        bundle_layer: bundle.into(),
        bundle_manifest: String::new(),
    }
}

#[test]
fn revision_integers_are_accepted() {
    for (text, want) in [
        ("0", 0u64),
        ("1", 1),
        ("9007199254740991", 9007199254740991),
    ] {
        let p: serde_json::Value =
            serde_json::from_str(&format!("{{\"revision\":{text}}}")).unwrap();
        assert_eq!(predicate_revision(&p).unwrap(), want, "{text}");
    }
}

#[test]
fn revision_non_integers_are_corrupt() {
    for text in [
        "true",
        "false",
        "\"2\"",
        "null",
        "1.0",
        "1e0",
        "-1",
        "-0",
        "{}",
        "[]",
        "9007199254740992",
    ] {
        let p: serde_json::Value =
            serde_json::from_str(&format!("{{\"revision\":{text}}}")).unwrap();
        assert!(
            matches!(predicate_revision(&p), Err(Error::ArtifactCorrupt(_))),
            "{text}"
        );
    }
    assert!(matches!(
        predicate_revision(&json!({"schema": 1})),
        Err(Error::ArtifactCorrupt(_))
    ));
}

#[test]
fn highest_revision_wins_wherever_listed() {
    let best = select(vec![
        cand("m1", "a", 1, "b"),
        cand("m2", "b", 2, "b"),
        cand("m3", "a", 0, "b"),
    ])
    .unwrap();
    assert_eq!((best.revision, best.blob.as_str()), (2, "b"));
}

#[test]
fn a_tie_of_different_documents_names_both_digests_and_the_revision() {
    let err = select(vec![cand("m1", "a", 3, "b"), cand("m2", "b", 3, "b")]).unwrap_err();
    let msg = err.to_string();
    assert!(matches!(err, Error::ArtifactCorrupt(_)));
    assert!(msg.contains("revision 3") && msg.contains(" a ") && msg.contains(" b"));
}

#[test]
fn the_same_document_under_the_same_revision_is_not_a_tie() {
    let best = select(vec![
        cand("m1", "a", 2, "b1"),
        cand("m1", "a", 2, "b2"),
        cand("m2", "b", 1, "b3"),
    ])
    .unwrap();
    assert_eq!(best.bundle_layer, "b1");
}

#[test]
fn a_tie_below_the_highest_revision_does_not_matter() {
    let best = select(vec![
        cand("m1", "a", 1, "b"),
        cand("m2", "b", 1, "b"),
        cand("m3", "a", 4, "b"),
    ])
    .unwrap();
    assert_eq!(best.revision, 4);
}
