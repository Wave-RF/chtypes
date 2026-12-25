//! Unit tests of `src/ocifetch/ensure.rs` and `layout.rs`: an installed entry
//! answers only by its own record, the one of the manifest its directory is named
//! by, and only as what that record says when the build is used. Compiled into
//! `ensure` under `cfg(test)` with `#[path]`, outside the published crate. The
//! registry, its builds and its keys are made in the test
//! (`entry_trust_support.rs`).

use std::path::Path;

use super::super::lock::{self, Lock, LockEntry};
use super::super::revocation::MEMO_TEST_LOCK;
use super::entry_trust_support::{Build, Key, LIBRARY, PLATFORM, Scratch, Site, digest};
use super::*;

/// A lock that pins "26.8" to `build` with its signature by `key`.
fn write_lock(path: &Path, build: &Build, key: &Key) {
    let mut lock = Lock::default();
    let entry = LockEntry {
        version: build.version.clone(),
        build: build.build.clone(),
        manifest: build.manifest.clone(),
        layer: build.layer.clone(),
        bundle: digest(&build.signature(key)),
        index: None,
    };
    lock.set_entry("26.8", PLATFORM, entry);
    lock::write(path, &lock).unwrap();
}

/// How the entry of one build comes to hold the record of another.
#[derive(Clone, Copy, Debug)]
enum Holds {
    Record,
    RecordAndLibrary,
    LinkToTheOther,
}

/// `wanted`'s entry with the record of `other`, whose own entry stands beside it
/// only where the first links to it.
fn plant(scratch: &Scratch, wanted: &Build, other: &Build, key: &Key, holds: Holds) {
    let root = scratch.root();
    if let Holds::LinkToTheOther = holds {
        let target = other.plant(&root, &key.id, &other.library);
        std::os::unix::fs::symlink(target, wanted.entry(&root)).unwrap();
        return;
    }
    let library = match holds {
        Holds::Record => &wanted.library,
        _ => &other.library,
    };
    let dir = wanted.plant(&root, &key.id, library);
    let theirs = other.plant(&scratch.dir.join("other"), &key.id, &other.library);
    let record = constants::CACHE_VERIFIED_RECORD;
    std::fs::copy(theirs.join(record), dir.join(record)).unwrap();
}

/// How a build is looked up.
#[derive(Clone, Copy, Debug, PartialEq)]
enum By {
    Line,
    ExactVersion,
    Pin,
}

/// Runs `look` for every entry of the build asked for that holds the record of
/// another manifest: a build of another line, and a newer one of the same line.
/// `look` gets the call's options, offline or not, and what is expected.
fn each_entry_with_another_record(by: By, look: impl Fn(&str, &Case<'_>)) {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let (key, name) = (Key::new(1), "own-record");
    let wanted = Build::new(name, "26.8.1.1", "20260801.000001");
    let request = if by == By::ExactVersion {
        "26.8.1.1"
    } else {
        "26.8"
    };
    for other in [
        Build::new(name, "26.9.1.1", "20260901.000001"),
        Build::new(name, "26.8.2.1", "20260802.000001"),
    ] {
        for holds in [
            Holds::Record,
            Holds::RecordAndLibrary,
            Holds::LinkToTheOther,
        ] {
            let linked = matches!(holds, Holds::LinkToTheOther);
            if by == By::Line && linked && other.version == "26.8.2.1" {
                // That newer build is installed itself, and answers its line.
                continue;
            }
            let site = Site::start();
            site.publish(&wanted, &[&key]);
            site.publish(&other, &[&key]);
            site.tag("26.8", &[&wanted]);
            site.tag("26.8.1.1", &[&wanted]);
            let scratch = Scratch::new(name);
            plant(&scratch, &wanted, &other, &key, holds);
            let lock = scratch.dir.join("chtypes.lock");
            write_lock(&lock, &wanted, &key);
            let case = Case {
                what: format!("{} {holds:?} {by:?}", other.version),
                wanted: &wanted,
                scratch: &scratch,
                options: &|offline| Options {
                    frozen: by == By::Pin,
                    offline,
                    lock_path: (by == By::Pin).then(|| lock.clone()),
                    ..scratch.options(&[&site], &key)
                },
            };
            look(request, &case);
            if linked {
                let own = other.entry(&scratch.root()).join(LIBRARY);
                assert_eq!(std::fs::read(own).unwrap(), other.library, "{}", case.what);
            }
        }
    }
}

struct Case<'a> {
    what: String,
    wanted: &'a Build,
    scratch: &'a Scratch,
    options: &'a dyn Fn(bool) -> Options,
}

