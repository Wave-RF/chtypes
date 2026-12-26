//! Unit tests of `src/ocifetch/prune.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::prune::tests`). The source sits under `tests/`, with the rest of
//! the test code, outside the published crate.
//!
//! The prune over hand-written records, under the v1 contract (a fixture cache
//! used whole): the grouping, the order, the dry run, a held build kept, and
//! the blobs and index entries that go with a removed build. The conformance
//! cases (`prune-*`) hold every binding to the same rules over signed layouts.

use super::super::{hold, oci};
use super::*;

fn scratch(name: &str) -> PathBuf {
    use std::time::{SystemTime, UNIX_EPOCH};
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    std::env::temp_dir().join(format!(
        "ocifetch-prune-{name}-{}-{nanos:x}-{:?}",
        std::process::id(),
        std::thread::current().id()
    ))
}

/// One record installed by hand under `root`, with its manifest blob (a
/// config and a layer) and an `index.json` entry; returns the entry
/// directory.
fn install(root: &Path, platform: &str, version: &str, build: &str) -> PathBuf {
    install_signed_by(root, platform, version, build, "")
}

/// [`install`] with `signed_by` as the record's signer.
fn install_signed_by(
    root: &Path,
    platform: &str,
    version: &str,
    build: &str,
    signed_by: &str,
) -> PathBuf {
    let blob = |bytes: &[u8]| {
        let digest = format!("sha256:{}", oci::sha256_hex(bytes));
        layout::write_atomic(&layout::blob_path(root, &digest).unwrap(), bytes).unwrap();
        digest
    };
    let config = blob(format!("config {platform} {version} {build}").as_bytes());
    let layer = blob(format!("layer {platform} {version} {build}").as_bytes());
    let manifest_bytes = serde_json::to_vec(&serde_json::json!({
        "config": {"digest": config},
        "layers": [{"digest": layer}],
    }))
    .unwrap();
    let manifest = blob(manifest_bytes.as_slice());
    layout::record_in_index(
        root,
        &manifest,
        manifest_bytes.len() as u64,
        constants::MEDIA_TYPE_MANIFEST,
        None,
        None,
    )
    .unwrap();
    let library = format!("library {platform} {version} {build}");
    let record = VerifiedRecord {
        platform: platform.to_string(),
        version: version.to_string(),
        build: build.to_string(),
        channel: None,
        index_digest: None,
        manifest_digest: manifest.clone(),
        layer_digest: layer,
        bundle_digest: None,
        bundle_manifest_digest: None,
        signed_by: signed_by.to_string(),
        library: "lib.so".to_string(),
        library_sha256: oci::sha256_hex(library.as_bytes()),
        library_bytes: library.len() as u64,
        predicate: serde_json::json!({"clickhouse_version": version, "build": build}),
    };
    let entry = layout::unpacked_dir(root, &manifest).unwrap();
    layout::write_atomic(&entry.join("lib.so"), library.as_bytes()).unwrap();
    layout::write_atomic(
        &entry.join(constants::CACHE_VERIFIED_RECORD),
        &record.to_json_bytes().unwrap(),
    )
    .unwrap();
    entry
}

fn options(cache: &Path) -> Options {
    Options {
        cache_dir: Some(cache.to_string_lossy().into_owned()),
        system_dirs: Vec::new(),
        ..Options::default()
    }
}

fn manifests(got: &[Superseded]) -> Vec<(String, bool)> {
    got.iter().map(|s| (s.manifest.clone(), s.in_use)).collect()
}

fn index_digests(root: &Path) -> Vec<String> {
    let doc: serde_json::Value =
        serde_json::from_slice(&std::fs::read(root.join("index.json")).unwrap()).unwrap();
    doc["manifests"]
        .as_array()
        .unwrap()
        .iter()
        .map(|d| d["digest"].as_str().unwrap().to_string())
        .collect()
}

#[test]
fn lines_are_two_numeric_parts() {
    for good in ["26.8", "0.0", "26.10"] {
        assert!(is_line(good), "{good}");
    }
    for bad in [
        "26", "26.8.15", "v26.8", "26.08", "026.8", "26.", ".8", "26.x", "",
    ] {
        assert!(!is_line(bad), "{bad}");
    }
    assert_eq!(line_of("26.8.15.10"), "26.8");
    assert_eq!(line_of("26"), "");
    assert_eq!(version_cmp("26.10.1.1", "26.9.3.38"), Ordering::Greater);
    assert_eq!(version_cmp("26.8.1.1", "26.8.1.1"), Ordering::Equal);
}

#[test]
fn misuse_is_refused_before_anything_is_read() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let cache = scratch("misuse");
    assert!(matches!(
        prune(options(&cache), None, 0, false),
        Err(Error::InvalidInput(_))
    ));
    assert!(matches!(
        prune(options(&cache), Some("26.8.15"), 1, false),
        Err(Error::InvalidInput(_))
    ));
    assert!(prune(options(&cache), None, 1, false).unwrap().is_empty());
    assert!(
        !cache.exists(),
        "a prune of nothing made {}",
        cache.display()
    );
}

