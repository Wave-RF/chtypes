//! Unit tests of `src/ocifetch/ensure.rs`: which installed entries a call may
//! use. Compiled into that module under `cfg(test)` with `#[path]`
//! (`ocifetch::ensure::entry_trust_tests`), outside the published crate.
//!
//! An entry's record names the key that verified it when it was installed. A
//! call uses the entry only if its OWN trust list holds that key; any other
//! entry (no signer, or a signer this call does not trust) counts as not
//! installed, or with allow-unsigned is used as an unsigned build, with one
//! warning. Each test runs over a registry, builds and keys it makes itself
//! (`entry_trust_support.rs`), and reads the library's bytes on disk: a record
//! that names the right signer beside the wrong library must fail it.

use serde_json::json;

use super::entry_trust_support::{
    Build, Key, LIBRARY, NoSleep, PLANTED_BUNDLE, PLATFORM, Scratch, Site, digest,
};
use super::*;

/// The shared texts, spelled out rather than read from the constants, so a
/// change to one fails this file.
const A: &str = "chtypes: WARNING: no signature verified under a trusted key; this artifact is used unsigned because the call allows unsigned artifacts";
const NO_SIGNER: &str = "an entry installed without a signature was not used, and no other installed artifact satisfies 26.8 for linux-arm64";
const UNKNOWN_SIGNER: &str = "an entry whose signer this call does not trust was not used, and no other installed artifact satisfies 26.8 for linux-arm64";
const BOTH_KINDS: &str = "an entry installed without a signature and an entry whose signer this call does not trust were not used, and no other installed artifact satisfies 26.8 for linux-arm64";
const HOST_LOCK: &str = "--lock: no trusted signature covers the build for linux-arm64, and a lock never pins an unsigned build";

/// What a planted entry's library holds, where the test tells it from the
/// build's own.
const PLANTED: &[u8] = b"the library of an entry written by hand\n";

/// The two records this call does not trust: no signer, and one it does not
/// know, with the refusal each gets.
fn untrusted_signers(other: &Key) -> [(String, &'static str); 2] {
    [
        (String::new(), NO_SIGNER),
        (other.id.clone(), UNKNOWN_SIGNER),
    ]
}

/// The library's bytes where `resolved` says it is.
fn bytes_of(resolved: &Resolved) -> Vec<u8> {
    std::fs::read(&resolved.library_path).unwrap()
}

fn message(result: Result<Resolved>) -> (String, String) {
    let err = result.expect_err("a refusal");
    (err.code().unwrap_or_default().to_string(), err.to_string())
}

/// The warning the kept-newer rule adds.
fn kept_newer(kept: &Build, offered: &Build) -> String {
    format!(
        "chtypes: a newer build is already installed locally ({} build {}, monotonic check) than the source just resolved ({} build {}) — keeping the existing install",
        kept.version, kept.build, offered.version, offered.build
    )
}

/// `resolved` is an installed entry this call used without trusting it: no
/// signer and no bundle, and warning A once.
fn assert_unsigned(resolved: &Resolved, what: &str) {
    assert_eq!(resolved.signed_by, "", "{what}: signed_by");
    assert_eq!(resolved.digests.bundle, None, "{what}: bundle");
    assert_eq!(
        resolved.digests.bundle_manifest, None,
        "{what}: bundle_manifest"
    );
    let warned = resolved.warnings.iter().filter(|w| *w == A).count();
    assert_eq!(warned, 1, "{what}: {:?}", resolved.warnings);
}

fn layer_requests(site: &Site, build: &Build) -> usize {
    let path = format!("blobs/{}", build.layer);
    site.requests().iter().filter(|p| **p == path).count()
}

// ---- a lookup that makes no request ------------------------------------------

/// Offline, and in the lookup an open makes, an entry this call does not trust
/// is refused with the shared text, whole; a second entry of the other kind
/// changes the text to the one for both.
#[test]
fn an_offline_lookup_refuses_an_entry_this_call_does_not_trust() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, want) in untrusted_signers(&other) {
        let scratch = Scratch::new("offline-refuses");
        let build = Build::new("offline-refuses", "26.8.1.1", "20260801.000001");
        let dir = build.plant(&scratch.root(), &signed_by, PLANTED);
        let options = || scratch.options(&[], &trusted);

        let (code, text) = message(ensure(
            "26.8",
            Options {
                offline: true,
                ..options()
            },
        ));
        assert_eq!(code, "CHTYPES_ARTIFACT_UNTRUSTED", "{text}");
        assert!(text.ends_with(want), "{text}");
        let err = resolve_installed("26.8", PLATFORM, options()).expect_err("a refusal");
        assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
        assert!(err.to_string().ends_with(want), "{err}");
        assert_eq!(
            std::fs::read(dir.join(LIBRARY)).unwrap(),
            PLANTED,
            "the entry stays as it was"
        );

        // Another line is not installed at all: still no answer, not a refusal.
        assert!(
            resolve_installed("26.9", PLATFORM, options())
                .unwrap()
                .is_none()
        );
    }

    let scratch = Scratch::new("offline-both");
    let one = Build::new("offline-both", "26.8.1.1", "20260801.000001");
    let two = Build::new("offline-both", "26.8.1.1", "20260801.000002");
    one.plant(&scratch.root(), "", PLANTED);
    two.plant(&scratch.root(), &other.id, PLANTED);
    let (_, text) = message(ensure(
        "26.8",
        Options {
            offline: true,
            ..scratch.options(&[], &trusted)
        },
    ));
    assert!(text.ends_with(BOTH_KINDS), "{text}");
}

/// With allow-unsigned the same entry is used, as an unsigned build: no signer
/// and no bundle even when its record names them, and one warning. `list`
/// still shows the record as it is.
#[test]
fn allow_unsigned_uses_an_untrusted_entry_as_an_unsigned_build() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, _) in untrusted_signers(&other) {
        let scratch = Scratch::new("offline-serves");
        let build = Build::new("offline-serves", "26.8.1.1", "20260801.000001");
        build.plant(&scratch.root(), &signed_by, PLANTED);
        let options = || Options {
            allow_unsigned: true,
            ..scratch.options(&[], &trusted)
        };
        let offline = ensure(
            "26.8",
            Options {
                offline: true,
                ..options()
            },
        )
        .unwrap();
        let found = resolve_installed("26.8", PLATFORM, options())
            .unwrap()
            .expect("the entry answers");
        for resolved in [&offline, &found] {
            assert_unsigned(resolved, &signed_by);
            assert_eq!(resolved.warnings, vec![A.to_string()]);
            assert_eq!(bytes_of(resolved), PLANTED);
            assert_eq!(resolved.digests.manifest, build.manifest);
        }

        let listed = list_installed(options()).unwrap();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].signed_by, signed_by, "list shows the record");
        assert_eq!(
            listed[0].digests.bundle.as_deref(),
            (!signed_by.is_empty()).then_some(PLANTED_BUNDLE)
        );
        assert!(listed[0].warnings.is_empty(), "{:?}", listed[0].warnings);
    }
}

/// A trusted entry answers before a newer untrusted one, in the cache and in a
/// system directory, with allow-unsigned or without; among untrusted ones, the
/// newest answers.
#[test]
fn a_trusted_entry_answers_before_a_newer_untrusted_one() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "trusted-first";
    let older = Build::new(name, "26.8.1.1", "20260801.000001");
    let newer = Build::new(name, "26.8.2.2", "20260802.000001");
    let newest = Build::new(name, "26.8.3.3", "20260803.000001");
    for allow_unsigned in [false, true] {
        for in_system in [false, true] {
            let scratch = Scratch::new(name);
            let home = if in_system {
                scratch.system()
            } else {
                scratch.root()
            };
            older.plant(&home, &trusted.id, &older.library);
            newer.plant(&scratch.root(), &other.id, PLANTED);
            newest.plant(&scratch.root(), "", PLANTED);
            let options = Options {
                allow_unsigned,
                system_dirs: vec![scratch.system()],
                ..scratch.options(&[], &trusted)
            };
            let found = resolve_installed("26.8", PLATFORM, options)
                .unwrap()
                .expect("the trusted entry answers");
            assert_eq!(found.version, "26.8.1.1");
            assert_eq!(found.signed_by, trusted.id);
            assert_eq!(bytes_of(&found), older.library);
            assert!(found.warnings.is_empty(), "{:?}", found.warnings);
        }
    }
    let scratch = Scratch::new(name);
    newer.plant(&scratch.root(), &other.id, PLANTED);
    newest.plant(&scratch.root(), "", PLANTED);
    let found = resolve_installed(
        "26.8",
        PLATFORM,
        Options {
            allow_unsigned: true,
            ..scratch.options(&[], &trusted)
        },
    )
    .unwrap()
    .expect("the newest untrusted entry answers");
    assert_eq!(found.version, "26.8.3.3");
    assert_unsigned(&found, "the newest");
}

/// A build whose signature lies in the cache's own blobs is installed from
/// them although an entry this call does not trust stands at its manifest, and
/// goes before a newer untrusted one.
#[test]
fn a_signed_pre_seeded_build_replaces_an_untrusted_entry() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, _) in untrusted_signers(&other) {
        for allow_unsigned in [false, true] {
            let name = "pre-seeded";
            let scratch = Scratch::new(name);
            let build = Build::new(name, "26.8.1.1", "20260801.000001");
            seed(&scratch.root(), &build, &build.signature(&trusted));
            build.plant(&scratch.root(), &signed_by, PLANTED);
            let newer = Build::new(name, "26.8.2.2", "20260802.000001");
            newer.plant(&scratch.root(), "", PLANTED);
            let found = resolve_installed(
                "26.8",
                PLATFORM,
                Options {
                    allow_unsigned,
                    ..scratch.options(&[], &trusted)
                },
            )
            .unwrap()
            .expect("the pre-seeded build answers");
            assert_eq!(found.signed_by, trusted.id);
            assert_eq!(found.digests.manifest, build.manifest);
            assert_eq!(bytes_of(&found), build.library);
            assert!(found.already_installed);
            assert!(found.warnings.is_empty(), "{:?}", found.warnings);
        }
    }
}

/// A build unpacked from a pre-seeded layout was on the machine already: no
/// layer was downloaded for it, so it is reported as already installed, by the
/// call that unpacks it and by the next one, with a lock that pins it and
/// without, from the cache's own blobs and from a system directory's.
#[test]
fn a_pre_seeded_build_is_already_installed() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "pre-seeded-already";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundle = build.signature(&trusted);
    for (pinned, in_system_dir) in [(false, false), (false, true), (true, false)] {
        for allow_unsigned in [false, true] {
            let scratch = Scratch::new(name);
            let seeded = if in_system_dir {
                scratch.system()
            } else {
                scratch.root()
            };
            seed(&seeded, &build, &bundle);
            let lock = scratch.dir.join("chtypes.lock");
            if pinned {
                write_lock(&lock, &build, &digest(&bundle));
            }
            let what = format!("pinned {pinned}, system {in_system_dir}, {allow_unsigned}");
            let call = |frozen: bool| {
                ensure(
                    "26.8",
                    Options {
                        allow_unsigned,
                        frozen,
                        offline: true,
                        lock_path: Some(lock.clone()),
                        system_dirs: vec![scratch.system()],
                        ..scratch.options(&[], &trusted)
                    },
                )
            };
            if pinned {
                // `--frozen` with no network only looks: it unpacks nothing.
                let err = call(true).expect_err("nothing is installed yet");
                assert_eq!(
                    err.code(),
                    Some("CHTYPES_ARTIFACT_MISSING"),
                    "{what}: {err}"
                );
            }
            assert!(!build.entry(&scratch.root()).exists(), "{what}");
            for (frozen, does) in [(false, "unpacks"), (false, "finds"), (true, "looks up")] {
                if frozen && !pinned {
                    continue;
                }
                let got = call(frozen).unwrap();
                assert!(got.already_installed, "{what}: the call that {does} it");
                assert_eq!(got.dir, build.entry(&scratch.root()), "{what}");
                assert_eq!(got.signed_by, trusted.id, "{what}");
                assert_eq!(bytes_of(&got), build.library, "{what}");
            }
        }
    }
}

/// Write `build` and `bundle`, its signature, as blobs of the layout at `root`,
/// listed in its `index.json`, with nothing unpacked.
fn seed(root: &Path, build: &Build, bundle: &[u8]) {
    let put = |bytes: &[u8]| {
        let d = digest(bytes);
        layout::put_blob(root, &d, bytes).unwrap();
        (d, bytes.len())
    };
    layout::ensure_layout(root).unwrap();
    put(&build.manifest_bytes);
    put(&build.layer_bytes);
    put(&build.config_bytes);
    let (bundle_digest, bundle_size) = put(bundle);
    let (empty, _) = put(b"{}");
    let referrer = serde_json::to_vec(&json!({
        "schemaVersion": 2,
        "mediaType": constants::MEDIA_TYPE_MANIFEST,
        "artifactType": constants::MEDIA_TYPE_BUNDLE,
        "config": {"mediaType": constants::MEDIA_TYPE_EMPTY_CONFIG, "digest": empty, "size": 2},
        "layers": [{"mediaType": constants::MEDIA_TYPE_BUNDLE, "digest": bundle_digest, "size": bundle_size}],
        "subject": {"mediaType": constants::MEDIA_TYPE_MANIFEST, "digest": build.manifest, "size": build.manifest_bytes.len()},
    }))
    .unwrap();
    put(&referrer);
    layout::record_in_index(
        root,
        &build.manifest,
        build.manifest_bytes.len() as u64,
        constants::MEDIA_TYPE_MANIFEST,
        Some(("linux", "arm64")),
        None,
    )
    .unwrap();
}

/// The dev channel ignores allow-unsigned, so it refuses an untrusted entry
/// with the option set.
#[test]
fn the_dev_channel_refuses_an_untrusted_entry_with_allow_unsigned_set() {
    let _dev = channel::use_dev_channel_for_tests();
    let other = Key::new(2);
    for (signed_by, want) in untrusted_signers(&other) {
        let scratch = Scratch::new("dev-channel");
        let build = Build::new("dev-channel", "26.8.1.1", "20260801.000001");
        build.plant(&scratch.root(), &signed_by, PLANTED);
        let options = || Options {
            allow_unsigned: true,
            trusted_keys: None,
            ..scratch.options(&[], &other)
        };
        let err = resolve_installed("26.8", PLATFORM, options()).expect_err("a refusal");
        assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
        assert!(err.to_string().ends_with(want), "{err}");
        let (code, text) = message(ensure(
            "26.8",
            Options {
                offline: true,
                ..options()
            },
        ));
        assert_eq!(code, "CHTYPES_ARTIFACT_UNTRUSTED", "{text}");
        assert!(text.ends_with(want), "{text}");
    }
    // The channel's own key is trusted, so the lookup itself works here.
    let scratch = Scratch::new("dev-channel-own");
    let build = Build::new("dev-channel", "26.8.1.1", "20260801.000001");
    build.plant(&scratch.root(), channel::DEV_KEY_ID, &build.library);
    let found = resolve_installed(
        "26.8",
        PLATFORM,
        Options {
            trusted_keys: None,
            ..scratch.options(&[], &other)
        },
    )
    .unwrap()
    .expect("the channel's own build answers");
    assert_eq!(found.signed_by, channel::DEV_KEY_ID);
}

/// `check_installed` judges the entry on disk under its own call's trust list:
/// a build another call resolved is refused here if this call does not trust
/// its signer.
#[test]
fn check_installed_refuses_an_entry_this_call_does_not_trust() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let scratch = Scratch::new("check-installed");
    let build = Build::new("check-installed", "26.8.1.1", "20260801.000001");
    build.plant(&scratch.root(), &other.id, PLANTED);
    let resolved = resolve_installed("26.8", PLATFORM, scratch.options(&[], &other))
        .unwrap()
        .expect("its own signer's call uses it");
    let offline = |allow_unsigned, key: &Key| Options {
        offline: true,
        allow_unsigned,
        ..scratch.options(&[], key)
    };
    let err = check_installed(&resolved, offline(false, &trusted)).expect_err("a refusal");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
    assert!(err.to_string().ends_with(UNKNOWN_SIGNER), "{err}");
    let warnings = check_installed(&resolved, offline(true, &trusted)).unwrap();
    assert_eq!(warnings, [constants::TEXT_WARNING_UNSIGNED]);
    let warnings = check_installed(&resolved, offline(false, &other)).unwrap();
    assert!(warnings.is_empty(), "{warnings:?}");
}

// ---- a fetch -----------------------------------------------------------------

