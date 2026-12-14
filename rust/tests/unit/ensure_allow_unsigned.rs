//! Unit tests of `src/ocifetch/ensure.rs` (allow-unsigned), compiled into that
//! module under `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::ensure::allow_unsigned_tests`). The source sits under `tests/`,
//! with the rest of the test code, outside the published crate.
//!
//! Every allow-unsigned skip returns one warning in the call's own result, the
//! same text in all four bindings with nothing appended. The conformance
//! corpus matches warnings by substring, so it cannot see an appended suffix:
//! these tests compare each call's whole warning list with the literal text.
//! Each call runs over the repository's own fetch-v1 trees through a `file://`
//! base, under the v1 contract (which honors allow-unsigned), with a trust
//! list that verifies nothing where the case needs an unsigned fetch.

use super::*;

/// The three texts, spelled out here rather than read from the constants, so
/// a change to a constant fails this file.
const REFERRER: &str = "chtypes: no referrer signature verified under a trusted key; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned";
const LOCKED: &str = "chtypes: the locked bundle is unsigned or untrusted; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned";
const SIGNED: &str =
    "chtypes: no signature found; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned";

fn fixtures() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/fetch-v1")
}

/// A tree's registry base on the `file` transport, as the conformance runner
/// spells it.
fn base(tree: &str) -> String {
    format!("file://{}/trees/{tree}/v2/chtypes/v1", fixtures().display())
}

/// A key directory's public key, as hex.
fn key_hex(key: &str) -> String {
    std::fs::read_to_string(fixtures().join(key).join("public.hex"))
        .unwrap()
        .trim()
        .to_string()
}

fn scratch(name: &str) -> PathBuf {
    use std::time::{SystemTime, UNIX_EPOCH};
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    std::env::temp_dir().join(format!(
        "ocifetch-allow-unsigned-{name}-{}-{nanos:x}-{:?}",
        std::process::id(),
        std::thread::current().id()
    ))
}

/// A call's options: the tree's one base, only `key` trusted, no system
/// directory, and allow-unsigned as given.
fn options(tree: &str, key: &str, cache: Option<&Path>, allow_unsigned: bool) -> Options {
    Options {
        platform: Some("linux-arm64".to_string()),
        bases: Some(vec![base(tree)]),
        cache_dir: cache.map(|c| c.to_string_lossy().into_owned()),
        system_dirs: Vec::new(),
        allow_unsigned,
        trusted_keys: Some(vec![key_hex(key)]),
        ..Options::default()
    }
}

/// A fixtures fetch: the fixtures repository beside the tree's base.
fn fetch_fixture(tree: &str, reference: &str, key: &str, allow: bool) -> Result<SignedArtifact> {
    fetch_signed(
        &[format!("{}{}", base(tree), constants::FIXTURES_REPO_SUFFIX)],
        reference,
        constants::PREDICATE_TYPE_FIXTURES,
        &mut options(tree, key, None, allow),
    )
}

/// A goldens fetch of the platform manifest `subject`.
fn goldens_fetch(tree: &str, subject: &str, key: &str, allow: bool) -> Result<SignedArtifact> {
    fetch_signed(
        &[base(tree)],
        subject,
        constants::PREDICATE_TYPE_GOLDENS,
        &mut options(tree, key, None, allow),
    )
}

/// `fixtures-digest-pin-no-tag-fallback`'s artifact: its manifest and the
/// sha256 of its content.
const FIXTURE_MANIFEST: &str =
    "sha256:ab8d66a2c16722d5e98e3d25ec158649328d71fe3669dcd35b0ae349488ec625";
const FIXTURE_CONTENT: &str = "6654170966ffaeb78957abc57ded1eaf11fa7c0384d1a654d8f5c4f3cc18aa1a";
/// `goldens-artifact-ok`'s subject, its one goldens referrer, and the sha256
/// of that document.
const ONE_GOLDENS_SUBJECT: &str =
    "sha256:2f18d3c765e5658a701cf010d58e6272b8a9ef4bde914e4a280933331c16ea76";
const ONE_GOLDENS_MANIFEST: &str =
    "sha256:f1bb56023e32b2b52f2ceb13f5acd1508272a965c5d87b56d9c414325ed28193";
const ONE_GOLDENS_CONTENT: &str =
    "f60c2c04587a41af9c6d07fdbac4be51e8f75d15616cdb1694fe4ae9b680bd2f";
/// `goldens-revision-highest`'s subject, which has two goldens referrers.
const TWO_GOLDENS_SUBJECT: &str =
    "sha256:3f87702ecc5a56424e9f36ac45fced05d79a9e5724fb7589e210e1ec90fb9fda";

#[test]
fn the_three_texts_are_the_shared_ones_exactly() {
    assert_eq!(WARN_UNSIGNED_REFERRER, REFERRER);
    assert_eq!(WARN_UNSIGNED_LOCKED, LOCKED);
    assert_eq!(WARN_UNSIGNED_SIGNED, SIGNED);
}

/// A fixture whose only signature no trusted key made is taken unsigned with
/// the no-signature text alone: its content, no statement and no bundle.
/// Without allow-unsigned the same fetch is refused as untrusted, and with
/// the key that signed it the same fetch verifies and warns nothing.
#[test]
fn an_unsigned_fixture_is_taken_with_the_no_signature_text_alone() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let got = fetch_fixture("fixtures-digest-pin", FIXTURE_MANIFEST, "other-key", true).unwrap();
    assert_eq!(got.warnings, vec![SIGNED.to_string()]);
    assert_eq!(got.statement, serde_json::Value::Null);
    assert_eq!(got.digests.manifest, FIXTURE_MANIFEST);
    assert_eq!(
        (got.digests.bundle, got.digests.bundle_manifest),
        (None, None)
    );
    assert_eq!(oci::sha256_hex(&got.bytes), FIXTURE_CONTENT);

    let refused = fetch_fixture("fixtures-digest-pin", FIXTURE_MANIFEST, "other-key", false);
    assert!(
        matches!(refused, Err(Error::ArtifactUntrusted(_))),
        "{refused:?}"
    );

    let signed = fetch_fixture("fixtures-digest-pin", FIXTURE_MANIFEST, "test-key", true).unwrap();
    assert!(signed.warnings.is_empty(), "{:?}", signed.warnings);
    assert!(signed.digests.bundle.is_some());
    assert_eq!(oci::sha256_hex(&signed.bytes), FIXTURE_CONTENT);
}

