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
//!
//! The same holds for the refusals of an unsigned platform manifest's config
//! blob, which stands in for the signed predicate, and for the lock pin's
//! refusal: the tests below compare each whole message with its literal, over
//! hand-built documents and over the corpus's `unsigned-config` tree.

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

// The config blob under allow-unsigned: it stands in for the predicate on every
// unsigned path and is checked as one, with the texts all four bindings share.
// The corpus matches those texts by substring, so the tests below compare each
// whole message with its literal.

/// The shared refusal texts, spelled out here rather than read from the
/// constants, so a change to a constant fails this file.
const NO_CONFIG: &str = "no trusted signature and no config blob to identify the library";

/// A config blob that passes every check for `26.9.1` on `linux-arm64` under
/// the v1 contract (abi 1), with `edit` applied.
fn config_doc(
    edit: impl FnOnce(&mut serde_json::Map<String, serde_json::Value>),
) -> serde_json::Value {
    let mut doc = serde_json::json!({
        "abi": 1,
        "os": "linux",
        "arch": "arm64",
        "clickhouse_version": "26.9.1.1",
        "build": "20260901.000001",
        "library": "libchtypes.so",
        "library_sha256": "00",
        "library_bytes": 5,
    });
    edit(doc.as_object_mut().unwrap());
    doc
}

/// `check_config_matches_request`'s answer for `doc` against `26.9.1` on
/// `linux-arm64`: `None` when it passes, else the whole error text.
fn config_check(doc: &serde_json::Value, request: &str, what: &str) -> Option<String> {
    let request = VersionRequest::parse(request).unwrap();
    match check_config_matches_request(doc, "linux-arm64", &request, what) {
        Ok(()) => None,
        Err(e) => {
            assert!(matches!(e, Error::ArtifactCorrupt(_)), "{e:?}");
            Some(e.to_string())
        }
    }
}

/// A lock entry pinning `version` and `build`; the digests are never read.
fn pin(version: &str, build: &str) -> LockEntry {
    LockEntry {
        version: version.to_string(),
        build: build.to_string(),
        manifest: String::new(),
        layer: String::new(),
        bundle: String::new(),
        index: None,
    }
}

/// The printing rule: a server value is printed bare only when its text (a
/// string's contents, or the compact JSON of anything else) is at most 64
/// characters of `[A-Za-z0-9._+-]`; otherwise as its length and checksum, so
/// a terminal escape never reaches an error message. Absent is `null`.
#[test]
fn server_values_print_bare_or_as_length_and_checksum() {
    use serde_json::json;
    let at_64 = "a".repeat(64);
    let at_65 = "a".repeat(65);
    let cases: Vec<(Option<serde_json::Value>, String)> = vec![
        (None, "null".into()),
        (Some(json!(null)), "null".into()),
        (Some(json!("26.9.1.1")), "26.9.1.1".into()),
        (Some(json!("a-Z_9.+")), "a-Z_9.+".into()),
        (Some(json!(2)), "2".into()),
        (Some(json!(-1)), "-1".into()),
        (Some(json!(true)), "true".into()),
        (Some(json!(at_64.clone())), at_64.clone()),
        (
            Some(json!(at_65)),
            "(65 bytes, sha256 635361c48bb9eab1)".into(),
        ),
        (
            Some(json!("20260902.000021\u{1b}[31m")),
            "(20 bytes, sha256 834d64340f99b057)".into(),
        ),
        (
            Some(json!("a b")),
            "(3 bytes, sha256 c8687a08aa5d6ed2)".into(),
        ),
        (
            Some(json!("\u{e9}")),
            "(2 bytes, sha256 4a99557e4033c353)".into(),
        ),
        (
            Some(json!({"x": 1})),
            "(7 bytes, sha256 5041bf1f713df204)".into(),
        ),
        (Some(json!("")), String::new()),
    ];
    for (value, want) in cases {
        assert_eq!(shown(value.as_ref()), want, "{value:?}");
    }
    assert_eq!(shown_text(&at_64), at_64);
}