/// A fetch treats an entry it does not trust as not installed: the build's
/// signature is looked for, and the verified build takes the entry's place, its
/// library included. With allow-unsigned it is the same, with no warning.
#[test]
fn a_fetch_replaces_an_untrusted_entry_with_the_signed_build() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, _) in untrusted_signers(&other) {
        for allow_unsigned in [false, true] {
            let name = "fetch-replaces";
            let scratch = Scratch::new(name);
            let site = Site::start();
            let build = Build::new(name, "26.8.1.1", "20260801.000001");
            site.publish(&build, &[&trusted]);
            site.tag("26.8", &[&build]);
            let dir = build.plant(&scratch.root(), &signed_by, PLANTED);

            let got = ensure(
                "26.8",
                Options {
                    allow_unsigned,
                    ..scratch.options(&[&site], &trusted)
                },
            )
            .unwrap();
            let what = format!("signer {signed_by:?}, allow-unsigned {allow_unsigned}");
            assert_eq!(bytes_of(&got), build.library, "{what}");
            assert_eq!(got.dir, dir, "{what}");
            assert_eq!(got.signed_by, trusted.id, "{what}");
            assert!(got.digests.bundle.is_some(), "{what}");
            assert!(!got.already_installed, "{what}");
            assert!(got.warnings.is_empty(), "{what}: {:?}", got.warnings);
            let record = layout::read_verified(&dir).unwrap().unwrap();
            assert_eq!(record.signed_by, trusted.id, "{what}");
            assert_eq!(layer_requests(&site, &build), 1, "{what}");
        }
    }
}

/// When no signature verifies, the fetch is refused and the entry stays exactly
/// as it was.
#[test]
fn a_fetch_no_signature_verifies_leaves_the_untrusted_entry_alone() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, _) in untrusted_signers(&other) {
        let name = "fetch-refused";
        let scratch = Scratch::new(name);
        let site = Site::start();
        let build = Build::new(name, "26.8.1.1", "20260801.000001");
        site.publish(&build, &[&other]);
        site.tag("26.8", &[&build]);
        let dir = build.plant(&scratch.root(), &signed_by, PLANTED);
        let record = dir.join(constants::CACHE_VERIFIED_RECORD);
        let before = std::fs::read(&record).unwrap();

        let (code, text) = message(ensure("26.8", scratch.options(&[&site], &trusted)));
        assert_eq!(code, "CHTYPES_ARTIFACT_UNTRUSTED", "{text}");
        assert_eq!(std::fs::read(&record).unwrap(), before);
        assert_eq!(std::fs::read(dir.join(LIBRARY)).unwrap(), PLANTED);
        assert_eq!(layer_requests(&site, &build), 0, "no layer is requested");
    }
}

/// With allow-unsigned and no signature that verifies, the installed entry is
/// used, not fetched again, with one warning A.
#[test]
fn a_fetch_uses_an_untrusted_entry_when_no_signature_verifies() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, _) in untrusted_signers(&other) {
        let name = "fetch-serves";
        let scratch = Scratch::new(name);
        let site = Site::start();
        let build = Build::new(name, "26.8.1.1", "20260801.000001");
        site.publish(&build, &[&other]);
        site.tag("26.8", &[&build]);
        build.plant(&scratch.root(), &signed_by, PLANTED);

        let got = ensure(
            "26.8",
            Options {
                allow_unsigned: true,
                ..scratch.options(&[&site], &trusted)
            },
        )
        .unwrap();
        assert_unsigned(&got, &signed_by);
        assert!(got.already_installed);
        assert_eq!(bytes_of(&got), PLANTED);
        assert_eq!(layer_requests(&site, &build), 0, "no layer is requested");
    }
}

/// A build already installed under a key this call trusts is answered without
/// looking its signature up again, with allow-unsigned or without: the status
/// of its revocation is still asked for, once, and says so when the listing
/// names no signature.
#[test]
fn an_installed_trusted_build_is_answered_without_its_signature() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    for allow_unsigned in [false, true] {
        let name = if allow_unsigned {
            "installed-trusted-allow"
        } else {
            "installed-trusted"
        };
        let scratch = Scratch::new(name);
        let site = Site::start();
        let build = Build::new(name, "26.8.1.1", "20260801.000001");
        // The registry no longer lists the signature that verified it.
        site.publish(&build, &[]);
        site.tag("26.8", &[&build]);
        build.plant(&scratch.root(), &trusted.id, &build.library);
        // A newer build this call does not trust never takes its place.
        let newer = Build::new(name, "26.8.2.2", "20260802.000001");
        newer.plant(&scratch.root(), "", PLANTED);
        let options = || Options {
            allow_unsigned,
            ..scratch.options(&[&site], &trusted)
        };

        let (code, text) = message(ensure(
            "26.8",
            Options {
                require_revocation_check: true,
                ..options()
            },
        ));
        assert_eq!(code, "CHTYPES_SOURCE_UNREACHABLE", "{text}");
        assert!(text.contains("revocation status not checked"), "{text}");

        let got = ensure("26.8", options()).unwrap();
        assert_eq!(got.signed_by, trusted.id);
        assert_eq!(got.version, "26.8.1.1");
        assert!(got.already_installed);
        assert_eq!(bytes_of(&got), build.library);
        assert_eq!(got.warnings.len(), 1, "{:?}", got.warnings);
        assert!(
            got.warnings[0].contains(&format!(
                "revocation status not checked for manifest {}",
                build.manifest
            )),
            "{:?}",
            got.warnings
        );
        let asked = site.requests();
        assert!(
            !asked.iter().any(|p| p.starts_with("blobs/")),
            "neither the config nor the layer is requested: {asked:?}"
        );
    }
}

/// A newer trusted install is kept in place of an installed trusted build the
/// registry still offers, as for a candidate whose signature was looked up.
#[test]
fn the_newer_build_check_runs_for_an_installed_trusted_build() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "installed-newer";
    let scratch = Scratch::new(name);
    let site = Site::start();
    let offered = Build::new(name, "26.8.1.1", "20260801.000001");
    let newer = Build::new(name, "26.8.2.2", "20260802.000001");
    site.publish(&offered, &[&trusted]);
    site.publish(&newer, &[&trusted]);
    site.tag("26.8", &[&offered]);
    offered.plant(&scratch.root(), &trusted.id, &offered.library);
    newer.plant(&scratch.root(), &trusted.id, &newer.library);
    let got = ensure("26.8", scratch.options(&[&site], &trusted)).unwrap();
    assert_eq!(got.version, "26.8.2.2");
    assert_eq!(got.warnings, vec![kept_newer(&newer, &offered)]);
}

// ---- a newer build already installed -----------------------------------------

/// A newer untrusted entry is never kept in place of a signed build: the signed
/// one is installed. A newer trusted one is kept, with the newer-build warning.
#[test]
fn a_signed_build_yields_only_to_a_newer_trusted_one() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, _) in untrusted_signers(&other) {
        for allow_unsigned in [false, true] {
            let name = "newer-untrusted";
            let scratch = Scratch::new(name);
            let site = Site::start();
            let offered = Build::new(name, "26.8.1.1", "20260801.000001");
            let newer = Build::new(name, "26.8.2.2", "20260802.000001");
            site.publish(&offered, &[&trusted]);
            site.tag("26.8", &[&offered]);
            newer.plant(&scratch.root(), &signed_by, PLANTED);
            let options = || Options {
                allow_unsigned,
                ..scratch.options(&[&site], &trusted)
            };
            let got = ensure("26.8", options()).unwrap();
            assert_eq!(got.version, "26.8.1.1");
            assert_eq!(got.signed_by, trusted.id);
            assert_eq!(bytes_of(&got), offered.library);
            assert!(got.warnings.is_empty(), "{:?}", got.warnings);

            // The same newer build under a trusted key is kept.
            site.publish(&newer, &[&trusted]);
            newer.plant(&scratch.root(), &trusted.id, &newer.library);
            let got = ensure("26.8", options()).unwrap();
            assert_eq!(got.version, "26.8.2.2");
            assert_eq!(got.signed_by, trusted.id);
            assert_eq!(got.warnings, vec![kept_newer(&newer, &offered)]);
        }
    }
}

/// Beside an unsigned build, which only allow-unsigned lets this far, every
/// newer install is kept: a trusted one with the newer-build warning alone, an
/// untrusted one with warning A too, and the newest trusted one before any
/// untrusted one.
#[test]
fn an_unsigned_build_yields_to_any_newer_install() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "unsigned-candidate";
    let offered = Build::new(name, "26.8.1.1", "20260801.000001");
    let second = Build::new(name, "26.8.2.2", "20260802.000001");
    let third = Build::new(name, "26.8.3.3", "20260803.000001");
    let fourth = Build::new(name, "26.8.4.4", "20260804.000001");
    let run = |installed: &[(&Build, &str)]| {
        let scratch = Scratch::new(name);
        let site = Site::start();
        site.publish(&offered, &[&other]);
        site.tag("26.8", &[&offered]);
        for build in [&second, &third, &fourth] {
            site.publish(build, &[&trusted]);
        }
        for (build, signed_by) in installed {
            build.plant(&scratch.root(), signed_by, &build.library);
        }
        let got = ensure(
            "26.8",
            Options {
                allow_unsigned: true,
                ..scratch.options(&[&site], &trusted)
            },
        )
        .unwrap();
        assert_eq!(layer_requests(&site, &offered), 0, "no layer is requested");
        assert!(got.already_installed);
        got
    };

    let got = run(&[(&second, &trusted.id)]);
    assert_eq!(got.version, "26.8.2.2");
    assert_eq!(got.signed_by, trusted.id);
    assert_eq!(got.warnings, vec![kept_newer(&second, &offered)]);

    for (signed_by, _) in untrusted_signers(&other) {
        let got = run(&[(&second, &signed_by)]);
        assert_eq!(got.version, "26.8.2.2");
        assert_unsigned(&got, &signed_by);
        assert_eq!(
            got.warnings,
            vec![A.to_string(), kept_newer(&second, &offered)]
        );
    }

    // The newest trusted one, although a newer one this call does not trust is
    // installed too.
    let got = run(&[
        (&second, trusted.id.as_str()),
        (&third, &trusted.id),
        (&fourth, &other.id),
    ]);
    assert_eq!(got.version, "26.8.3.3");
    assert_eq!(got.signed_by, trusted.id);
    assert_eq!(got.warnings, vec![kept_newer(&third, &offered)]);
}

/// A newer unsigned build still installs beside an older signed one. The listing
/// names no signature, so it says nothing of a revocation either: one warning, or
/// a refusal, before the layer, for a call that requires the check.
#[test]
fn a_newer_unsigned_build_installs_beside_an_older_signed_one() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "unsigned-newer";
    let scratch = Scratch::new(name);
    let site = Site::start();
    let older = Build::new(name, "26.8.1.1", "20260801.000001");
    let newer = Build::new(name, "26.8.2.2", "20260802.000001");
    older.plant(&scratch.root(), &trusted.id, &older.library);
    site.publish(&newer, &[]);
    site.tag("26.8", &[&newer]);
    let options = |require_revocation_check| Options {
        allow_unsigned: true,
        require_revocation_check,
        ..scratch.options(&[&site], &trusted)
    };
    let not_checked = format!(
        "chtypes: revocation status not checked for manifest {}",
        newer.manifest
    );
    let err = ensure("26.8", options(true)).expect_err("the check is required");
    assert!(
        err.to_string()
            .ends_with(": the listing names no signature"),
        "{err}"
    );
    assert_eq!(layer_requests(&site, &newer), 0);
    let got = ensure("26.8", options(false)).unwrap();
    assert_eq!(got.version, "26.8.2.2");
    assert_unsigned(&got, "the unsigned build");
    assert_eq!(got.warnings.len(), 2, "{:?}", got.warnings);
    assert_eq!(got.warnings[0], A);
    assert!(
        got.warnings[1].starts_with(&not_checked),
        "{:?}",
        got.warnings
    );
    assert_eq!(bytes_of(&got), newer.library);
    assert!(
        layout::read_verified(&older.entry(&scratch.root()))
            .unwrap()
            .is_some(),
        "the signed install stays"
    );
}

// ---- the install step ----------------------------------------------------------

/// A stored revocation goes on with the build when its entry is replaced, its
/// bytes unchanged: one that does not verify, which is only a warning, and one
/// that does, which a call that allows revoked builds installs past.
#[test]
fn a_replaced_entrys_stored_revocation_is_kept() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "revocation-kept";
    for verifies in [false, true] {
        let scratch = Scratch::new(name);
        let site = Site::start();
        let build = Build::new(name, "26.8.1.1", "20260801.000001");
        site.publish(&build, &[&trusted]);
        site.tag("26.8", &[&build]);
        let dir = build.plant(&scratch.root(), "", PLANTED);
        let stored = build.revocation(if verifies { &trusted } else { &other });
        let path = dir.join(constants::CACHE_REVOCATION_RECORD);
        std::fs::write(&path, &stored).unwrap();

        let got = ensure(
            "26.8",
            Options {
                allow_revoked: verifies,
                ..scratch.options(&[&site], &trusted)
            },
        )
        .unwrap();
        assert_eq!(got.signed_by, trusted.id);
        assert_eq!(bytes_of(&got), build.library);
        assert_eq!(std::fs::read(&path).unwrap(), stored);
        assert_eq!(got.warnings.len(), 1, "{:?}", got.warnings);
        let want = if verifies {
            "chtypes: allowing a revoked build: "
        } else {
            "does not verify and is ignored: "
        };
        assert!(got.warnings[0].contains(want), "{:?}", got.warnings);
    }
}

/// Several calls that allow unsigned builds install one unsigned build into one
/// cache at once. Each ends with a usable build, and the first entry in place
/// stays: none of them replaces another's.
#[test]
fn concurrent_unsigned_installs_keep_the_first_entry() {
    let name = "unsigned-at-once";
    let trusted_hex = Key::new(1).hex;
    let (scratch, site, build) = {
        let _v2 = channel::use_prod_v2_for_tests();
        let site = Site::start();
        let build = Build::new(name, "26.8.1.1", "20260801.000001");
        site.publish(&build, &[]);
        site.tag("26.8", &[&build]);
        (Scratch::new(name), site, build)
    };
    const N: usize = 8;
    let start = std::sync::Barrier::new(N);
    let entries: Vec<(u64, Vec<String>)> = std::thread::scope(|scope| {
        let threads: Vec<_> = (0..N)
            .map(|_| {
                scope.spawn(|| {
                    let _v2 = channel::use_prod_v2_for_tests();
                    let options = Options {
                        allow_unsigned: true,
                        trusted_keys: Some(vec![trusted_hex.clone()]),
                        ..scratch.options(&[&site], &Key::new(1))
                    };
                    start.wait();
                    let got = ensure("26.8", options).expect("each install succeeds");
                    assert_unsigned(&got, "a concurrent install");
                    assert_eq!(bytes_of(&got), build.library);
                    use std::os::unix::fs::MetadataExt as _;
                    (std::fs::metadata(&got.dir).unwrap().ino(), got.warnings)
                })
            })
            .collect();
        threads.into_iter().map(|t| t.join().unwrap()).collect()
    });
    let first = entries[0].0;
    assert!(
        entries.iter().all(|(entry, _)| *entry == first),
        "an entry was replaced: {entries:?}"
    );
    let beside: Vec<_> = std::fs::read_dir(build.entry(&scratch_root(&scratch)).parent().unwrap())
        .unwrap()
        .filter_map(|e| Some(e.ok()?.file_name()))
        .collect();
    assert_eq!(beside.len(), 1, "nothing is left beside it: {beside:?}");
}

/// Calls that trust the signer and calls that do not, and allow unsigned builds,
/// install one build at once. Each ends with a usable build, a trusting one always
/// with the signed one.
#[test]
fn concurrent_signed_and_unsigned_installs_each_end_with_a_usable_build() {
    let name = "signed-and-unsigned-at-once";
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let site = Site::start();
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    site.publish(&build, &[&trusted]);
    site.tag("26.8", &[&build]);
    const N: usize = 12;
    for round in 0..10 {
        let scratch = Scratch::new(name);
        let start = std::sync::Barrier::new(N);
        let results: Vec<Result<Resolved>> = std::thread::scope(|scope| {
            let calls: Vec<_> = (0..N)
                .map(|i| {
                    let (scratch, site, start) = (&scratch, &site, &start);
                    let key = if i % 2 == 1 { &trusted } else { &other };
                    scope.spawn(move || {
                        let _v2 = channel::use_prod_v2_for_tests();
                        let options = Options {
                            allow_unsigned: i % 2 == 0,
                            ..scratch.options(&[site], key)
                        };
                        start.wait();
                        ensure("26.8", options)
                    })
                })
                .collect();
            calls.into_iter().map(|c| c.join().unwrap()).collect()
        });
        // Read once every call is over: a build another call replaces is away for
        // a moment.
        for (i, got) in results.into_iter().enumerate() {
            let got = got.unwrap_or_else(|e| panic!("round {round}, call {i}: {e}"));
            assert_eq!(bytes_of(&got), build.library, "round {round}, call {i}");
            if i % 2 == 1 {
                assert_eq!(got.signed_by, trusted.id, "round {round}, call {i}");
                assert!(!got.warnings.iter().any(|w| w == A), "{:?}", got.warnings);
            }
        }
    }
}

/// Clears this thread's install hooks when it is dropped.
struct Hooks;
impl Drop for Hooks {
    fn drop(&mut self) {
        for hook in [
            &layout::BEFORE_MOVE_ASIDE,
            &layout::BEFORE_PUT_BACK,
            &layout::BEFORE_READ_BACK,
        ] {
            hook.with(|hook| *hook.borrow_mut() = None);
        }
    }
}