/// One goldens document that no trusted key signed is taken unsigned with the
/// no-signature text alone. Without allow-unsigned it is refused as
/// untrusted, and with the key that signed it, it verifies and warns nothing.
#[test]
fn one_unsigned_goldens_document_is_taken_with_the_no_signature_text_alone() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let got = goldens_fetch("generic", ONE_GOLDENS_SUBJECT, "other-key", true).unwrap();
    assert_eq!(got.warnings, vec![SIGNED.to_string()]);
    assert_eq!(got.statement, serde_json::Value::Null);
    assert_eq!(got.digests.manifest, ONE_GOLDENS_MANIFEST);
    assert_eq!(
        (got.digests.bundle, got.digests.bundle_manifest),
        (None, None)
    );
    assert_eq!(oci::sha256_hex(&got.bytes), ONE_GOLDENS_CONTENT);

    let refused = goldens_fetch("generic", ONE_GOLDENS_SUBJECT, "other-key", false);
    assert!(
        matches!(refused, Err(Error::ArtifactUntrusted(_))),
        "{refused:?}"
    );

    let signed = goldens_fetch("generic", ONE_GOLDENS_SUBJECT, "test-key", true).unwrap();
    assert!(signed.warnings.is_empty(), "{:?}", signed.warnings);
    assert_eq!(signed.digests.manifest, ONE_GOLDENS_MANIFEST);
    assert!(signed.digests.bundle.is_some());
}

/// Two goldens documents with no signature to read a revision from: none can
/// be chosen, so under allow-unsigned the fetch is corrupt. Without it the
/// fetch is refused as untrusted, as before.
#[test]
fn two_unsigned_goldens_documents_are_corrupt() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let err = goldens_fetch("generic", TWO_GOLDENS_SUBJECT, "other-key", true).unwrap_err();
    assert!(matches!(err, Error::ArtifactCorrupt(_)), "{err:?}");
    assert!(
        err.to_string().contains(&format!(
            "2 unsigned goldens documents of {TWO_GOLDENS_SUBJECT}: no signature to read a revision from, so none can be chosen"
        )),
        "{err}"
    );

    let refused = goldens_fetch("generic", TWO_GOLDENS_SUBJECT, "other-key", false);
    assert!(
        matches!(refused, Err(Error::ArtifactUntrusted(_))),
        "{refused:?}"
    );
}

/// An ensure of a platform manifest with no signature referrer
/// (`no-bundle-allow-unsigned`) returns the referrer text alone.
#[test]
fn an_unsigned_platform_manifest_returns_the_referrer_text_alone() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let base_dir = scratch("ensure");
    let cache = base_dir.join("cache");
    let got = ensure(
        "t-no-bundle-allow-unsigned",
        options("trust", "test-key", Some(&cache), true),
    )
    .unwrap();
    assert_eq!(got.warnings, vec![REFERRER.to_string()]);
    assert_eq!(got.version, "26.8.1.12");
    assert!(got.signed_by.is_empty());
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// A `--frozen` ensure whose locked bundle does not verify
/// (`frozen-locked-bundle-unreadable`) goes on under allow-unsigned with the
/// locked-bundle text alone, and without it is refused as untrusted.
#[test]
fn a_locked_bundle_that_does_not_verify_returns_the_locked_text_alone() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let base_dir = scratch("frozen");
    let lock_path = base_dir.join("chtypes.lock");
    std::fs::create_dir_all(&base_dir).unwrap();
    std::fs::copy(
        fixtures().join("locks/inputs/frozen-locked-bundle-unreadable.json"),
        &lock_path,
    )
    .unwrap();
    let frozen = |cache: &str, allow: bool| {
        let mut o = options(
            "trust-referrers-refused",
            "test-key",
            Some(&base_dir.join(cache)),
            allow,
        );
        o.frozen = true;
        o.lock_path = Some(lock_path.clone());
        ensure("26.8.3.3", o)
    };
    let got = frozen("cache-allowed", true).unwrap();
    assert_eq!(got.warnings, vec![LOCKED.to_string()]);
    assert_eq!(
        (got.version.as_str(), got.build.as_str()),
        ("26.8.3.3", "20260803.000003")
    );
    assert!(got.signed_by.is_empty());

    let refused = frozen("cache-refused", false);
    assert!(
        matches!(refused, Err(Error::ArtifactUntrusted(_))),
        "{refused:?}"
    );
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// `chtypes resolve` of a line whose one platform has no verified signature
/// (`resolve-build-untrusted`) returns the referrer text once, alone.
#[test]
fn resolve_returns_the_referrer_text_once_per_unsigned_platform() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let base_dir = scratch("resolve");
    let (resolutions, warnings) = super::super::resolve::resolve(
        "26.5",
        options(
            "resolve-build",
            "test-key",
            Some(&base_dir.join("cache")),
            true,
        ),
    )
    .unwrap();
    assert_eq!(resolutions.len(), 1, "{resolutions:?}");
    assert_eq!(warnings, vec![REFERRER.to_string()]);
    let _ = std::fs::remove_dir_all(&base_dir);
}