/// Every config refusal, in the shared rule's order, against its whole
/// literal text: the missing config, the parse, the object, abi, platform,
/// version, the string fields and `library_bytes`, and the pin. A signed
/// predicate's refusal names it instead.
#[test]
fn config_checks_carry_the_shared_texts() {
    use serde_json::json;
    let _v1 = channel::use_fetch_v1_for_tests();
    const C: &str = "CHTYPES_ARTIFACT_CORRUPT: ";
    let refused = |edit: fn(&mut serde_json::Map<String, serde_json::Value>)| {
        config_check(&config_doc(edit), "26.9.1", WHAT_CONFIG)
    };

    assert_eq!(NO_CONFIG_BLOB, NO_CONFIG);
    assert_eq!(
        config_check(&config_doc(|_| {}), "26.9.1", WHAT_CONFIG),
        None
    );
    // A literal tag names no range: any string version answers it.
    assert_eq!(
        config_check(
            &config_doc(|d| {
                d.insert("clickhouse_version".into(), json!("x"));
            }),
            "nightly",
            WHAT_CONFIG
        ),
        None
    );

    // abi: an integer that differs prints it; anything else prints no value.
    let abi_is = |v: serde_json::Value| {
        config_check(
            &config_doc(|d| {
                d.insert("abi".into(), v);
            }),
            "26.9.1",
            WHAT_CONFIG,
        )
    };
    assert_eq!(
        abi_is(json!(2)),
        Some(format!("{C}config blob abi=2, want 1"))
    );
    assert_eq!(
        abi_is(json!(-1)),
        Some(format!("{C}config blob abi=-1, want 1"))
    );
    for not_an_integer in [json!(true), json!(1.0), json!("1"), json!(null), json!([1])] {
        assert_eq!(
            abi_is(not_an_integer.clone()),
            Some(format!("{C}config blob abi is not an integer")),
            "{not_an_integer:?}"
        );
    }
    assert_eq!(
        refused(|d| {
            d.remove("abi");
        }),
        Some(format!("{C}config blob abi is not an integer"))
    );
    assert_eq!(
        config_check(
            &config_doc(|d| {
                d.insert("abi".into(), json!(2));
            }),
            "26.9.1",
            WHAT_SIGNED
        ),
        Some(format!("{C}signed predicate abi=2, want 1"))
    );

    // platform
    assert_eq!(
        refused(|d| {
            d.insert("os".into(), json!("darwin"));
        }),
        Some(format!(
            "{C}config blob platform darwin-arm64 disagreed with requested linux-arm64"
        ))
    );
    assert_eq!(
        refused(|d| {
            d.remove("os");
        }),
        Some(format!(
            "{C}config blob platform null-arm64 disagreed with requested linux-arm64"
        ))
    );
    assert_eq!(
        refused(|d| {
            d.insert("arch".into(), json!("arm64\u{1b}[31m"));
        }),
        Some(format!(
            "{C}config blob platform linux-(10 bytes, sha256 f6866564a078d0bc) disagreed with requested linux-arm64"
        ))
    );

    // version
    assert_eq!(
        refused(|d| {
            d.insert("clickhouse_version".into(), json!("26.7.1.1"));
        }),
        Some(format!(
            "{C}config blob version 26.7.1.1 does not lie within requested 26.9.1"
        ))
    );
    assert_eq!(
        refused(|d| {
            d.insert("clickhouse_version".into(), json!(26));
        }),
        Some(format!(
            "{C}config blob version 26 does not lie within requested 26.9.1"
        ))
    );
    assert_eq!(
        refused(|d| {
            d.remove("clickhouse_version");
        }),
        Some(format!(
            "{C}config blob version null does not lie within requested 26.9.1"
        ))
    );
    assert_eq!(
        config_check(&config_doc(|_| {}), "26.9.1.2", WHAT_CONFIG),
        Some(format!(
            "{C}config blob version 26.9.1.1 does not lie within requested 26.9.1.2"
        ))
    );

    // the string fields, in order
    assert_eq!(
        refused(|d| {
            d.remove("build");
        }),
        Some(format!("{C}config blob missing string field build"))
    );
    assert_eq!(
        refused(|d| {
            d.insert("library".into(), json!(5));
        }),
        Some(format!("{C}config blob missing string field library"))
    );
    assert_eq!(
        refused(|d| {
            d.insert("library_sha256".into(), json!(null));
        }),
        Some(format!(
            "{C}config blob missing string field library_sha256"
        ))
    );

    // library_bytes: a non-negative JSON integer, never a bool
    for bad in [json!(-1), json!(true), json!(5.0), json!("5"), json!(null)] {
        assert_eq!(
            config_check(
                &config_doc(|d| {
                    d.insert("library_bytes".into(), bad.clone());
                }),
                "26.9.1",
                WHAT_CONFIG
            ),
            Some(format!(
                "{C}config blob missing integer field library_bytes"
            )),
            "{bad:?}"
        );
    }
    assert_eq!(
        refused(|d| {
            d.remove("library_bytes");
        }),
        Some(format!(
            "{C}config blob missing integer field library_bytes"
        ))
    );

    // The parse: not JSON (a repeated key, invalid UTF-8 and nesting past the
    // parser's limit included), then not an object.
    let parse = |bytes: &[u8]| {
        parse_config_blob(bytes)
            .map(|_| ())
            .map_err(|e| e.to_string())
    };
    assert_eq!(
        parse(b"not json\n"),
        Err(format!(
            "{C}config blob is not valid JSON: expected ident at line 1 column 2"
        ))
    );
    assert_eq!(
        parse(br#"{"build":"a","build":"b"}"#),
        Err(format!(
            "{C}config blob is not valid JSON: duplicate object key \"build\" at line 1 column 20"
        ))
    );
    let not_utf8 = parse(b"{\"build\":\"\xff\"}").unwrap_err();
    assert!(
        not_utf8.starts_with(&format!("{C}config blob is not valid JSON: ")),
        "{not_utf8}"
    );
    let deep = parse(format!("{}{}", "[".repeat(200), "]".repeat(200)).as_bytes()).unwrap_err();
    assert!(
        deep.starts_with(&format!(
            "{C}config blob is not valid JSON: recursion limit exceeded"
        )),
        "{deep}"
    );
    for not_an_object in [&b"[{}]"[..], b"null", b"\"s\"", b"1"] {
        assert_eq!(
            parse(not_an_object),
            Err(format!("{C}config blob is not a JSON object")),
            "{}",
            String::from_utf8_lossy(not_an_object)
        );
    }
    assert_eq!(parse(b"{}"), Ok(()));

    // The pin: its version and build against the predicate's, on both paths,
    // every value printed by the rule above, the lock's included.
    const P: &str = "CHTYPES_ARTIFACT_PINNED: chtypes: --frozen: the ";
    let doc = config_doc(|_| {});
    assert!(check_pin(&doc, &pin("26.9.1.1", "20260901.000001"), WHAT_CONFIG).is_ok());
    let pinned = |doc: &serde_json::Value, entry: LockEntry, what: &str| {
        let e = check_pin(doc, &entry, what).unwrap_err();
        assert!(matches!(e, Error::ArtifactPinned(_)), "{e:?}");
        e.to_string()
    };
    assert_eq!(
        pinned(&doc, pin("26.9.1.0", "20260901.000001"), WHAT_CONFIG),
        format!(
            "{P}config blob's version/build 26.9.1.1/20260901.000001 disagreed with the lock's 26.9.1.0/20260901.000001"
        )
    );
    assert_eq!(
        pinned(&doc, pin("26.9.1.1", "20260901.000000"), WHAT_SIGNED),
        format!(
            "{P}signed predicate's version/build 26.9.1.1/20260901.000001 disagreed with the lock's 26.9.1.1/20260901.000000"
        )
    );
    assert_eq!(
        pinned(
            &config_doc(|d| {
                d.insert("build".into(), json!("20260902.000021\u{1b}[31m"));
            }),
            pin("26.9.1.1", "20260901.000001"),
            WHAT_CONFIG
        ),
        format!(
            "{P}config blob's version/build 26.9.1.1/(20 bytes, sha256 834d64340f99b057) disagreed with the lock's 26.9.1.1/20260901.000001"
        )
    );
    assert_eq!(
        pinned(
            &doc,
            pin("26.9.2.0\u{1b}]0;x\u{7}", "20260901.000001"),
            WHAT_CONFIG
        ),
        format!(
            "{P}config blob's version/build 26.9.1.1/20260901.000001 disagreed with the lock's (14 bytes, sha256 d7b4e12cb8b20766)/20260901.000001"
        )
    );
    assert_eq!(
        pinned(
            &config_doc(|d| {
                d.remove("clickhouse_version");
            }),
            pin("26.9.1.1", "20260901.000001"),
            WHAT_CONFIG
        ),
        format!(
            "{P}config blob's version/build null/20260901.000001 disagreed with the lock's 26.9.1.1/20260901.000001"
        )
    );
}

/// No config member, an empty digest and the OCI empty config are each the
/// missing text, refused before anything is requested: the source here has no
/// base at all, so a request would be a different error.
#[test]
fn a_missing_config_is_refused_before_any_request() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let client = Client::new();
    let auth = AuthConfig::default();
    let source = Source {
        bases: &[],
        client: &client,
        auth: &auth,
        budget: super::super::http::Budget::default(),
    };
    let layer = serde_json::json!({"mediaType": constants::MEDIA_TYPE_LAYER, "digest": format!("sha256:{}", "1".repeat(64)), "size": 1});
    let config_with = |media_type: &str, digest: &str| serde_json::json!({"mediaType": media_type, "digest": digest, "size": 2});
    let real_digest = format!("sha256:{}", "2".repeat(64));
    let manifests = [
        serde_json::json!({"schemaVersion": 2, "mediaType": constants::MEDIA_TYPE_MANIFEST, "layers": [layer]}),
        serde_json::json!({"schemaVersion": 2, "mediaType": constants::MEDIA_TYPE_MANIFEST, "config": config_with(constants::MEDIA_TYPE_CONFIG, ""), "layers": [layer]}),
        serde_json::json!({"schemaVersion": 2, "mediaType": constants::MEDIA_TYPE_MANIFEST, "config": config_with(constants::MEDIA_TYPE_EMPTY_CONFIG, &real_digest), "layers": [layer]}),
    ];
    let request = VersionRequest::parse("26.9.1").unwrap();
    for m in manifests {
        let manifest: oci::Manifest = serde_json::from_value(m.clone()).unwrap();
        let err = unsigned_config(&source, &manifest, "linux-arm64", &request).unwrap_err();
        assert_eq!(
            err.to_string(),
            format!("CHTYPES_ARTIFACT_CORRUPT: {NO_CONFIG}"),
            "{m}"
        );
    }
}

