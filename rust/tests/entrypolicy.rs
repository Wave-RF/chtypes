//! The cache-entry rule (docs/guides/fetch-v1.md §1): an installed entry is
//! served to a call only if that call's own trust list holds the signer its
//! record names, or the call allows unsigned artifacts, with the unsigned
//! warning every time.
//!
//! Each test installs from the shared fetch fixtures through the fixture
//! server (scripts/fetch-v1/server.py), once under the v1 contract and once
//! under the production generation-2 channel. Without the corpus (a copy of
//! this crate alone) every test here skips, loudly. Nothing here sets an
//! environment variable.
//!
//! The fetch layer is not public API (see `src/ocifetch/mod.rs`), so this file
//! compiles it under its own crate root, as tests/prodv2channel.rs does.

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

use std::collections::BTreeMap;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::SystemTime;

use ocifetch::channel;
use ocifetch::constants;
use ocifetch::dsse::TrustedKey;
use ocifetch::ensure::{self, Options, Resolved};
use ocifetch::entrypolicy::entry_not_used;
use ocifetch::error::Error;
use ocifetch::layout;
use ocifetch::oci;
use ocifetch::resolve::resolve;
use serde_json::Value;

// The shared cases whose trees these tests install from: one build signed by
// the fixtures' test key, one signed by their other key, one with no signature.
const CASE_SIGNED: &str = "line-ok";
const SPELLING_SIGNED: &str = "26.8";
const CASE_OTHER: &str = "untrusted-key";
const SPELLING_OTHER: &str = "t-untrusted-key";
const CASE_UNSIGNED: &str = "no-bundle-allow-unsigned";
const SPELLING_UNSIGNED: &str = "t-no-bundle-allow-unsigned";
const PLATFORM: &str = "linux-arm64";

const NO_SIGNATURE: &str = "an entry installed without a signature was not used";
const NOT_TRUSTED: &str = "an entry whose signer this call does not trust was not used";

struct NoSleepClock;

impl ocifetch::http::Clock for NoSleepClock {
    fn now(&self) -> SystemTime {
        SystemTime::now()
    }
    fn sleep(&self, _seconds: f64) {}
}

struct Server(Child);

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

/// One run: a fixture server over one corpus, under one contract.
struct Rig {
    port: u16,
    tmp: PathBuf,
    test_hex: String,
    other_hex: String,
    test_id: String,
    other_id: String,
    dirs: AtomicUsize,
    _server: Server,
}

/// What one call asks for, beyond its case's base and the test key.
#[derive(Default, Clone)]
struct Ask {
    other_key: bool,
    allow_unsigned: bool,
    offline: bool,
    system_dirs: Vec<PathBuf>,
    lock_path: Option<PathBuf>,
    lock_write: bool,
    frozen: bool,
}

