//! Unit tests of `src/ocifetch/ensure.rs` (the cache faults), compiled into
//! that module under `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::ensure::cache_strict_tests`). The source sits under `tests/`,
//! with the rest of the test code, outside the published crate.
//!
//! Public issue #486: every cache fault, in the default mode (absent, plus a
//! warning naming the path) and in strict mode (`CHTYPES_CACHE_UNUSABLE`
//! naming the path and the reason, and no fall-through to a system dir), and
//! the class of a failed write. Every fault is made by a real chmod or write,
//! and each chmod is proved to have taken effect before the case runs.

use super::*;
use std::os::unix::fs::PermissionsExt;

fn scratch(name: &str) -> PathBuf {
    use std::time::{SystemTime, UNIX_EPOCH};
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    std::env::temp_dir().join(format!(
        "ocifetch-486s-{name}-{}-{nanos:x}-{:?}",
        std::process::id(),
        std::thread::current().id()
    ))
}

/// One record installed by hand under `root`, signed by the active contract's
/// own key.
fn write_record(root: &Path, version: &str, build: &str) -> PathBuf {
    let library = format!("library {version} {build}");
    let manifest = oci::sha256_hex(format!("{}{version}{build}", root.display()).as_bytes());
    let record = VerifiedRecord {
        platform: "linux-arm64".to_string(),
        version: version.to_string(),
        build: build.to_string(),
        channel: None,
        index_digest: None,
        manifest_digest: format!("sha256:{manifest}"),
        layer_digest: format!("sha256:{}", "c".repeat(64)),
        bundle_digest: None,
        bundle_manifest_digest: None,
        signed_by: trust::trusted_keys(None).unwrap()[0].keyid.clone(),
        library: "lib.so".to_string(),
        library_sha256: oci::sha256_hex(library.as_bytes()),
        library_bytes: library.len() as u64,
        predicate: serde_json::json!({"clickhouse_version": version, "build": build}),
    };
    let entry = root.join(constants::CACHE_UNPACKED_DIR).join(&manifest);
    layout::write_atomic(&entry.join("lib.so"), library.as_bytes()).unwrap();
    layout::write_atomic(
        &entry.join(constants::CACHE_VERIFIED_RECORD),
        &record.to_json_bytes().unwrap(),
    )
    .unwrap();
    entry
}

fn set_mode(p: &Path, mode: u32) {
    std::fs::set_permissions(p, std::fs::Permissions::from_mode(mode)).unwrap();
}

/// The positive control: the chmod took effect for this process. `false`
/// when it did not (root ignores modes), and the case is skipped loudly.
fn denied(p: &Path) -> bool {
    let refused = if std::fs::symlink_metadata(p).is_ok_and(|m| m.is_dir()) {
        std::fs::read_dir(p).is_err()
    } else {
        std::fs::read(p).is_err()
    };
    if !refused {
        eprintln!(
            "SKIPPED (loudly): {} is readable after chmod 000; running as root?",
            p.display()
        );
    }
    refused
}

fn options(cache: &Path, system_dirs: Vec<PathBuf>, strict: bool) -> Options {
    Options {
        platform: Some("linux-arm64".to_string()),
        cache_dir: Some(cache.to_string_lossy().into_owned()),
        system_dirs,
        strict_cache: Some(strict),
        ..Options::default()
    }
}

/// Applies one fault to a cache holding one good record at `entry`;
/// returns the path the error and the warning must name, or `None` when
/// the positive control failed.
fn apply(name: &str, cache: &Path, entry: &Path) -> Option<PathBuf> {
    let chmod_000 = |p: &Path| {
        set_mode(p, 0);
        denied(p).then(|| p.to_path_buf())
    };
    match name {
        "root-000" => chmod_000(cache),
        "unpacked-000" => chmod_000(&cache.join(constants::CACHE_UNPACKED_DIR)),
        "entry-000" => chmod_000(entry),
        "record-000" => chmod_000(&entry.join(constants::CACHE_VERIFIED_RECORD)),
        "record-garbage-noblobs" => {
            let p = entry.join(constants::CACHE_VERIFIED_RECORD);
            std::fs::write(&p, b"not json {").unwrap();
            assert!(!cache.join("blobs").exists(), "positive control: no blobs");
            Some(p)
        }
        "root-is-a-file" => {
            std::fs::remove_dir_all(cache).unwrap();
            std::fs::write(cache, b"not a cache").unwrap();
            Some(cache.to_path_buf())
        }
        "layout-0x" => {
            std::fs::remove_dir_all(cache).unwrap();
            layout::write_atomic(&cache.join("26.1").join("manifest.json"), b"{}").unwrap();
            Some(cache.to_path_buf())
        }
        other => panic!("unknown fault {other}"),
    }
}

/// Undoes every chmod under `base` so it can be removed.
fn restore(base: &Path) {
    fn walk(p: &Path) {
        let is_dir = std::fs::symlink_metadata(p).is_ok_and(|m| m.is_dir());
        set_mode(p, if is_dir { 0o755 } else { 0o644 });
        if is_dir {
            if let Ok(entries) = std::fs::read_dir(p) {
                for e in entries.flatten() {
                    walk(&e.path());
                }
            }
        }
    }
    walk(base);
    let _ = std::fs::remove_dir_all(base);
}