/// Per platform and line, the newest `keep` stay; the report is in the
/// constants' platform order, then oldest first; a dry run removes nothing;
/// a held build is reported in use and kept; and a removed build takes its
/// entry, its blobs and its index entry with it, and nothing a remaining
/// build names.
#[test]
fn superseded_builds_go_oldest_first_and_a_held_one_stays() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let root = scratch("lines");
    let amd_old = install(&root, "linux-amd64", "26.8.14.1", "20260801.000000");
    let amd_new = install(&root, "linux-amd64", "26.8.15.2", "20260901.000000");
    let arm_oldest = install(&root, "linux-arm64", "26.8.9.1", "20260701.000000");
    let arm_old = install(&root, "linux-arm64", "26.8.14.1", "20260801.000000");
    let arm_new = install(&root, "linux-arm64", "26.8.14.1", "20260802.000000");
    let arm_other_line = install(&root, "linux-arm64", "26.9.1.1", "20260901.000000");

    let dry = prune(options(&root), None, 1, true).unwrap();
    assert_eq!(
        manifests(&dry),
        vec![
            (entry_manifest(&amd_old), false),
            (entry_manifest(&arm_oldest), false),
            (entry_manifest(&arm_old), false),
        ],
        "the report order: {dry:?}"
    );
    assert!(arm_oldest.exists() && arm_old.exists() && amd_old.exists());
    assert!(
        prune(options(&root), Some("26.9"), 1, false)
            .unwrap()
            .is_empty()
    );
    assert_eq!(
        manifests(&prune(options(&root), None, 2, true).unwrap()),
        vec![(entry_manifest(&arm_oldest), false)]
    );

    // A build this process holds is in use, and kept.
    assert_eq!(hold::hold(&arm_old), hold::HoldState::Held);
    let before = index_digests(&root);
    let got = prune(options(&root), Some("26.8"), 1, false).unwrap();
    assert_eq!(
        manifests(&got),
        vec![
            (entry_manifest(&amd_old), false),
            (entry_manifest(&arm_oldest), false),
            (entry_manifest(&arm_old), true),
        ]
    );
    assert!(!arm_oldest.exists() && !amd_old.exists());
    for kept in [&arm_old, &arm_new, &amd_new, &arm_other_line] {
        assert!(
            kept.join(constants::CACHE_VERIFIED_RECORD).is_file(),
            "{} was removed",
            kept.display()
        );
    }
    let gone = [entry_manifest(&arm_oldest), entry_manifest(&amd_old)];
    let want: Vec<String> = before.into_iter().filter(|d| !gone.contains(d)).collect();
    assert_eq!(index_digests(&root), want);
    for digest in &gone {
        assert!(
            !layout::blob_path(&root, digest).unwrap().exists(),
            "{digest}"
        );
    }
    let leftovers: Vec<String> = std::fs::read_dir(root.join(constants::CACHE_UNPACKED_DIR))
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .filter(|n| n.starts_with(".prune-"))
        .collect();
    assert!(
        leftovers.is_empty(),
        "aside directories left: {leftovers:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A build is superseded only by newer builds at least as trusted under this
/// call's own trust list: a newer build the call does not trust never makes a
/// trusted one go. A call that trusts none of them prunes by age alone.
#[test]
fn an_untrusted_build_never_supersedes_a_trusted_one() {
    let _v1 = channel::use_fetch_v1_for_tests();
    let trusted = super::super::trust::trusted_keys(None).unwrap()[0]
        .keyid
        .clone();
    let root = scratch("trust");
    let mut builds = Vec::new();
    for (day, signed_by) in [
        (1, trusted.as_str()),
        (2, ""),
        (3, trusted.as_str()),
        (4, "00112233445566ff"),
        (5, ""),
    ] {
        builds.push(entry_manifest(&install_signed_by(
            &root,
            "linux-arm64",
            &format!("26.8.{day}.1"),
            &format!("2026080{day}.000000"),
            signed_by,
        )));
    }
    let pruned = |options: Options, keep: usize| -> Vec<usize> {
        prune(options, None, keep, true)
            .unwrap()
            .iter()
            .map(|s| 1 + builds.iter().position(|b| *b == s.manifest).unwrap())
            .collect()
    };
    // The signed build of day 3 stays, with two newer unsigned ones beside it.
    assert_eq!(pruned(options(&root), 1), [1, 2, 4]);
    assert_eq!(pruned(options(&root), 2), [2]);
    // Another call's trust list: none of them is trusted.
    let others_key = super::super::ensure::entry_trust_support::Key::new(9).hex;
    let others = || Options {
        trusted_keys: Some(vec![others_key.clone()]),
        ..options(&root)
    };
    assert_eq!(pruned(others(), 1), [1, 2, 3, 4]);
    assert_eq!(pruned(others(), 2), [1, 2, 3]);
    let _ = std::fs::remove_dir_all(&root);
}
