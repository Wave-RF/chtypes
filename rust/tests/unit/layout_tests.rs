//! Unit tests of `src/ocifetch/layout.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::layout::tests`). The source sits under `tests/`, with the rest
//! of the test code, outside the published crate.

use super::*;

#[test]
fn write_atomic_then_read_back() {
    let dir = std::env::temp_dir().join(format!("ocifetch-layout-test-{}", unique_suffix()));
    let path = dir.join("a").join("b.json");
    write_atomic(&path, b"{}").unwrap();
    assert_eq!(std::fs::read(&path).unwrap(), b"{}");
    let _ = std::fs::remove_dir_all(&dir);
}

fn sample_record() -> VerifiedRecord {
    VerifiedRecord {
        platform: "linux-arm64".to_string(),
        version: "26.8.15.10".to_string(),
        build: "20261001.183455".to_string(),
        channel: None,
        index_digest: None,
        manifest_digest: format!("sha256:{}", "a".repeat(64)),
        layer_digest: format!("sha256:{}", "b".repeat(64)),
        bundle_digest: None,
        bundle_manifest_digest: None,
        signed_by: String::new(),
        library: "libchtypes.so".to_string(),
        library_sha256: "c".repeat(64),
        library_bytes: 3,
        predicate: serde_json::json!({"build": "20261001.183455"}),
    }
}

