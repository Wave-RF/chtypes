//! Unit tests of `src/ocifetch/ensure.rs` and `revocation.rs`: what a check for
//! a revocation needs to count, and what a process keeps of one
//! (docs/guides/fetch-v1.md, "Build-level revocation"). Compiled into `ensure`
//! under `cfg(test)` with `#[path]`, outside the published crate. They hold what
//! the shared cases do not; the registry, its builds and its keys are made in the
//! test (`entry_trust_support.rs`).

use std::io::{Read as _, Write as _};
use std::net::TcpStream;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde_json::json;

use super::super::goldens::fetch_goldens;
use super::super::http::{AuthConfig, Budget, Client};
use super::super::oci::Source;
use super::super::referrers::artifact_statement;
use super::super::revocation::{
    self, CheckDeadline, CheckRetry, ForgetDeadlines, MEMO_TEST_LOCK,
    remembers_a_deadline_for_tests, use_check_deadline_for_tests, use_check_retry_for_tests,
};
use super::super::trust::TrustedKey;
use super::entry_trust_support::{Build, Key, Loopback, PLATFORM, Scratch, Site, digest};
use super::*;

const NOT_CHECKED: &str = "chtypes: revocation status not checked for manifest ";

/// Keeps the conformance suite's reset out of the middle of a test.
fn alone() -> MutexGuard<'static, ()> {
    MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner())
}

/// The path of `build`'s listing under a base.
fn api(build: &Build) -> String {
    format!("referrers/{}", build.manifest)
}

fn fallback(build: &Build) -> String {
    let hex = build.manifest.trim_start_matches("sha256:");
    format!("manifests/sha256-{hex}")
}

/// `build` installed under `key` in a cache of its own, and what an open looks
/// up there.
fn installed(name: &str, build: &Build, key: &Key) -> (Scratch, Resolved) {
    let scratch = Scratch::new(name);
    build.plant(&scratch.root(), &key.id, &build.library);
    let resolved = resolve_installed("26.8", PLATFORM, scratch.options(&[], key))
        .unwrap()
        .expect("the installed build");
    (scratch, resolved)
}

/// A registry that serves `build` as "26.8", signed by `key`.
fn registry(build: &Build, key: &Key) -> Site {
    let site = Site::start();
    site.publish(build, &[key]);
    site.tag("26.8", &[build]);
    site
}

fn required(options: Options) -> Options {
    Options {
        require_revocation_check: true,
        ..options
    }
}

fn assert_not_checked(warnings: &[String], build: &Build, cause: &str) {
    let one = [format!("{NOT_CHECKED}{}", build.manifest)];
    assert!(
        warnings.len() == 1 && warnings[0].starts_with(&one[0]) && warnings[0].contains(cause),
        "want one warning with {cause:?}: {warnings:?}"
    );
}

/// Has the check of `resolved` run into its deadline once, and gives how long the
/// deadline and its memory last until the guards are dropped, which is to be before
/// `site` is. The registry holds the request until the check has ended; it is over,
/// and out of the log, when this returns.
fn run_into_the_deadline(
    site: &Site,
    build: &Build,
    resolved: &Resolved,
    options: Options,
) -> (ForgetDeadlines, CheckDeadline, CheckRetry) {
    let guards = (
        ForgetDeadlines,
        use_check_deadline_for_tests(Duration::from_millis(300)),
        use_check_retry_for_tests(Duration::from_secs(600)),
    );
    let (release, held) = std::sync::mpsc::channel::<()>();
    site.before(&api(build), move || {
        let _ = held.recv(); // an error, once `release` is dropped
    });
    let started = Instant::now();
    let warnings = check_installed(resolved, options).expect("a warning");
    assert!(started.elapsed() >= Duration::from_millis(300));
    assert_not_checked(&warnings, build, "the check passed its 0.3s deadline: ");
    drop(release);
    let released = Instant::now();
    while !site.requests().contains(&api(build)) {
        let waited = released.elapsed();
        assert!(waited.as_secs() < 30, "the held request is not over");
        std::thread::sleep(Duration::from_millis(5));
    }
    guards
}

/// The record comes before all else: while a deadline is remembered, a call whose
/// installed record is gone, cannot be read or is another build's is told so, and
/// not that the status was not checked.
#[test]
fn the_record_comes_before_a_remembered_deadline() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "record-first");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    let (scratch, resolved) = installed(name, &build, &key);
    let options = || scratch.options(&[&site], &key);
    let _guards = run_into_the_deadline(&site, &build, &resolved, options());

    let record = resolved.dir.join(constants::CACHE_VERIFIED_RECORD);
    let own = std::fs::read(&record).unwrap();
    let another = Build::new(name, "26.8.1.2", "20260802.000001");
    let another = another.plant(&scratch.dir.join("another"), &key.id, &build.library);
    let another = std::fs::read(another.join(constants::CACHE_VERIFIED_RECORD)).unwrap();
    for (what, now) in [
        ("gone", None),
        ("unreadable", Some(b"{".to_vec())),
        ("another build's", Some(another)),
    ] {
        match now {
            None => std::fs::remove_file(&record).unwrap(),
            Some(bytes) => std::fs::write(&record, bytes).unwrap(),
        }
        for strict in [false, true] {
            let options = Options {
                require_revocation_check: strict,
                ..options()
            };
            let err = check_installed(&resolved, options).expect_err(what);
            assert_eq!(
                err.code(),
                Some("CHTYPES_ARTIFACT_MISSING"),
                "{what}: {err}"
            );
            assert!(err.to_string().contains("26.8"), "{what}: {err}");
        }
    }
    std::fs::write(&record, own).unwrap();
    let warnings = check_installed(&resolved, options()).unwrap();
    assert_not_checked(&warnings, &build, "ran into its deadline");
    assert_eq!(site.requests(), Vec::<String>::new());
}