/// An online call installs the build asked for in place of an entry that holds
/// another manifest's record.
fn is_installed_anew(request: &str, case: &Case<'_>) {
    let (what, wanted) = (&case.what, case.wanted);
    let got = ensure(request, (case.options)(false)).expect(what);
    assert_eq!(got.version, wanted.version, "{what}");
    assert_eq!(got.digests.manifest, wanted.manifest, "{what}");
    assert_eq!(got.dir, wanted.entry(&case.scratch.root()), "{what}");
    let library = std::fs::read(&got.library_path).unwrap();
    assert_eq!(library, wanted.library, "{what}");
    assert!(!got.already_installed, "{what}");
    assert_eq!(got.warnings, Vec::<String>::new(), "{what}");
    // The entry is the build's own from here on.
    let checked = check_installed(&got, (case.options)(false)).unwrap();
    assert_eq!(checked.len(), 0, "{what}");
    let again = ensure(request, (case.options)(true)).expect(what);
    assert_eq!(again.digests.manifest, wanted.manifest, "{what}");
}

/// Offline, such an entry is not installed.
fn is_missing(request: &str, case: &Case<'_>) {
    let what = &case.what;
    let got = ensure(request, (case.options)(true));
    let missing = got.expect_err(what);
    assert_eq!(missing.code(), Some("CHTYPES_ARTIFACT_MISSING"), "{what}");
}

#[test]
fn an_entry_with_another_builds_record_does_not_answer_its_line() {
    each_entry_with_another_record(By::Line, is_installed_anew);
}

#[test]
fn an_entry_with_another_builds_record_does_not_answer_its_exact_version() {
    each_entry_with_another_record(By::ExactVersion, is_installed_anew);
}

#[test]
fn an_entry_with_another_builds_record_does_not_answer_its_pin() {
    each_entry_with_another_record(By::Pin, is_installed_anew);
}

#[test]
fn an_entry_with_another_builds_record_is_missing_offline_by_its_line() {
    each_entry_with_another_record(By::Line, is_missing);
}

#[test]
fn an_entry_with_another_builds_record_is_missing_offline_by_its_exact_version() {
    each_entry_with_another_record(By::ExactVersion, is_missing);
}

#[test]
fn an_entry_with_another_builds_record_is_missing_offline_by_its_pin() {
    each_entry_with_another_record(By::Pin, is_missing);
}

/// The lookup an open makes finds no such entry.
#[test]
fn an_entry_with_another_builds_record_is_not_found_as_installed() {
    for by in [By::Line, By::ExactVersion] {
        each_entry_with_another_record(by, |request, case| {
            let found = resolve_installed(request, PLATFORM, (case.options)(true)).unwrap();
            assert!(found.is_none(), "{}: {found:?}", case.what);
        });
    }
}

/// A build used unsigned has one warning, from the lookup or from the check.
#[test]
fn an_entry_that_is_untrusted_when_it_is_checked_has_the_unsigned_warning() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let (key, other, name) = (Key::new(1), Key::new(2), "unsigned-at-the-check");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = Site::start();
    site.publish(&build, &[&key]);
    let unsigned = [constants::TEXT_WARNING_UNSIGNED.to_string()];
    for offline in [false, true] {
        for now in [String::new(), other.id.clone()] {
            let what = format!("offline {offline}, signed by {now:?}");
            let scratch = Scratch::new(name);
            let options = |allow_unsigned: bool| Options {
                offline,
                allow_unsigned,
                ..scratch.options(&[&site], &key)
            };
            let find = || {
                let found = resolve_installed("26.8", PLATFORM, options(true)).unwrap();
                found.expect("the installed build")
            };
            build.plant(&scratch.root(), &key.id, &build.library);
            let found = find();
            assert_eq!(found.warnings, Vec::<String>::new(), "{what}");
            let warned = check_installed(&found, options(true)).unwrap();
            assert_eq!(warned, Vec::<String>::new(), "{what}: while it is trusted");

            build.plant(&scratch.root(), &now, &build.library);
            let warned = check_installed(&found, options(true)).unwrap();
            assert_eq!(warned, unsigned, "{what}");
            let refused = check_installed(&found, options(false)).expect_err(&what);
            assert_eq!(refused.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{what}");

            let found = find();
            assert_eq!(found.warnings, unsigned, "{what}");
            let warned = check_installed(&found, options(true)).unwrap();
            assert_eq!(warned, Vec::<String>::new(), "{what}: said already");
        }
    }
}