impl Rig {
    fn cache(&self) -> PathBuf {
        let n = self.dirs.fetch_add(1, Ordering::Relaxed);
        let d = self.tmp.join(format!("cache-{n}"));
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    /// A call against `case_id`'s tree that trusts the test key alone, or the
    /// other key alone with `ask.other_key`.
    fn options(&self, cache: &Path, case_id: &str, ask: &Ask) -> Options {
        Options {
            platform: Some(PLATFORM.to_string()),
            bases: Some(vec![format!(
                "http://127.0.0.1:{}/s-{case_id}/chtypes/v1",
                self.port
            )]),
            cache_dir: Some(cache.to_string_lossy().into_owned()),
            system_dirs: ask.system_dirs.clone(),
            offline: ask.offline,
            allow_unsigned: ask.allow_unsigned,
            lock_path: ask.lock_path.clone(),
            lock_write: ask.lock_write,
            frozen: ask.frozen,
            trusted_keys: Some(vec![if ask.other_key {
                self.other_hex.clone()
            } else {
                self.test_hex.clone()
            }]),
            clock: Some(Box::new(NoSleepClock)),
            ..Options::default()
        }
    }
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("the repository root")
        .to_path_buf()
}

fn read_hex(path: &Path) -> String {
    std::fs::read_to_string(path)
        .unwrap_or_else(|e| panic!("{}: {e}", path.display()))
        .trim()
        .to_string()
}

/// Runs `body` once under the v1 contract and once under the production
/// generation-2 channel, each against its own corpus; skips loudly when the
/// corpus is not beside this crate.
fn each_run(test: &str, body: impl Fn(&Rig)) {
    for (name, corpus) in [("v1", "fetch-v1"), ("v2", "fetch-v2")] {
        let fixtures = repo_root().join("tests").join("fixtures").join(corpus);
        let server = repo_root()
            .join("scripts")
            .join("fetch-v1")
            .join("server.py");
        if !fixtures.join("cases.json").is_file() || !server.is_file() {
            eprintln!(
                "SKIPPED (loudly): {test} [{name}]: the shared fetch fixtures ({}) or {} are not beside this crate; nothing was exercised",
                fixtures.display(),
                server.display()
            );
            continue;
        }
        let _guard = if name == "v1" {
            channel::use_fetch_v1_for_tests()
        } else {
            channel::use_prod_v2_for_tests()
        };
        assert_eq!(channel::active().name, name);
        let mut child = Command::new("python3")
            .arg(&server)
            .arg("--fixtures")
            .arg(&fixtures)
            .arg("--port")
            .arg("0")
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()
            .expect("starting the fixture server");
        let mut reader = BufReader::new(child.stdout.take().expect("the server's stdout"));
        let server = Server(child);
        let mut line = String::new();
        reader
            .read_line(&mut line)
            .expect("the server's first line");
        let fields: Vec<&str> = line.split_whitespace().collect();
        assert!(
            fields.len() == 3 && fields[0] == "LISTENING",
            "server.py printed {line:?}"
        );
        let port: u16 = fields[1].parse().expect("a port number");
        std::thread::spawn(move || {
            let _ = std::io::copy(&mut reader, &mut std::io::sink());
        });
        let tmp =
            std::env::temp_dir().join(format!("entrypolicy-{test}-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let test_hex = read_hex(&fixtures.join("test-key").join("public.hex"));
        let other_hex = read_hex(&fixtures.join("other-key").join("public.hex"));
        let keyid = |hex: &str| TrustedKey::from_hex(hex).expect("a key").keyid;
        let rig = Rig {
            port,
            tmp: tmp.clone(),
            test_id: keyid(&test_hex),
            other_id: keyid(&other_hex),
            test_hex,
            other_hex,
            dirs: AtomicUsize::new(0),
            _server: server,
        };
        body(&rig);
        drop(rig);
        let _ = std::fs::remove_dir_all(&tmp);
    }
}

fn fetch(spelling: &str, options: Options) -> Result<Resolved, Error> {
    ensure::reset_revocation_memo_for_tests();
    ensure::ensure(spelling, options)
}

fn installed(spelling: &str, options: Options) -> Result<Option<Resolved>, Error> {
    ensure::reset_revocation_memo_for_tests();
    ensure::resolve_installed(spelling, PLATFORM, options)
}

fn check(resolved: &Resolved, options: Options) -> Result<Vec<String>, Error> {
    ensure::reset_revocation_memo_for_tests();
    ensure::check_installed(resolved, options)
}

/// Every file under `entry`, by relative path, as its sha256.
fn entry_files(entry: &Path) -> BTreeMap<String, String> {
    fn walk(base: &Path, dir: &Path, out: &mut BTreeMap<String, String>) {
        for e in std::fs::read_dir(dir).unwrap() {
            let e = e.unwrap();
            let p = e.path();
            if e.file_type().unwrap().is_dir() {
                walk(base, &p, out);
            } else {
                let rel = p.strip_prefix(base).unwrap().to_string_lossy().into_owned();
                out.insert(rel, oci::sha256_hex(&std::fs::read(&p).unwrap()));
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(entry, entry, &mut out);
    assert!(
        !out.is_empty(),
        "the entry {} holds no file",
        entry.display()
    );
    out
}

fn sha(path: &Path) -> String {
    oci::sha256_hex(&std::fs::read(path).unwrap())
}

/// Changes the record of the entry at `entry` in place.
fn rewrite_record(entry: &Path, change: impl FnOnce(&mut Value)) {
    let path = entry.join(constants::CACHE_VERIFIED_RECORD);
    let mut doc: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    change(&mut doc);
    std::fs::write(&path, serde_json::to_vec(&doc).unwrap()).unwrap();
    assert!(
        layout::read_verified(entry).unwrap().is_some(),
        "the rewritten record is not readable"
    );
}

fn record_signer(entry: &Path) -> String {
    layout::read_verified(entry)
        .unwrap()
        .expect("a record")
        .signed_by
}

/// Fails unless `got` is CHTYPES_ARTIFACT_UNTRUSTED; with `detail` it must
/// also be a passed-over entry's, naming that kind.
fn want_untrusted<T: std::fmt::Debug>(what: &str, got: Result<T, Error>, detail: &str) {
    match got {
        Err(e @ Error::ArtifactUntrusted(_)) => {
            if !detail.is_empty() {
                assert!(
                    entry_not_used(&e) && e.to_string().contains(detail),
                    "{what} = {e}; want the entry reported as not used, with {detail:?}"
                );
            }
        }
        other => panic!("{what} = {other:?}; want CHTYPES_ARTIFACT_UNTRUSTED"),
    }
}

fn one_unsigned_warning(what: &str, warnings: &[String]) {
    let n = warnings
        .iter()
        .filter(|w| *w == constants::WARNING_UNSIGNED)
        .count();
    assert_eq!(
        n, 1,
        "{what} carries the unsigned warning {n} time(s), want 1: {warnings:?}"
    );
}

/// Fails unless `got` is a serve under the unsigned allowance: no signer
/// named, and the unsigned warning exactly once.
fn want_unsigned_serve(what: &str, got: Result<Resolved, Error>) -> Resolved {
    let resolved = got.unwrap_or_else(|e| panic!("{what} = {e}; want the entry served"));
    one_unsigned_warning(what, &resolved.warnings);
    assert_eq!(resolved.signed_by, "", "{what} names a signer; want none");
    resolved
}

fn some(what: &str, got: Result<Option<Resolved>, Error>) -> Result<Resolved, Error> {
    got.map(|r| r.unwrap_or_else(|| panic!("{what}: nothing installed answers")))
}

/// An entry installed without a signature is refused by a call that does not
/// allow unsigned artifacts, online, offline, in resolve_installed, in
/// check_installed and in an offline resolve, and is left as it was; a call
/// that allows them is served it with the unsigned warning every time.
#[test]
fn an_entry_with_no_signer() {
    each_run("an_entry_with_no_signer", |rig| {
        let cache = rig.cache();
        let strict = Ask::default();
        let allowing = Ask {
            allow_unsigned: true,
            ..Ask::default()
        };
        let offline = |a: &Ask| Ask {
            offline: true,
            ..a.clone()
        };
        let o = |a: &Ask| rig.options(&cache, CASE_UNSIGNED, a);

        let first = want_unsigned_serve(
            "the unsigned install",
            fetch(SPELLING_UNSIGNED, o(&allowing)),
        );
        assert_eq!(record_signer(&first.dir), "");
        let version = first.version.clone();
        let before = entry_files(&first.dir);

        want_untrusted(
            "online, unsigned not allowed",
            fetch(SPELLING_UNSIGNED, o(&strict)),
            "",
        );
        want_untrusted(
            "offline, unsigned not allowed",
            fetch(&version, o(&offline(&strict))),
            NO_SIGNATURE,
        );
        want_untrusted(
            "resolve_installed, unsigned not allowed",
            installed(&version, o(&strict)),
            NO_SIGNATURE,
        );
        want_untrusted(
            "check_installed, unsigned not allowed",
            check(&first, o(&strict)),
            NO_SIGNATURE,
        );
        want_untrusted(
            "resolve offline, unsigned not allowed",
            resolve(&version, o(&offline(&strict))),
            NO_SIGNATURE,
        );
        assert_eq!(
            entry_files(&first.dir),
            before,
            "the refused entry changed on disk"
        );

        // Served under the allowance, with the warning on every serve.
        for i in 1..=2 {
            let served = want_unsigned_serve(
                &format!("online serve {i}"),
                fetch(SPELLING_UNSIGNED, o(&allowing)),
            );
            assert!(served.already_installed && served.dir == first.dir);
            want_unsigned_serve(
                &format!("offline serve {i}"),
                fetch(&version, o(&offline(&allowing))),
            );
            let served = want_unsigned_serve(
                &format!("resolve_installed serve {i}"),
                some("resolve_installed", installed(&version, o(&allowing))),
            );
            one_unsigned_warning(
                &format!("check_installed serve {i}"),
                &check(&served, o(&allowing)).expect("check_installed"),
            );
            let (_, warnings) = resolve(&version, o(&offline(&allowing))).expect("resolve offline");
            one_unsigned_warning(&format!("resolve offline serve {i}"), &warnings);
        }
        assert_eq!(
            entry_files(&first.dir),
            before,
            "the entry served under the allowance changed on disk"
        );
    });
}

/// An entry whose record names a signer outside the call's trust list is the
/// same case as one with no signer. The same entry is served, with no
/// warning, to a call that trusts that signer.
#[test]
fn an_entry_with_a_signer_the_call_does_not_trust() {
    each_run("an_entry_with_a_signer_the_call_does_not_trust", |rig| {
        let cache = rig.cache();
        let trusts_test = Ask::default();
        let trusts_other = Ask {
            other_key: true,
            ..Ask::default()
        };
        let offline = |a: &Ask| Ask {
            offline: true,
            ..a.clone()
        };
        let o = |a: &Ask| rig.options(&cache, CASE_OTHER, a);

        let first = fetch(SPELLING_OTHER, o(&trusts_other)).expect("the install");
        assert_eq!(first.signed_by, rig.other_id);
        assert!(first.warnings.is_empty(), "{:?}", first.warnings);
        let version = first.version.clone();
        let before = entry_files(&first.dir);

        want_untrusted(
            "online, signer not trusted",
            fetch(SPELLING_OTHER, o(&trusts_test)),
            "",
        );
        want_untrusted(
            "offline, signer not trusted",
            fetch(&version, o(&offline(&trusts_test))),
            NOT_TRUSTED,
        );
        want_untrusted(
            "resolve_installed, signer not trusted",
            installed(&version, o(&trusts_test)),
            NOT_TRUSTED,
        );
        want_untrusted(
            "check_installed, signer not trusted",
            check(&first, o(&trusts_test)),
            NOT_TRUSTED,
        );
        assert_eq!(
            entry_files(&first.dir),
            before,
            "the refused entry changed on disk"
        );

        // The control: a call that trusts the recorded signer is served it.
        let served = [
            ("online", fetch(SPELLING_OTHER, o(&trusts_other))),
            ("offline", fetch(&version, o(&offline(&trusts_other)))),
            (
                "resolve_installed",
                some("resolve_installed", installed(&version, o(&trusts_other))),
            ),
        ];
        for (what, got) in served {
            let got = got.unwrap_or_else(|e| panic!("{what} = {e}"));
            assert_eq!(
                (
                    got.already_installed,
                    &got.dir,
                    got.signed_by.as_str(),
                    got.warnings.len()
                ),
                (true, &first.dir, rig.other_id.as_str(), 0),
                "{what}: {:?}",
                got.warnings
            );
        }
        let warnings = check(&first, o(&trusts_other)).expect("check_installed");
        assert!(
            !warnings.iter().any(|w| w == constants::WARNING_UNSIGNED),
            "{warnings:?}"
        );

        // A call that allows unsigned artifacts is served it as an unsigned one.
        let allowing = Ask {
            allow_unsigned: true,
            ..Ask::default()
        };
        want_unsigned_serve(
            "online, signer not trusted, unsigned allowed",
            fetch(SPELLING_OTHER, o(&allowing)),
        );
        want_unsigned_serve(
            "resolve_installed, signer not trusted, unsigned allowed",
            some("resolve_installed", installed(&version, o(&allowing))),
        );
        assert_eq!(
            entry_files(&first.dir),
            before,
            "the entry served under the allowance changed on disk"
        );
    });
}

/// Online, an entry with no signer counts as not installed. When a signature
/// verifies under the call's trust list, the build is installed again from a
/// layer checked against the signed subject, so the record names the signer
/// for exactly that content. The entry planted here holds other library
/// bytes: they must never end up recorded as signed.
#[test]
fn a_signer_is_recorded_only_for_checked_content() {
    each_run("a_signer_is_recorded_only_for_checked_content", |rig| {
        let cache = rig.cache();
        let o = |a: &Ask| rig.options(&cache, CASE_SIGNED, a);

        let first = fetch(SPELLING_SIGNED, o(&Ask::default())).expect("the install");
        assert_eq!(first.signed_by, rig.test_id);
        let signed_sha = sha(&first.library_path);
        let signed_bundle = first.digests.bundle.clone();

        // Plant: the same entry, with no signer and other library bytes.
        let planted: &[u8] = b"library bytes the signed statement does not cover";
        let planted_sha = oci::sha256_hex(planted);
        std::fs::write(&first.library_path, planted).unwrap();
        rewrite_record(&first.dir, |doc| {
            doc["signed_by"] = Value::Null;
            doc["digests"]["bundle"] = Value::Null;
            doc["digests"]["bundle_manifest"] = Value::Null;
            doc["library_sha256"] = Value::from(planted_sha.clone());
            doc["library_bytes"] = Value::from(planted.len());
        });
        assert_ne!(planted_sha, signed_sha);
        assert_eq!(sha(&first.library_path), planted_sha);
        assert_eq!(
            record_signer(&first.dir),
            "",
            "the plant did not change the entry"
        );

        let resolved = fetch(SPELLING_SIGNED, o(&Ask::default())).expect("the second call");
        assert_eq!(
            (
                resolved.signed_by.as_str(),
                &resolved.digests.bundle,
                resolved.warnings.len()
            ),
            (rig.test_id.as_str(), &signed_bundle, 0),
            "{:?}",
            resolved.warnings
        );
        let record = layout::read_verified(&resolved.dir)
            .unwrap()
            .expect("a record");
        let on_disk = sha(&resolved.library_path);
        eprintln!(
            "after the call: record signed_by {:?}, record library_sha256 {}, library on disk {on_disk} (signed {signed_sha}, planted {planted_sha})",
            record.signed_by, record.library_sha256
        );
        assert_eq!(record.signed_by, rig.test_id);
        assert!(
            on_disk == signed_sha && record.library_sha256 == signed_sha,
            "the record names a signer for content that is not the signed library: on disk {on_disk}, recorded {}, signed {signed_sha}",
            record.library_sha256
        );

        // The entry is now one the call trusts: served offline with no warning.
        let again = fetch(
            &first.version,
            o(&Ask {
                offline: true,
                ..Ask::default()
            }),
        )
        .expect("the offline call");
        assert_eq!(
            (
                again.signed_by.as_str(),
                again.warnings.len(),
                sha(&again.library_path)
            ),
            (rig.test_id.as_str(), 0, signed_sha)
        );
    });
}

/// The newer-installed substitution keeps only an entry the call's policy
/// serves.
#[test]
fn a_newer_installed_entry_counts_only_when_served() {
    each_run("a_newer_installed_entry_counts_only_when_served", |rig| {
        let cache = rig.cache();
        let o = |a: &Ask| rig.options(&cache, CASE_SIGNED, a);
        let first = fetch(SPELLING_SIGNED, o(&Ask::default())).expect("the install");

        // A newer build of the same line, installed without a signature.
        let newer = oci::sha256_hex(b"a newer build of the line, installed without a signature");
        let newer_dir = first.dir.parent().unwrap().join(&newer);
        for (rel, _) in entry_files(&first.dir) {
            let to = newer_dir.join(&rel);
            std::fs::create_dir_all(to.parent().unwrap()).unwrap();
            std::fs::copy(first.dir.join(&rel), &to).unwrap();
        }
        rewrite_record(&newer_dir, |doc| {
            doc["signed_by"] = Value::Null;
            doc["digests"]["manifest"] = Value::from(format!("sha256:{newer}"));
            doc["digests"]["bundle"] = Value::Null;
            doc["digests"]["bundle_manifest"] = Value::Null;
            doc["build"] = Value::from("99990101.000000");
            doc["predicate"]["build"] = Value::from("99990101.000000");
        });

        let resolved = fetch(SPELLING_SIGNED, o(&Ask::default())).expect("the call");
        assert_eq!(resolved.dir, first.dir);
        assert!(resolved.warnings.is_empty(), "{:?}", resolved.warnings);
        let resolved = fetch(
            SPELLING_SIGNED,
            o(&Ask {
                allow_unsigned: true,
                ..Ask::default()
            }),
        )
        .expect("the call under the allowance");
        assert_eq!(resolved.dir, newer_dir);
        one_unsigned_warning(
            "the newer build kept under the allowance",
            &resolved.warnings,
        );
    });
}

/// An entry the lock pins is served to a frozen call only under that call's
/// policy. Offline it is refused; online the pinned bundle is verified and
/// the build installed again. A lock pins a signed bundle, so the unsigned
/// allowance never applies: offline the entry is still refused, and online a
/// pinned bundle that does not verify under the call's trust list is
/// CHTYPES_ARTIFACT_UNTRUSTED.
#[test]
fn a_frozen_install_under_policy() {
    each_run("a_frozen_install_under_policy", |rig| {
        let cache = rig.cache();
        let lock = rig.tmp.join("chtypes.lock");
        let pinned = Ask {
            lock_path: Some(lock.clone()),
            ..Ask::default()
        };
        let o = |a: &Ask| rig.options(&cache, CASE_SIGNED, a);

        let first = fetch(
            SPELLING_SIGNED,
            o(&Ask {
                lock_write: true,
                ..pinned.clone()
            }),
        )
        .expect("the install that writes the lock");
        let signed_sha = sha(&first.library_path);
        let frozen = Ask {
            frozen: true,
            ..pinned
        };

        // Online, a call that trusts only the other key: the pinned bundle
        // does not verify, and allowing unsigned artifacts does not help,
        // whether the pinned entry is installed or the cache is empty.
        let signed = entry_files(&first.dir);
        let other_allowing = Ask {
            other_key: true,
            allow_unsigned: true,
            ..frozen.clone()
        };
        want_untrusted(
            "frozen online, the pinned bundle not verifying, unsigned allowed",
            fetch(SPELLING_SIGNED, o(&other_allowing)),
            "",
        );
        assert_eq!(
            entry_files(&first.dir),
            signed,
            "the pinned entry changed on disk"
        );
        want_untrusted(
            "frozen online into an empty cache, the pinned bundle not verifying, unsigned allowed",
            fetch(
                SPELLING_SIGNED,
                rig.options(&rig.cache(), CASE_SIGNED, &other_allowing),
            ),
            "",
        );

        // The pinned entry, as a call that trusted another key left it.
        let other_id = rig.other_id.clone();
        rewrite_record(&first.dir, |doc| doc["signed_by"] = Value::from(other_id));
        let before = entry_files(&first.dir);

        want_untrusted(
            "frozen and offline, signer not trusted",
            fetch(
                SPELLING_SIGNED,
                o(&Ask {
                    offline: true,
                    ..frozen.clone()
                }),
            ),
            NOT_TRUSTED,
        );
        assert_eq!(
            entry_files(&first.dir),
            before,
            "the refused entry changed on disk"
        );
        want_untrusted(
            "frozen and offline, unsigned allowed",
            fetch(
                SPELLING_SIGNED,
                o(&Ask {
                    offline: true,
                    allow_unsigned: true,
                    ..frozen.clone()
                }),
            ),
            NOT_TRUSTED,
        );
        assert_eq!(
            entry_files(&first.dir),
            before,
            "the refused entry changed on disk"
        );

        let resolved = fetch(SPELLING_SIGNED, o(&frozen)).expect("the frozen call");
        assert_eq!(
            (resolved.signed_by.as_str(), resolved.already_installed),
            (rig.test_id.as_str(), false)
        );
        assert_eq!(record_signer(&resolved.dir), rig.test_id);
        assert_eq!(sha(&resolved.library_path), signed_sha);
    });
}

/// A read-only system directory's records are under the same rule, and are
/// never written to.
#[test]
fn a_system_dir_entry_under_policy() {
    each_run("a_system_dir_entry_under_policy", |rig| {
        let seed = rig.cache();
        let first = want_unsigned_serve(
            "the unsigned install",
            fetch(
                SPELLING_UNSIGNED,
                rig.options(
                    &seed,
                    CASE_UNSIGNED,
                    &Ask {
                        allow_unsigned: true,
                        ..Ask::default()
                    },
                ),
            ),
        );
        let system = first
            .dir
            .ancestors()
            .nth(3)
            .expect("the layout root")
            .to_path_buf();
        let before = entry_files(&first.dir);
        let cache = rig.cache();
        let with_system = Ask {
            system_dirs: vec![system],
            ..Ask::default()
        };
        let o = |a: &Ask| rig.options(&cache, CASE_UNSIGNED, a);

        want_untrusted(
            "resolve_installed over a system directory",
            installed(&first.version, o(&with_system)),
            NO_SIGNATURE,
        );
        want_untrusted(
            "offline over a system directory",
            fetch(
                &first.version,
                o(&Ask {
                    offline: true,
                    ..with_system.clone()
                }),
            ),
            NO_SIGNATURE,
        );
        want_unsigned_serve(
            "resolve_installed over a system directory, unsigned allowed",
            some(
                "resolve_installed",
                installed(
                    &first.version,
                    o(&Ask {
                        allow_unsigned: true,
                        ..with_system.clone()
                    }),
                ),
            ),
        );
        assert_eq!(
            entry_files(&first.dir),
            before,
            "the system directory's entry changed on disk"
        );
    });
}