/// A remembered address is not asked again until its time is up, and is asked where
/// the check is required.
#[test]
fn a_remembered_address_is_not_checked_and_is_asked_where_the_check_is_required() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "deadline-address");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let gone = registry(&build, &key);
    let (scratch, resolved) = installed(name, &build, &key);
    let options = scratch.options(&[&gone], &key);
    let _guards = run_into_the_deadline(&gone, &build, &resolved, options);
    let _deadline = use_check_deadline_for_tests(Duration::from_secs(5));

    let base = gone.base.clone();
    let site = Site::at_the_address_of(gone);
    assert_eq!(site.base, base);
    let digests = site.publish_with(
        &build,
        &[
            (constants::MEDIA_TYPE_BUNDLE, build.signature(&key)),
            (constants::REVOCATION_ARTIFACT_TYPE, build.revocation(&key)),
        ],
    );
    let options = || scratch.options(&[&site], &key);
    for _ in 0..2 {
        let warnings = check_installed(&resolved, options()).unwrap();
        assert_not_checked(&warnings, &build, "ran into its deadline");
        assert_eq!(site.requests(), Vec::<String>::new());
    }
    let err = check_installed(&resolved, required(options())).expect_err("revoked");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_REVOKED"), "{err}");
    let bundle = format!("blobs/{}", digest(&build.revocation(&key)));
    let asked = [api(&build), format!("manifests/{}", digests[1]), bundle];
    assert_eq!(site.requests(), asked);
}

/// A check over the same servers that ends in time ends the memory of a deadline,
/// also when it has no answer: the next call asks.
#[test]
fn a_check_that_ends_in_time_without_an_answer_ends_a_remembered_deadline() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "deadline-ended");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    let (scratch, resolved) = installed(name, &build, &key);
    let options = || scratch.options(&[&site], &key);
    let (_forget, _deadline, _retry) = run_into_the_deadline(&site, &build, &resolved, options());
    let _deadline = use_check_deadline_for_tests(Duration::from_secs(5));

    // Remembered: nothing is asked.
    let warnings = check_installed(&resolved, options()).unwrap();
    assert_not_checked(&warnings, &build, "ran into its deadline");
    assert_eq!(site.requests(), Vec::<String>::new());
    // Required: it is asked, and a 503 is an end in time.
    site.fail(&api(&build), 503);
    site.fail(&fallback(&build), 503);
    let err = check_installed(&resolved, required(options())).expect_err("refused");
    assert_eq!(err.code(), Some("CHTYPES_SOURCE_UNREACHABLE"), "{err}");
    assert_eq!(site.requests(), [api(&build), fallback(&build)]);
    // So the next call asks, whether or not it requires the check.
    let warnings = check_installed(&resolved, options()).unwrap();
    assert_not_checked(&warnings, &build, "returned unexpected status 503");
    assert_eq!(site.requests(), [api(&build), fallback(&build)]);
}

/// An entry of the signature's type whose digest is of another algorithm, or is
/// not there, names no signature. The listing around it is an answer all the
/// same: the next server decides, with no warning, where the check is required
/// too. With no other server, the listing names no signature.
#[test]
fn a_listing_of_signatures_that_cannot_be_asked_for_is_an_answer() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "odd-digests");
    let sha512 = format!("sha512:{}", "a".repeat(128));
    for (n, digest) in [json!(sha512), json!(null), json!(""), json!("absent")]
        .into_iter()
        .enumerate()
    {
        let build = Build::new(name, "26.8.1.1", &format!("20260801.00000{n}"));
        let site = registry(&build, &key);
        let mirror = Site::start();
        let mut entry = json!({
            "mediaType": constants::MEDIA_TYPE_MANIFEST,
            "artifactType": constants::MEDIA_TYPE_BUNDLE,
            "size": 2,
        });
        if digest != "absent" {
            entry["digest"] = digest.clone();
        }
        mirror.publish(&build, &[]);
        mirror.list(&build.manifest, &[entry]);
        let (scratch, resolved) = installed(name, &build, &key);
        let both = || required(scratch.options(&[&mirror, &site], &key));
        let warnings = check_installed(&resolved, both()).unwrap_or_else(|e| panic!("{e}"));
        assert_eq!(warnings, Vec::<String>::new(), "{digest}");
        assert_eq!(mirror.requests(), [api(&build)], "{digest}");

        // A fetch into another cache: the same listing, read for the signature.
        let fresh = Scratch::new(name);
        let got = ensure("26.8", required(fresh.options(&[&mirror, &site], &key)))
            .unwrap_or_else(|e| panic!("{digest}: {e}"));
        assert_eq!(got.signed_by, key.id, "{digest}");
        assert_eq!(got.warnings, Vec::<String>::new(), "{digest}");

        let warnings = check_installed(&resolved, scratch.options(&[&mirror], &key)).unwrap();
        assert_not_checked(&warnings, &build, "): the listing names no signature");
    }
}

/// A fetch whose first server refuses the connection takes the build from the
/// next, and says that the first one's revocations are not known, or is refused
/// where the check is required, before the layer. A revocation the second one
/// lists counts all the same.
#[test]
fn a_fetch_past_a_server_that_refuses_the_connection_warns() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (key, name) = (Key::new(1), "refused-connection");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    let scratch = Scratch::new(name);
    let dead = scratch.options(&[], &key).bases.unwrap().remove(0);
    let bases = vec![dead.clone(), site.base.clone()];
    let options = |scratch: &Scratch| Options {
        bases: Some(bases.clone()),
        ..scratch.options(&[], &key)
    };
    let cause = format!(
        "{NOT_CHECKED}{} (bases: {dead}, {s}): {dead} gave no listing, and {s}, asked after it, shows no valid revocation; try again, take {dead} out of the list, or put {s} first: ",
        build.manifest,
        s = site.base
    );
    let err = ensure("26.8", required(options(&scratch))).expect_err("refused");
    assert_eq!(err.code(), Some("CHTYPES_SOURCE_UNREACHABLE"), "{err}");
    let text = cause.trim_start_matches("chtypes: ");
    assert!(err.to_string().contains(text), "{err}");
    let layer = format!("blobs/{}", build.layer);
    assert!(!site.requests().contains(&layer));
    let got = ensure("26.8", options(&scratch)).unwrap();
    assert_eq!(got.warnings.len(), 1, "{:?}", got.warnings);
    assert!(got.warnings[0].starts_with(&cause), "{:?}", got.warnings);

    site.publish_with(
        &build,
        &[
            (constants::MEDIA_TYPE_BUNDLE, build.signature(&key)),
            (constants::REVOCATION_ARTIFACT_TYPE, build.revocation(&key)),
        ],
    );
    let fresh = Scratch::new(name);
    let err = ensure("26.8", options(&fresh)).expect_err("revoked");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_REVOKED"), "{err}");
}