fn on_step(
    hook: &'static std::thread::LocalKey<layout::InstallHook>,
    act: impl FnMut(&Path) + 'static,
) {
    hook.with(|hook| *hook.borrow_mut() = Some(Box::new(act)));
}

/// Two calls that trust the signer, and an unsigned installer. The slow call looks
/// at an untrusted entry; before it moves that entry, the quick one replaces it, so
/// what the slow one moves is the quick one's signed build. The unsigned installer
/// takes the free place before the slow one can put that back, and the quick one
/// reads its entry back at that moment. Each call still ends with the signed build,
/// from the one layer it downloaded.
#[test]
fn a_signed_build_another_installer_moved_away_goes_in_again() {
    use std::sync::mpsc::channel as pipe;
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "moved-away";
    let site = Site::start();
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    site.publish(&build, &[&trusted]);
    site.tag("26.8", &[&build]);
    let scratch = Scratch::new(name);
    let entry = build.plant(&scratch.root(), "", PLANTED);
    let (looked, on_looked) = pipe::<()>();
    let (placed, on_placed) = pipe::<()>();
    let (taken, on_taken) = pipe::<()>();
    let (went_on, on_went_on) = pipe::<()>();
    let (root, theirs) = (scratch.root(), build.clone());
    let options = || scratch.options(&[&site], &trusted);
    let (slow, quick) = std::thread::scope(|scope| {
        let slow = scope.spawn(|| {
            let (_v2, _hooks) = (channel::use_prod_v2_for_tests(), Hooks);
            let mut first = true;
            on_step(&layout::BEFORE_MOVE_ASIDE, move |_| {
                if std::mem::take(&mut first) {
                    looked.send(()).unwrap();
                    on_placed.recv().unwrap();
                }
            });
            let mut free = true;
            on_step(&layout::BEFORE_PUT_BACK, move |_| {
                if !std::mem::take(&mut free) {
                    return; // once both calls go on, there may be another
                }
                theirs.plant(&root, "", PLANTED); // the place is free
                taken.send(()).unwrap();
                // Until the quick call goes in again, or is over.
                let _ = on_went_on.recv();
            });
            ensure("26.8", options())
        });
        on_looked.recv().unwrap();
        let quick = scope.spawn(|| {
            let (_v2, _hooks) = (channel::use_prod_v2_for_tests(), Hooks);
            let mut first = true;
            on_step(&layout::BEFORE_READ_BACK, move |_| {
                if std::mem::take(&mut first) {
                    placed.send(()).unwrap();
                    on_taken.recv().unwrap();
                }
            });
            let mut moves = 0;
            on_step(&layout::BEFORE_MOVE_ASIDE, move |_| {
                moves += 1;
                if moves == 2 {
                    let _ = went_on.send(()); // it has read the unsigned entry
                }
            });
            ensure("26.8", options())
        });
        (slow.join().unwrap(), quick.join().unwrap())
    });
    for (call, got) in [("slow", slow), ("quick", quick)] {
        let got = got.unwrap_or_else(|e| panic!("the {call} call: {e}"));
        assert_eq!(got.signed_by, trusted.id, "{call}");
        assert!(
            !got.warnings.iter().any(|w| w == A),
            "{call}: {:?}",
            got.warnings
        );
        assert!(!got.already_installed, "{call}");
    }
    assert_eq!(layer_requests(&site, &build), 2, "one for each call");
    let record = layout::read_verified(&entry).unwrap().unwrap();
    assert_eq!(record.signed_by, trusted.id);
    let beside = std::fs::read_dir(entry.parent().unwrap()).unwrap().count();
    assert_eq!(beside, 1, "something is left beside the entry");
}

fn assert_contended(result: Result<Resolved>, entry: &Path, what: &str) {
    let Err(Error::CacheUnusable(fault)) = result else {
        panic!("{what}: {result:?}, want a contended entry");
    };
    assert_eq!(
        (fault.path.as_path(), fault.reason.as_str()),
        (entry, "contended"),
        "{what}"
    );
    assert_eq!(fault.os_error, None, "{what}");
    assert_eq!(
        fault.message,
        format!(
            "{} is unusable as a cache: contended. Other processes kept putting their own build in its place; try again, or use another cache directory (CHTYPES_CACHE).",
            entry.display()
        ),
        "{what}"
    );
}

/// Untrusted builds take the place of a signed one after its install, up to seven
/// times, and it goes in again from the one layer the call downloaded. The eighth
/// time is an error of its own, and the untrusted build is never the answer.
#[test]
fn a_signed_build_an_untrusted_one_replaced_goes_in_again() {
    let (_v2, _hooks) = (channel::use_prod_v2_for_tests(), Hooks);
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "replaced-after";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundle = build.signature(&trusted);
    for kind in ["fetch", "pinned", "pre-seeded"] {
        for signer in [String::new(), other.id.clone()] {
            for times in [1, 7, 8] {
                let what = format!("{kind}, replaced {times} times by {signer:?}");
                let site = Site::start();
                site.publish(&build, &[&trusted]);
                site.tag("26.8", &[&build]);
                let scratch = Scratch::new(name);
                let (root, theirs, signer) = (scratch.root(), build.clone(), signer.clone());
                let mut installs = 0;
                on_step(&layout::BEFORE_READ_BACK, move |entry| {
                    installs += 1;
                    if installs <= times {
                        std::fs::remove_dir_all(entry).unwrap();
                        theirs.plant(&root, &signer, PLANTED);
                    }
                });
                let entry = build.entry(&scratch.root());
                let options = scratch.options(&[&site], &trusted);
                let got = match kind {
                    "fetch" => ensure("26.8", options),
                    "pinned" => {
                        let lock = scratch.dir.join("chtypes.lock");
                        write_lock(&lock, &build, &digest(&bundle));
                        let (lock_path, frozen) = (Some(lock), true);
                        ensure(
                            "26.8",
                            Options {
                                lock_path,
                                frozen,
                                ..options
                            },
                        )
                    }
                    _ => {
                        seed(&scratch.root(), &build, &bundle);
                        ensure(
                            "26.8",
                            Options {
                                offline: true,
                                ..options
                            },
                        )
                    }
                };
                let layers = usize::from(kind != "pre-seeded");
                assert_eq!(layer_requests(&site, &build), layers, "{what}");
                if times == 8 {
                    if kind == "pre-seeded" {
                        // The lookup goes on, as past any blobs it cannot install.
                        let (code, _) = message(got);
                        assert!(
                            ["CHTYPES_ARTIFACT_UNTRUSTED", "CHTYPES_ARTIFACT_MISSING"]
                                .contains(&code.as_str()),
                            "{what}: {code}"
                        );
                    } else {
                        assert_contended(got, &entry, &what);
                    }
                    continue;
                }
                let got = got.unwrap_or_else(|e| panic!("{what}: {e}"));
                assert_eq!(got.signed_by, trusted.id, "{what}");
                assert!(
                    !got.warnings.iter().any(|w| w == A),
                    "{what}: {:?}",
                    got.warnings
                );
                assert_eq!(bytes_of(&got), build.library, "{what}");
            }
        }
    }
}

/// An entry that must be replaced and cannot be moved is a cache that cannot be
/// written, with no other process about: the error says so, and why.
#[cfg(unix)]
#[test]
fn an_entry_that_cannot_be_moved_is_unwritable() {
    use std::os::unix::fs::PermissionsExt;
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "cannot-be-moved";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = Site::start();
    site.publish(&build, &[&trusted]);
    site.tag("26.8", &[&build]);
    let mode = |dir: &Path, mode| {
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(mode)).unwrap();
    };
    for readable in [true, false] {
        let scratch = Scratch::new(name);
        let entry = build.plant(&scratch.root(), "", PLANTED);
        if !readable {
            std::fs::write(entry.join(constants::CACHE_VERIFIED_RECORD), "{").unwrap();
        }
        mode(&entry, 0o555);
        if std::fs::write(entry.join("probe"), "").is_ok() {
            mode(&entry, 0o755);
            eprintln!("SKIPPED (loudly): a 0555 directory took a file; running as root?");
            return;
        }
        let got = ensure("26.8", scratch.options(&[&site], &trusted));
        mode(&entry, 0o755);
        let Err(Error::CacheUnusable(fault)) = got else {
            panic!("readable {readable}: {got:?}, want an entry that cannot be written");
        };
        assert_eq!(
            (
                fault.path.as_path(),
                fault.reason.as_str(),
                fault.os_error.as_deref()
            ),
            (entry.as_path(), "unwritable", Some("EACCES")),
            "readable {readable}"
        );
        let library = std::fs::read(entry.join("libchtypes.so")).unwrap();
        assert_eq!(library, PLANTED, "readable {readable}");
        let beside = std::fs::read_dir(entry.parent().unwrap()).unwrap().count();
        assert_eq!(beside, 1, "something is left beside the entry");
    }
}

/// A build removed before its call reads it back goes in again too.
#[test]
fn a_signed_build_removed_before_it_is_read_back_goes_in_again() {
    let (_v2, _hooks) = (channel::use_prod_v2_for_tests(), Hooks);
    let trusted = Key::new(1);
    let name = "removed-after";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = Site::start();
    site.publish(&build, &[&trusted]);
    site.tag("26.8", &[&build]);
    let scratch = Scratch::new(name);
    let mut first = true;
    on_step(&layout::BEFORE_READ_BACK, move |entry| {
        if std::mem::take(&mut first) {
            std::fs::remove_dir_all(entry).unwrap();
        }
    });
    let got = ensure("26.8", scratch.options(&[&site], &trusted)).unwrap();
    assert_eq!(got.signed_by, trusted.id);
    assert_eq!(bytes_of(&got), build.library);
    assert_eq!(layer_requests(&site, &build), 1);
}

fn scratch_root(scratch: &Scratch) -> PathBuf {
    let _v2 = channel::use_prod_v2_for_tests();
    scratch.root()
}

/// An entry that appears while a verified build is being downloaded does not
/// keep it out: an untrusted one is replaced, and a trusted one answers. The
/// call's answer is read from what is on disk afterwards.
#[test]
fn a_verified_install_wins_over_an_untrusted_entry_written_meanwhile() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "written-meanwhile";
    for (signed_by, replaced) in [
        (String::new(), true),
        (other.id.clone(), true),
        (trusted.id.clone(), false),
    ] {
        let scratch = Scratch::new(name);
        let site = Site::start();
        let build = Build::new(name, "26.8.1.1", "20260801.000001");
        site.publish(&build, &[&trusted]);
        site.tag("26.8", &[&build]);
        let (root, theirs, signer) = (scratch.root(), build.clone(), signed_by.clone());
        site.before(&format!("blobs/{}", build.layer), move || {
            theirs.plant(&root, &signer, PLANTED);
        });
        let got = ensure("26.8", scratch.options(&[&site], &trusted)).unwrap();
        let record = layout::read_verified(&got.dir).unwrap().unwrap();
        assert_eq!(record.signed_by, trusted.id, "{signed_by:?}");
        assert_eq!(got.signed_by, trusted.id, "{signed_by:?}");
        let want: &[u8] = if replaced { &build.library } else { PLANTED };
        assert_eq!(bytes_of(&got), want, "{signed_by:?}");
        assert_eq!(
            got.digests.bundle, record.bundle_digest,
            "the answer is the record on disk"
        );
    }
}

/// An entry another process puts in place while this call downloads the same
/// build is a build used without a download, so it is checked for a revocation
/// like any other: one that appears after this call checked the unsigned build it
/// was offered, in the registry's listing or stored beside the entry, is still
/// found.
#[test]
fn a_revoked_entry_written_meanwhile_is_refused() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    // Each way has a build of its own: the check's answer is kept per manifest for
    // the whole process.
    for (listed, build_id) in [(true, "20260801.000001"), (false, "20260801.000002")] {
        let name = "revoked-meanwhile";
        let build = Build::new(name, "26.8.1.1", build_id);
        let revocation = build.revocation(&trusted);
        for allow_revoked in [false, true] {
            let site = std::sync::Arc::new(Site::start());
            site.publish(&build, &[&other]);
            site.tag("26.8", &[&build]);
            let scratch = Scratch::new(name);
            let (root, theirs, signer) = (scratch.root(), build.clone(), trusted.id.clone());
            let (registry, revocation) = (site.clone(), revocation.clone());
            let signature = build.signature(&other);
            site.before(&format!("blobs/{}", build.layer), move || {
                let dir = theirs.plant(&root, &signer, PLANTED);
                if listed {
                    registry.refer(
                        &theirs.manifest,
                        &[
                            (constants::MEDIA_TYPE_BUNDLE, signature),
                            (constants::REVOCATION_ARTIFACT_TYPE, revocation),
                        ],
                    );
                } else {
                    std::fs::write(dir.join(constants::CACHE_REVOCATION_RECORD), revocation)
                        .unwrap();
                }
            });
            let got = ensure(
                "26.8",
                Options {
                    allow_unsigned: true,
                    allow_revoked,
                    ..scratch.options(&[&site], &trusted)
                },
            );
            assert_eq!(layer_requests(&site, &build), 1, "listed {listed}");
            if !allow_revoked {
                let (code, text) = message(got);
                assert_eq!(code, "CHTYPES_ARTIFACT_REVOKED", "listed {listed}: {text}");
                continue;
            }
            let got = got.unwrap();
            assert_eq!(got.signed_by, trusted.id, "listed {listed}");
            assert_eq!(bytes_of(&got), PLANTED, "listed {listed}");
            assert!(!got.already_installed, "listed {listed}");
            assert_eq!(got.source, site.base, "listed {listed}");
            assert_eq!(got.warnings.len(), 1, "listed {listed}: {:?}", got.warnings);
            assert!(
                got.warnings[0].starts_with("chtypes: allowing a revoked build: "),
                "listed {listed}: {:?}",
                got.warnings
            );
        }
    }
}

/// An unsigned build offered by the registry is checked for a revocation as a
/// signed one is: before its layer is requested, from the listing its signature
/// was looked for in, and by its two digests alone, whatever its own document
/// says. The message names what the revocation says it revokes.
#[test]
fn a_revoked_build_is_not_installed_unsigned() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "unsigned-revoked";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let mut signed_as = build.clone();
    signed_as.predicate["build"] = json!("20260801.000777");
    signed_as.predicate["clickhouse_version"] = json!("26.8.1.7");
    let site = Site::start();
    site.publish_with(
        &build,
        &[
            (constants::MEDIA_TYPE_BUNDLE, build.signature(&other)),
            (
                constants::REVOCATION_ARTIFACT_TYPE,
                signed_as.revocation(&trusted),
            ),
        ],
    );
    site.tag("26.8", &[&build]);
    let listings = |requests: &[String]| {
        let named = listing_paths(&build);
        requests.iter().filter(|r| named.contains(r)).count()
    };
    let scratch = Scratch::new(name);
    let options = |allow_revoked| Options {
        allow_unsigned: true,
        allow_revoked,
        ..scratch.options(&[&site], &trusted)
    };
    let (code, text) = message(ensure("26.8", options(false)));
    let revoked = format!(
        "26.8.1.7 linux-arm64 build 20260801.000777 (manifest {}) is revoked: TEST-1 https://example.com/TEST-1 (crash): a test",
        build.manifest
    );
    assert_eq!(text, format!("{code}: {revoked}"));
    assert_eq!(code, "CHTYPES_ARTIFACT_REVOKED");
    let asked = site.requests();
    assert_eq!(listings(&asked), 1, "{asked:?}");
    assert!(!asked.iter().any(|r| r.contains(&build.layer)), "{asked:?}");
    assert!(!build.entry(&scratch.root()).exists());

    let got = ensure("26.8", options(true)).unwrap();
    assert_unsigned(&got, "with the override");
    let allowed = format!("chtypes: allowing a revoked build: {revoked}");
    assert_eq!(got.warnings, [A.to_string(), allowed]);
    let asked = site.requests();
    assert_eq!(listings(&asked), 1, "{asked:?}");
    // It is stored beside the entry, for a call that makes no request.
    let (code, text) = message(ensure(
        "26.8",
        Options {
            offline: true,
            ..options(false)
        },
    ));
    assert_eq!(text, format!("{code}: {revoked}"));
}

/// `chtypes verify` reports records as they are, so whether an entry is signed is
/// asked of this call's trust list and never of the record: an entry whose signer
/// it does not trust is matched to its stored revocation by the two digests
/// alone, and a trusted entry by its signed predicate too.
#[test]
fn verify_finds_the_revocation_of_an_entry_this_call_does_not_trust() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "verify-unsigned";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let mut signed_as = build.clone();
    signed_as.predicate["build"] = json!("20260801.000777");
    for (signed_by, revoked) in [
        (String::new(), true),
        (other.id.clone(), true),
        (trusted.id.clone(), false),
    ] {
        let scratch = Scratch::new(name);
        let dir = build.plant(&scratch.root(), &signed_by, PLANTED);
        std::fs::write(
            dir.join(constants::CACHE_REVOCATION_RECORD),
            signed_as.revocation(&trusted),
        )
        .unwrap();
        let found = verify_installed(scratch.options(&[], &trusted)).unwrap();
        assert_eq!(found.len(), 1, "{signed_by:?}");
        assert!(found[0].ok, "{signed_by:?}: {}", found[0].detail);
        assert_eq!(found[0].revocation.is_some(), revoked, "{signed_by:?}");
        assert_eq!(
            found[0].detail.contains("build 20260801.000777 "),
            revoked,
            "{signed_by:?}: {}",
            found[0].detail
        );
    }
}