/// The library is checked against the predicate's sha256, then its size, and
/// each refusal names where the expected value came from.
#[test]
fn library_checks_name_their_source() {
    let dir = scratch("library");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("libchtypes.so"), b"abc").unwrap();
    let files = std::collections::HashSet::from([PathBuf::from("libchtypes.so")]);
    let sha = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
    assert!(verify_unpacked_library(&dir, &files, "libchtypes.so", sha, 3, WHAT_CONFIG).is_ok());
    let refused = |want_sha: &str, want_bytes: u64, what: &str| {
        let e = verify_unpacked_library(&dir, &files, "libchtypes.so", want_sha, want_bytes, what)
            .unwrap_err();
        assert!(matches!(e, Error::ArtifactCorrupt(_)), "{e:?}");
        e.to_string()
    };
    let other = "0".repeat(64);
    assert_eq!(
        refused(&other, 3, WHAT_CONFIG),
        format!(
            "CHTYPES_ARTIFACT_CORRUPT: library sha256 {sha} disagreed with the config blob's {other}"
        )
    );
    assert_eq!(
        refused(&other, 3, WHAT_SIGNED),
        format!(
            "CHTYPES_ARTIFACT_CORRUPT: library sha256 {sha} disagreed with the signed predicate's {other}"
        )
    );
    // An empty or unprintable digest is still compared, and printed by the rule.
    assert_eq!(
        refused("", 3, WHAT_CONFIG),
        format!("CHTYPES_ARTIFACT_CORRUPT: library sha256 {sha} disagreed with the config blob's ")
    );
    assert_eq!(
        refused(&sha.to_uppercase(), 3, WHAT_CONFIG),
        format!(
            "CHTYPES_ARTIFACT_CORRUPT: library sha256 {sha} disagreed with the config blob's {}",
            sha.to_uppercase()
        )
    );
    assert_eq!(
        refused(sha, 4, WHAT_CONFIG),
        "CHTYPES_ARTIFACT_CORRUPT: library size 3 disagreed with the config blob's 4"
    );
    assert_eq!(
        refused(sha, 4, WHAT_SIGNED),
        "CHTYPES_ARTIFACT_CORRUPT: library size 3 disagreed with the signed predicate's 4"
    );
    // Both differ: the sha256 is checked first, so its text is the answer.
    assert_eq!(
        refused(&other, 4, WHAT_CONFIG),
        format!(
            "CHTYPES_ARTIFACT_CORRUPT: library sha256 {sha} disagreed with the config blob's {other}"
        )
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// A tar stream of `entries`, each a name, a type and a body; a symlink's
/// body is its target.
fn tar_with(entries: &[(&str, tar::EntryType, &[u8])]) -> Vec<u8> {
    let mut out = Vec::new();
    {
        let mut builder = tar::Builder::new(&mut out);
        for (name, kind, body) in entries {
            let mut header = tar::Header::new_gnu();
            header.set_entry_type(*kind);
            header.set_mode(0o600);
            if *kind == tar::EntryType::Symlink {
                header.set_size(0);
                header
                    .set_link_name(std::str::from_utf8(body).unwrap())
                    .unwrap();
                builder
                    .append_data(&mut header, name, std::io::empty())
                    .unwrap();
            } else {
                header.set_size(body.len() as u64);
                builder.append_data(&mut header, name, *body).unwrap();
            }
        }
        builder.finish().unwrap();
    }
    out
}

/// The library is found only among the regular files the unpack itself wrote,
/// by the unpack's own path rule. A name that is absolute, climbs out with
/// `..`, or carries a terminal escape is refused, with the name printed by the
/// rule for server values, and nothing outside the unpack directory is read:
/// beside it sits a file whose bytes ARE the expected ones, so reading it
/// would pass both the sha256 and the size check.
#[test]
fn the_library_is_found_only_among_the_unpacked_files() {
    const C: &str = "CHTYPES_ARTIFACT_CORRUPT: ";
    let base_dir = scratch("library-path");
    let tmp = base_dir.join("unpack");
    let outside = base_dir.join("outside");
    std::fs::create_dir_all(&tmp).unwrap();
    std::fs::create_dir_all(&outside).unwrap();
    std::fs::write(outside.join("libchtypes.so"), b"outside").unwrap();
    let outside_sha = "31207a2065f46a5b948fce6fe5c13e85abaf5631e2f894b47dcd4fce14f6c57b";
    let inside_sha = "106b086224a4d945eae25f7be3805a931a873270326dd868b0e41f71ee9fff72";

    let files = unpack::unpack_tar(
        &tar_with(&[
            ("libchtypes.so", tar::EntryType::Regular, &b"inside"[..]),
            ("lib", tar::EntryType::Directory, &b""[..]),
            ("lib/other.so", tar::EntryType::Regular, &b"other"[..]),
        ]),
        &tmp,
    )
    .unwrap();
    assert_eq!(
        files,
        std::collections::HashSet::from([
            PathBuf::from("libchtypes.so"),
            PathBuf::from("lib/other.so"),
        ])
    );
    let verify = |name: &str, sha: &str, bytes: u64, what: &str| {
        verify_unpacked_library(&tmp, &files, name, sha, bytes, what).map_err(|e| {
            assert!(matches!(e, Error::ArtifactCorrupt(_)), "{e:?}");
            e.to_string()
        })
    };

    // The library the layer holds, by the name the unpack gave it, at the top
    // or nested.
    assert_eq!(verify("libchtypes.so", inside_sha, 6, WHAT_CONFIG), Ok(()));
    assert_eq!(
        verify(
            "lib/other.so",
            "d9298a10d1b0735837dc4bd85dac641b0f3cef27a47e5d53a54f2f3f5b2fcffa",
            5,
            WHAT_CONFIG
        ),
        Ok(())
    );
    // The same file under a name normalization would change is not that name.
    assert_eq!(
        verify("./libchtypes.so", inside_sha, 6, WHAT_CONFIG),
        Err(format!(
            "{C}tarball contains no file at (15 bytes, sha256 611483d498913a96) (the config blob's library path)"
        ))
    );
    assert_eq!(
        verify("libchtypes.so/", inside_sha, 6, WHAT_CONFIG),
        Err(format!(
            "{C}tarball contains no file at (14 bytes, sha256 7d76d9072c4ddc4e) (the config blob's library path)"
        ))
    );

    // An absolute name: the file it names has the expected bytes, and is never
    // read.
    let absolute = outside.join("libchtypes.so").to_string_lossy().into_owned();
    let got = verify(&absolute, outside_sha, 7, WHAT_CONFIG).unwrap_err();
    assert_eq!(
        got,
        format!(
            "{C}tarball contains no file at {} (the config blob's library path)",
            shown_text(&absolute)
        )
    );
    assert!(!got.contains(&absolute), "{got}");
    // A `..` name, climbing out of the unpack directory to the same file.
    assert_eq!(
        verify("../outside/libchtypes.so", outside_sha, 7, WHAT_CONFIG),
        Err(format!(
            "{C}tarball contains no file at (24 bytes, sha256 758f5a115e4ca1e5) (the config blob's library path)"
        ))
    );
    // A name carrying a terminal escape that no entry has: refused, and the
    // escape never reaches the text.
    let got = verify("libchtypes.so\u{1b}[2J", inside_sha, 6, WHAT_SIGNED).unwrap_err();
    assert_eq!(
        got,
        format!(
            "{C}tarball contains no file at (17 bytes, sha256 f2c6a23fa37b80a4) (the signed predicate's library path)"
        )
    );
    assert!(!got.contains('\u{1b}'), "{got:?}");
    // A directory the layer holds is not a file.
    assert_eq!(
        verify("lib", inside_sha, 6, WHAT_CONFIG),
        Err(format!(
            "{C}tarball contains no file at lib (the config blob's library path)"
        ))
    );
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// A tar entry's name reaches a refusal only as the rule for server values
/// prints it, so a name carrying a terminal escape never does as it is.
#[test]
fn tar_entry_names_print_by_the_rule() {
    let base_dir = scratch("tar-names");
    let escaped = "x\u{1b}[2J";
    let refused = |entries: &[(&str, tar::EntryType, &[u8])], n: usize| {
        let dest = base_dir.join(n.to_string());
        std::fs::create_dir_all(&dest).unwrap();
        let e = unpack::unpack_tar(&tar_with(entries), &dest).unwrap_err();
        assert!(matches!(e, Error::ArtifactCorrupt(_)), "{e:?}");
        let text = e.to_string();
        assert!(!text.contains('\u{1b}'), "{text:?}");
        text
    };
    assert_eq!(
        refused(
            &[(escaped, tar::EntryType::Symlink, &b"libchtypes.so"[..])],
            0
        ),
        "CHTYPES_ARTIFACT_CORRUPT: tar entry (5 bytes, sha256 08328e11ac4517b9) has type Symlink; only regular files and directories are allowed"
    );
    assert_eq!(
        refused(
            &[
                (escaped, tar::EntryType::Regular, &b"a"[..]),
                (escaped, tar::EntryType::Regular, &b"b"[..]),
            ],
            1
        ),
        "CHTYPES_ARTIFACT_CORRUPT: tar entry (5 bytes, sha256 08328e11ac4517b9) appears more than once"
    );
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// A tree's file under its registry root, as JSON.
fn tree_doc(tree: &str, path: &str) -> serde_json::Value {
    let file = fixtures()
        .join("trees")
        .join(tree)
        .join("v2/chtypes/v1")
        .join(path);
    serde_json::from_slice(&std::fs::read(&file).unwrap()).unwrap()
}

/// A `--frozen` ensure of `tag` in `tree`, signed by the test key, with a lock
/// that pins the tag's manifest, layer and signature bundle (read from the
/// tree) under `version` and `build`, into its own cache under `base_dir`.
fn signed_frozen_ensure(
    tree: &str,
    tag: &str,
    version: &str,
    build: &str,
    base_dir: &Path,
) -> Result<Resolved> {
    let index = tree_doc(tree, &format!("manifests/{tag}"));
    let manifest = index["manifests"][0]["digest"].as_str().unwrap();
    let layer = tree_doc(tree, &format!("manifests/{manifest}"))["layers"][0]["digest"].clone();
    let listing = tree_doc(tree, &format!("referrers/{manifest}"));
    let referrer = listing["manifests"][0]["digest"].as_str().unwrap();
    let bundle = tree_doc(tree, &format!("manifests/{referrer}"))["layers"][0]["digest"].clone();
    let lock = serde_json::json!({
        "schema": 3,
        "abi": 1,
        "platforms": ["linux-arm64"],
        "requests": {tag: {"linux-arm64": {
            "version": version,
            "build": build,
            "manifest": manifest,
            "layer": layer,
            "bundle": bundle,
        }}},
    });
    let dir = base_dir.join(format!("frozen-{tag}"));
    std::fs::create_dir_all(&dir).unwrap();
    let lock_path = dir.join("chtypes.lock");
    std::fs::write(&lock_path, serde_json::to_vec(&lock).unwrap()).unwrap();
    let mut o = options(tree, "test-key", Some(&dir.join("cache")), false);
    o.frozen = true;
    o.lock_path = Some(lock_path);
    ensure(tag, o)
}

/// The shared field check runs on a signed predicate too, with the same
/// texts, on a fetch, `--frozen` and `chtypes resolve`: `build`, `library` and
/// `library_sha256` must be non-empty strings (an empty one is missing),
/// `library_bytes` a non-negative integer, and `library` a plain file path. On
/// `--frozen` it comes before the pin: the lock below also disagrees with the
/// predicate's version.
#[test]
fn signed_predicate_fields_carry_the_shared_texts() {
    use serde_json::json;
    let _v1 = channel::use_fetch_v1_for_tests();
    const C: &str = "CHTYPES_ARTIFACT_CORRUPT: ";

    for what in [WHAT_SIGNED, WHAT_CONFIG] {
        let fields = |edit: fn(&mut serde_json::Map<String, serde_json::Value>)| {
            library_fields(&config_doc(edit), what).map_err(|e| {
                assert!(matches!(e, Error::ArtifactCorrupt(_)), "{e:?}");
                e.to_string()
            })
        };
        assert_eq!(
            fields(|_| {}),
            Ok(("00".to_string(), 5, "libchtypes.so".to_string()))
        );
        let missing = |name: &str| Err(format!("{C}{what} missing string field {name}"));
        assert_eq!(
            fields(|d| {
                d.remove("build");
            }),
            missing("build")
        );
        assert_eq!(
            fields(|d| {
                d.insert("build".into(), json!(""));
            }),
            missing("build")
        );
        assert_eq!(
            fields(|d| {
                d.insert("library".into(), json!(""));
            }),
            missing("library")
        );
        assert_eq!(
            fields(|d| {
                d.insert("library_sha256".into(), json!(""));
            }),
            missing("library_sha256")
        );
        assert_eq!(
            fields(|d| {
                d.remove("library_sha256");
            }),
            missing("library_sha256")
        );
        // In order: an empty build is named before a missing library.
        assert_eq!(
            fields(|d| {
                d.insert("build".into(), json!(""));
                d.remove("library");
            }),
            missing("build")
        );
        for bad in [json!(-1), json!(true), json!(5.0), json!(null)] {
            let mut doc = config_doc(|_| {});
            doc["library_bytes"] = bad.clone();
            assert_eq!(
                library_fields(&doc, what).map_err(|e| e.to_string()),
                Err(format!("{C}{what} missing integer field library_bytes")),
                "{bad:?}"
            );
        }
        // The library names a file exactly as the unpack names one: a name
        // normalization would change, or one that leaves the directory, is
        // refused before the layer is requested; a plain or nested one is not.
        let library = |name: &str| {
            let mut doc = config_doc(|_| {});
            doc["library"] = json!(name);
            library_fields(&doc, what)
                .map(|(_, _, library)| library)
                .map_err(|e| e.to_string())
        };
        for plain in ["libchtypes.so", "lib/libchtypes.so"] {
            assert_eq!(library(plain), Ok(plain.to_string()), "{plain}");
        }
        for (name, shown) in [
            ("libchtypes.so/", "(14 bytes, sha256 7d76d9072c4ddc4e)"),
            ("./libchtypes.so", "(15 bytes, sha256 611483d498913a96)"),
            ("a//b.so", "(7 bytes, sha256 24f3465a413bab08)"),
            ("a/./b.so", "(8 bytes, sha256 2ff49d2f058f60d4)"),
            ("/libchtypes.so", "(14 bytes, sha256 bf48a0a00ac4cf7e)"),
            ("../libchtypes.so", "(16 bytes, sha256 d169c7498def1d44)"),
            (".", "."),
        ] {
            assert_eq!(
                library(name),
                Err(format!(
                    "{C}{what} library is not a plain file path: {shown}"
                )),
                "{name}"
            );
        }
    }
    // The config blob's own check refuses an empty string the same way.
    for name in ["build", "library", "library_sha256"] {
        let mut doc = config_doc(|_| {});
        doc[name] = json!("");
        assert_eq!(
            config_check(&doc, "26.9.1", WHAT_CONFIG),
            Some(format!("{C}config blob missing string field {name}")),
            "{name}"
        );
    }

    // Over the corpus's tree: a signed statement that omits build, and one
    // that omits library_sha256.
    let base_dir = scratch("signed-fields");
    let fetch = |spelling: &str| {
        ensure(
            spelling,
            options(
                "trust-pin-predicate",
                "test-key",
                Some(&base_dir.join("cache")),
                false,
            ),
        )
        .map(|r| r.version)
        .map_err(|e| e.to_string())
    };
    assert_eq!(
        fetch("26.9.4.4"),
        Err(format!("{C}signed predicate missing string field build"))
    );
    assert_eq!(
        fetch("26.9.4.2"),
        Err(format!(
            "{C}signed predicate missing string field library_sha256"
        ))
    );
    let resolved = super::super::resolve::resolve(
        "26.9.4.2",
        options(
            "trust-pin-predicate",
            "test-key",
            Some(&base_dir.join("cache")),
            false,
        ),
    );
    assert_eq!(
        resolved.map(|(r, _)| r).map_err(|e| e.to_string()),
        Err(format!(
            "{C}signed predicate missing string field library_sha256"
        ))
    );
    let frozen = signed_frozen_ensure(
        "trust-pin-predicate",
        "26.9.4.4",
        "26.9.4.0",
        "20260904.000000",
        &base_dir,
    );
    assert_eq!(
        frozen.map(|r| r.version).map_err(|e| e.to_string()),
        Err(format!("{C}signed predicate missing string field build"))
    );
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// The `unsigned-config` tree's cases: each artifact, unsigned, is fetched,
/// frozen and resolved, and each refusal's WHOLE text is compared, where the
/// corpus can only match a substring. The ok case installs the config's
/// version and build.
#[test]
fn config_refusals_carry_the_shared_texts() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let base_dir = scratch("config-texts");
    let corrupt = |m: &str| format!("CHTYPES_ARTIFACT_CORRUPT: {m}");
    let floating: Vec<(&str, String)> = vec![
        ("26.9.1.1", corrupt(NO_CONFIG)),
        (
            "26.9.1.2",
            corrupt("config blob is not valid JSON: expected ident at line 1 column 2"),
        ),
        ("26.9.1.3", corrupt("config blob is not a JSON object")),
        (
            "26.9.1.4",
            corrupt(
                "library sha256 9e495d3dd856a198ed2aac83dc5abf8e17f940f114664c2c6ec73ca397d02cbf disagreed with the config blob's 3e4ce1fea430c88c183cb060da75130506b881dd8f83139f87db84a3fb5f8a00",
            ),
        ),
        (
            "26.9.1.5",
            corrupt("library size 90 disagreed with the config blob's 91"),
        ),
        ("26.9.1.6", corrupt("config blob abi=2, want 1")),
        (
            "26.9.1.7",
            corrupt("config blob platform darwin-arm64 disagreed with requested linux-arm64"),
        ),
        (
            "26.9.1.8",
            corrupt("config blob version 26.7.1.1 does not lie within requested 26.9.1.8"),
        ),
        (
            "26.9.1.9",
            corrupt("config blob missing string field build"),
        ),
        (
            "26.9.1.10",
            corrupt(
                "config blob is not valid JSON: duplicate object key \"build\" at line 11 column 9",
            ),
        ),
        ("26.9.1.12", corrupt("config blob abi is not an integer")),
        ("26.9.1.13", corrupt("config blob abi is not an integer")),
        (
            "26.9.1.14",
            corrupt("config blob missing integer field library_bytes"),
        ),
        (
            "26.9.1.15",
            corrupt("config blob missing integer field library_bytes"),
        ),
        // Both the sha256 and the size differ: the sha256 is checked first.
        (
            "26.9.1.16",
            corrupt(
                "library sha256 5a66e090a70e458f3fba887fd38f45af5aca27e988425d8d8a5f14b079ec0cd8 disagreed with the config blob's 3e4ce1fea430c88c183cb060da75130506b881dd8f83139f87db84a3fb5f8a00",
            ),
        ),
        // An empty string is a missing one.
        (
            "26.9.1.17",
            corrupt("config blob missing string field library_sha256"),
        ),
        (
            "26.9.1.18",
            corrupt("config blob missing string field library"),
        ),
    ];
    for (request, want) in &floating {
        let got = ensure(
            request,
            options(
                "unsigned-config",
                "test-key",
                Some(&base_dir.join("cache")),
                true,
            ),
        );
        assert_eq!(
            got.map(|r| r.version).map_err(|e| e.to_string()),
            Err(want.clone()),
            "{request}"
        );
    }
    // A config whose bytes are not its digest's is corrupt before it is
    // parsed, with the digest check's own text.
    let tampered = ensure(
        "26.9.1.11",
        options(
            "unsigned-config",
            "test-key",
            Some(&base_dir.join("cache")),
            true,
        ),
    );
    assert_eq!(
        tampered.map(|r| r.version).map_err(|e| e.to_string()),
        Err(corrupt(
            "digest mismatch: got sha256:df13d29f572b016704a4e5eea77d60045ff4ba168b06c89ba5dcf0b7637d5480, want sha256:aa18c74ae3634e8ca640a9eec81011075413d0b64b231c22f5d8a2278b7251fc"
        ))
    );

    // Each frozen artifact's lock pins the version and build it was published
    // under, so the wrong-version and no-build rows also disagree with the pin:
    // their CORRUPT texts pin the order, the request and field checks before
    // the pin's.
    let frozen: Vec<(&str, &str, String)> = vec![
        (
            "frozen-unsigned-config-missing",
            "26.9.2.1",
            corrupt(NO_CONFIG),
        ),
        (
            "frozen-unsigned-config-not-json",
            "26.9.2.2",
            corrupt("config blob is not valid JSON: expected ident at line 1 column 2"),
        ),
        (
            "frozen-unsigned-config-array",
            "26.9.2.3",
            corrupt("config blob is not a JSON object"),
        ),
        (
            "frozen-unsigned-config-library-sha256-mismatch",
            "26.9.2.4",
            corrupt(
                "library sha256 eabb9300121e0553f68274e97522f43b8bdf4dc6fb276b5bd93238112def1a14 disagreed with the config blob's 3e4ce1fea430c88c183cb060da75130506b881dd8f83139f87db84a3fb5f8a00",
            ),
        ),
        (
            "frozen-unsigned-config-library-bytes-mismatch",
            "26.9.2.5",
            corrupt("library size 90 disagreed with the config blob's 91"),
        ),
        (
            "frozen-unsigned-config-wrong-abi",
            "26.9.2.6",
            corrupt("config blob abi=2, want 1"),
        ),
        (
            "frozen-unsigned-config-wrong-os",
            "26.9.2.7",
            corrupt("config blob platform darwin-arm64 disagreed with requested linux-arm64"),
        ),
        (
            "frozen-unsigned-config-wrong-version",
            "26.9.2.8",
            corrupt("config blob version 26.7.1.1 does not lie within requested 26.9.2.8"),
        ),
        (
            "frozen-unsigned-config-no-build",
            "26.9.2.9",
            corrupt("config blob missing string field build"),
        ),
    ];
    for (case, request, want) in &frozen {
        let got = frozen_ensure("unsigned-config", case, None, request, &base_dir, true);
        assert_eq!(
            got.map(|r| r.version).map_err(|e| e.to_string()),
            Err(want.clone()),
            "{case}"
        );
    }

    let ok = ensure(
        "26.9.1",
        options(
            "unsigned-config",
            "test-key",
            Some(&base_dir.join("cache")),
            true,
        ),
    )
    .unwrap();
    assert_eq!(
        (ok.version.as_str(), ok.build.as_str()),
        ("26.9.1.20", "20260901.000020")
    );
    assert_eq!(ok.warnings, vec![REFERRER.to_string()]);
    assert!(ok.signed_by.is_empty());
    assert_eq!(ok.digests.bundle, None);
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// A `--frozen` ensure with the input lock `lock_case`, rewritten to pin
/// `repin` (version, build) when given, into its own cache under `base_dir`.
fn frozen_ensure(
    tree: &str,
    lock_case: &str,
    repin: Option<(&str, &str)>,
    request: &str,
    base_dir: &Path,
    allow_unsigned: bool,
) -> Result<Resolved> {
    let mut lock: serde_json::Value = serde_json::from_slice(
        &std::fs::read(fixtures().join(format!("locks/inputs/{lock_case}.json"))).unwrap(),
    )
    .unwrap();
    if let Some((version, build)) = repin {
        for by_platform in lock["requests"].as_object_mut().unwrap().values_mut() {
            for entry in by_platform.as_object_mut().unwrap().values_mut() {
                entry["version"] = version.into();
                entry["build"] = build.into();
            }
        }
    }
    let name = format!(
        "{lock_case}-{}",
        repin.map(|(v, b)| format!("{v}-{b}")).unwrap_or_default()
    );
    let dir = base_dir.join(oci::sha256_hex(name.as_bytes()));
    std::fs::create_dir_all(&dir).unwrap();
    let lock_path = dir.join("chtypes.lock");
    std::fs::write(&lock_path, serde_json::to_vec(&lock).unwrap()).unwrap();
    let mut o = options(tree, "test-key", Some(&dir.join("cache")), allow_unsigned);
    o.frozen = true;
    o.lock_path = Some(lock_path);
    ensure(request, o)
}

/// An unsigned `--frozen` install takes nothing from the pin: a pin whose
/// version or build is not the config's is refused (every value printed by
/// the rule, an escape included), and one that agrees installs the config's
/// version and build with no bundle digest, in the result and on disk.
#[test]
fn an_unsigned_frozen_install_takes_nothing_from_the_pin() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let base_dir = scratch("frozen-pin");
    const P: &str = "CHTYPES_ARTIFACT_PINNED: chtypes: --frozen: the ";

    let err = frozen_ensure(
        "unsigned-config",
        "frozen-unsigned-config-version-not-the-pins",
        None,
        "26.9.2",
        &base_dir,
        true,
    )
    .unwrap_err();
    assert_eq!(
        err.to_string(),
        format!(
            "{P}config blob's version/build 26.9.2.20/20260902.000020 disagreed with the lock's 26.9.2.19/20260902.000019"
        )
    );
    let err = frozen_ensure(
        "unsigned-config",
        "frozen-unsigned-config-build-escape",
        None,
        "26.9.2.21",
        &base_dir,
        true,
    )
    .unwrap_err()
    .to_string();
    assert_eq!(
        err,
        format!(
            "{P}config blob's version/build 26.9.2.21/(20 bytes, sha256 834d64340f99b057) disagreed with the lock's 26.9.2.21/20260902.000099"
        )
    );
    assert!(!err.contains('\u{1b}'), "{err:?}");

    // The same artifact, pinned with the config's own version and build.
    let got = frozen_ensure(
        "unsigned-config",
        "frozen-unsigned-config-version-not-the-pins",
        Some(("26.9.2.20", "20260902.000020")),
        "26.9.2",
        &base_dir,
        true,
    )
    .unwrap();
    assert_eq!(
        (got.version.as_str(), got.build.as_str()),
        ("26.9.2.20", "20260902.000020")
    );
    assert_eq!(got.warnings, vec![LOCKED.to_string()]);
    assert_eq!(got.digests.bundle, None);
    let record = layout::read_verified(&got.dir).unwrap().unwrap();
    assert_eq!(record.bundle_digest, None);
    assert_eq!(
        (record.version.as_str(), record.build.as_str()),
        ("26.9.2.20", "20260902.000020")
    );

    // An older tree's locked bundle that does not verify: the same holds, and
    // a pin that names another version is refused rather than recorded.
    let got = frozen_ensure(
        "trust-referrers-refused",
        "frozen-locked-bundle-unreadable",
        None,
        "26.8.3.3",
        &base_dir,
        true,
    )
    .unwrap();
    assert_eq!(got.digests.bundle, None);
    assert_eq!(
        layout::read_verified(&got.dir)
            .unwrap()
            .unwrap()
            .bundle_digest,
        None
    );
    let err = frozen_ensure(
        "trust-referrers-refused",
        "frozen-locked-bundle-unreadable",
        Some(("26.8.3.2", "20260803.000003")),
        "26.8.3.3",
        &base_dir,
        true,
    )
    .unwrap_err();
    assert_eq!(
        err.to_string(),
        format!(
            "{P}config blob's version/build 26.8.3.3/20260803.000003 disagreed with the lock's 26.8.3.2/20260803.000003"
        )
    );
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// A signed `--frozen` install takes nothing from the pin either: a pin whose
/// version or build is not the signed predicate's is refused, and one that
/// agrees records the predicate's values and the digest of the bundle that
/// verified.
#[test]
fn a_signed_frozen_install_takes_nothing_from_the_pin() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let base_dir = scratch("frozen-signed-pin");
    let err = frozen_ensure(
        "trust-pin-predicate",
        "frozen-pin-version-disagrees-with-predicate",
        None,
        "26.9.4.1",
        &base_dir,
        false,
    )
    .unwrap_err();
    assert_eq!(
        err.to_string(),
        "CHTYPES_ARTIFACT_PINNED: chtypes: --frozen: the signed predicate's version/build 26.9.4.1/20260904.000001 disagreed with the lock's 26.9.4.0/20260904.000000"
    );

    let lock: serde_json::Value = serde_json::from_slice(
        &std::fs::read(
            fixtures().join("locks/inputs/frozen-pin-version-disagrees-with-predicate.json"),
        )
        .unwrap(),
    )
    .unwrap();
    let pinned_bundle = lock["requests"]["26.9.4.1"]["linux-arm64"]["bundle"]
        .as_str()
        .unwrap()
        .to_string();
    let got = frozen_ensure(
        "trust-pin-predicate",
        "frozen-pin-version-disagrees-with-predicate",
        Some(("26.9.4.1", "20260904.000001")),
        "26.9.4.1",
        &base_dir,
        false,
    )
    .unwrap();
    assert_eq!(
        (got.version.as_str(), got.build.as_str()),
        ("26.9.4.1", "20260904.000001")
    );
    assert!(!got.signed_by.is_empty());
    assert!(got.warnings.is_empty(), "{:?}", got.warnings);
    assert_eq!(got.digests.bundle.as_deref(), Some(pinned_bundle.as_str()));
    let record = layout::read_verified(&got.dir).unwrap().unwrap();
    assert_eq!(
        record.bundle_digest.as_deref(),
        Some(pinned_bundle.as_str())
    );
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// `chtypes resolve` checks an unsigned platform's config blob as a fetch
/// does: missing, not JSON, and a version outside the request are each
/// refused with the whole shared text.
#[test]
fn resolve_refuses_a_config_outside_the_request() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let base_dir = scratch("resolve-config");
    for (spelling, want) in [
        ("26.9.3.1", format!("CHTYPES_ARTIFACT_CORRUPT: {NO_CONFIG}")),
        ("26.9.3.2", "CHTYPES_ARTIFACT_CORRUPT: config blob is not valid JSON: expected ident at line 1 column 2".to_string()),
        ("26.9.3.8", "CHTYPES_ARTIFACT_CORRUPT: config blob version 26.7.1.1 does not lie within requested 26.9.3.8".to_string()),
    ] {
        let got = super::super::resolve::resolve(
            spelling,
            options("unsigned-config", "test-key", Some(&base_dir.join("cache")), true),
        );
        assert_eq!(got.map(|(r, _)| r).map_err(|e| e.to_string()), Err(want), "{spelling}");
    }
    let _ = std::fs::remove_dir_all(&base_dir);
}

/// A clock that never sleeps and counts the sleeps it was asked for.
struct CountingClock(std::sync::Arc<std::sync::atomic::AtomicUsize>);

impl super::super::http::Clock for CountingClock {
    fn now(&self) -> std::time::SystemTime {
        std::time::SystemTime::now()
    }
    fn sleep(&self, _seconds: f64) {
        self.0.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    }
}

/// A loopback registry that answers every request with `status` and an empty
/// body; returns its base and its request count. Its thread ends with the
/// test process.
fn answering(status: u16) -> (String, std::sync::Arc<std::sync::atomic::AtomicUsize>) {
    use std::io::{Read as _, Write as _};
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let count = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let counted = count.clone();
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let mut head = Vec::new();
            let mut chunk = [0u8; 1024];
            while !head.windows(4).any(|w| w == b"\r\n\r\n") {
                match stream.read(&mut chunk) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => head.extend_from_slice(&chunk[..n]),
                }
            }
            counted.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let _ = write!(
                stream,
                "HTTP/1.1 {status} Status\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            );
        }
    });
    (format!("http://{addr}/v2/chtypes/v1"), count)
}