/// A fetch whose installed build is gone when it is checked installs it again,
/// with every check of a first install; a second time is the error. A call that
/// may not ask the network has none to install.
#[test]
fn a_fetch_installs_a_build_that_was_taken_away() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "taken-away");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let another = Build::new(name, "26.8.1.0", "20260731.000001");
    let planted = b"what the lost entry held";
    // How an entry is lost, how often, and whether a signature still verifies.
    for (what, times, signed) in [
        ("gone", 1, true),
        ("unreadable", 1, true),
        ("another build's", 1, true),
        ("gone", 1, false),
        ("gone", 2, true),
    ] {
        let site = registry(&build, &key);
        let scratch = Scratch::new(name);
        let root = scratch.root();
        let dir = build.plant(&root, &key.id, planted);
        let elsewhere = another.plant(&scratch.dir.join("x"), &key.id, planted);
        if !signed {
            site.publish(&build, &[]);
        }
        let record = dir.join(constants::CACHE_VERIFIED_RECORD);
        let taken = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let (count, lost) = (taken.clone(), record.clone());
        let theirs = build.clone();
        let (their_root, their_key) = (root.clone(), key.id.clone());
        let options = Options {
            before_index_rename: Some(Box::new(move || {
                let n = count.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                if n >= times {
                    return;
                }
                match what {
                    "gone" => std::fs::remove_dir_all(lost.parent().unwrap()).unwrap(),
                    "unreadable" => std::fs::write(&lost, b"{").unwrap(),
                    _ => {
                        let other = elsewhere.join(constants::CACHE_VERIFIED_RECORD);
                        std::fs::copy(other, &lost).map(drop).unwrap();
                    }
                }
            })),
            ..scratch.options(&[&site], &key)
        };
        // Another installer is first at the second try too, and its entry is lost.
        if times == 2 {
            site.before(&format!("blobs/{}", build.layer), move || {
                // So that this try puts the entry into the index again.
                std::fs::remove_file(their_root.join("index.json")).unwrap();
                theirs.plant(&their_root, &their_key, planted);
            });
        }
        site.requests();
        let got = ensure("26.8", options);
        let layers = format!("blobs/{}", build.layer);
        let asked = site.requests();
        let layers = asked.iter().filter(|r| **r == layers).count();
        if !signed {
            let err = got.expect_err("nothing of the lost record counts");
            assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
            assert_eq!(layers, 0);
        } else if times == 2 {
            let err = got.expect_err("lost twice");
            assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_MISSING"), "{err}");
            assert_eq!(taken.load(std::sync::atomic::Ordering::SeqCst), 2);
        } else {
            let got = got.expect(what);
            assert!(!got.already_installed, "{what}");
            assert_eq!((layers, got.warnings.len()), (1, 0), "{what}: {got:?}");
            assert_eq!(std::fs::read(&got.library_path).unwrap(), build.library);
            assert!(asked.contains(&api(&build)), "{what}: {asked:?}");
        }
    }

    // Offline there is nothing to install from.
    let scratch = Scratch::new(name);
    let dir = build.plant(&scratch.root(), &key.id, &build.library);
    std::fs::remove_file(dir.join(constants::CACHE_VERIFIED_RECORD)).unwrap();
    let options = Options {
        offline: true,
        ..scratch.options(&[], &key)
    };
    let err = ensure("26.8", options).expect_err("nothing is installed");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_MISSING"), "{err}");
}

/// A fetch that finds its build installed reads the record again before it uses
/// a kept answer: what happened to the entry since it was first looked at counts.
#[test]
fn a_fetch_reads_the_record_again_before_it_uses_a_kept_answer() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, other, name) = (Key::new(1), Key::new(2), "record-again");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    let scratch = Scratch::new(name);
    let root = scratch.root();
    build.plant(&root, &key.id, &build.library);
    let listings = || {
        let asked = site.requests();
        asked.iter().filter(|r| **r == api(&build)).count()
    };
    ensure("26.8", scratch.options(&[&site], &key)).unwrap();
    assert_eq!(listings(), 1);
    ensure("26.8", scratch.options(&[&site], &key)).unwrap();
    assert_eq!(listings(), 0, "the kept answer serves");

    build.plant(&root, &key.id, &build.library);
    // The entry goes into the index again, which is after the first look.
    std::fs::remove_file(root.join("index.json")).unwrap();
    let (theirs, their_root, other) = (build.clone(), root.clone(), other.id.clone());
    let options = Options {
        before_index_rename: Some(Box::new(move || {
            theirs.plant(&their_root, &other, &theirs.library);
        })),
        ..scratch.options(&[&site], &key)
    };
    let err = ensure("26.8", options).expect_err("another signer's");
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_UNTRUSTED"), "{err}");
    assert_eq!(listings(), 0);
}