#[test]
fn install_unpacked_is_idempotent() {
    let root = std::env::temp_dir().join(format!("ocifetch-install-test-{}", unique_suffix()));
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let record = sample_record().to_json_bytes().unwrap();
    let mut calls = 0;
    let dir1 = install_unpacked(&root, digest, |tmp| {
        calls += 1;
        write_atomic(&tmp.join("verified.json"), &record)
    })
    .unwrap();
    let dir2 = install_unpacked(&root, digest, |tmp| {
        calls += 1;
        write_atomic(&tmp.join("verified.json"), &record)
    })
    .unwrap();
    assert_eq!(dir1, dir2);
    assert_eq!(calls, 1, "the second install must not re-run build()");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn record_round_trips_and_writes_every_member() {
    let bytes = sample_record().to_json_bytes().unwrap();
    let doc: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
    assert!(doc["channel"].is_null() && doc["signed_by"].is_null());
    assert!(doc["digests"]["index"].is_null() && doc["digests"]["bundle_manifest"].is_null());
    let back = VerifiedRecord::from_json_bytes(&bytes).unwrap();
    assert_eq!(back.build, "20261001.183455");
    assert_eq!(back.library_sha256, "c".repeat(64));
}

#[test]
fn foreign_and_malformed_records_are_refused() {
    // The v1 contract's schema-1 record, with a schema-2 one as the foreign
    // record (the dev channel's own case is the reverse: tests/devchannel.rs).
    let _v1 = channel::use_fetch_v1_for_tests();
    let good = String::from_utf8(sample_record().to_json_bytes().unwrap()).unwrap();
    let old_flat =
        r#"{"platform":"linux-arm64","version":"26.8.15.10","build":"1","manifest_digest":"x"}"#;
    for doc in [
        "not json".to_string(),
        String::new(),
        old_flat.to_string(),
        good.replacen("\"schema\":1", "\"schema\":2", 1),
        good.replacen(
            "\"library\":\"libchtypes.so\"",
            "\"library\":\"/etc/passwd\"",
            1,
        ),
        good.replacen("\"library\":\"libchtypes.so\"", "\"library\":\"../x\"", 1),
        good.replacen(&"c".repeat(64), "abc", 1),
        good.replacen("\"signed_by\":null,", "", 1),
    ] {
        assert!(
            VerifiedRecord::from_json_bytes(doc.as_bytes()).is_err(),
            "accepted: {doc}"
        );
    }
    assert!(VerifiedRecord::from_json_bytes(good.as_bytes()).is_ok());
}

#[test]
fn install_unpacked_replaces_an_unreadable_record() {
    let root = std::env::temp_dir().join(format!("ocifetch-replace-test-{}", unique_suffix()));
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let stale = unpacked_dir(&root, digest).unwrap();
    std::fs::create_dir_all(&stale).unwrap();
    std::fs::write(stale.join("manifest.json"), b"{}").unwrap();
    std::fs::write(stale.join("verified.json"), br#"{"platform":"x"}"#).unwrap();
    let record = sample_record().to_json_bytes().unwrap();
    let dir = install_unpacked(&root, digest, |tmp| {
        write_atomic(&tmp.join("libchtypes.so"), b"abc")?;
        write_atomic(&tmp.join("verified.json"), &record)
    })
    .unwrap();
    assert!(read_verified(&dir).unwrap().is_some());
    assert!(!dir.join("manifest.json").exists());
    let _ = std::fs::remove_dir_all(&root);
}

/// Many installers of one build into one cache at once (public issue
/// #482): every one succeeds and names the same entry, and nothing but
/// the entry is left under `unpacked/sha256/`.
#[test]
fn concurrent_installs_all_succeed_and_leave_one_entry() {
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let record = sample_record().to_json_bytes().unwrap();
    for _ in 0..10 {
        let root = std::env::temp_dir().join(format!("ocifetch-race-test-{}", unique_suffix()));
        let barrier = std::sync::Barrier::new(16);
        let results: Vec<Result<PathBuf>> = std::thread::scope(|scope| {
            let handles: Vec<_> = (0..16)
                .map(|_| {
                    scope.spawn(|| {
                        barrier.wait();
                        install_unpacked(&root, digest, |tmp| {
                            write_atomic(&tmp.join("libchtypes.so"), b"abc")?;
                            write_atomic(&tmp.join("verified.json"), &record)
                        })
                    })
                })
                .collect();
            handles.into_iter().map(|h| h.join().unwrap()).collect()
        });
        let want = unpacked_dir(&root, digest).unwrap();
        for r in results {
            assert_eq!(r.unwrap(), want);
        }
        assert!(read_verified(&want).unwrap().is_some());
        let left: Vec<_> = std::fs::read_dir(want.parent().unwrap())
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        assert_eq!(left, vec![std::ffi::OsString::from("a".repeat(64))]);
        let _ = std::fs::remove_dir_all(&root);
    }
}

#[test]
fn only_manifest_hex_names_are_listed() {
    let root = std::env::temp_dir().join(format!("ocifetch-list-test-{}", unique_suffix()));
    let record = sample_record().to_json_bytes().unwrap();
    for name in [".tmp-1".to_string(), "unpack-2".to_string(), "b".repeat(64)] {
        let dir = root.join(constants::CACHE_UNPACKED_DIR).join(name);
        write_atomic(&dir.join("verified.json"), &record).unwrap();
    }
    let listed = list_verified(&root).unwrap();
    assert_eq!(listed.len(), 1);
    assert!(listed[0].0.ends_with("b".repeat(64)));
    let _ = std::fs::remove_dir_all(&root);
}

/// The next names [`unique_suffix`] hands out on this thread.
fn force_suffixes(names: &[&str]) {
    FORCED_SUFFIXES.with(|q| q.borrow_mut().extend(names.iter().map(|n| n.to_string())));
}

/// Temporary and aside names carry the process id and fresh random bits
/// (public issue #482): the main thread is `ThreadId(1)` in every
/// process, so a clock reading and a thread id repeated across processes.
#[test]
fn temporary_names_carry_the_process_id_and_differ() {
    let (a, b) = (unique_suffix(), unique_suffix());
    assert!(a.starts_with(&format!("{}-", std::process::id())), "{a}");
    assert_ne!(a, b);
}

/// A temporary directory whose name another installer holds is never
/// shared: the install draws a fresh name, and the other installer's
/// directory and its files are left as they were. When two processes
/// shared one, whichever renamed it into place first took the other's
/// half-written files with it, and the other then failed on a path that
/// had vanished, `No such file or directory` (public issue #482).
#[test]
fn a_temporary_directory_another_installer_holds_is_never_shared() {
    let root = std::env::temp_dir().join(format!("ocifetch-tmp-held-{}", unique_suffix()));
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let parent = unpacked_dir(&root, digest)
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf();
    let theirs = parent.join(".tmp-held");
    std::fs::create_dir_all(&theirs).unwrap();
    std::fs::write(theirs.join("half-written"), b"theirs").unwrap();
    force_suffixes(&["held"]);
    let record = sample_record().to_json_bytes().unwrap();
    let dir = install_unpacked(&root, digest, |tmp| {
        std::fs::write(tmp.join("libchtypes.so"), b"abc")?;
        std::fs::write(tmp.join("verified.json"), &record)?;
        Ok(())
    })
    .unwrap();
    assert!(read_verified(&dir).unwrap().is_some());
    assert!(
        !dir.join("half-written").exists(),
        "the other installer's file was installed as this one's"
    );
    assert_eq!(
        std::fs::read(theirs.join("half-written")).ok().as_deref(),
        Some(&b"theirs"[..]),
        "the other installer's temporary directory was taken"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A temporary file another writer holds is never opened, truncated or
/// renamed away: the write draws a fresh name (public issue #482).
#[test]
fn a_temporary_file_another_writer_holds_is_never_shared() {
    let dir = std::env::temp_dir().join(format!("ocifetch-tmpfile-held-{}", unique_suffix()));
    std::fs::create_dir_all(&dir).unwrap();
    let theirs = dir.join(".tmp-index.json-held");
    std::fs::write(&theirs, b"theirs").unwrap();
    force_suffixes(&["held"]);
    write_atomic(&dir.join("index.json"), b"ours").unwrap();
    assert_eq!(std::fs::read(dir.join("index.json")).unwrap(), b"ours");
    assert_eq!(
        std::fs::read(&theirs).ok().as_deref(),
        Some(&b"theirs"[..]),
        "the other writer's temporary file was taken"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The aside directory is a fresh one too: an existing `.stale-*` name
/// (here an empty directory, which a rename onto it would silently
/// replace) is never reused, and the entry it replaces is moved INTO a
/// new directory.
#[test]
fn an_aside_name_another_installer_holds_is_never_reused() {
    let root = std::env::temp_dir().join(format!("ocifetch-stale-held-{}", unique_suffix()));
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let entry = unpacked_dir(&root, digest).unwrap();
    std::fs::create_dir_all(&entry).unwrap();
    std::fs::write(entry.join("verified.json"), br#"{"platform":"x"}"#).unwrap();
    let theirs = entry.parent().unwrap().join(".stale-held");
    std::fs::create_dir(&theirs).unwrap();
    // The temporary directory draws the first name, the aside the second.
    force_suffixes(&["mine", "held"]);
    let record = sample_record().to_json_bytes().unwrap();
    let dir = install_unpacked(&root, digest, |tmp| {
        std::fs::write(tmp.join("libchtypes.so"), b"abc")?;
        std::fs::write(tmp.join("verified.json"), &record)?;
        Ok(())
    })
    .unwrap();
    assert!(read_verified(&dir).unwrap().is_some());
    assert!(
        theirs.is_dir(),
        "the other installer's aside directory was taken"
    );
    let _ = std::fs::remove_dir_all(&root);
}