/// A config blob the registry does not serve is the transport's error, never a
/// fallback: a 503 is retried on the standard schedule and is then
/// `CHTYPES_SOURCE_UNREACHABLE`, and a 410 is `CHTYPES_SOURCE_RETIRED` at once.
#[test]
fn an_unserved_config_is_the_transports_error() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let manifest: oci::Manifest = serde_json::from_value(serde_json::json!({
        "schemaVersion": 2,
        "mediaType": constants::MEDIA_TYPE_MANIFEST,
        "config": {"mediaType": constants::MEDIA_TYPE_CONFIG, "digest": format!("sha256:{}", "2".repeat(64)), "size": 2},
        "layers": [{"mediaType": constants::MEDIA_TYPE_LAYER, "digest": format!("sha256:{}", "1".repeat(64)), "size": 1}],
    }))
    .unwrap();
    let request = VersionRequest::parse("26.9.1").unwrap();
    for (status, code, requests, sleeps) in [
        (
            503,
            "CHTYPES_SOURCE_UNREACHABLE",
            constants::RETRY_ATTEMPTS as usize,
            constants::RETRY_ATTEMPTS as usize - 1,
        ),
        (410, "CHTYPES_SOURCE_RETIRED", 1, 0),
    ] {
        let (base, count) = answering(status);
        let slept = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let client = Client::with_clock(Box::new(CountingClock(slept.clone())));
        let auth = AuthConfig::default();
        let bases = [base];
        let source = Source {
            bases: &bases,
            client: &client,
            auth: &auth,
            budget: super::super::http::Budget::default(),
        };
        let err = unsigned_config(&source, &manifest, "linux-arm64", &request).unwrap_err();
        assert_eq!(err.code(), code, "{status}: {err}");
        assert_eq!(
            count.load(std::sync::atomic::Ordering::SeqCst),
            requests,
            "{status}"
        );
        assert_eq!(
            slept.load(std::sync::atomic::Ordering::SeqCst),
            sleeps,
            "{status}"
        );
    }
}