/// A build this call refuses for want of a trusted signature is refused as
/// revoked when a trusted key revoked it: named by the listing its signature was
/// looked for in, or stored. The override does not make it a trusted one, and a
/// revocation that does not verify, or cannot be read, changes nothing.
#[test]
fn a_build_that_is_revoked_and_not_trusted_is_refused_as_revoked() {
    let _v2 = channel::use_prod_v2_for_tests();
    let (trusted, other) = (Key::new(1), Key::new(2));
    let name = "revoked-untrusted";
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let serve = |revoked_by: &Key| {
        let site = Site::start();
        let listed = site.publish_with(
            &build,
            &[
                (constants::MEDIA_TYPE_BUNDLE, build.signature(&other)),
                (
                    constants::REVOCATION_ARTIFACT_TYPE,
                    build.revocation(revoked_by),
                ),
            ],
        );
        site.tag("26.8", &[&build]);
        (site, listed)
    };
    let fetch = |site: &Site, scratch: &Scratch, allow_revoked| {
        let options = Options {
            allow_revoked,
            ..scratch.options(&[site], &trusted)
        };
        ensure("26.8", options).expect_err("a refusal")
    };
    let (site, listed) = serve(&trusted);
    let scratch = Scratch::new(name);
    let err = fetch(&site, &scratch, false);
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_REVOKED"), "{err}");
    let layer = format!("blobs/{}", build.layer);
    assert!(!site.requests().contains(&layer));
    let untrusted = fetch(&site, &scratch, true);
    assert_eq!(
        untrusted.code(),
        Some("CHTYPES_ARTIFACT_UNTRUSTED"),
        "{untrusted}"
    );

    // Not verified, and not readable: the refusal is the untrusted build's own.
    let (foreign, _) = serve(&other);
    let err = fetch(&foreign, &scratch, false);
    assert_eq!(err.to_string(), untrusted.to_string());
    site.fail(&format!("manifests/{}", listed[1]), 503);
    let err = fetch(&site, &scratch, false);
    assert_eq!(err.to_string(), untrusted.to_string());

    // Stored beside an entry this call does not use.
    let dir = build.plant(&scratch.root(), &other.id, &build.library);
    std::fs::write(
        dir.join(constants::CACHE_REVOCATION_RECORD),
        build.revocation(&trusted),
    )
    .unwrap();
    let err = fetch(&site, &scratch, false);
    assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_REVOKED"), "{err}");
}

/// When no listing names a signature, the cause names every server that could not
/// be asked. The failure is the first that is not temporary, else the first, and
/// gives a call that requires the check its code.
#[test]
fn a_status_no_server_shows_names_the_servers_that_were_not_asked() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "not-asked");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let (scratch, resolved) = installed(name, &build, &key);
    let answering = |status| {
        let site = Site::start();
        site.down(status);
        site
    };
    let (a, b, c) = (answering(503), answering(404), answering(403));
    let cause = |skipped: &[&Site], failing: &Site| {
        let named: Vec<&str> = skipped.iter().map(|s| s.base.as_str()).collect();
        let url = failing.base.replace("/chtypes/v2", "/v2/chtypes/v2");
        format!(
            "): {} could not be asked for its listing: {{code}}: {url}/referrers/{}",
            named.join(", "),
            build.manifest
        )
    };
    for (sites, code, want) in [
        (vec![&b, &a], "CHTYPES_SOURCE_UNREACHABLE", cause(&[&a], &a)),
        (
            vec![&a, &b, &c],
            "CHTYPES_SOURCE_FORBIDDEN",
            cause(&[&a, &c], &c),
        ),
    ] {
        let want = want.replace("{code}", code);
        let warnings = check_installed(&resolved, scratch.options(&sites, &key)).unwrap();
        assert_not_checked(&warnings, &build, &want);
        let err = check_installed(&resolved, required(scratch.options(&sites, &key)))
            .expect_err("the check is required");
        assert_eq!(err.code(), Some(code), "{err}");
        assert!(err.to_string().contains(&want), "{err}");
    }
}

/// A base that answers every request `101 Switching Protocols` and keeps the
/// connection open as long as the server is held.
fn switching() -> (String, Loopback) {
    let mut held = Vec::new();
    let server = Loopback::start(move |mut sock| {
        let _ = sock.read(&mut [0u8; 4096]);
        let _ = sock.write_all(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\nConnection: Upgrade\r\n\r\n",
        );
        held.push(sock);
    });
    (format!("http://{}/chtypes/v2", server.address), server)
}

/// A base that switches protocols has not answered: a fetch and a resolve go on to
/// the next base, and a check of an installed build says so within its time.
#[test]
fn a_base_that_answers_101_is_passed_over() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "switching");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let (site, (bad, _server)) = (registry(&build, &key), switching());
    let scratch = Scratch::new(name);
    let options = |bases: &[&str]| Options {
        bases: Some(bases.iter().map(ToString::to_string).collect()),
        ..scratch.options(&[], &key)
    };
    let started = Instant::now();
    for bases in [&[&*bad][..], &[&*bad, &*site.base]] {
        let alone = bases.len() == 1;
        let resolved = super::super::resolve::resolve("26.8", options(bases)).map(drop);
        let fetched = ensure("26.8", options(bases)).map(drop);
        for (what, got) in [("resolve", resolved), ("fetch", fetched)] {
            let Err(err) = got else {
                assert!(!alone, "{what}");
                continue;
            };
            assert!(alone, "{what}: {err}");
            assert_eq!(
                err.code(),
                Some("CHTYPES_SOURCE_UNREACHABLE"),
                "{what}: {err}"
            );
            assert!(err.to_string().contains("unexpected status 101"), "{err}");
        }
    }
    let resolved = resolve_installed("26.8", PLATFORM, options(&[]))
        .unwrap()
        .expect("the installed build");
    let warnings = check_installed(&resolved, options(&[&bad])).unwrap();
    assert_not_checked(&warnings, &build, "101");
    let err = check_installed(&resolved, required(options(&[&bad]))).expect_err("required");
    assert_eq!(err.code(), Some("CHTYPES_SOURCE_UNREACHABLE"), "{err}");
    assert!(started.elapsed() < Duration::from_secs(5));
}

