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
    let first = install_unpacked(&root, digest, &|_| true, |tmp| {
        calls += 1;
        write_atomic(&tmp.join("verified.json"), &record)
    })
    .unwrap();
    let second = install_unpacked(&root, digest, &|_| true, |tmp| {
        calls += 1;
        write_atomic(&tmp.join("verified.json"), &record)
    })
    .unwrap();
    assert_eq!(first.dir, second.dir);
    assert!(!first.theirs && second.theirs);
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
    let dir = install_unpacked(&root, digest, &|_| true, |tmp| {
        write_atomic(&tmp.join("libchtypes.so"), b"abc")?;
        write_atomic(&tmp.join("verified.json"), &record)
    })
    .unwrap()
    .dir;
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
        let results: Vec<Result<Placed>> = std::thread::scope(|scope| {
            let handles: Vec<_> = (0..16)
                .map(|_| {
                    scope.spawn(|| {
                        barrier.wait();
                        install_unpacked(&root, digest, &|_| true, |tmp| {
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
            assert_eq!(r.unwrap().dir, want);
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
    let dir = install_unpacked(&root, digest, &|_| true, |tmp| {
        std::fs::write(tmp.join("libchtypes.so"), b"abc")?;
        std::fs::write(tmp.join("verified.json"), &record)?;
        Ok(())
    })
    .unwrap()
    .dir;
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
    let dir = install_unpacked(&root, digest, &|_| true, |tmp| {
        std::fs::write(tmp.join("libchtypes.so"), b"abc")?;
        std::fs::write(tmp.join("verified.json"), &record)?;
        Ok(())
    })
    .unwrap()
    .dir;
    assert!(read_verified(&dir).unwrap().is_some());
    assert!(
        theirs.is_dir(),
        "the other installer's aside directory was taken"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// What an install finds at its destination when it looks: an entry its `keep`
/// refuses is replaced and one it accepts is kept, at each of the three looks
/// (before the build, after the rename that could not replace it, and after the
/// entry was moved aside). The library's bytes say which of the two is there.
#[test]
fn an_install_asks_keep_at_every_look() {
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let record = |signed_by: &str| {
        VerifiedRecord {
            signed_by: signed_by.to_string(),
            ..sample_record()
        }
        .to_json_bytes()
        .unwrap()
    };
    let write = |dir: &Path, library: &[u8], signed_by: &str| {
        let _ = std::fs::remove_dir_all(dir);
        write_atomic(&dir.join("libchtypes.so"), library).unwrap();
        write_atomic(&dir.join("verified.json"), &record(signed_by)).unwrap();
    };
    for look in [
        "before the build",
        "after the rename",
        "after the move aside",
    ] {
        for (found, want) in [("refused", &b"ours"[..]), ("accepted", b"theirs")] {
            let root = std::env::temp_dir().join(format!("ocifetch-look-{}", unique_suffix()));
            let entry = unpacked_dir(&root, digest).unwrap();
            if look == "before the build" {
                write(&entry, b"theirs", found);
            }
            if look == "after the move aside" {
                // A foreign directory, so the install goes on to move it, and
                // another installer's entry in its place just before it does.
                std::fs::create_dir_all(entry.join("foreign")).unwrap();
                let found = found.to_string();
                let mut first = true;
                BEFORE_MOVE_ASIDE.with(|hook| {
                    *hook.borrow_mut() = Some(Box::new(move |dest: &Path| {
                        if std::mem::take(&mut first) {
                            let _ = std::fs::remove_dir_all(dest);
                            std::fs::create_dir_all(dest).unwrap();
                            std::fs::write(dest.join("libchtypes.so"), b"theirs").unwrap();
                            let record = VerifiedRecord {
                                signed_by: found.clone(),
                                ..sample_record()
                            };
                            let bytes = record.to_json_bytes().unwrap();
                            std::fs::write(dest.join("verified.json"), bytes).unwrap();
                        }
                    }));
                });
            }
            let dir = install_unpacked(
                &root,
                digest,
                &|existing| existing.signed_by == "accepted",
                |tmp| {
                    if look == "after the rename" {
                        write(&entry, b"theirs", found);
                    }
                    write_atomic(&tmp.join("libchtypes.so"), b"ours")?;
                    write_atomic(&tmp.join("verified.json"), &record("ours"))
                },
            )
            .unwrap()
            .dir;
            BEFORE_MOVE_ASIDE.with(|hook| *hook.borrow_mut() = None);
            assert_eq!(
                std::fs::read(dir.join("libchtypes.so")).unwrap(),
                want,
                "an entry that is {found}, met {look}"
            );
            let left: Vec<_> = std::fs::read_dir(entry.parent().unwrap())
                .unwrap()
                .map(|e| e.unwrap().file_name())
                .collect();
            assert_eq!(left.len(), 1, "{found}, {look}: {left:?}");
            let _ = std::fs::remove_dir_all(&root);
        }
    }
}

/// A replaced entry's stored revocation is in the new entry, byte for byte, and
/// the new entry's own is never overwritten; an entry put back keeps its own.
#[test]
fn a_replaced_entrys_revocation_is_carried() {
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let name = constants::CACHE_REVOCATION_RECORD;
    for (ours, want) in [(None, &b"theirs"[..]), (Some(&b"ours"[..]), b"ours")] {
        let root = std::env::temp_dir().join(format!("ocifetch-carry-{}", unique_suffix()));
        let entry = unpacked_dir(&root, digest).unwrap();
        let record = sample_record().to_json_bytes().unwrap();
        write_atomic(&entry.join("verified.json"), &record).unwrap();
        write_atomic(&entry.join(name), b"theirs").unwrap();
        let dir = install_unpacked(&root, digest, &|_| false, |tmp| {
            if let Some(ours) = ours {
                write_atomic(&tmp.join(name), ours)?;
            }
            write_atomic(&tmp.join("verified.json"), &record)
        })
        .unwrap()
        .dir;
        assert_eq!(std::fs::read(dir.join(name)).unwrap(), want);
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// The stored revocation moves with its entry, unread: a directory in its place
/// is one no reader can read. A plain file where the entry belongs holds none.
#[test]
fn an_install_moves_a_revocation_it_cannot_read_and_replaces_a_plain_file() {
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let name = constants::CACHE_REVOCATION_RECORD;
    let record = sample_record().to_json_bytes().unwrap();
    let root = std::env::temp_dir().join(format!("ocifetch-unread-{}", unique_suffix()));
    let entry = unpacked_dir(&root, digest).unwrap();
    let install = || {
        install_unpacked(&root, digest, &|_| false, |tmp| {
            write_atomic(&tmp.join("verified.json"), &record)
        })
        .unwrap()
    };

    write_atomic(&entry.join("verified.json"), &record).unwrap();
    write_atomic(&entry.join(name).join("inside"), b"stored").unwrap();
    assert_eq!(install().dir, entry);
    assert_eq!(
        std::fs::read(entry.join(name).join("inside")).unwrap(),
        b"stored"
    );

    std::fs::remove_dir_all(&entry).unwrap();
    std::fs::write(&entry, b"not a directory").unwrap();
    assert_eq!(install().dir, entry);
    assert!(entry.join("verified.json").is_file());
    let _ = std::fs::remove_dir_all(&root);
}

/// The install takes over the revocation of the entry it moves aside. Another
/// installer's entry that it keeps gets it, whether that one took the place
/// first or was itself moved aside and put back.
#[test]
fn a_revocation_taken_over_goes_to_the_entry_that_is_kept() {
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let name = constants::CACHE_REVOCATION_RECORD;
    let stands = |signed_by: &str| {
        VerifiedRecord {
            signed_by: signed_by.to_string(),
            ..sample_record()
        }
        .to_json_bytes()
        .unwrap()
    };
    // It is kept at the fourth look when it takes the place first, and at the
    // fifth when an entry to replace stands there until that one is moved.
    for (put_back, looks) in [(false, 4), (true, 5)] {
        let root = std::env::temp_dir().join(format!("ocifetch-kept-{}", unique_suffix()));
        let entry = unpacked_dir(&root, digest).unwrap();
        write_atomic(&entry.join("verified.json"), &stands("replace")).unwrap();
        write_atomic(&entry.join(name), b"stored").unwrap();
        let asked = std::cell::Cell::new(0);
        let keep = |record: &VerifiedRecord| {
            asked.set(asked.get() + 1);
            // The third look is at the entry moved aside: the place is free.
            if asked.get() == 3 {
                let next = if put_back { "replace" } else { "keep" };
                write_atomic(&entry.join("verified.json"), &stands(next)).unwrap();
            }
            record.signed_by == "keep"
        };
        let moved = std::rc::Rc::new(std::cell::Cell::new(0));
        let (count, kept) = (moved.clone(), stands("keep"));
        BEFORE_MOVE_ASIDE.with(|hook| {
            *hook.borrow_mut() = Some(Box::new(move |dest: &Path| {
                count.set(count.get() + 1);
                if count.get() == 2 {
                    write_atomic(&dest.join("verified.json"), &kept).unwrap();
                }
            }));
        });
        let placed = install_unpacked(&root, digest, &keep, |tmp| {
            write_atomic(&tmp.join("verified.json"), &stands("ours"))
        });
        BEFORE_MOVE_ASIDE.with(|hook| *hook.borrow_mut() = None);
        let placed = placed.unwrap();
        assert!(placed.theirs && placed.record.signed_by == "keep");
        assert_eq!((asked.get(), moved.get()), (looks, 1 + i32::from(put_back)));
        assert_eq!(std::fs::read(entry.join(name)).unwrap(), b"stored");
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// An entry `keep` refuses is there at each rename: the install tries eight times,
/// and then says that the entry is contended.
#[test]
fn an_entry_that_keeps_taking_the_place_first_is_contended() {
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let theirs = sample_record().to_json_bytes().unwrap();
    let ours = VerifiedRecord {
        signed_by: "ours".to_string(),
        ..sample_record()
    };
    for times in [7, 8] {
        let root = std::env::temp_dir().join(format!("ocifetch-contended-{}", unique_suffix()));
        let entry = unpacked_dir(&root, digest).unwrap();
        write_atomic(&entry.join("verified.json"), &theirs).unwrap();
        let asked = std::cell::Cell::new(0);
        let keep = |record: &VerifiedRecord| {
            asked.set(asked.get() + 1);
            // Every look but the first is one of a pair, the second of them at the
            // entry moved aside: the place is free, and the next entry takes it.
            let moved = (asked.get() - 1) / 2;
            if asked.get() % 2 == 1 && (1..times).contains(&moved) {
                write_atomic(&entry.join("verified.json"), &theirs).unwrap();
            }
            record.signed_by == "ours"
        };
        let serves = |record: &VerifiedRecord| record.signed_by == "ours";
        let mut builds = 0;
        let got = install_until_usable(&root, digest, &keep, &serves, |tmp| {
            builds += 1;
            write_atomic(&tmp.join("verified.json"), &ours.to_json_bytes()?)
        });
        assert_eq!(builds, 1, "{times}");
        if times == 7 {
            assert_eq!(got.unwrap().record, ours);
        } else {
            let Err(Error::CacheUnusable(fault)) = got else {
                panic!("{got:?}, want a contended entry");
            };
            assert_eq!((fault.path, fault.reason.as_str()), (entry, "contended"));
        }
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// The last attempt decides which of the two errors it is: an entry that could not
/// be moved at first, or that another process moved first at the end, is still
/// contended when others kept taking its place.
#[cfg(unix)]
#[test]
fn the_last_attempt_says_whether_an_entry_is_contended() {
    use std::os::unix::fs::PermissionsExt;
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let theirs = sample_record().to_json_bytes().unwrap();
    let mode = |dir: &Path, mode| {
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(mode)).unwrap();
    };
    for denied_at_first in [true, false] {
        let root = std::env::temp_dir().join(format!("ocifetch-last-{}", unique_suffix()));
        let entry = unpacked_dir(&root, digest).unwrap();
        write_atomic(&entry.join("verified.json"), &theirs).unwrap();
        if denied_at_first {
            mode(&entry, 0o555);
        }
        let moves = std::rc::Rc::new(std::cell::Cell::new(0));
        let count = moves.clone();
        BEFORE_MOVE_ASIDE.with(|hook| {
            *hook.borrow_mut() = Some(Box::new(move |entry| {
                count.set(count.get() + 1);
                match (denied_at_first, count.get()) {
                    (true, 2) => mode(entry, 0o755),
                    (false, 8) => std::fs::remove_dir_all(entry).unwrap(),
                    _ => {}
                }
            }));
        });
        let keep = |_: &VerifiedRecord| {
            // Asked of the entry moved aside: the place is free, and the next one takes it.
            if !entry.exists() && moves.get() < 8 {
                write_atomic(&entry.join("verified.json"), &theirs).unwrap();
            }
            false
        };
        let got = install_until_usable(&root, digest, &keep, &|_| false, |tmp| {
            write_atomic(&tmp.join("verified.json"), &theirs)
        });
        BEFORE_MOVE_ASIDE.with(|hook| *hook.borrow_mut() = None);
        assert_eq!(moves.get(), 8, "denied at first: {denied_at_first}");
        let Err(Error::CacheUnusable(fault)) = got else {
            panic!("{got:?}, want a contended entry");
        };
        assert_eq!(
            (fault.path, fault.reason.as_str()),
            (entry, "contended"),
            "denied at first: {denied_at_first}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// An install that cannot take the stored revocation over fails, and the entry
/// is back where it was, revocation and all.
#[cfg(unix)]
#[test]
fn an_entry_whose_revocation_cannot_move_is_put_back() {
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let name = constants::CACHE_REVOCATION_RECORD;
    let record = sample_record().to_json_bytes().unwrap();
    let root = std::env::temp_dir().join(format!("ocifetch-stuck-{}", unique_suffix()));
    let entry = unpacked_dir(&root, digest).unwrap();
    write_atomic(&entry.join("verified.json"), &record).unwrap();
    write_atomic(&entry.join(name), b"stored").unwrap();
    let staged = std::rc::Rc::new(std::cell::RefCell::new(PathBuf::new()));
    let src = staged.clone();
    BEFORE_MOVE_ASIDE.with(|hook| {
        *hook.borrow_mut() = Some(Box::new(move |_: &Path| {
            // A link to itself: nothing can be moved into it, whoever is asking.
            let src = src.borrow();
            std::fs::remove_dir_all(&*src).unwrap();
            std::os::unix::fs::symlink(&*src, &*src).unwrap();
        }));
    });
    let result = install_unpacked(&root, digest, &|_| false, |tmp| {
        *staged.borrow_mut() = tmp.to_path_buf();
        write_atomic(&tmp.join("verified.json"), &record)
    });
    BEFORE_MOVE_ASIDE.with(|hook| *hook.borrow_mut() = None);
    assert!(result.is_err());
    assert_eq!(std::fs::read(entry.join(name)).unwrap(), b"stored");
    assert_eq!(std::fs::read(entry.join("verified.json")).unwrap(), record);
    let _ = std::fs::remove_dir_all(&root);
}

/// Another installer may be replacing the entry an install left in place: for a
/// moment the entry is gone. The install waits for it, answers with the record
/// that is there then, and says the entry is the other installer's.
#[test]
fn an_install_reads_back_the_entry_that_is_in_place() {
    let digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let ours = sample_record();
    let signed = VerifiedRecord {
        signed_by: "other".to_string(),
        ..ours.clone()
    };
    let same_signer = VerifiedRecord {
        index_digest: Some(format!("sha256:{}", "d".repeat(64))),
        ..ours.clone()
    };
    for (after, theirs) in [
        (None, false),
        (Some(&ours), false),
        (Some(&signed), true),
        (Some(&same_signer), true),
    ] {
        let root = std::env::temp_dir().join(format!("ocifetch-read-back-{}", unique_suffix()));
        let bytes = after.map(|record| record.to_json_bytes().unwrap());
        let writer = std::rc::Rc::new(std::cell::RefCell::new(None));
        let slot = writer.clone();
        BEFORE_READ_BACK.with(|hook| {
            *hook.borrow_mut() = Some(Box::new(move |entry: &Path| {
                let Some(bytes) = bytes.clone() else { return };
                std::fs::remove_dir_all(entry).unwrap();
                let entry = entry.to_path_buf();
                *slot.borrow_mut() = Some(std::thread::spawn(move || {
                    std::thread::sleep(std::time::Duration::from_millis(60));
                    write_atomic(&entry.join("verified.json"), &bytes).unwrap();
                }));
            }));
        });
        let got = install_unpacked(&root, digest, &|_| true, |tmp| {
            write_atomic(&tmp.join("verified.json"), &ours.to_json_bytes().unwrap())
        });
        BEFORE_READ_BACK.with(|hook| *hook.borrow_mut() = None);
        if let Some(writer) = writer.borrow_mut().take() {
            writer.join().unwrap();
        }
        let got = got.unwrap();
        assert_eq!(&got.record, after.unwrap_or(&ours));
        assert_eq!(got.theirs, theirs, "{after:?}");
        let _ = std::fs::remove_dir_all(&root);
    }

    // An entry found in place is the other installer's even when its record is
    // the one this install would have written.
    let root = std::env::temp_dir().join(format!("ocifetch-read-back-{}", unique_suffix()));
    let record = ours.to_json_bytes().unwrap();
    let got = install_unpacked(&root, digest, &|_| true, |tmp| {
        let entry = unpacked_dir(&root, digest)?;
        write_atomic(&entry.join("verified.json"), &record)?;
        write_atomic(&tmp.join("verified.json"), &record)
    })
    .unwrap();
    assert!(got.theirs);
    let _ = std::fs::remove_dir_all(&root);
}