#[test]
fn every_cache_fault_in_both_modes() {
    // The v1 cache rules these cases specify: a fixture cache used whole.
    let _v1 = channel::use_fetch_v1_for_tests();
    for (name, reason, warns) in [
        ("root-000", "unreadable_root", true),
        ("unpacked-000", "unreadable_root", true),
        ("entry-000", "unreadable_entry", true),
        ("record-000", "unreadable_entry", true),
        ("record-garbage-noblobs", "unacceptable_record", false),
        ("root-is-a-file", "not_a_directory", true),
        ("layout-0x", "layout_0x", false),
    ] {
        for with_system in [false, true] {
            let base = scratch(name);
            let (cache, system) = (base.join("cache"), base.join("system"));
            let entry = write_record(&cache, "26.8.1.1", "20260801.000001");
            let sys_entry = write_record(&system, "26.8.1.1", "20260801.000001");
            let Some(path) = apply(name, &cache, &entry) else {
                restore(&base);
                continue;
            };
            let warning = format!("{} could not be read (", path.display());
            let systems = if with_system {
                vec![system.clone()]
            } else {
                Vec::new()
            };

            // Default mode: absent, with a warning for K1/K2.
            let got = resolve_installed(
                "26.8",
                "linux-arm64",
                options(&cache, systems.clone(), false),
            )
            .unwrap_or_else(|e| panic!("{name}: default resolve_installed = {e}"));
            if with_system {
                let got = got.unwrap_or_else(|| panic!("{name}: nothing from the system dir"));
                assert_eq!(got.dir, sys_entry, "{name}");
                assert_eq!(
                    got.warnings.join("\n").contains(&warning),
                    warns,
                    "{name}: {:?}",
                    got.warnings
                );
            } else {
                assert!(got.is_none(), "{name}: answered from a faulted cache");
            }
            let notes = missing_notes(&options(&cache, systems.clone(), false)).join("\n");
            assert_eq!(notes.contains(&warning), warns, "{name}: {notes}");
            list_installed(options(&cache, systems.clone(), false)).unwrap();
            verify_installed(options(&cache, systems.clone(), false)).unwrap();

            // Strict mode: CHTYPES_CACHE_UNUSABLE, with or without a system dir.
            let mut offline = options(&cache, systems.clone(), true);
            offline.offline = true;
            let results: Vec<(&str, Error)> = vec![
                (
                    "resolve_installed",
                    resolve_installed(
                        "26.8",
                        "linux-arm64",
                        options(&cache, systems.clone(), true),
                    )
                    .unwrap_err(),
                ),
                (
                    "list_installed",
                    list_installed(options(&cache, systems.clone(), true)).unwrap_err(),
                ),
                (
                    "verify_installed",
                    verify_installed(options(&cache, systems.clone(), true))
                        .err()
                        .expect("an error"),
                ),
                ("ensure(offline)", ensure("26.8", offline).unwrap_err()),
                (
                    "probe_cache",
                    probe_cache(options(&cache, systems.clone(), true)).unwrap_err(),
                ),
            ];
            for (call, err) in results {
                let Error::CacheUnusable(f) = &err else {
                    panic!(
                        "{name}, system {with_system}: {call} = {err}, want CHTYPES_CACHE_UNUSABLE"
                    )
                };
                assert_eq!(
                    (f.reason.as_str(), &f.path),
                    (reason, &path),
                    "{name}: {call}"
                );
                assert_eq!(f.os_error.is_some(), warns, "{name}: {call}");
                assert!(
                    f.message.contains(&format!(
                        "{} is unusable as a cache: {reason}",
                        path.display()
                    )),
                    "{name}: {call}: {}",
                    f.message
                );
                assert_eq!(err.exit_code(), Some(9));
            }
            restore(&base);
        }
    }
}

#[test]
fn a_failed_write_is_cache_unusable() {
    // The v1 cache rules these cases specify: a fixture cache used whole.
    let _v1 = channel::use_fetch_v1_for_tests();
    let base = scratch("unwritable");
    let cache = base.join("cache");
    std::fs::create_dir_all(&cache).unwrap();
    set_mode(&cache, 0o555);
    if std::fs::create_dir(cache.join("probe")).is_ok() {
        eprintln!("SKIPPED (loudly): a 0555 directory took a mkdir; running as root?");
        restore(&base);
        return;
    }
    let err = layout::ensure_layout(&cache).unwrap_err();
    let Error::CacheUnusable(f) = &err else {
        panic!("ensure_layout into a read-only cache = {err}")
    };
    assert_eq!(
        (f.reason.as_str(), f.os_error.as_deref()),
        ("unwritable", Some("EACCES"))
    );
    assert!(f.path.starts_with(&cache), "{}", f.path.display());
    restore(&base);
}