/// A listing that was refused is named wherever something is used unsigned: for a
/// signed document outside a fetch of a build, and for an installed build this
/// call does not trust.
#[test]
fn a_refused_listing_is_named_outside_a_first_install() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "refused-listing");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let (first, second) = (Site::start(), Site::start());
    for site in [&first, &second] {
        site.publish(&build, &[]);
        site.tag("26.8", &[&build]);
    }
    first.fail(&api(&build), 403);
    let asked = first.base.replacen("/chtypes", "/v2/chtypes", 1);
    let want = format!(
        "{}; the signature listing at {asked}/{} answered 403",
        constants::TEXT_WARNING_UNSIGNED,
        api(&build)
    );
    let scratch = Scratch::new(name);
    let options = || Options {
        allow_unsigned: true,
        ..scratch.options(&[&first, &second], &key)
    };
    let bases = [first.base.clone(), second.base.clone()];
    let kind = constants::PREDICATE_TYPE_FIXTURES;
    let got = fetch_signed(&bases, &build.manifest, kind, &mut options()).unwrap();
    assert_eq!(got.warnings, std::slice::from_ref(&want));

    build.plant(&scratch.root(), "", &build.library);
    let got = ensure("26.8", options()).unwrap();
    assert!(got.already_installed);
    assert!(got.warnings.contains(&want), "{:?}", got.warnings);
    assert!(
        !got.warnings
            .iter()
            .any(|w| w == constants::TEXT_WARNING_UNSIGNED),
        "{:?}",
        got.warnings
    );
}

/// A base whose port is none is one that cannot be reached: alone it is the
/// error, before or after a good one it is passed over, and nothing of it reaches
/// the other.
#[test]
fn a_base_whose_port_cannot_be_used_is_passed_over() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "unusable-port");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    for bad in [
        "https://zz-user:zz-word/x@zz-host.test/zz-path",
        "http://127.0.0.1:99999/zz-path",
    ] {
        let site = registry(&build, &key);
        let scratch = Scratch::new(name);
        let options = |bases: &[&str]| Options {
            bases: Some(bases.iter().map(ToString::to_string).collect()),
            ..scratch.options(&[], &key)
        };
        let named = format!("{}://(unreadable host)", bad.split_once(':').unwrap().0);
        let refused = |what: &str, got: Result<()>| {
            let err = got.expect_err(what);
            assert_eq!(
                err.code(),
                Some("CHTYPES_SOURCE_UNREACHABLE"),
                "{what}: {err}"
            );
            let text = err.to_string();
            assert!(text.contains(&named), "{what}: {text}");
            assert!(
                !text.contains("zz-") && !text.contains("99999"),
                "{what}: {text}"
            );
        };
        let tags = super::super::tags::published_versions;
        let resolve = super::super::resolve::resolve;
        refused("list", tags(&options(&[bad])).map(drop));
        refused("resolve", resolve("26.8", options(&[bad])).map(drop));
        refused("fetch", ensure("26.8", options(&[bad])).map(drop));
        for bases in [[bad, &site.base], [&site.base, bad]] {
            resolve("26.8", options(&bases)).unwrap();
            let got = ensure("26.8", options(&bases)).unwrap();
            assert_eq!(std::fs::read(&got.library_path).unwrap(), build.library);
            std::fs::remove_dir_all(scratch.root()).unwrap();
        }
        let got = ensure("26.8", options(&[&site.base])).unwrap();
        // The good base alone says that there is no revocation; behind one that
        // did not answer it cannot.
        assert!(
            check_installed(&got, options(&[&site.base, bad]))
                .unwrap()
                .is_empty()
        );
        for bases in [&[bad][..], &[bad, &site.base]] {
            let warnings = check_installed(&got, options(bases)).unwrap();
            assert_not_checked(&warnings, &build, &named);
            assert!(!warnings[0].contains("zz-"), "{warnings:?}");
            refused(
                "a required check",
                check_installed(&got, required(options(bases))).map(drop),
            );
        }
        let asked = site.requests();
        assert!(
            !asked.is_empty() && !asked.iter().any(|r| r.contains("zz-")),
            "{asked:?}"
        );
    }
}

/// An installer that replaces an entry moves it aside first: an open that looks
/// just then finds the new one a moment later.
#[test]
fn an_entry_that_is_being_replaced_is_looked_for_again() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "moved-aside");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let site = registry(&build, &key);
    let (scratch, resolved) = installed(name, &build, &key);
    let aside = scratch.dir.join("aside");
    std::fs::rename(&resolved.dir, &aside).unwrap();
    std::thread::scope(|s| {
        s.spawn(|| {
            std::thread::sleep(Duration::from_millis(100));
            std::fs::rename(&aside, &resolved.dir).unwrap();
        });
        let warnings = check_installed(&resolved, scratch.options(&[&site], &key));
        assert_eq!(warnings.unwrap(), Vec::<String>::new());
    });
}

/// The same of a build a lock pins: it is installed again by the pin, once, and
/// offline there is nothing to install it from.
#[test]
fn a_frozen_fetch_installs_a_build_that_was_taken_away() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, other, name) = (Key::new(1), Key::new(2), "frozen-taken-away");
    let build = Build::new(name, "26.8.1.1", "20260801.000001");
    let planted = b"what the lost entry held";
    // How an entry is lost, and how often.
    for (what, times) in [("gone", 1), ("another signer's", 1), ("gone", 2)] {
        let site = std::sync::Arc::new(registry(&build, &key));
        let scratch = Scratch::new(name);
        let options = |frozen: bool| Options {
            lock_path: Some(scratch.dir.join("chtypes.lock")),
            lock_write: !frozen,
            frozen,
            // A pin takes no unsigned build, whatever the call allows.
            allow_unsigned: frozen,
            ..scratch.options(&[&site], &key)
        };
        let dir = ensure("26.8", options(false)).unwrap().dir;
        std::fs::write(dir.join("marker"), planted).unwrap();
        let lose = {
            let (build, other, root) = (build.clone(), other.id.clone(), scratch.root());
            move || {
                if what == "gone" {
                    std::fs::remove_dir_all(build.entry(&root)).unwrap();
                } else {
                    build.plant(&root, &other, planted);
                }
            }
        };
        site.before(&api(&build), lose.clone());
        let layer = format!("blobs/{}", build.layer);
        if times == 2 {
            // Another installer is first at the second try too.
            let (again, theirs) = (site.clone(), build.clone());
            let (root, id) = (scratch.root(), key.id.clone());
            site.before(&layer, move || {
                theirs.plant(&root, &id, &theirs.library);
                again.before(&api(&theirs), lose);
            });
        }
        site.requests();
        let got = ensure("26.8", options(true));
        let asked = site.requests();
        assert_eq!(asked.iter().filter(|r| **r == layer).count(), 1, "{what}");
        if times == 2 {
            let err = got.expect_err("lost twice");
            assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_MISSING"), "{err}");
            let err = ensure(
                "26.8",
                Options {
                    offline: true,
                    ..options(true)
                },
            )
            .expect_err("nothing is installed");
            assert_eq!(err.code(), Some("CHTYPES_ARTIFACT_MISSING"), "{err}");
            continue;
        }
        let got = got.expect(what);
        assert_eq!(got.digests.manifest, build.manifest, "{what}");
        assert_eq!(got.signed_by, key.id, "{what}");
        assert!(!got.already_installed && got.warnings.is_empty(), "{got:?}");
        assert_eq!(std::fs::read(&got.library_path).unwrap(), build.library);
        assert!(!dir.join("marker").exists(), "{what}");
        // The pinned bundle is read again, and the listing before the layer.
        assert_eq!(asked.iter().filter(|r| **r == api(&build)).count(), 2);
    }
}

