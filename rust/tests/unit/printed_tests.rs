//! The unit tests of `src/ocifetch/printed.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::printed::tests`). They live outside the published crate.

use super::*;
use serde_json::json;

/// A signed value is printed only in its own field's form, and otherwise
/// named by its kind.
#[test]
fn a_signed_value_prints_in_its_fields_form_alone() {
    let digest = format!("sha256:{}", "a1".repeat(32));
    for (field, value) in [
        ("clickhouse_version", "26.8.15.10"),
        ("build", "20261001.183455"),
        ("os", "linux"),
        ("arch", "arm64"),
        ("manifest", &digest),
        ("abi_fingerprint", &digest),
        ("predicateType", constants::PREDICATE_TYPE_GOLDENS),
    ] {
        assert_eq!(signed(field, Some(&json!(value))), value);
        for other in ["\u{1b}[31m", "", "Zq7Marker", "https://x.test/"] {
            let got = signed(field, Some(&json!(other)));
            assert_eq!(got, "a string of another form", "{field} {other:?}");
        }
    }
    assert_eq!(
        signed("library", Some(&json!("libchtypes.so"))),
        "a string of another form"
    );
    assert_eq!(signed("abi", Some(&json!(3))), "3");
    assert_eq!(signed("abi", Some(&json!(3.5))), "a number of another form");
    assert_eq!(signed("build", Some(&json!(3))), "a number of another form");
    assert_eq!(signed("os", Some(&json!(true))), "a boolean");
    assert_eq!(signed("os", Some(&json!(["linux"]))), "an array");
    assert_eq!(signed("os", Some(&json!({"linux": 1}))), "an object");
    assert_eq!(signed("os", Some(&json!(null))), "absent or null");
    assert_eq!(signed("os", None), "absent or null");
}

#[test]
fn a_digest_prints_whole_only_when_it_is_one() {
    let digest = format!("sha256:{}", "a1".repeat(32));
    assert_eq!(shown_digest(&digest), digest);
    for other in ["sha256:Zq7", "Zq7", ""] {
        assert!(shown_digest(other).starts_with('('), "{other:?}");
    }
    assert!(shown_digest(&digest.to_uppercase()).starts_with('('));
}
