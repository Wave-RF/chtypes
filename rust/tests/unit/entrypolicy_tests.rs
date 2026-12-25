//! Unit tests of `src/ocifetch/entrypolicy.rs`, compiled into that module under
//! `cfg(test)` with `#[path]` (`ocifetch::entrypolicy::tests`), outside the
//! published crate: the one decision every lookup asks, and the whole text of
//! each refusal.

use std::path::Path;

use super::super::ensure::entry_trust_support::{Build, Key, Scratch};
use super::super::ensure::{Options, installed_lines, resolve_installed};
use super::super::{channel, layout, trust};
use super::*;

const A: &str = "chtypes: WARNING: no signature verified under a trusted key; this artifact is used unsigned because the call allows unsigned artifacts";

/// Trusted is exactly "the record names a key of this call's list": no signer
/// and an unknown signer are one case, whatever the list holds.
#[test]
fn an_entry_is_trusted_only_under_a_key_of_the_calls_own_list() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (mine, other) = (Key::new(1), Key::new(2));
    let trust = trust::trusted_keys(Some(std::slice::from_ref(&mine.hex))).unwrap();
    for allow_unsigned in [false, true] {
        let policy = EntryPolicy {
            trust: &trust,
            allow_unsigned,
        };
        let empty = EntryPolicy {
            trust: &[],
            allow_unsigned,
        };
        assert!(policy.trusts(&mine.id) && policy.serves(&mine.id));
        assert!(!empty.trusts(&mine.id));
        for signed_by in ["", other.id.as_str(), &mine.id[..15], &mine.hex] {
            assert!(!policy.trusts(signed_by), "{signed_by:?}");
            assert_eq!(policy.serves(signed_by), allow_unsigned, "{signed_by:?}");
        }
    }
}

/// An existing entry stays only if it is at least as trusted as what would
/// replace it.
#[test]
fn an_existing_entry_stays_only_if_it_is_as_trusted() {
    let _v2 = channel::use_prod_v2_for_tests();
    let mine = Key::new(1);
    let trust = trust::trusted_keys(Some(std::slice::from_ref(&mine.hex))).unwrap();
    let policy = EntryPolicy {
        trust: &trust,
        allow_unsigned: true,
    };
    let scratch = Scratch::new("keeps");
    let build = Build::new("keeps", "26.8.1.1", "20260801.000001");
    let record = |signed_by: &str| {
        layout::read_verified(&build.plant(&scratch.root(), signed_by, b"x"))
            .unwrap()
            .unwrap()
    };
    let (signed, unsigned) = (record(&mine.id), record(""));
    let own = &build.manifest;
    assert!(policy.keeps(&signed, own, true) && policy.keeps(&signed, own, false));
    assert!(!policy.keeps(&unsigned, own, true) && policy.keeps(&unsigned, own, false));
    // A record of another manifest is no entry of this one.
    let another = &build.layer;
    assert!(!policy.keeps(&signed, another, true) && !policy.keeps(&unsigned, another, false));
    assert!(policy.answers(&signed, own) && !policy.answers(&signed, another));
}

/// The three refusals, whole, as all four bindings print them.
#[test]
fn the_refusal_texts_are_the_shared_ones_exactly() {
    let text = |signers: &[&str]| {
        let mut passed = PassedOver::default();
        assert!(!passed.any());
        for s in signers {
            passed.note(s);
        }
        assert!(passed.any());
        match passed.refusal("26.8", "linux-arm64") {
            Error::ArtifactUntrusted(text) => text,
            e => panic!("{e:?}"),
        }
    };
    assert_eq!(
        text(&[""]),
        "an entry installed without a signature was not used, and no other installed artifact satisfies 26.8 for linux-arm64"
    );
    assert_eq!(
        text(&["00112233445566ff"]),
        "an entry whose signer this call does not trust was not used, and no other installed artifact satisfies 26.8 for linux-arm64"
    );
    for both in [["", "00112233445566ff"], ["00112233445566ff", ""]] {
        assert_eq!(
            text(&both),
            "an entry installed without a signature and an entry whose signer this call does not trust were not used, and no other installed artifact satisfies 26.8 for linux-arm64"
        );
    }
}

/// `admit` adds warning A once, whatever warnings the build already carries.
#[test]
fn an_admitted_entry_is_warned_about_once() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (mine, other) = (Key::new(1), Key::new(2));
    let trust = trust::trusted_keys(Some(std::slice::from_ref(&mine.hex))).unwrap();
    let scratch = Scratch::new("admit");
    let build = Build::new("admit", "26.8.1.1", "20260801.000001");
    build.plant(&scratch.root(), &other.id, b"x");
    let resolved = resolve_installed("26.8", build.platform, scratch.options(&[], &other))
        .unwrap()
        .unwrap();
    let policy = |allow_unsigned| EntryPolicy {
        trust: &trust,
        allow_unsigned,
    };
    for (before, after) in [
        (vec![], vec![A]),
        (vec![A], vec![A]),
        (vec!["another"], vec!["another", A]),
    ] {
        let mut given = resolved.clone();
        given.warnings = before.iter().map(|w| (*w).to_string()).collect();
        let got = policy(true).admit(given.clone()).unwrap();
        assert_eq!(got.warnings, after);
        assert_eq!(
            (
                got.signed_by,
                got.digests.bundle,
                got.digests.bundle_manifest
            ),
            (String::new(), None, None)
        );
        assert!(matches!(
            policy(false).admit(given),
            Err(Error::ArtifactUntrusted(_))
        ));
    }
}

/// The lines installed for a platform, from the cache and the system
/// directories, whatever signed them, in numeric order; another platform's are
/// not among them, and none at all is the shared text, whole.
#[test]
fn the_installed_lines_are_numeric_and_of_one_platform() {
    let _v2 = channel::use_prod_v2_for_tests();
    let mine = Key::new(1);
    let scratch = Scratch::new("lines");
    let options = |system: &Path| Options {
        offline: true,
        system_dirs: vec![system.to_path_buf()],
        ..scratch.options(&[], &mine)
    };
    let system = scratch.system();
    let err = installed_lines(options(&system)).expect_err("nothing is installed");
    assert!(
        matches!(&err, Error::ArtifactMissing(text) if text == "no build is installed for linux-arm64; offline"),
        "{err:?}"
    );
    let plant = |platform, root: &Path, version, signed_by: &str| {
        Build::on(platform, "lines", version, "20260801.000001").plant(root, signed_by, b"x");
    };
    plant("linux-amd64", &scratch.root(), "26.1.1.1", &mine.id);
    assert!(installed_lines(options(&system)).is_err());
    plant("linux-arm64", &scratch.root(), "26.10.1.1", &mine.id);
    plant("linux-arm64", &scratch.root(), "26.3.2.2", "");
    plant("linux-arm64", &system, "26.3.1.1", &mine.id);
    plant("linux-arm64", &system, "25.12.1.1", "00112233445566ff");
    assert_eq!(
        installed_lines(options(&system)).unwrap(),
        ["25.12", "26.3", "26.10"]
    );
}