/// A revocation that verifies counts whatever stands beside it: one no base
/// serves, listed before it or after it, neither hides it nor is reported in its
/// place, in a fetch and in the check of an installed build.
#[test]
fn a_revocation_that_is_not_served_hides_no_verified_one() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "unread-beside");
    for (first, build_id) in [(true, "20260801.000021"), (false, "20260801.000022")] {
        let build = Build::new(name, "26.8.1.1", build_id);
        let another = Build::new(name, "26.8.1.2", build_id);
        let site = Site::start();
        let of = constants::REVOCATION_ARTIFACT_TYPE;
        let (unread, verified) = (another.revocation(&key), build.revocation(&key));
        let mut listed = vec![(of, unread.clone()), (of, verified)];
        if !first {
            listed.reverse();
        }
        listed.push((constants::MEDIA_TYPE_BUNDLE, build.signature(&key)));
        site.publish_with(&build, &listed);
        site.tag("26.8", &[&build]);
        site.fail(&format!("blobs/{}", digest(&unread)), 503);
        let (scratch, resolved) = installed(name, &build, &key);
        for strict in [false, true] {
            let options = || Options {
                require_revocation_check: strict,
                ..scratch.options(&[&site], &key)
            };
            let what = format!("listed first {first}, strict {strict}");
            let err = check_installed(&resolved, options()).expect_err(&what);
            assert_eq!(
                err.code(),
                Some("CHTYPES_ARTIFACT_REVOKED"),
                "{what}: {err}"
            );
            let fresh = Scratch::new(name);
            let options = Options {
                require_revocation_check: strict,
                ..fresh.options(&[&site], &key)
            };
            let err = ensure("26.8", options).expect_err(&what);
            assert_eq!(
                err.code(),
                Some("CHTYPES_ARTIFACT_REVOKED"),
                "{what}: {err}"
            );
        }
    }
}

/// What a loopback server does with a request: its target, and its connection.
type Answering = Box<dyn Fn(&str, TcpStream) + Send>;

/// A loopback registry in front of `site`: it sends every request on, and answers
/// `path` with a login whose token server never answers. Its base, how often the
/// token server was asked, and the two servers, which answer as long as they are
/// held.
fn behind_a_login(site: &Site, path: &str) -> (String, Arc<AtomicUsize>, [Loopback; 2]) {
    let serve = |answer: Answering| {
        Loopback::start(move |mut stream| {
            let (mut head, mut byte) = (Vec::new(), [0u8; 1]);
            while !head.ends_with(b"\r\n\r\n") && matches!(stream.read(&mut byte), Ok(1)) {
                head.push(byte[0]);
            }
            let head = String::from_utf8_lossy(&head).into_owned();
            answer(head.split(' ').nth(1).unwrap_or(""), stream);
        })
    };
    let asked = Arc::new(AtomicUsize::new(0));
    let (count, held) = (asked.clone(), Mutex::new(Vec::new()));
    let realm = serve(Box::new(move |_, stream| {
        count.fetch_add(1, Ordering::SeqCst);
        held.lock().unwrap().push(stream);
    }));
    let at = realm.address;
    let origin = site.base.strip_suffix("/chtypes/v2").unwrap().to_string();
    let path = format!("/{path}");
    let front = serve(Box::new(move |target, mut stream| {
        let head = if target.ends_with(&path) {
            format!("401 Unauthorized\r\nWWW-Authenticate: Bearer realm=\"http://{at}/t\"")
        } else {
            format!("307 Temporary Redirect\r\nLocation: {origin}{target}")
        };
        let end = "Content-Length: 0\r\nConnection: close";
        let _ = write!(stream, "HTTP/1.1 {head}\r\n{end}\r\n\r\n");
    }));
    let base = format!("http://{}/chtypes/v2", front.address);
    (base, asked, [realm, front])
}

/// What `start` makes, at an address where this process remembers no deadline, which
/// is what `remembered` says of it. The servers at other addresses last meanwhile,
/// so that the system gives another one each time.
fn at_a_new_address<S>(start: impl Fn() -> S, remembered: impl Fn(&S) -> bool) -> S {
    let mut passed_over = Vec::new();
    while passed_over.len() < 50 {
        let server = start();
        if !remembered(&server) {
            return server;
        }
        passed_over.push(server);
    }
    panic!(
        "this test cannot begin: a check of this process ran into its deadline at each of the \
         {} addresses the system gave, so none would be made there",
        passed_over.len()
    );
}