/// The answer kept for the process is filed by the manifest and by how the call
/// judged the build. Both calls are made in one process, in both orders.
#[test]
fn a_kept_revocation_answer_never_crosses_between_signed_and_unsigned() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = super::super::revocation::MEMO_TEST_LOCK
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    let (signer, revoker) = (Key::new(1), Key::new(2));
    for (signed_first, build_id) in [(true, "20260801.000011"), (false, "20260801.000012")] {
        let name = "kept-answer";
        let build = Build::new(name, "26.8.1.1", build_id);
        let mut another = build.clone();
        another.predicate["build"] = json!("20260801.000777");
        let site = Site::start();
        site.publish_with(
            &build,
            &[
                (constants::MEDIA_TYPE_BUNDLE, build.signature(&signer)),
                (
                    constants::REVOCATION_ARTIFACT_TYPE,
                    another.revocation(&revoker),
                ),
            ],
        );
        site.tag("26.8", &[&build]);
        for signed in [signed_first, !signed_first] {
            let what = format!("signed first {signed_first}, signed {signed}");
            // A cache of its own, so nothing a call stored reaches the other.
            let scratch = Scratch::new(name);
            build.plant(&scratch.root(), &signer.id, PLANTED);
            let mut trusted_keys = vec![revoker.hex.clone()];
            if signed {
                trusted_keys.push(signer.hex.clone());
            }
            for again in [false, true] {
                let got = ensure(
                    "26.8",
                    Options {
                        allow_unsigned: true,
                        trusted_keys: Some(trusted_keys.clone()),
                        ..scratch.options(&[&site], &revoker)
                    },
                );
                if signed {
                    let got = got.unwrap_or_else(|e| panic!("{what}, again {again}: {e}"));
                    assert_eq!(got.signed_by, signer.id, "{what}");
                } else {
                    let (code, text) = message(got);
                    assert_eq!(code, "CHTYPES_ARTIFACT_REVOKED", "{what}: {text}");
                }
            }
        }
    }
}

/// A call that downloaded the layer does not report the build as already
/// installed, even when another process's entry is the one in place and the one
/// returned, and it names the base it downloaded from.
#[test]
fn a_build_downloaded_by_the_call_is_not_already_installed() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "downloaded";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundle = build.signature(&trusted);
    for pinned in [false, true] {
        for meanwhile in [false, true] {
            let site = Site::start();
            site.publish(&build, &[&trusted]);
            site.tag("26.8", &[&build]);
            let scratch = Scratch::new(name);
            let lock = scratch.dir.join("chtypes.lock");
            if pinned {
                write_lock(&lock, &build, &digest(&bundle));
            }
            if meanwhile {
                let (root, theirs, signer) = (scratch.root(), build.clone(), trusted.id.clone());
                site.before(&format!("blobs/{}", build.layer), move || {
                    theirs.plant(&root, &signer, PLANTED);
                });
            }
            let got = ensure(
                "26.8",
                Options {
                    lock_path: pinned.then_some(lock),
                    frozen: pinned,
                    ..scratch.options(&[&site], &trusted)
                },
            )
            .unwrap();
            let what = format!("pinned {pinned}, meanwhile {meanwhile}");
            let want = if meanwhile { PLANTED } else { &build.library };
            assert_eq!(bytes_of(&got), want, "{what}");
            assert_eq!(layer_requests(&site, &build), 1, "{what}");
            assert!(!got.already_installed, "{what}");
            assert_eq!(got.source, site.base, "{what}");
        }
    }
}

/// The same under a pin: the entry that is in place may hold a revocation the
/// pinned build's own check could not see.
#[test]
fn a_pinned_fetch_checks_an_entry_written_meanwhile() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "pinned-meanwhile";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = Site::start();
    let bundle = build.signature(&trusted);
    site.publish(&build, &[&trusted]);
    let scratch = Scratch::new(name);
    let lock = scratch.dir.join("chtypes.lock");
    write_lock(&lock, &build, &digest(&bundle));
    let (root, theirs, signer) = (scratch.root(), build.clone(), trusted.id.clone());
    let revocation = build.revocation(&trusted);
    site.before(&format!("blobs/{}", build.layer), move || {
        let dir = theirs.plant(&root, &signer, PLANTED);
        std::fs::write(dir.join(constants::CACHE_REVOCATION_RECORD), revocation).unwrap();
    });
    let (code, text) = message(ensure(
        "26.8",
        Options {
            lock_path: Some(lock),
            frozen: true,
            ..scratch.options(&[&site], &trusted)
        },
    ));
    assert_eq!(code, "CHTYPES_ARTIFACT_REVOKED", "{text}");
}

/// With the override, a revoked build this call checked before its download is
/// checked again when another process's copy is the one in place, and its warning
/// is still given once.
#[test]
fn a_revoked_build_written_meanwhile_is_warned_about_once() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "warned-meanwhile";
    for (pinned, build_id) in [(false, "20260801.000001"), (true, "20260801.000002")] {
        let build = Build::new(name, "26.8.1.1", build_id);
        let site = Site::start();
        let bundle = build.signature(&trusted);
        site.publish(&build, &[]);
        site.refer(
            &build.manifest,
            &[
                (constants::MEDIA_TYPE_BUNDLE, bundle.clone()),
                (
                    constants::REVOCATION_ARTIFACT_TYPE,
                    build.revocation(&trusted),
                ),
            ],
        );
        site.tag("26.8", &[&build]);
        let scratch = Scratch::new(name);
        let lock = scratch.dir.join("chtypes.lock");
        if pinned {
            write_lock(&lock, &build, &digest(&bundle));
        }
        let (root, theirs, signer) = (scratch.root(), build.clone(), trusted.id.clone());
        site.before(&format!("blobs/{}", build.layer), move || {
            theirs.plant(&root, &signer, PLANTED);
        });
        let got = ensure(
            "26.8",
            Options {
                lock_path: pinned.then_some(lock),
                frozen: pinned,
                allow_revoked: true,
                ..scratch.options(&[&site], &trusted)
            },
        )
        .unwrap();
        assert_eq!(bytes_of(&got), PLANTED, "pinned {pinned}");
        assert_eq!(got.warnings.len(), 1, "pinned {pinned}: {:?}", got.warnings);
    }
}

// ---- a stored revocation ---------------------------------------------------------

/// A revocation stored beside the build in any searched directory refuses it,
/// although the entry that answers has none: the copy in a system directory is
/// read there, is checked against the build being used and not against the
/// record beside it, and is not copied.
#[test]
fn a_revocation_stored_in_a_system_directory_refuses_the_cached_build() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "system-revocation";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let stored = build.revocation(&trusted);
    for another_builds_record in [false, true] {
        let scratch = Scratch::new(name);
        let dir = build.plant(&scratch.root(), &trusted.id, &build.library);
        let system = if another_builds_record {
            // The entry's record describes another build altogether.
            let mut odd = build.clone();
            odd.version = "26.8.9.9".to_string();
            odd.predicate["clickhouse_version"] = json!("26.8.9.9");
            odd.predicate["build"] = json!("20260809.000009");
            odd.plant(&scratch.system(), &other.id, PLANTED)
        } else {
            build.plant(&scratch.system(), "", PLANTED)
        };
        std::fs::write(system.join(constants::CACHE_REVOCATION_RECORD), &stored).unwrap();
        let options = || Options {
            offline: true,
            system_dirs: vec![scratch.system()],
            ..scratch.options(&[], &trusted)
        };

        let (code, text) = message(ensure("26.8", options()));
        assert_eq!(code, "CHTYPES_ARTIFACT_REVOKED", "{text}");
        assert!(text.contains("TEST-1"), "{text}");
        let found = resolve_installed("26.8", PLATFORM, options())
            .unwrap()
            .expect("the cached build");
        assert_eq!(found.dir, dir);
        let err = check_installed(&found, options()).expect_err("a refusal");
        assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_REVOKED"), "{err}");
        let verified = verify_installed(options()).unwrap();
        let mine = verified
            .iter()
            .find(|v| v.dir == dir)
            .expect("verify names the cached entry");
        assert!(mine.revocation.is_some(), "verify reports it revoked");
        assert!(
            !dir.join(constants::CACHE_REVOCATION_RECORD).exists(),
            "nothing is copied out of the system directory"
        );
    }
}

/// A verified build whose stored revocation lies in a searched directory is
/// refused before its layer is requested, by a fetch and by a pinned fetch; the
/// override installs it.
#[test]
fn a_stored_revocation_refuses_a_fetch_before_its_layer() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "stored-before-layer";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = Site::start();
    let bundle = build.signature(&trusted);
    site.publish(&build, &[&trusted]);
    site.tag("26.8", &[&build]);
    for pinned in [false, true] {
        let scratch = Scratch::new(name);
        let system = build.plant(&scratch.system(), "", PLANTED);
        std::fs::write(
            system.join(constants::CACHE_REVOCATION_RECORD),
            build.revocation(&trusted),
        )
        .unwrap();
        let lock = scratch.dir.join("chtypes.lock");
        if pinned {
            write_lock(&lock, &build, &digest(&bundle));
        }
        let options = || Options {
            system_dirs: vec![scratch.system()],
            lock_path: pinned.then(|| lock.clone()),
            frozen: pinned,
            ..scratch.options(&[&site], &trusted)
        };
        let _ = site.requests();
        let (code, text) = message(ensure("26.8", options()));
        assert_eq!(code, "CHTYPES_ARTIFACT_REVOKED", "pinned {pinned}: {text}");
        assert_eq!(layer_requests(&site, &build), 0, "pinned {pinned}");
        assert!(!build.entry(&scratch.root()).exists(), "pinned {pinned}");

        let got = ensure(
            "26.8",
            Options {
                allow_revoked: true,
                ..options()
            },
        )
        .unwrap();
        assert_eq!(bytes_of(&got), build.library);
        assert_eq!(got.warnings.len(), 1, "{:?}", got.warnings);
        assert!(
            got.warnings[0].starts_with("chtypes: allowing a revoked build: "),
            "{:?}",
            got.warnings
        );
    }
}

// ---- a lock ------------------------------------------------------------------------

/// A lock that pins `build` for "26.8", with `bundle` as its bundle digest.
fn write_lock(path: &Path, build: &Build, bundle: &str) {
    let mut lock = Lock::default();
    lock.set_entry(
        "26.8",
        PLATFORM,
        LockEntry {
            version: build.version.clone(),
            build: build.build.clone(),
            manifest: build.manifest.clone(),
            layer: build.layer.clone(),
            bundle: bundle.to_string(),
            index: None,
        },
    );
    lock::write(path, &lock).unwrap();
}

/// Offline under a lock, trust is asked before the pin, over every searched
/// directory: an untrusted entry neither hides a trusted one further on nor
/// counts as disagreeing with the pin; alone, it is refused as untrusted.
#[test]
fn a_pin_is_answered_by_a_trusted_entry_first() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "pin-lookup";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let run = |pin: &str, cached: Option<&str>, system: Option<&str>, frozen: bool| {
        let scratch = Scratch::new(name);
        if let Some(signed_by) = cached {
            build.plant(&scratch.root(), signed_by, PLANTED);
        }
        if let Some(signed_by) = system {
            build.plant(&scratch.system(), signed_by, &build.library);
        }
        let lock = scratch.dir.join("chtypes.lock");
        write_lock(&lock, &build, pin);
        ensure(
            "26.8",
            Options {
                offline: true,
                frozen,
                lock_path: Some(lock),
                system_dirs: vec![scratch.system()],
                ..scratch.options(&[], &trusted)
            },
        )
        .map(|got| (got.signed_by.clone(), bytes_of(&got), got.source))
    };
    let another = digest(b"another bundle");
    for frozen in [false, true] {
        for (signed_by, want) in untrusted_signers(&other) {
            // 1. The trusted entry that matches, past the untrusted one.
            let (signer, bytes, source) =
                run(PLANTED_BUNDLE, Some(&signed_by), Some(&trusted.id), frozen).unwrap();
            assert_eq!(signer, trusted.id);
            assert_eq!(bytes, build.library);
            assert!(source.starts_with("system:"), "{source}");
            // 2. Only a trusted entry can disagree with the pin.
            let err = run(&another, Some(&signed_by), Some(&trusted.id), frozen)
                .expect_err("the trusted entry disagrees");
            assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_PINNED"), "{err}");
            // 3. An untrusted entry alone, whatever it records.
            for pin in [PLANTED_BUNDLE, &another] {
                let err = run(pin, Some(&signed_by), None, frozen).expect_err("a refusal");
                assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
                assert!(err.to_string().ends_with(want), "{err}");
            }
        }
        // 4. Nothing at all.
        let err = run(PLANTED_BUNDLE, None, None, frozen).expect_err("nothing is installed");
        assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_MISSING"), "{err}");
    }
}

/// Allow-unsigned does not change what answers an offline request under a lock:
/// a trusted install that matches the pin, in the cache or a system directory,
/// then the signed build among the cache's blobs, and never the untrusted entry
/// at the pinned manifest.
#[test]
fn an_offline_pin_takes_a_trusted_build_and_never_an_untrusted_entry() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "offline-pin-order";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let signature = build.signature(&trusted);
    let signed_by_another = build.signature(&other);
    const SYSTEM: &[u8] = b"the system directory's library";
    for (signed_by, refusal) in untrusted_signers(&other) {
        // The untrusted entry is always in the cache. Each case adds a trusted
        // install in the system directory, a signature among the cache's blobs,
        // or both.
        let run = |pin: &str, system: bool, blobs: Option<&[u8]>| {
            let scratch = Scratch::new(name);
            build.plant(&scratch.root(), &signed_by, PLANTED);
            if system {
                build.plant(&scratch.system(), &trusted.id, SYSTEM);
            }
            if let Some(bundle) = blobs {
                seed(&scratch.root(), &build, bundle);
            }
            let lock = scratch.dir.join("chtypes.lock");
            write_lock(&lock, &build, pin);
            let got = ensure(
                "26.8",
                Options {
                    allow_unsigned: true,
                    offline: true,
                    lock_path: Some(lock),
                    system_dirs: vec![scratch.system()],
                    ..scratch.options(&[], &trusted)
                },
            )
            .map(|got| {
                assert_eq!(got.request, "26.8");
                assert!(got.already_installed);
                let bytes = bytes_of(&got);
                (got, bytes)
            });
            let cached = layout::read_verified(&build.entry(&scratch.root())).unwrap();
            (got, cached.unwrap().signed_by)
        };
        // 1. The trusted install that matches the pin, with or without a signed
        // build among the blobs; the cache's entry stays as it was.
        for blobs in [None, Some(signature.as_slice())] {
            let (got, cached) = run(PLANTED_BUNDLE, true, blobs);
            let (got, bytes) = got.unwrap();
            assert_eq!(bytes, SYSTEM, "signed by {signed_by:?}");
            assert_eq!(got.signed_by, trusted.id);
            assert!(got.source.starts_with("system:"), "{}", got.source);
            assert_eq!(got.warnings, Vec::<String>::new());
            assert_eq!(cached, signed_by);
        }
        // 2. The signed build among the cache's blobs takes the entry's place.
        let (got, cached) = run(&digest(&signature), false, Some(&signature));
        let (got, bytes) = got.unwrap();
        assert_eq!(bytes, build.library, "signed by {signed_by:?}");
        assert_eq!(got.signed_by, trusted.id);
        assert_eq!(got.digests.bundle, Some(digest(&signature)));
        assert_eq!(got.source, "cache");
        assert_eq!(got.warnings, Vec::<String>::new());
        assert_eq!(cached, trusted.id);
        // 3. With neither, a refusal that names the entry, with no hint.
        for blobs in [None, Some(signed_by_another.as_slice())] {
            let (got, cached) = run(PLANTED_BUNDLE, false, blobs);
            let (code, text) = message(got.map(|(got, _)| got));
            assert_eq!(code, "CHTYPES_ARTIFACT_UNTRUSTED", "{text}");
            assert!(text.ends_with(refusal), "{text}");
            assert_eq!(cached, signed_by);
        }
    }
}

/// Online under a lock, an untrusted entry at the pinned manifest counts as not
/// installed: the pinned bundle is fetched and verified, and the verified build
/// takes the entry's place.
#[test]
fn a_pinned_fetch_replaces_an_untrusted_entry() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    for (signed_by, _) in untrusted_signers(&other) {
        let name = "pinned-replaces";
        let scratch = Scratch::new(name);
        let site = Site::start();
        let build = Build::new(name, "26.8.1.1", "20260801.000001");
        site.publish(&build, &[&trusted]);
        let dir = build.plant(&scratch.root(), &signed_by, PLANTED);
        let bundle = digest(&build.signature(&trusted));
        let lock = scratch.dir.join("chtypes.lock");
        write_lock(&lock, &build, &bundle);
        let got = ensure(
            "26.8",
            Options {
                frozen: true,
                lock_path: Some(lock),
                ..scratch.options(&[&site], &trusted)
            },
        )
        .unwrap();
        assert_eq!(got.signed_by, trusted.id);
        assert_eq!(got.digests.bundle.as_deref(), Some(bundle.as_str()));
        assert_eq!(got.dir, dir);
        assert_eq!(bytes_of(&got), build.library);
        assert!(got.warnings.is_empty(), "{:?}", got.warnings);
    }
}

