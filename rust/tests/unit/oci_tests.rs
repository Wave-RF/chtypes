//! The unit tests of `src/ocifetch/oci.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::oci::tests`). They live outside the published crate.

use super::*;

#[test]
fn wire_url_inserts_v2_for_http() {
    let address = checked::address("https://registry.wavehouse.dev/chtypes/v1").unwrap();
    let u = wire_url(&address, "manifests/26.8");
    assert_eq!(
        u,
        "https://registry.wavehouse.dev/v2/chtypes/v1/manifests/26.8"
    );
}

#[test]
fn wire_url_appends_directly_for_file() {
    let address = checked::address("file:///tmp/trees/basic/v2/chtypes/v1").unwrap();
    let u = wire_url(&address, "manifests/26.8");
    assert_eq!(u, "file:///tmp/trees/basic/v2/chtypes/v1/manifests/26.8");
}

#[test]
fn version_request_floating_matches_prefix() {
    let r = VersionRequest::parse("26.8").unwrap();
    assert!(r.matches("26.8.15.10"));
    assert!(!r.matches("26.7.15.10"));
    assert!(!r.is_exact());
}

#[test]
fn version_request_exact_requires_equality() {
    let r = VersionRequest::parse("26.8.15.10").unwrap();
    assert!(r.matches("26.8.15.10"));
    assert!(!r.matches("26.8.15.11"));
    assert!(r.is_exact());
}

#[test]
fn non_numeric_spelling_is_a_literal_tag() {
    let r = VersionRequest::parse("t-untrusted-key").unwrap();
    assert!(r.is_literal());
    assert_eq!(r.tag(), "t-untrusted-key");
    assert!(!r.matches("26.8.15.10"));
    assert!(!VersionRequest::parse("26.8").unwrap().is_literal());
}

#[test]
fn version_request_refuses_v_prefix_and_channel_suffix() {
    assert!(VersionRequest::parse("v26.8").is_err());
    assert!(VersionRequest::parse("26.8.15.10-lts").is_err());
}