/// A deadline that ends at any request of a check is reported as the deadline:
/// at the listing, at the manifest of a revocation and at its bundle, whether the
/// server stalls or its token server does. It is never a build that is not
/// trusted. No other call of the fetch layer has a deadline or a cancel.
///
/// Every round has to make its check. A call that does not require one makes none
/// at an address where a check ran into its deadline a short time ago (above), and
/// the system gives an address again once its server is gone. So the servers of all
/// rounds last until the end, and each round's address is one where this process
/// remembers no deadline.
#[test]
fn a_deadline_at_any_request_of_a_check_is_the_deadline() {
    let _v2 = channel::use_prod_v2_for_tests();
    let _serial = alone();
    let (key, name) = (Key::new(1), "deadline-anywhere");
    let limit = Duration::from_millis(300);
    let _limit = use_check_deadline_for_tests(limit);
    let (mut sites, mut logins) = (Vec::new(), Vec::new());
    let _forget = ForgetDeadlines;
    for (n, at) in ["listing", "manifest", "bundle"].into_iter().enumerate() {
        for login in [false, true] {
            for strict in [false, true] {
                let what = format!("{at}, login {login}, strict {strict}");
                let id = format!("20260801.1{n}{}{}", u8::from(login), u8::from(strict));
                let build = Build::new(name, "26.8.1.1", &id);
                let (scratch, resolved) = installed(name, &build, &key);
                let at_base = |base: &str| Options {
                    bases: Some(vec![base.to_string()]),
                    require_revocation_check: strict,
                    ..scratch.options(&[], &key)
                };
                let remembered = |base: &str| {
                    let res = resources(&mut at_base(base)).unwrap();
                    remembers_a_deadline_for_tests(&res)
                };
                let site = at_a_new_address(Site::start, |site| remembered(&site.base));
                let revocation = build.revocation(&key);
                let digests = site.publish_with(
                    &build,
                    &[
                        (constants::MEDIA_TYPE_BUNDLE, build.signature(&key)),
                        (constants::REVOCATION_ARTIFACT_TYPE, revocation.clone()),
                    ],
                );
                let path = match at {
                    "listing" => api(&build),
                    "manifest" => format!("manifests/{}", digests[1]),
                    _ => format!("blobs/{}", digest(&revocation)),
                };
                let mut asked = None;
                let base = if login {
                    let (base, count, servers) = at_a_new_address(
                        || behind_a_login(&site, &path),
                        |login| remembered(&login.0),
                    );
                    asked = Some(count);
                    logins.push(servers);
                    base
                } else {
                    site.before(&path, || std::thread::sleep(Duration::from_millis(1500)));
                    site.base.clone()
                };
                let options = at_base(&base);
                let started = Instant::now();
                let got = check_installed(&resolved, options);
                let took = started.elapsed();
                assert!(took >= limit && took < 4 * limit, "{what}: {took:?}");
                let late = "the check passed its 0.3s deadline: ";
                if strict {
                    let err = got.expect_err(&what);
                    assert_eq!(
                        err.code(),
                        Some("CHTYPES_SOURCE_UNREACHABLE"),
                        "{what}: {err}"
                    );
                    assert!(err.to_string().contains(late), "{what}: {err}");
                } else {
                    assert_not_checked(&got.expect(&what), &build, late);
                }
                if let Some(asked) = asked {
                    assert_eq!(asked.load(Ordering::SeqCst), 1, "{what}");
                }
                // What the round's address was chosen by does know of a deadline.
                assert!(remembered(&base), "{what}: the deadline is not remembered");
                sites.push(site);
            }
        }
    }
}

/// A deadline that ends at any request of a signature lookup, a build's or a
/// goldens document's, is the transport's error: never a build or a document that
/// is not trusted, and never one that is taken unsigned. The caller of these two
/// lookups gives the deadline.
#[test]
fn a_deadline_in_a_signature_lookup_is_the_deadline() {
    let _v2 = channel::use_prod_v2_for_tests();
    let key = Key::new(1);
    let trust = [TrustedKey::from_hex(&key.hex).unwrap()];
    let limit = Duration::from_millis(300);
    let build = Build::new("deadline-lookup", "26.8.1.1", "20260801.000031");
    for goldens in [false, true] {
        let steps: &[&str] = if goldens {
            &[
                "listed", "document", "content", "listing", "manifest", "bundle",
            ]
        } else {
            &["listing", "manifest", "bundle"]
        };
        for at in steps {
            for login in [false, true] {
                for allow_unsigned in [false, true] {
                    let what = format!(
                        "{at}, goldens {goldens}, login {login}, unsigned {allow_unsigned}"
                    );
                    let site = Site::start();
                    site.publish(&build, &[&key]);
                    let content = br#"{"cases":[]}"#;
                    let listed = site.document(
                        &build.manifest,
                        constants::GOLDENS_ARTIFACT_TYPE,
                        constants::GOLDENS_ARTIFACT_TYPE,
                        content,
                    );
                    site.list(&build.manifest, std::slice::from_ref(&listed));
                    let document = listed["digest"].as_str().unwrap().to_string();
                    let subject = if goldens { &document } else { &build.manifest };
                    let signature = if goldens {
                        key.bundle(&json!({
                            "_type": constants::STATEMENT_TYPE,
                            "subject": [{"name": "goldens", "digest": {"sha256": digest(content)[7..]}}],
                            "predicateType": constants::PREDICATE_TYPE_GOLDENS,
                            "predicate": {"revision": 1},
                        }))
                    } else {
                        build.signature(&key)
                    };
                    let bundles = [(constants::MEDIA_TYPE_BUNDLE, signature.clone())];
                    let signed = site.refer(subject, &bundles);
                    let path = match *at {
                        "listed" => api(&build),
                        "document" => format!("manifests/{document}"),
                        "content" => format!("blobs/{}", digest(content)),
                        "listing" => format!("referrers/{subject}"),
                        "manifest" => format!("manifests/{}", signed[0]),
                        _ => format!("blobs/{}", digest(&signature)),
                    };
                    let look = |base: &str, deadline: Option<Duration>| {
                        let (bases, auth) = ([base.to_string()], AuthConfig::default());
                        let client = Client::new();
                        let source = Source {
                            bases: &bases,
                            client: &client,
                            auth: &auth,
                            budget: Budget {
                                single: true,
                                deadline: deadline.map(|d| Instant::now() + d),
                            },
                        };
                        if goldens {
                            let of = &build.manifest;
                            return fetch_goldens(&source, of, &trust, allow_unsigned)
                                .map(|_| true);
                        }
                        artifact_statement(&source, subject, &trust, allow_unsigned)
                            .map(|found| found.signature.is_ok())
                    };
                    assert!(look(&site.base, None).expect(&what), "{what}");
                    let (base, _servers) = if login {
                        let (base, _, servers) = behind_a_login(&site, &path);
                        (base, Some(servers))
                    } else {
                        site.before(&path, || std::thread::sleep(Duration::from_millis(1500)));
                        (site.base.clone(), None)
                    };
                    let started = Instant::now();
                    let got = look(&base, Some(limit));
                    let took = started.elapsed();
                    assert!(took >= limit && took < 4 * limit, "{what}: {took:?}");
                    let err = got.expect_err(&what);
                    assert_eq!(
                        err.code(),
                        Some("CHTYPES_SOURCE_UNREACHABLE"),
                        "{what}: {err}"
                    );
                }
            }
        }
    }
}