/// A pin is never answered by an unsigned build, allow-unsigned or not: when the
/// bundle it names does not verify, `--frozen`, and a plain fetch that follows
/// the lock, are refused with the shared text, whole and with no hint, before
/// the layer is requested. An untrusted entry already at the pinned manifest
/// changes nothing.
#[test]
fn a_pin_whose_bundle_does_not_verify_is_refused_whatever_the_call_allows() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "pin-not-verified";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = Site::start();
    site.publish(&build, &[&other]);
    site.tag("26.8", &[&build]);
    for frozen in [false, true] {
        for allow_unsigned in [false, true] {
            for installed in [None, Some(String::new()), Some(other.id.clone())] {
                let what =
                    format!("frozen {frozen}, allowed {allow_unsigned}, installed {installed:?}");
                let scratch = Scratch::new(name);
                if let Some(signed_by) = &installed {
                    build.plant(&scratch.root(), signed_by, PLANTED);
                }
                let lock = scratch.dir.join("chtypes.lock");
                // The bundle the registry serves, which only another key signed.
                write_lock(&lock, &build, &digest(&build.signature(&other)));
                let _ = site.requests();
                let (code, text) = message(ensure(
                    "26.8",
                    Options {
                        frozen,
                        allow_unsigned,
                        lock_path: Some(lock),
                        ..scratch.options(&[&site], &trusted)
                    },
                ));
                assert_eq!(code, "CHTYPES_ARTIFACT_UNTRUSTED", "{what}: {text}");
                assert_eq!(
                    text,
                    format!("{code}: {}", constants::TEXT_PINNED_BUNDLE_NOT_VERIFIED),
                    "{what}"
                );
                assert_eq!(layer_requests(&site, &build), 0, "{what}");
            }
        }
    }
}

/// An untrusted entry that matches the pin in every digest never answers it with
/// allow-unsigned on: the pinned bundle is fetched, verifies, and the verified
/// build takes the entry's place.
#[test]
fn an_untrusted_entry_that_matches_the_pin_does_not_answer_it() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "pin-matches";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundle = digest(&build.signature(&trusted));
    let site = Site::start();
    site.publish(&build, &[&trusted]);
    for frozen in [false, true] {
        let scratch = Scratch::new(name);
        let entry = build.plant(&scratch.root(), &other.id, PLANTED);
        let record = entry.join(constants::CACHE_VERIFIED_RECORD);
        let text = std::fs::read_to_string(&record).unwrap();
        std::fs::write(&record, text.replace(PLANTED_BUNDLE, &bundle)).unwrap();
        let lock = scratch.dir.join("chtypes.lock");
        write_lock(&lock, &build, &bundle);
        let got = ensure(
            "26.8",
            Options {
                frozen,
                allow_unsigned: true,
                lock_path: Some(lock),
                ..scratch.options(&[&site], &trusted)
            },
        )
        .unwrap();
        assert_eq!(got.signed_by, trusted.id, "frozen {frozen}");
        assert_eq!(bytes_of(&got), build.library, "frozen {frozen}");
        assert_eq!(got.warnings, Vec::<String>::new(), "frozen {frozen}");
    }
}

/// Another process's untrusted build takes the place of the pinned one after its
/// install and before the call reads it back. Allow-unsigned is off for the whole
/// of a pinned call, so that build is not the answer: the verified one goes in
/// again, from the one layer the call downloaded.
#[test]
fn a_pinned_install_never_answers_with_an_untrusted_entry_put_in_place_meanwhile() {
    let (_v2, _hooks) = (channel::use_prod_v2_for_tests(), Hooks);
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "pin-raced";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundle = digest(&build.signature(&trusted));
    for frozen in [false, true] {
        for signer in [String::new(), other.id.clone()] {
            let what = format!("frozen {frozen}, by {signer:?}");
            let site = Site::start();
            site.publish(&build, &[&trusted]);
            let scratch = Scratch::new(name);
            let (root, theirs) = (scratch.root(), build.clone());
            let raced = std::rc::Rc::new(std::cell::Cell::new(false));
            let race = raced.clone();
            on_step(&layout::BEFORE_READ_BACK, move |entry| {
                if !race.replace(true) {
                    std::fs::remove_dir_all(entry).unwrap();
                    theirs.plant(&root, &signer, PLANTED);
                }
            });
            let lock = scratch.dir.join("chtypes.lock");
            write_lock(&lock, &build, &bundle);
            let got = ensure(
                "26.8",
                Options {
                    frozen,
                    allow_unsigned: true,
                    lock_path: Some(lock),
                    ..scratch.options(&[&site], &trusted)
                },
            )
            .unwrap();
            assert!(raced.get(), "{what}: the other process never ran");
            assert_eq!(got.signed_by, trusted.id, "{what}");
            assert_eq!(bytes_of(&got), build.library, "{what}");
            assert_eq!(got.warnings, Vec::<String>::new(), "{what}");
            assert_eq!(layer_requests(&site, &build), 1, "{what}");
        }
    }
}

/// A lock never pins a host build this call does not trust: the call is refused
/// with the shared text, whole, before the layer is requested, and writes no
/// lock. That holds for a build with no signature, one whose signer is unknown,
/// one already installed, and a newer install that would be kept.
#[test]
fn a_lock_is_refused_for_a_host_build_this_call_does_not_trust() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "lock-refused";
    let offered = Build::new(name, "26.8.1.1", "20260801.000001");
    let newer = Build::new(name, "26.8.2.2", "20260802.000001");
    let none: &[&Key] = &[];
    let unknown: &[&Key] = &[&other];
    type Installed<'a> = Option<(&'a Build, String)>;
    let cases: [(&str, &[&Key], Installed<'_>); 5] = [
        ("no signature", none, None),
        ("an unknown signer", unknown, None),
        (
            "installed without a signature",
            none,
            Some((&offered, String::new())),
        ),
        (
            "installed by an unknown signer",
            unknown,
            Some((&offered, other.id.clone())),
        ),
        (
            "a newer install of an unknown signer",
            none,
            Some((&newer, other.id.clone())),
        ),
    ];
    for (what, signers, installed) in cases {
        for update in [false, true] {
            let scratch = Scratch::new(name);
            let site = Site::start();
            site.publish(&offered, signers);
            site.tag("26.8", &[&offered]);
            if let Some((build, signed_by)) = &installed {
                build.plant(&scratch.root(), signed_by, PLANTED);
            }
            let lock = scratch.dir.join("chtypes.lock");
            let (code, text) = message(ensure(
                "26.8",
                Options {
                    allow_unsigned: true,
                    lock_path: Some(lock.clone()),
                    lock_write: !update,
                    update,
                    ..scratch.options(&[&site], &trusted)
                },
            ));
            assert_eq!(code, "CHTYPES_ARTIFACT_UNTRUSTED", "{what}: {text}");
            assert!(text.ends_with(HOST_LOCK), "{what}: {text}");
            assert!(!lock.exists(), "{what}: a lock was written");
            let asked = site.requests();
            assert!(
                !asked
                    .iter()
                    .any(|r| r.contains(&offered.layer) || r.contains(&newer.manifest)),
                "{what}: the layer was requested, or a build the lock cannot pin was asked about: {asked:?}"
            );
        }
    }

    // A signed host build writes its lock with the option set.
    let scratch = Scratch::new(name);
    let site = Site::start();
    site.publish(&offered, &[&trusted]);
    site.tag("26.8", &[&offered]);
    let lock = scratch.dir.join("chtypes.lock");
    ensure(
        "26.8",
        Options {
            allow_unsigned: true,
            lock_path: Some(lock.clone()),
            lock_write: true,
            ..scratch.options(&[&site], &trusted)
        },
    )
    .unwrap();
    assert!(lock.exists());
}

// ---- the hint ----------------------------------------------------------------------

/// The refusal of a build none of whose signatures verifies says how to take it
/// unsigned, only where that helps: on a fetch and on `resolve`, before the count
/// of unreadable referrers, which ends the message. A call that writes or updates
/// a lock, a fixtures or goldens fetch, and a channel that ignores the option
/// say nothing of it.
#[test]
fn an_unsigned_build_is_refused_with_a_hint_only_where_it_helps() {
    use super::super::resolve::resolve;
    let hint = format!(
        "under a trusted key ({})",
        constants::TEXT_HINT_ALLOW_UNSIGNED
    );
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "hint";
    let skipped = "; unreadable referrers skipped: 1";
    let site = Site::start();
    let scratch = Scratch::new(name);
    let lock = scratch.dir.join("chtypes.lock");
    let publish = |readable: bool| {
        let build = Build::new(name, "26.8.1.1", "20260801.000001");
        let bundle = if readable {
            build.signature(&other)
        } else {
            b"{}".to_vec()
        };
        site.publish_with(&build, &[(constants::MEDIA_TYPE_BUNDLE, bundle)]);
        site.tag("26.8", &[&build]);
        build
    };
    let untrusted = |result: Result<()>| {
        let err = result.expect_err("a refusal");
        assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
        let text = err.to_string();
        assert!(!text.contains(constants::ENV_ALLOW_UNSIGNED_NAME), "{text}");
        text
    };
    {
        let _v2 = channel::use_prod_v2_for_tests();
        let options = || scratch.options(&[&site], &trusted);
        for (readable, end) in [(true, String::new()), (false, skipped.to_string())] {
            publish(readable);
            let want = format!("{hint}{end}");
            let text = untrusted(ensure("26.8", options()).map(drop));
            assert!(text.ends_with(&want), "fetch: {text}");
            let text = untrusted(resolve("26.8", options()).map(drop));
            assert!(text.ends_with(&want), "resolve: {text}");
            for update in [false, true] {
                let text = untrusted(
                    ensure(
                        "26.8",
                        Options {
                            lock_path: Some(lock.clone()),
                            lock_write: !update,
                            update,
                            ..options()
                        },
                    )
                    .map(drop),
                );
                let want = format!("under a trusted key{end}");
                assert!(text.ends_with(&want), "update {update}: {text}");
            }
        }
        let build = publish(true);
        for predicate_type in [
            constants::PREDICATE_TYPE_FIXTURES,
            constants::PREDICATE_TYPE_GOLDENS,
        ] {
            site.refer(
                &build.manifest,
                &[
                    (constants::MEDIA_TYPE_BUNDLE, build.signature(&other)),
                    (constants::GOLDENS_ARTIFACT_TYPE, b"{}".to_vec()),
                ],
            );
            let bases = [site.base.clone()];
            let text = untrusted(
                fetch_signed(&bases, &build.manifest, predicate_type, &mut options()).map(drop),
            );
            let end = "a trusted key";
            assert!(text.ends_with(end), "{predicate_type}: {text}");
        }
    }
    // The dev channel ignores the option. Its fetches reach only its own base, so
    // the hint is asked for directly.
    let _dev = channel::use_dev_channel_for_tests();
    assert_eq!(channel::unsigned_hint(&Options::default()), "");
}

// ---- a signature that could not be read --------------------------------------------

/// With allow-unsigned, a signature that could not be read is not a signature
/// that is not there: when no base answered a part of the lookup and nothing
/// verified, the call fails with that failure's code, whether or not an entry is
/// installed. One base that answers is enough for the build to be taken.
#[test]
fn allow_unsigned_does_not_cover_a_signature_no_base_answered_for() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "unread";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let referrers_path = format!("referrers/{}", build.manifest);
    let fallback = format!(
        "manifests/sha256-{}",
        build.manifest.trim_start_matches("sha256:")
    );
    // One registry, the paths it fails with a status (or answers with a body
    // that is no listing), and what the call answers.
    let one_base = |fail: &[(&str, u16)], junk: Option<&str>, signers: &[&Key]| {
        let site = Site::start();
        site.publish(&build, signers);
        site.tag("26.8", &[&build]);
        for (path, status) in fail {
            site.fail(path, *status);
        }
        if let Some(path) = junk {
            site.serve(path, b"not a listing");
        }
        site
    };
    let run = |sites: &[&Site], installed: bool| {
        let scratch = Scratch::new(name);
        if installed {
            build.plant(&scratch.root(), "", &build.library);
        }
        ensure(
            "26.8",
            Options {
                allow_unsigned: true,
                ..scratch.options(sites, &trusted)
            },
        )
        .map(|got| {
            assert_eq!(bytes_of(&got), build.library);
            got.warnings.iter().filter(|w| *w == A).count()
        })
    };
    let refused = |sites: &[&Site], code: &str, what: &str| {
        for installed in [false, true] {
            let err = run(sites, installed).expect_err(what);
            assert_eq!(
                err.code(),
                Some(code),
                "{what}, installed {installed}: {err}"
            );
        }
    };
    let served = |sites: &[&Site], what: &str| {
        for installed in [false, true] {
            let warned = run(sites, installed).unwrap_or_else(|e| panic!("{what}: {e}"));
            assert_eq!(warned, 1, "{what}, installed {installed}");
        }
    };

    served(&[&one_base(&[], None, &[])], "a listing nobody has");
    // Each step of the listing is a lookup of its own: the fallback tag's 404
    // says nothing about the referrers API's failure, and the other way around.
    refused(
        &[&one_base(&[(&referrers_path, 503)], None, &[])],
        "CHTYPES_SOURCE_UNREACHABLE",
        "the referrers API fails",
    );
    refused(
        &[&one_base(&[(&fallback, 403)], None, &[])],
        "CHTYPES_SOURCE_FORBIDDEN",
        "the fallback tag fails",
    );
    refused(
        &[&one_base(
            &[(&referrers_path, 403), (&fallback, 503)],
            None,
            &[],
        )],
        "CHTYPES_SOURCE_FORBIDDEN",
        "the first failure's code",
    );
    refused(
        &[&one_base(&[], Some(&referrers_path), &[])],
        "CHTYPES_SOURCE_UNREACHABLE",
        "a 200 that is no listing",
    );
    let oversized = one_base(&[], None, &[]);
    oversized.serve(&referrers_path, &over(constants::MANIFEST_MAX_BYTES));
    refused(
        &[&oversized],
        "CHTYPES_ARTIFACT_CORRUPT",
        "a listing over its cap",
    );
    // A listed signature, its manifest or its bundle.
    let unknown: &[&Key] = &[&other];
    let site = one_base(&[], None, &[]);
    let listed = site.refer(
        &build.manifest,
        &[(constants::MEDIA_TYPE_BUNDLE, build.signature(&other))],
    );
    let signature = format!("manifests/{}", listed[0]);
    let bundle = format!("blobs/{}", digest(&build.signature(&other)));
    served(&[&one_base(&[], None, unknown)], "an unknown signer");
    served(
        &[&one_base(&[(&signature, 404)], None, unknown)],
        "a signature that is gone",
    );
    refused(
        &[&one_base(&[(&signature, 503)], None, unknown)],
        "CHTYPES_SOURCE_UNREACHABLE",
        "a listed signature fails",
    );
    refused(
        &[&one_base(&[(&bundle, 403)], None, unknown)],
        "CHTYPES_SOURCE_FORBIDDEN",
        "a listed bundle fails",
    );

    // Two bases: one that answers is an answer.
    let failing = one_base(&[(&referrers_path, 503), (&fallback, 503)], None, &[]);
    let mirror = one_base(&[], None, &[]);
    served(&[&failing, &mirror], "the second base answers");
    served(&[&mirror, &failing], "the first base answers");
    let empty = one_base(&[], None, &[]);
    empty.list(&build.manifest, &[]);
    served(&[&empty, &failing], "the first base names none");
    served(&[&failing, &empty], "the second base names none");
    let gone = one_base(&[(&signature, 404)], None, unknown);
    let broken = one_base(&[(&signature, 503)], None, unknown);
    served(&[&gone, &broken], "404 on one base, 503 on the other");
    refused(
        &[&broken, &broken],
        "CHTYPES_SOURCE_UNREACHABLE",
        "503 on both bases",
    );

    // When no base answers, the first failure that is not temporary is the
    // answer, in whatever order the bases are named.
    for (path, signers) in [
        (&referrers_path, &[][..]),
        (&fallback, &[]),
        (&signature, unknown),
        (&bundle, unknown),
    ] {
        let down = one_base(&[(path, 503)], None, signers);
        for (status, code) in [
            (401, "CHTYPES_SOURCE_UNAUTHORIZED"),
            (403, "CHTYPES_SOURCE_FORBIDDEN"),
        ] {
            let refusing = one_base(&[(path, status)], None, signers);
            let what = format!("{status} and 503 for {path}");
            refused(&[&refusing, &down], code, &what);
            refused(&[&down, &refusing], code, &what);
        }
    }
    let forbidden = one_base(&[(&referrers_path, 403)], None, &[]);
    let unauthorized = one_base(&[(&referrers_path, 401)], None, &[]);
    refused(
        &[&unauthorized, &forbidden],
        "CHTYPES_SOURCE_UNAUTHORIZED",
        "401, then 403",
    );
    let down = one_base(&[(&referrers_path, 503)], None, &[]);
    for sites in [[&oversized, &down], [&down, &oversized]] {
        refused(
            &sites,
            "CHTYPES_ARTIFACT_CORRUPT",
            "a listing over its cap, and 503",
        );
    }
    // A listing over its cap beside a base that answers is answered.
    for other in [&mirror, &empty] {
        served(&[&oversized, other], "a listing over its cap first");
        served(&[other, &oversized], "a listing over its cap last");
    }

    // Without allow-unsigned the lookup is refused as it is.
    let scratch = Scratch::new(name);
    let (code, _) = message(ensure("26.8", scratch.options(&[&failing], &trusted)));
    assert_eq!(code, "CHTYPES_ARTIFACT_UNTRUSTED");
}