/// Where a call looks for the revocations of a build.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Of {
    /// One it refuses, as no trusted key signed it.
    Untrusted,
    /// One it takes unsigned.
    Unsigned,
    /// The one a lock pins, installed already.
    WarmPin,
    /// One for another platform, which a lock is to pin.
    OtherPlatform,
}

/// A deadline that ends at any request of a lookup of revocations is the
/// transport's error, whichever build is looked at: never that the build is not
/// trusted, and never that nothing revokes it. The caller of each lookup gives
/// the deadline.
fn a_deadline_ends_the_lookup(of: Of) {
    let _v2 = channel::use_prod_v2_for_tests();
    let (key, other, name) = (Key::new(1), Key::new(2), "deadline-revocations");
    let limit = Duration::from_millis(300);
    let build = Build::new(name, "26.8.1.1", "20260801.000041");
    let signer = match of {
        Of::Untrusted | Of::Unsigned => &other,
        Of::WarmPin | Of::OtherPlatform => &key,
    };
    let revocation = build.revocation(&key);
    // Only the pin's listing is read by the lookup itself.
    let steps: &[&str] = match of {
        Of::WarmPin => &["listing", "manifest", "bundle"],
        _ => &["manifest", "bundle"],
    };
    let mut wrong = Vec::new();
    for at in steps {
        for login in [false, true] {
            let what = format!("{of:?}, {at}, login {login}");
            let site = Site::start();
            let bundles = [
                (constants::MEDIA_TYPE_BUNDLE, build.signature(signer)),
                (constants::REVOCATION_ARTIFACT_TYPE, revocation.clone()),
            ];
            let digests = site.publish_with(&build, &bundles);
            let path = match *at {
                "listing" => api(&build),
                "manifest" => format!("manifests/{}", digests[1]),
                _ => format!("blobs/{}", digest(&revocation)),
            };
            let scratch = Scratch::new(name);
            let mut options = scratch.options(&[&site], &key);
            options.require_revocation_check = true;
            let res = resources(&mut options).unwrap();
            let look = |base: &str, deadline: Option<Duration>| -> Result<()> {
                let bases = [base.to_string()];
                let source = |deadline: Option<Duration>| Source {
                    bases: &bases,
                    client: &res.client,
                    auth: &res.auth,
                    budget: Budget {
                        single: true,
                        deadline: deadline.map(|d| Instant::now() + d),
                    },
                };
                let trust = &res.trust;
                let unsigned = of == Of::Unsigned;
                let predicate = (!matches!(of, Of::Untrusted)).then_some(&build.predicate);
                let (manifest, layer) = (&build.manifest, &build.layer);
                let sub = Subject::of_statement(predicate, manifest, layer, PLATFORM, "26.8");
                if of == Of::WarmPin {
                    let out = revocation::check_listing(&source(deadline), trust, &sub)?;
                    return revocation::settle(&res, &sub, &out, false).map(|_| ());
                }
                let listing = artifact_statement(&source(None), manifest, trust, unsigned)?.listing;
                let source = source(deadline);
                match of {
                    Of::Untrusted => revocation::refuse_if_revoked(&res, &source, &sub, &listing),
                    Of::OtherPlatform => revocation_of_locked_platform(
                        &res,
                        &source,
                        &listing,
                        &build.predicate,
                        manifest,
                        layer,
                        PLATFORM,
                        "26.8",
                    )
                    .map(|_| ()),
                    _ => {
                        let out = revocation::check_read_listing(&source, trust, &sub, &listing)?;
                        revocation::settle(&res, &sub, &out, false).map(|_| ())
                    }
                }
            };
            let revoked = look(&site.base, None).expect_err(&what);
            assert_eq!(revoked.code(), Some("CHTYPES_ARTIFACT_REVOKED"), "{what}");
            let (base, _servers) = if login {
                let (base, _, servers) = behind_a_login(&site, &path);
                (base, Some(servers))
            } else {
                site.before(&path, || std::thread::sleep(Duration::from_millis(1500)));
                (site.base.clone(), None)
            };
            let started = Instant::now();
            let got = look(&base, Some(limit));
            let took = started.elapsed();
            assert!(took >= limit && took < 4 * limit, "{what}: {took:?}");
            match got {
                Err(e) if e.code() == Some("CHTYPES_SOURCE_UNREACHABLE") => {}
                got => wrong.push(format!("{what}: {got:?}")),
            }
        }
    }
    assert!(wrong.is_empty(), "{wrong:#?}");
}

#[test]
fn a_deadline_in_the_revocations_of_an_untrusted_build_is_the_deadline() {
    a_deadline_ends_the_lookup(Of::Untrusted);
}

#[test]
fn a_deadline_in_the_revocations_of_an_unsigned_build_is_the_deadline() {
    a_deadline_ends_the_lookup(Of::Unsigned);
}

#[test]
fn a_deadline_in_the_check_of_an_installed_pin_is_the_deadline() {
    a_deadline_ends_the_lookup(Of::WarmPin);
}

#[test]
fn a_deadline_in_the_check_of_a_locks_other_platform_is_the_deadline() {
    a_deadline_ends_the_lookup(Of::OtherPlatform);
}