/// The online `resolve` reads a signature the same way, and the lock's other
/// platforms do too.
#[test]
fn resolve_and_a_lock_do_not_take_an_unread_signature_for_none() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "unread-elsewhere";
    let site = Site::start();
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let amd = Build::on("linux-amd64", name, "26.8.1.1", "20260801.000001");
    site.publish(&build, &[&trusted]);
    site.publish(&amd, &[]);
    site.tag("26.8", &[&build, &amd]);
    let scratch = Scratch::new(name);
    let options = || Options {
        allow_unsigned: true,
        ..scratch.options(&[&site], &trusted)
    };
    let (found, warnings) = super::super::resolve::resolve("26.8", options()).unwrap();
    assert_eq!(found.len(), 2, "{found:?}");
    assert_eq!(warnings, vec![A.to_string()]);

    site.fail(&format!("referrers/{}", amd.manifest), 503);
    let err = super::super::resolve::resolve("26.8", options()).expect_err("unread");
    assert_eq!(err.code(), Some("CHTYPES_SOURCE_UNREACHABLE"), "{err}");
    let lock = scratch.dir.join("chtypes.lock");
    let (code, text) = message(ensure(
        "26.8",
        Options {
            lock_path: Some(lock.clone()),
            lock_write: true,
            ..options()
        },
    ));
    assert_eq!(code, "CHTYPES_SOURCE_UNREACHABLE", "{text}");
    assert!(!lock.exists());
}

// ---- a signature only the second base serves -------------------------------------

/// How a base that has a build may answer for a signature it does not have, in
/// both parts of the listing.
const WITHOUT_A_SIGNATURE: [&str; 8] = [
    "404",
    "401",
    "403",
    "503",
    "an empty listing",
    "a listing of goldens",
    "no listing at all",
    "a listing over its cap",
];

/// The two requests a listing of `build` is read with.
fn listing_paths(build: &Build) -> [String; 2] {
    let hex = build.manifest.trim_start_matches("sha256:");
    [
        format!("referrers/{}", build.manifest),
        format!("manifests/sha256-{hex}"),
    ]
}

/// A body one byte over `cap`.
fn over(cap: u64) -> Vec<u8> {
    vec![b' '; usize::try_from(cap).unwrap() + 1]
}

/// A registry that serves `builds` as "26.8" and answers for their signatures
/// with one of [`WITHOUT_A_SIGNATURE`].
fn without_a_signature(builds: &[&Build], answer: &str) -> Site {
    let site = Site::start();
    site.tag("26.8", builds);
    for build in builds {
        site.publish(build, &[]);
        let body = match answer {
            "an empty listing" => {
                site.list(&build.manifest, &[]);
                continue;
            }
            "a listing of goldens" => {
                site.refer(
                    &build.manifest,
                    &[(constants::GOLDENS_ARTIFACT_TYPE, b"{}".to_vec())],
                );
                continue;
            }
            "no listing at all" => b"not a listing".to_vec(),
            "a listing over its cap" => over(constants::MANIFEST_MAX_BYTES),
            status => {
                for path in listing_paths(build) {
                    site.fail(&path, status.parse().unwrap());
                }
                continue;
            }
        };
        for path in listing_paths(build) {
            site.serve(&path, &body);
        }
    }
    site
}

/// A registry that serves `builds` as "26.8" with `bundles` as the referrers of
/// each, listed by the referrers API alone: it has no fallback tag.
fn with_referrers(
    builds: &[&Build],
    bundles: impl Fn(&Build) -> Vec<(&'static str, Vec<u8>)>,
) -> Site {
    let site = Site::start();
    site.tag("26.8", builds);
    for build in builds {
        site.publish_with(build, &bundles(build));
        site.fail(&listing_paths(build)[1], 404);
    }
    site
}

/// A base that has no signature of a build to name says nothing about the next
/// base: its referrers API is asked too, with allow-unsigned or without, by a
/// fetch, by an update, for each platform a new lock pins, and by the online
/// `resolve`. A base that gave no listing may have a revocation it did not show,
/// so the status of each build the call uses or pins is then not checked.
#[test]
fn a_signature_only_the_second_base_lists_is_found() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "second-base";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let amd = Build::on("linux-amd64", name, "26.8.1.1", "20260801.000001");
    let registry = with_referrers(&[&build, &amd], |b| {
        vec![(constants::MEDIA_TYPE_BUNDLE, b.signature(&trusted))]
    });
    for answer in WITHOUT_A_SIGNATURE {
        let mirror = without_a_signature(&[&build, &amd], answer);
        for allow_unsigned in [false, true] {
            for call in ["fetch", "lock", "update"] {
                let what = format!("{answer}, allow-unsigned {allow_unsigned}, {call}");
                let scratch = Scratch::new(name);
                let lock = scratch.dir.join("chtypes.lock");
                if call == "update" {
                    write_lock(&lock, &build, PLANTED_BUNDLE);
                }
                registry.requests();
                let got = ensure(
                    "26.8",
                    Options {
                        allow_unsigned,
                        lock_path: (call != "fetch").then(|| lock.clone()),
                        lock_write: call == "lock",
                        update: call == "update",
                        ..scratch.options(&[&mirror, &registry], &trusted)
                    },
                )
                .unwrap_or_else(|e| panic!("{what}: {e}"));
                assert_eq!(got.signed_by, trusted.id, "{what}");
                let answers = ["404", "an empty listing", "a listing of goldens"];
                let unchecked: &[&Build] = match call {
                    _ if answers.contains(&answer) => &[],
                    "lock" => &[&build, &amd],
                    _ => &[&build],
                };
                assert_eq!(got.warnings.len(), unchecked.len(), "{what}: {got:?}");
                for b in unchecked {
                    let not_checked = format!(
                        "chtypes: revocation status not checked for manifest {} (bases: {m}, {r}): {m} gave no listing, and {r}, asked after it, ",
                        b.manifest,
                        m = mirror.base,
                        r = registry.base
                    );
                    assert!(
                        got.warnings.iter().any(|w| w.starts_with(&not_checked)),
                        "{what}: {:?}",
                        got.warnings
                    );
                }
                assert_eq!(bytes_of(&got), build.library, "{what}");
                let asked = registry.requests();
                let [api, fallback] = listing_paths(&build);
                assert!(asked.contains(&api), "{what}: {asked:?}");
                assert!(!asked.contains(&fallback), "{what}: {asked:?}");
                if call == "fetch" {
                    continue;
                }
                let written = lock::read(&lock).unwrap().unwrap();
                // An update pins the host's platform again.
                let pinned = [(PLATFORM, &build), ("linux-amd64", &amd)];
                let pinned = &pinned[..if call == "lock" { 2 } else { 1 }];
                for (platform, b) in pinned {
                    let entry = written.entry("26.8", platform).unwrap();
                    assert_eq!(entry.manifest, b.manifest, "{what}, {platform}");
                    assert_eq!(
                        entry.bundle,
                        digest(&b.signature(&trusted)),
                        "{what}, {platform}"
                    );
                }
            }
            let what = format!("{answer}, allow-unsigned {allow_unsigned}, resolve");
            let scratch = Scratch::new(name);
            let (found, warnings) = super::super::resolve::resolve(
                "26.8",
                Options {
                    allow_unsigned,
                    ..scratch.options(&[&mirror, &registry], &trusted)
                },
            )
            .unwrap_or_else(|e| panic!("{what}: {e}"));
            assert_eq!(found.len(), 2, "{what}: {found:?}");
            assert_eq!(warnings, Vec::<String>::new(), "{what}");
        }
    }
}

/// The referrers API is asked on every base before the fallback tag is asked on
/// any, and the first listing that names a signature is the one read, whoever
/// signed it.
#[test]
fn the_first_listing_that_names_a_signature_is_the_one_read() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "listing-order";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let [api, fallback] = listing_paths(&build);
    let run = |sites: &[&Site], allow_unsigned: bool| {
        let scratch = Scratch::new(name);
        ensure(
            "26.8",
            Options {
                allow_unsigned,
                ..scratch.options(sites, &trusted)
            },
        )
        .map(|got| (got.signed_by, got.warnings))
    };
    let signed = (trusted.id.clone(), Vec::new());
    let listed_by = |key: &Key| {
        with_referrers(&[&build], |b| {
            vec![(constants::MEDIA_TYPE_BUNDLE, b.signature(key))]
        })
    };
    // Lists its signature in the fallback tag alone.
    let tagged_by = |key: &Key| {
        let site = Site::start();
        site.tag("26.8", &[&build]);
        site.publish(&build, &[key]);
        site.fail(&api, 404);
        site
    };

    // The second base's referrers API comes before the first base's fallback tag.
    let (registry, tagged) = (listed_by(&trusted), tagged_by(&other));
    assert_eq!(run(&[&tagged, &registry], false).unwrap(), signed);
    let asked = tagged.requests();
    assert!(!asked.contains(&fallback), "{asked:?}");

    // No base's referrers API names one: each is asked before the fallback tag.
    let (tagged, empty) = (
        tagged_by(&trusted),
        without_a_signature(&[&build], "an empty listing"),
    );
    assert_eq!(run(&[&tagged, &empty], false).unwrap(), signed);
    let asked = empty.requests();
    assert!(asked.contains(&api), "{asked:?}");
    assert!(!asked.contains(&fallback), "{asked:?}");

    // The first base's listing names a signature this call does not trust.
    let untrusted = listed_by(&other);
    registry.requests();
    let err = run(&[&untrusted, &registry], false).expect_err("a refusal");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
    assert_eq!(
        run(&[&untrusted, &registry], true).unwrap(),
        (String::new(), vec![A.to_string()])
    );
    let asked = registry.requests();
    assert!(!asked.contains(&api), "{asked:?}");
}

/// A signed document that is neither a build nor goldens has its signature found
/// the same way.
#[test]
fn a_signed_documents_signature_is_found_on_the_second_base() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let document: &[u8] = b"a signed document\n";
    let publish = |signed: bool| {
        let site = Site::start();
        let listed = site.document(&digest(b"{}"), "application/json", "text/plain", document);
        let manifest = listed["digest"].as_str().unwrap().to_string();
        site.list(&manifest, &[]);
        if signed {
            let bundle = trusted.bundle(&json!({
                "_type": constants::STATEMENT_TYPE,
                "subject": [{"name": "document", "digest": {"sha256": oci::sha256_hex(document)}}],
                "predicateType": constants::PREDICATE_TYPE_FIXTURES,
                "predicate": {"revision": 1},
            }));
            site.refer(&manifest, &[(constants::MEDIA_TYPE_BUNDLE, bundle)]);
            let hex = manifest.trim_start_matches("sha256:");
            site.fail(&format!("manifests/sha256-{hex}"), 404);
        }
        (site, manifest)
    };
    let (mirror, manifest) = publish(false);
    let (registry, _) = publish(true);
    for allow_unsigned in [false, true] {
        let scratch = Scratch::new("signed-document");
        let got = fetch_signed(
            &[mirror.base.clone(), registry.base.clone()],
            &manifest,
            constants::PREDICATE_TYPE_FIXTURES,
            &mut Options {
                allow_unsigned,
                ..scratch.options(&[], &trusted)
            },
        )
        .unwrap_or_else(|e| panic!("allow-unsigned {allow_unsigned}: {e}"));
        assert_eq!(got.bytes, document);
        assert_eq!(got.statement, json!({"revision": 1}));
        assert_eq!(got.warnings, Vec::<String>::new());
    }
}

/// Allow-unsigned takes a signed document that is neither a build nor goldens as
/// it is only when its signature is missing, never when it could not be read:
/// the listing, or the manifest or bundle of a signature it names.
#[test]
fn a_signed_document_is_not_taken_unsigned_when_its_signature_is_unread() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let document: &[u8] = b"a signed document\n";
    let statement = json!({
        "_type": constants::STATEMENT_TYPE,
        "subject": [{"name": "document", "digest": {"sha256": oci::sha256_hex(document)}}],
        "predicateType": constants::PREDICATE_TYPE_FIXTURES,
        "predicate": {"revision": 1},
    });
    // A registry that holds the document and these signatures of it: its manifest,
    // and each signature's manifest and bundle.
    let publish = |signers: &[&Key]| {
        let site = Site::start();
        let listed = site.document(&digest(b"{}"), "application/json", "text/plain", document);
        let manifest = listed["digest"].as_str().unwrap().to_string();
        let bundles: Vec<Vec<u8>> = signers.iter().map(|k| k.bundle(&statement)).collect();
        let entries: Vec<_> = bundles
            .iter()
            .map(|b| (constants::MEDIA_TYPE_BUNDLE, b.clone()))
            .collect();
        let signatures: Vec<(String, String)> = site
            .refer(&manifest, &entries)
            .iter()
            .zip(&bundles)
            .map(|(m, b)| (format!("manifests/{m}"), format!("blobs/{}", digest(b))))
            .collect();
        (site, manifest, signatures)
    };
    let run = |sites: &[&Site], manifest: &str, allow_unsigned: bool| {
        let scratch = Scratch::new("unread-document");
        let bases: Vec<String> = sites.iter().map(|s| s.base.clone()).collect();
        fetch_signed(
            &bases,
            manifest,
            constants::PREDICATE_TYPE_FIXTURES,
            &mut Options {
                allow_unsigned,
                ..scratch.options(&[], &trusted)
            },
        )
    };
    let refused = |sites: &[&Site], manifest: &str, code: &str, what: &str| {
        let err = run(sites, manifest, true).map(|got| got.warnings);
        assert_eq!(err.expect_err(what).code(), Some(code), "{what}");
        let err = run(sites, manifest, false).map(|got| got.warnings);
        let off = err.expect_err(what);
        assert_eq!(
            off.code(),
            Some("CHTYPES_ARTIFACT_UNTRUSTED"),
            "{what}, without it"
        );
    };
    let unsigned = |sites: &[&Site], manifest: &str, what: &str| {
        let got = run(sites, manifest, true).unwrap_or_else(|e| panic!("{what}: {e}"));
        assert_eq!(got.bytes, document, "{what}");
        assert!(got.statement.is_null(), "{what}");
        // A listing a base refused to give is named after the warning's text.
        let [warning] = &got.warnings[..] else {
            panic!("{what}: {:?}", got.warnings);
        };
        let rest = warning.strip_prefix(A).expect(what);
        assert!(
            rest.is_empty() || rest.starts_with("; the signature listing at http://"),
            "{what}: {warning}"
        );
        let err = run(sites, manifest, false).map(|got| got.warnings);
        assert_eq!(
            err.expect_err(what).code(),
            Some("CHTYPES_ARTIFACT_UNTRUSTED"),
            "{what}, without it"
        );
    };

    // The listing: each of its two requests, with the other one answered.
    for step in [0, 1] {
        for (status, code) in [
            (401, "CHTYPES_SOURCE_UNAUTHORIZED"),
            (403, "CHTYPES_SOURCE_FORBIDDEN"),
            (503, "CHTYPES_SOURCE_UNREACHABLE"),
        ] {
            let (site, manifest, _) = publish(&[]);
            let path = [
                format!("referrers/{manifest}"),
                format!(
                    "manifests/sha256-{}",
                    manifest.trim_start_matches("sha256:")
                ),
            ][step]
                .clone();
            site.fail(&path, status);
            refused(&[&site], &manifest, code, &format!("{status} for {path}"));
            // Another base that answers is an answer.
            let (answers, _, _) = publish(&[]);
            unsigned(&[&site, &answers], &manifest, "the second base answers");
        }
    }
    let (empty, manifest, _) = publish(&[]);
    unsigned(&[&empty], &manifest, "a listing that names no signature");

    // A signature the listing names: its manifest, then its bundle.
    let (site, manifest, signatures) = publish(&[&other]);
    unsigned(&[&site], &manifest, "an unknown signer");
    let (signature, bundle) = signatures[0].clone();
    for path in [&signature, &bundle] {
        for (status, code) in [
            (401, "CHTYPES_SOURCE_UNAUTHORIZED"),
            (403, "CHTYPES_SOURCE_FORBIDDEN"),
            (503, "CHTYPES_SOURCE_UNREACHABLE"),
        ] {
            let (site, manifest, _) = publish(&[&other]);
            site.fail(path, status);
            refused(&[&site], &manifest, code, &format!("{status} for {path}"));
        }
        let (gone, manifest, _) = publish(&[&other]);
        gone.fail(path, 404);
        unsigned(&[&gone], &manifest, "a signature that is gone");
        for (body, what) in [
            (b"other bytes".to_vec(), "wrong bytes"),
            (over(constants::MANIFEST_MAX_BYTES), "a body over its cap"),
        ] {
            let (wrong, manifest, _) = publish(&[&other]);
            wrong.serve(path, &body);
            refused(&[&wrong], &manifest, "CHTYPES_ARTIFACT_CORRUPT", what);
        }
    }

    // A signature that verifies wins, whatever else could not be read.
    for signers in [[&other, &trusted], [&trusted, &other]] {
        let (site, manifest, _) = publish(&signers);
        site.fail(&bundle, 503);
        for allow_unsigned in [false, true] {
            let got = run(&[&site], &manifest, allow_unsigned).unwrap();
            assert_eq!(got.bytes, document);
            assert_eq!(got.statement, json!({"revision": 1}));
            assert_eq!(got.warnings, Vec::<String>::new());
        }
    }
}

/// A listed signature's manifest and bundle, and the bundle a lock pins, come
/// from the first base that serves them: a 404, a refusal and a server error go
/// on to the next. A retired repository's 410 ends the call.
#[test]
fn a_signature_the_first_base_does_not_serve_comes_from_the_second() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "second-base-document";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundle = build.signature(&trusted);
    let signed = || {
        with_referrers(&[&build], |b| {
            vec![(constants::MEDIA_TYPE_BUNDLE, b.signature(&trusted))]
        })
    };
    let registry = signed();
    let listed = registry.refer(
        &build.manifest,
        &[(constants::MEDIA_TYPE_BUNDLE, bundle.clone())],
    );
    let blob = format!("blobs/{}", digest(&bundle));
    for (path, pinned) in [
        (format!("manifests/{}", listed[0]), false),
        (blob.clone(), false),
        (blob, true),
    ] {
        for status in [404, 401, 403, 503, 410] {
            for allow_unsigned in [false, true] {
                let what = format!(
                    "{status} for {path}, pinned {pinned}, allow-unsigned {allow_unsigned}"
                );
                let mirror = signed();
                mirror.fail(&path, status);
                registry.requests();
                let scratch = Scratch::new(name);
                let lock = scratch.dir.join("chtypes.lock");
                if pinned {
                    write_lock(&lock, &build, &digest(&bundle));
                }
                let got = ensure(
                    "26.8",
                    Options {
                        allow_unsigned,
                        frozen: pinned,
                        lock_path: pinned.then_some(lock),
                        ..scratch.options(&[&mirror, &registry], &trusted)
                    },
                );
                if status == 410 {
                    let (code, text) = message(got);
                    assert_eq!(code, "CHTYPES_SOURCE_RETIRED", "{what}: {text}");
                    assert_eq!(registry.requests(), Vec::<String>::new(), "{what}");
                    continue;
                }
                let got = got.unwrap_or_else(|e| panic!("{what}: {e}"));
                assert_eq!(got.signed_by, trusted.id, "{what}");
                assert_eq!(got.warnings, Vec::<String>::new(), "{what}");
                assert_eq!(registry.requests(), vec![path.clone()], "{what}");
            }
        }
    }
}

/// Bytes that are not the document a digest names are no reason to ask the next
/// base, and neither is a body over the document's cap. Their signature is passed
/// over, so another one listed still counts, and since nobody read it,
/// allow-unsigned does not take the build for an unsigned one: it is corrupt
/// before its layer is requested.
#[test]
fn a_signature_served_as_other_bytes_is_passed_over_and_never_missing() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "other-bytes";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundles = |signers: &[&Key]| -> Vec<(&'static str, Vec<u8>)> {
        signers
            .iter()
            .map(|key| (constants::MEDIA_TYPE_BUNDLE, build.signature(key)))
            .collect()
    };
    // Both bases list `signers`' signatures, and the first serves `body` for the
    // manifest or the bundle of the one at `at`.
    let run = |signers: &[&Key], at: usize, body: &[u8], manifest: bool, allow_unsigned: bool| {
        let (mirror, registry) = (Site::start(), Site::start());
        let mut path = format!("blobs/{}", digest(&build.signature(signers[at])));
        for site in [&mirror, &registry] {
            site.tag("26.8", &[&build]);
            let listed = site.publish_with(&build, &bundles(signers));
            if manifest {
                path = format!("manifests/{}", listed[at]);
            }
        }
        mirror.serve(&path, body);
        let scratch = Scratch::new(name);
        let got = ensure(
            "26.8",
            Options {
                allow_unsigned,
                ..scratch.options(&[&mirror, &registry], &trusted)
            },
        );
        assert_eq!(registry.requests(), Vec::<String>::new(), "the second base");
        let layers = layer_requests(&mirror, &build);
        got.map(|got| (got.signed_by, got.warnings))
            .map_err(|e| (e.code().unwrap_or_default().to_string(), layers))
    };
    for (body, manifest) in [
        (b"other bytes".to_vec(), true),
        (b"other bytes".to_vec(), false),
        (over(constants::MANIFEST_MAX_BYTES), true),
        (over(constants::BUNDLE_MAX_BYTES), false),
    ] {
        for (allow_unsigned, code) in [
            (false, "CHTYPES_ARTIFACT_UNTRUSTED"),
            (true, "CHTYPES_ARTIFACT_CORRUPT"),
        ] {
            let what = format!(
                "{} bytes, manifest {manifest}, allow-unsigned {allow_unsigned}",
                body.len()
            );
            for (signers, at) in [
                (&[&trusted][..], 0),
                (&[&trusted, &other], 0),
                (&[&other, &trusted], 1),
            ] {
                assert_eq!(
                    run(signers, at, &body, manifest, allow_unsigned),
                    Err((code.to_string(), 0)),
                    "{what}, {at} of {}",
                    signers.len()
                );
            }
            assert_eq!(
                run(&[&other, &trusted], 0, &body, manifest, allow_unsigned),
                Ok((trusted.id.clone(), Vec::new())),
                "{what}, another signature verifies"
            );
        }
    }
}

/// A signature one base does not serve and another serves as other bytes, or
/// over its cap, exists and was not read, in whatever order the bases are named:
/// the build is corrupt, however the first one answered.
#[test]
fn a_signature_one_base_lacks_and_another_serves_wrong_is_corrupt() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "gone-and-wrong";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundle = build.signature(&trusted);
    let bases = || {
        let site = Site::start();
        site.tag("26.8", &[&build]);
        let listed = site.publish_with(&build, &[(constants::MEDIA_TYPE_BUNDLE, bundle.clone())]);
        (site, format!("manifests/{}", listed[0]))
    };
    let blob = format!("blobs/{}", digest(&bundle));
    for (manifest, body) in [
        (true, b"other bytes".to_vec()),
        (true, over(constants::MANIFEST_MAX_BYTES)),
        (false, b"other bytes".to_vec()),
        (false, over(constants::BUNDLE_MAX_BYTES)),
    ] {
        for status in [404, 401, 403, 503] {
            let ((lacking, path), (wrong, _)) = (bases(), bases());
            let path = if manifest { path } else { blob.clone() };
            lacking.fail(&path, status);
            wrong.serve(&path, &body);
            let what = format!("{status}, and {} bytes, manifest {manifest}", body.len());
            for (sites, allow_unsigned, want) in [
                ([&lacking, &wrong], false, "CHTYPES_ARTIFACT_UNTRUSTED"),
                ([&lacking, &wrong], true, "CHTYPES_ARTIFACT_CORRUPT"),
                ([&wrong, &lacking], false, "CHTYPES_ARTIFACT_UNTRUSTED"),
                ([&wrong, &lacking], true, "CHTYPES_ARTIFACT_CORRUPT"),
            ] {
                let scratch = Scratch::new(name);
                let (code, text) = message(ensure(
                    "26.8",
                    Options {
                        allow_unsigned,
                        ..scratch.options(&sites, &trusted)
                    },
                ));
                assert_eq!(code, want, "{what}: {text}");
                for site in sites {
                    assert_eq!(layer_requests(site, &build), 0, "{what}");
                }
            }
        }
    }
}

/// The bundle a lock pins is read like a listed one: a body over its cap is not
/// looked for on the next base, and when no base serves it the failure named is
/// the first that is not temporary.
#[test]
fn a_pinned_bundle_no_base_serves_names_the_lasting_failure() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "pinned-failure";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let bundle = build.signature(&trusted);
    let path = format!("blobs/{}", digest(&bundle));
    let base = |status: Option<u16>| {
        let site = Site::start();
        site.publish(&build, &[&trusted]);
        if let Some(status) = status {
            site.fail(&path, status);
        }
        site
    };
    let refused = |sites: &[&Site], want: &str| {
        for allow_unsigned in [false, true] {
            let scratch = Scratch::new(name);
            let lock = scratch.dir.join("chtypes.lock");
            write_lock(&lock, &build, &digest(&bundle));
            let (code, text) = message(ensure(
                "26.8",
                Options {
                    allow_unsigned,
                    frozen: true,
                    lock_path: Some(lock),
                    ..scratch.options(sites, &trusted)
                },
            ));
            assert_eq!(code, want, "allow-unsigned {allow_unsigned}: {text}");
        }
    };
    let (unauthorized, forbidden) = (base(Some(401)), base(Some(403)));
    for temporary in [base(Some(404)), base(Some(503))] {
        for (lasting, want) in [
            (&unauthorized, "CHTYPES_SOURCE_UNAUTHORIZED"),
            (&forbidden, "CHTYPES_SOURCE_FORBIDDEN"),
        ] {
            refused(&[lasting, &temporary], want);
            refused(&[&temporary, lasting], want);
        }
        refused(&[&temporary], "CHTYPES_SOURCE_UNREACHABLE");
    }
    refused(&[&unauthorized, &forbidden], "CHTYPES_SOURCE_UNAUTHORIZED");
    let (oversized, registry) = (base(None), base(None));
    oversized.serve(&path, &over(constants::BUNDLE_MAX_BYTES));
    refused(&[&oversized, &registry], "CHTYPES_ARTIFACT_CORRUPT");
    assert_eq!(registry.requests(), Vec::<String>::new());
}

/// A signature's bundle has one size limit, for a listed one and for the one a
/// lock pins: at the limit it verifies, and one byte over it is never read,
/// though its bytes are the ones listed.
#[test]
fn a_signature_bundle_has_a_size_limit() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "bundle-size";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    for over in [0, 1] {
        let mut bundle = build.signature(&trusted);
        bundle.resize(constants::BUNDLE_MAX_BYTES as usize + over, b' ');
        let site = Site::start();
        site.publish_with(&build, &[(constants::MEDIA_TYPE_BUNDLE, bundle.clone())]);
        site.tag("26.8", &[&build]);
        for (frozen, allow_unsigned) in [(false, false), (false, true), (true, false), (true, true)]
        {
            let scratch = Scratch::new(name);
            let lock = scratch.dir.join("chtypes.lock");
            write_lock(&lock, &build, &digest(&bundle));
            let got = ensure(
                "26.8",
                Options {
                    allow_unsigned,
                    frozen,
                    lock_path: frozen.then_some(lock),
                    ..scratch.options(&[&site], &trusted)
                },
            );
            let what = format!("{over} over, frozen {frozen}, allow-unsigned {allow_unsigned}");
            if over == 0 {
                let got = got.unwrap_or_else(|e| panic!("{what}: {e}"));
                assert_eq!(got.signed_by, trusted.id, "{what}");
                assert_eq!(got.warnings, Vec::<String>::new(), "{what}");
                continue;
            }
            let (code, text) = message(got);
            let want = if frozen || allow_unsigned {
                "CHTYPES_ARTIFACT_CORRUPT"
            } else {
                "CHTYPES_ARTIFACT_UNTRUSTED"
            };
            assert_eq!(code, want, "{what}: {text}");
        }
    }
}

/// The revocation check reads the same listing: a revocation only the second
/// base lists refuses a build being installed, one that is installed, one an open
/// finds and one a lock pins, and so does one the first base lists and does not
/// serve.
#[test]
fn a_revocation_only_the_second_base_serves_is_found() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "second-base-revocation";
    let mut seq = 0;
    for answer in WITHOUT_A_SIGNATURE
        .into_iter()
        .chain(["a revocation it does not serve"])
    {
        for call in ["fetch", "installed", "open", "pinned"] {
            let what = format!("{answer}, {call}");
            // A build of its own: the check's answer is kept for the process.
            seq += 1;
            let build = Build::new(name, "26.8.1.1", &format!("20260801.{seq:06}"));
            let revocation = build.revocation(&trusted);
            let revoked = || {
                with_referrers(&[&build], |b| {
                    vec![
                        (constants::MEDIA_TYPE_BUNDLE, b.signature(&trusted)),
                        (constants::REVOCATION_ARTIFACT_TYPE, revocation.clone()),
                    ]
                })
            };
            let registry = revoked();
            let mirror = if answer == "a revocation it does not serve" {
                let mirror = revoked();
                mirror.fail(&format!("blobs/{}", digest(&revocation)), 403);
                mirror
            } else {
                without_a_signature(&[&build], answer)
            };
            let scratch = Scratch::new(name);
            if call != "fetch" {
                build.plant(&scratch.root(), &trusted.id, &build.library);
            }
            let options = || scratch.options(&[&mirror, &registry], &trusted);
            let code = match call {
                "open" => {
                    let found = resolve_installed("26.8", PLATFORM, options())
                        .unwrap()
                        .unwrap();
                    check_installed(&found, options())
                        .map(|_| ())
                        .map_err(|e| e.code().unwrap_or_default().to_string())
                }
                _ => {
                    let lock = scratch.dir.join("chtypes.lock");
                    let pinned = call == "pinned";
                    if pinned {
                        write_lock(&lock, &build, PLANTED_BUNDLE);
                    }
                    ensure(
                        "26.8",
                        Options {
                            frozen: pinned,
                            lock_path: pinned.then_some(lock),
                            ..options()
                        },
                    )
                    .map(|_| ())
                    .map_err(|e| e.code().unwrap_or_default().to_string())
                }
            };
            assert_eq!(code, Err("CHTYPES_ARTIFACT_REVOKED".to_string()), "{what}");
            for site in [&mirror, &registry] {
                assert_eq!(layer_requests(site, &build), 0, "{what}");
            }
        }
    }
}

// ---- offline resolve ------------------------------------------------------------------

/// Offline `resolve` leaves out a platform whose only installed build this call
/// does not trust, answers the others, and refuses with the first such platform
/// in the platform table's order only when none is answered. With
/// allow-unsigned each untrusted one is answered, with one warning A each.
#[test]
fn offline_resolve_leaves_out_an_untrusted_platform() {
    use super::super::resolve::resolve;
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "offline-resolve";
    let platforms: Vec<&'static str> = constants::PLATFORMS.iter().map(|p| p.key).collect();
    let (first, second, third) = (platforms[0], platforms[1], platforms[2]);
    let build = |platform| Build::on(platform, name, "26.8.1.1", "20260801.000001");
    let scratch = Scratch::new(name);
    let options = |allow_unsigned| Options {
        offline: true,
        allow_unsigned,
        ..scratch.options(&[], &trusted)
    };
    build(second).plant(&scratch.root(), "", PLANTED);
    build(first).plant(&scratch.root(), &other.id, PLANTED);

    let err = resolve("26.8", options(false)).expect_err("nothing is answered");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
    assert!(
        err.to_string().ends_with(&format!(
            "an entry whose signer this call does not trust was not used, and no other installed artifact satisfies 26.8 for {first}"
        )),
        "{err}"
    );
    let (found, warnings) = resolve("26.8", options(true)).unwrap();
    assert_eq!(found.len(), 2);
    assert_eq!(warnings, vec![A.to_string(), A.to_string()]);

    build(third).plant(&scratch.root(), &trusted.id, PLANTED);
    let (found, warnings) = resolve("26.8", options(false)).unwrap();
    let named: Vec<_> = found.iter().map(|r| r.platform.as_str()).collect();
    assert_eq!(named, vec![third]);
    assert!(warnings.is_empty(), "{warnings:?}");
}

// ---- this SDK's own build ------------------------------------------------------------------

/// An SDK ahead of the registry is told of a cached build of its own only when
/// this call would use it: one it does not trust is not named.
#[test]
fn an_untrusted_cached_build_is_not_offered_as_this_sdks_own() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "own-build";
    let own = "ab".repeat(32);
    let _own = channel::use_own_fingerprint_for_tests(&own);
    let site = Site::start();
    let offered = Build::new(name, "26.8.1.1", "20260801.000001");
    site.publish(&offered, &[&trusted]);
    site.tag("26.8", &[&offered]);
    let mut cached = Build::new(name, "26.8.2.2", "20260802.000001");
    cached.predicate["abi_fingerprint"] = json!(format!("sha256:{own}"));
    let run = |signed_by: &str, allow_unsigned: bool| {
        let scratch = Scratch::new(name);
        cached.plant(&scratch.root(), signed_by, PLANTED);
        let (_, text) = message(ensure(
            "26.8",
            Options {
                allow_unsigned,
                ..scratch.options(&[&site], &trusted)
            },
        ));
        text.contains(&cached.build)
    };
    assert!(run(&trusted.id, false), "a trusted one is named");
    assert!(!run("", false), "no signer");
    assert!(!run(&other.id, false), "an unknown signer");
    assert!(run(&other.id, true), "allow-unsigned would use it");
}

// ---- an unsigned build's config blob ---------------------------------------------------------

/// An unsigned build whose config descriptor names more than the fetch layer
/// reads is refused with the shared text, whole, before the blob is requested;
/// one that names no size is read under the same cap.
#[test]
fn an_oversized_config_blob_is_refused_before_it_is_requested() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "config-size";
    let run = |build: &Build| {
        let scratch = Scratch::new(name);
        let site = Site::start();
        site.publish(build, &[]);
        site.tag("26.8", &[build]);
        let result = ensure(
            "26.8",
            Options {
                allow_unsigned: true,
                ..scratch.options(&[&site], &trusted)
            },
        )
        .map(|got| bytes_of(&got));
        (result, site.requests())
    };
    let descriptor = |build: &Build, size: Option<u64>| {
        let mut d = json!({"mediaType": constants::MEDIA_TYPE_CONFIG, "digest": build.config});
        if let Some(size) = size {
            d["size"] = json!(size);
        }
        d
    };

    let mut over = Build::new(name, "26.8.1.1", "20260801.000001");
    over.set_config(descriptor(&over, Some(4_194_305)));
    let (result, requests) = run(&over);
    let err = result.expect_err("a refusal");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_CORRUPT"), "{err}");
    assert!(
        err.to_string().ends_with(&format!(
            "config blob {}'s descriptor names 4194305 bytes, over the 4194304-byte cap",
            over.config
        )),
        "{err}"
    );
    assert!(
        !requests.contains(&format!("blobs/{}", over.config)),
        "the config blob was requested: {requests:?}"
    );

    for size in [Some(4_194_304), None] {
        let mut build = Build::new(name, "26.8.1.1", "20260801.000001");
        build.set_config(descriptor(&build, size));
        let (result, _) = run(&build);
        assert_eq!(result.unwrap(), build.library, "{size:?}");
    }

    let mut huge = Build::new(name, "26.8.1.1", "20260801.000001");
    let mut bytes = huge.config_bytes.clone();
    bytes.extend(std::iter::repeat_n(b' ', 4_194_304));
    huge.config = digest(&bytes);
    huge.config_bytes = bytes;
    huge.set_config(descriptor(&huge, None));
    let (result, requests) = run(&huge);
    let err = result.expect_err("a blob over the cap");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_CORRUPT"), "{err}");
    assert!(
        !requests.contains(&format!("blobs/{}", huge.layer)),
        "the layer was requested: {requests:?}"
    );
}

// ---- goldens ---------------------------------------------------------------------------------

/// A goldens document is signed as soon as one of its bundles verifies. When
/// none verifies and matches, one whose verified bundle does not match its
/// document makes the fetch corrupt, in whatever order it is listed and with
/// allow-unsigned or without; a document that verifies and matches still wins.
#[test]
fn a_goldens_document_a_bundle_verifies_for_is_never_unsigned() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let build = Build::new("goldens", "26.8.1.1", "20260801.000001");
    let statement = |document: &[u8], predicate_type: &str| {
        json!({
            "_type": constants::STATEMENT_TYPE,
            "subject": [{"name": "goldens.json", "digest": {"sha256": oci::sha256_hex(document)}}],
            "predicateType": predicate_type,
            "predicate": {"revision": 1},
        })
    };
    let fetch = |documents: &[(&[u8], Vec<u8>)], allow_unsigned: bool| {
        let site = Site::start();
        let listed: Vec<_> = documents
            .iter()
            .map(|(document, bundle)| {
                let d = site.document(
                    &build.manifest,
                    constants::GOLDENS_ARTIFACT_TYPE,
                    "application/json",
                    document,
                );
                site.refer(
                    d["digest"].as_str().unwrap(),
                    &[(constants::MEDIA_TYPE_BUNDLE, bundle.clone())],
                );
                d
            })
            .collect();
        site.list(&build.manifest, &listed);
        let scratch = Scratch::new("goldens");
        fetch_signed(
            std::slice::from_ref(&site.base),
            &build.manifest,
            constants::PREDICATE_TYPE_GOLDENS,
            &mut Options {
                allow_unsigned,
                clock: Some(Box::new(NoSleep)),
                ..scratch.options(&[&site], &trusted)
            },
        )
        .map(|got| (got.bytes, got.warnings.len()))
    };
    let (one, two): (&[u8], &[u8]) = (b"{\"one\":1}", b"{\"two\":2}");
    let goldens = constants::PREDICATE_TYPE_GOLDENS;
    let good = (one, trusted.bundle(&statement(one, goldens)));
    let untrusted = (one, other.bundle(&statement(one, goldens)));
    for (what, mismatched) in [
        (
            "another document's",
            trusted.bundle(&statement(b"x", goldens)),
        ),
        (
            "another predicate's",
            trusted.bundle(&statement(two, constants::PREDICATE_TYPE_FIXTURES)),
        ),
        ("no statement at all", trusted.bundle_of(b"[]")),
    ] {
        let bad = (two, mismatched);
        for allow_unsigned in [false, true] {
            for documents in [
                vec![bad.clone()],
                vec![bad.clone(), untrusted.clone()],
                vec![untrusted.clone(), bad.clone()],
            ] {
                let err = fetch(&documents, allow_unsigned).expect_err(what);
                assert_eq!(
                    err.code(),
                    Some("CHTYPES_ARTIFACT_CORRUPT"),
                    "{what}, {} documents, allow-unsigned {allow_unsigned}: {err}",
                    documents.len()
                );
            }
            for documents in [
                vec![bad.clone(), good.clone()],
                vec![good.clone(), bad.clone()],
            ] {
                let (bytes, warnings) = fetch(&documents, allow_unsigned).unwrap();
                assert_eq!(bytes, one, "{what}");
                assert_eq!(warnings, 0, "{what}");
            }
        }
    }
}

/// The bundle a lock pins holds a statement of the artifact predicate type, with
/// everything else in it as the lock says.
#[test]
fn a_pinned_statement_has_the_artifact_predicate_type() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "pinned-type";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    for predicate_type in [
        constants::PREDICATE_TYPE_ARTIFACT,
        constants::PREDICATE_TYPE_REVOCATION,
        constants::PREDICATE_TYPE_GOLDENS,
        "",
    ] {
        let subject = build.layer.trim_start_matches("sha256:");
        let bundle = trusted.bundle(&json!({
            "_type": constants::STATEMENT_TYPE,
            "subject": [{"name": LIBRARY, "digest": {"sha256": subject}}],
            "predicateType": predicate_type,
            "predicate": build.predicate,
        }));
        let scratch = Scratch::new(name);
        let site = Site::start();
        site.publish_with(&build, &[(constants::MEDIA_TYPE_BUNDLE, bundle.clone())]);
        let lock = scratch.dir.join("chtypes.lock");
        write_lock(&lock, &build, &digest(&bundle));
        let got = ensure(
            "26.8",
            Options {
                frozen: true,
                lock_path: Some(lock),
                ..scratch.options(&[&site], &trusted)
            },
        );
        if predicate_type == constants::PREDICATE_TYPE_ARTIFACT {
            assert_eq!(bytes_of(&got.expect("the right type")), build.library);
            continue;
        }
        let err = got.expect_err("another type");
        assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_CORRUPT"), "{err}");
        assert!(err.to_string().contains("predicateType is"), "{err}");
        assert!(
            !site.requests().iter().any(|r| r.contains(&build.layer)),
            "{predicate_type:?}: the layer was requested"
        );
    }
}

/// `resolve` gives one warning for each platform it takes unsigned, which names
/// a listing that was refused; so does its refusal.
#[test]
fn resolve_warns_for_each_unsigned_platform_and_names_a_refused_listing() {
    let _v2 = channel::use_prod_v2_for_tests();
    let trusted = Key::new(1);
    let name = "resolve-warnings";
    let build = |platform| Build::on(platform, name, "26.8.1.1", "20260801.000001");
    let builds = ["linux-amd64", "linux-arm64", "darwin-arm64"].map(build);
    let (signers, none): (&[&Key], &[&Key]) = (&[&trusted], &[]);
    let publish = |site: &Site| {
        for build in &builds {
            let signed = build.platform == "linux-arm64";
            site.publish(build, if signed { signers } else { none });
        }
        site.tag("26.8", &[&builds[0], &builds[1], &builds[2]]);
    };
    let (first, second) = (Site::start(), Site::start());
    publish(&first);
    publish(&second);
    let scratch = Scratch::new(name);
    let ask = |allow_unsigned| {
        super::super::resolve::resolve(
            "26.8",
            Options {
                allow_unsigned,
                ..scratch.options(&[&first, &second], &trusted)
            },
        )
    };
    let (found, warnings) = ask(true).unwrap();
    assert_eq!(found.len(), 3, "{found:?}");
    assert_eq!(warnings, [A, A]);

    let refused = &builds[0].manifest;
    first.fail(&format!("referrers/{refused}"), 403);
    // A repository is asked under `/v2/` of its host.
    let asked = first.base.replacen("/chtypes", "/v2/chtypes", 1);
    let named = format!("; the signature listing at {asked}/referrers/{refused} answered 403");
    let (_, warnings) = ask(true).unwrap();
    assert_eq!(warnings, [format!("{A}{named}"), A.to_string()]);
    let err = ask(false).expect_err("no signature verifies").to_string();
    assert!(err.contains(&named[2..]), "{err}");

    // The one base alone: its own refusal is the answer.
    let alone = super::super::resolve::resolve(
        "26.8",
        Options {
            allow_unsigned: true,
            ..scratch.options(&[&first], &trusted)
        },
    );
    let err = alone.expect_err("the listing was refused");
    assert_eq!(err.code(), Some("CHTYPES_SOURCE_FORBIDDEN"), "{err}");
    assert!(
        !err.to_string().contains("the signature listing at"),
        "{err}"
    );
}

/// Bases that are not used, each with what every call that reads its options says
/// of it, before any request and also when it makes none.
const BASES_NOT_USED: [(&str, &str); 13] = [
    ("https://", NO_HOST),
    ("https:///r", NO_HOST),
    ("https://?x", NO_HOST),
    ("https://:443/r", NO_HOST),
    (
        "https://bob:Zq7Marker@reg.test/r?x=Zq7Query",
        WITH_USER_SHOWN,
    ),
    (
        "bob:Zq7Marker@reg.test/r?next=https://x.test/Zq7Query",
        WITH_USER,
    ),
    (
        "bob:Zq7Marker@reg.test?next=https://x.test/y@Zq7Query",
        WITH_USER,
    ),
    ("https:\\\\bob:Zq7Marker@reg.test", WITH_USER),
    ("//bob:Zq7Marker@reg.test/r?Zq7Query", NOT_A_URL),
    ("http:/bob:Zq7Marker@reg.test/r?Zq7Query", NOT_A_URL),
    (
        "reg.test/r#https://bob:Zq7Marker@x.test/Zq7Query",
        NOT_A_URL,
    ),
    ("Zq7 $&'()=~\u{1b}[31m", NOT_A_URL),
    ("https:///bob:Zq7Marker@reg.test/r?Zq7Query", NO_HOST),
];
const NO_HOST: &str = "the base https://(unreadable host) names no host";
const NOT_A_URL: &str = "the base (not shown) is not a URL";
const WITH_USER: &str = "the base (not shown) was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead";
const WITH_USER_SHOWN: &str = "the base https://reg.test/r was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead";

/// Every public call that takes bases, by name, and whether it makes a request.
type Call<'a> = (&'a str, bool, Box<dyn Fn(Options) -> Option<Error> + 'a>);

/// The shared table's rows of bases that are not well formed.
fn malformed_bases() -> Vec<serde_json::Value> {
    let path =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/redirect-rules/cases.json");
    let table: serde_json::Value =
        serde_json::from_slice(&std::fs::read(path).expect("the shared table")).unwrap();
    let rows = table["malformed_bases"]
        .as_array()
        .expect("the section")
        .clone();
    assert!(rows.len() >= 47, "{} rows", rows.len());
    rows
}

fn every_call<'a>(scratch: &'a Scratch, installed: &'a Resolved) -> Vec<Call<'a>> {
    vec![
        (
            "list tags",
            true,
            Box::new(|o| super::super::tags::published_versions(&o).err()),
        ),
        (
            "resolve",
            true,
            Box::new(|o| super::super::resolve::resolve("26.8", o).err()),
        ),
        ("ensure", true, Box::new(|o| ensure("26.8", o).err())),
        (
            "update",
            true,
            Box::new(|o| {
                let lock_path = Some(scratch.dir.join("chtypes.lock"));
                ensure(
                    "26.8",
                    Options {
                        update: true,
                        lock_path,
                        ..o
                    },
                )
                .err()
            }),
        ),
        (
            "fetch_signed",
            true,
            Box::new(|mut o| {
                let bases = o.bases.clone().unwrap();
                let reference = &installed.digests.manifest;
                fetch_signed(
                    &bases,
                    reference,
                    constants::PREDICATE_TYPE_FIXTURES,
                    &mut o,
                )
                .err()
            }),
        ),
        (
            "offline ensure",
            false,
            Box::new(|o| ensure("26.8", Options { offline: true, ..o }).err()),
        ),
        (
            "resolve_installed",
            false,
            Box::new(|o| resolve_installed("26.8", PLATFORM, o).err()),
        ),
        (
            "list_installed",
            false,
            Box::new(|o| list_installed(o).err()),
        ),
        (
            "verify_installed",
            false,
            Box::new(|o| verify_installed(o).err()),
        ),
        (
            "installed_lines",
            false,
            Box::new(|o| installed_lines(o).err()),
        ),
        (
            "prune",
            false,
            Box::new(|o| super::super::prune::prune(o, None, 1, true).err()),
        ),
        (
            "strict check_installed",
            true,
            Box::new(|o| {
                check_installed(
                    installed,
                    Options {
                        require_revocation_check: true,
                        ..o
                    },
                )
                .err()
            }),
        ),
        (
            "missing_notes",
            false,
            Box::new(|o| {
                let notes = missing_notes(&o).join("; ");
                assert!(!notes.contains("Zq7") && !notes.contains("zz-"), "{notes}");
                None
            }),
        ),
    ]
}

/// Every public call refuses a base it cannot use, with one text and before any
/// request, and says nothing of what the base holds; a token of another form is
/// named before it. The rows of the shared table say what may be printed.
#[test]
fn no_call_prints_the_text_of_a_base_that_is_not_used() {
    let _v2 = channel::use_prod_v2_for_tests();
    let key = Key::new(1);
    let name = "bases-not-used";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let scratch = Scratch::new(name);
    build.plant(&scratch.root(), &key.id, &build.library);
    let installed = resolve_installed("26.8", PLATFORM, scratch.options(&[], &key));
    let installed = installed.unwrap().expect("the planted build");
    let ask = |call: &Call<'_>, bases: &[String], token: Option<&str>| {
        let options = Options {
            bases: Some(bases.to_vec()),
            token: token.map(str::to_string),
            ..scratch.options(&[], &key)
        };
        call.2(options).map(|e| (e.code().unwrap_or_default(), e.to_string()))
    };
    for call in &every_call(&scratch, &installed) {
        let what = call.0;
        if what != "missing_notes" {
            for (base, why) in BASES_NOT_USED {
                // Second in the list: every base is judged before one is asked.
                let bases = ["http://127.0.0.1:1/r".to_string(), base.to_string()];
                let (code, text) = ask(call, &bases, None).expect(what);
                assert_eq!(code, "CHTYPES_SOURCE_INCOMPATIBLE", "{what} {base}");
                assert_eq!(text, format!("{code}: {why}"), "{what} {base}");
                let (_, text) = ask(call, &bases, Some("Zq7 token")).expect(what);
                assert!(
                    text.contains("the token option holds a line break"),
                    "{what}: {text}"
                );
            }
        }
        for row in malformed_bases() {
            // A `setting` is for the variable alone (tests/cli_prodv2.rs).
            let Some(base) = row["base"].as_str() else {
                continue;
            };
            let got = ask(call, &[base.to_string()], None);
            assert!(got.is_some() || !call.1, "{what}: {row}");
            let Some((code, text)) = got else { continue };
            let want = row["text"].as_str().unwrap();
            if let Some(refused) = row["code"].as_str() {
                assert_eq!(code, refused, "{what}: {row}");
                assert_eq!(text, format!("{refused}: {want}"), "{what}: {row}");
            } else {
                // Refused by the request to it, whose text names it.
                assert_eq!(code, "CHTYPES_SOURCE_UNREACHABLE", "{what}: {row}");
                assert!(call.1 && text.contains(want), "{what}: {row}: {text}");
            }
            for hidden in row["hidden"].as_array().unwrap() {
                assert!(
                    !text.contains(hidden.as_str().unwrap()),
                    "{what}: {row}: {text}"
                );
            }
        }
    }
}
