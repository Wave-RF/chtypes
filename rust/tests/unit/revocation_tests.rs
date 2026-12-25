//! Unit tests of `src/ocifetch/revocation.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::revocation::tests`). The source sits under `tests/`, with the
//! rest of the test code, outside the published crate.

use std::collections::HashMap;

use super::super::trust;
use super::*;

/// The installed-build check, as an open makes it.
fn check(res: &Resources, resolved: &Resolved) -> Result<Vec<String>> {
    Ok(check_installed_once(res, resolved)??)
}

fn decode_hex(s: &str) -> Vec<u8> {
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).expect("hex"))
        .collect()
}

/// The table all four bindings read: one answer for every 410 body in it
/// (`tests/fixtures/revoked-410/cases.json`). Under the v1 contract every
/// 410 is a retired repository.
#[test]
fn gone_error_answers_the_shared_table() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/revoked-410/cases.json");
    let table: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&path).expect("read the shared table"))
            .expect("parse the shared table");
    let cases = table["cases"].as_array().expect("cases");
    assert!(!cases.is_empty(), "the revoked-410 table has no rows");
    const URL: &str = "https://registry.example/v2/chtypes/v2/manifests/26.13";
    let mut failures = Vec::new();
    let mut revoked_rows = 0;
    for case in cases {
        let name = case["name"].as_str().expect("name");
        let body = match (case["body_text"].as_str(), case["body_hex"].as_str()) {
            (Some(text), _) => text.as_bytes().to_vec(),
            (None, Some(hex)) => decode_hex(hex),
            (None, None) => panic!("{name}: neither body_text nor body_hex"),
        };
        let want_code = case["code"].as_str().expect("code");
        let err = gone_error(URL, 410, &body, true);
        if err.code() != Some(want_code) {
            failures.push(format!(
                "{name}: code {:?}, want {want_code}: {err}",
                err.code()
            ));
            continue;
        }
        if gone_error(URL, 410, &body, false).code() != Some("CHTYPES_SOURCE_RETIRED") {
            failures.push(format!(
                "{name}: with revocation off, not a retired repository"
            ));
        }
        let Error::ArtifactRevoked(rev) = &err else {
            continue;
        };
        revoked_rows += 1;
        let want = &case["revoked"];
        let want_message = format!(
            "{URL} answered 410 Gone: {}",
            want["text"].as_str().expect("text")
        );
        if rev.message() != want_message {
            failures.push(format!(
                "{name}: message\n got {:?}\nwant {want_message:?}",
                rev.message()
            ));
        }
        if rev.signed || !rev.manifest.is_empty() {
            failures.push(format!("{name}: want an unsigned revocation, got {rev:?}"));
        }
        let field = |a: &serde_json::Value, k: &str| a[k].as_str().unwrap_or("").to_string();
        let want_advisories: Vec<Advisory> = want["advisories"]
            .as_array()
            .expect("advisories")
            .iter()
            .map(|a| Advisory {
                id: field(a, "id"),
                url: field(a, "url"),
                class: field(a, "class"),
                summary: field(a, "summary"),
                build: field(a, "build"),
                superseded_by: field(a, "superseded_by"),
                revoked_at: String::new(),
            })
            .collect();
        if rev.advisories != want_advisories {
            failures.push(format!(
                "{name}: advisories\n got {:?}\nwant {want_advisories:?}",
                rev.advisories
            ));
        }
    }
    assert!(revoked_rows > 0, "the table has no revoked row");
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[test]
fn lone_surrogate_escapes_are_found_only_when_unpaired() {
    assert!(has_lone_surrogate_escape(br#""a\ud800b""#));
    assert!(has_lone_surrogate_escape(br#""\udc00""#));
    assert!(has_lone_surrogate_escape(br#""\ud800\u0041""#));
    assert!(!has_lone_surrogate_escape(br#""\ud83d\ude00""#));
    assert!(!has_lone_surrogate_escape(br#""plain \\ud800 text""#));
}

#[test]
fn advisory_parts_are_left_out_with_their_separators() {
    let a = Advisory {
        id: "GHSA-x".into(),
        url: "https://u".into(),
        class: "crash".into(),
        summary: "boom".into(),
        build: "20261001.000001".into(),
        superseded_by: "20261002.000001".into(),
        revoked_at: String::new(),
    };
    assert_eq!(
        advisory_text(&a),
        "GHSA-x https://u (crash) build 20261001.000001, superseded by build 20261002.000001: boom"
    );
    let only_summary = Advisory {
        summary: "just this".into(),
        ..Advisory::default()
    };
    assert_eq!(advisory_text(&only_summary), "just this");
    assert_eq!(
        revoked_410_text(&[], 0),
        "revoked, and the registry names no advisory"
    );
}

// ---- the installed-build check: the memo and the deadline ----------------
//
// What no conformance case reaches (docs/guides/fetch-v1.md, "Build-level
// revocation"): the in-process memo, and the 5 s deadline (shortened here).
// Each test checks a build of its own digest, so the process-wide memo never
// mixes two of them; the lock keeps the conformance suite's per-case reset
// out of the middle of one.

use std::io::{Read, Write};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use super::super::ensure::entry_trust_support::Loopback;
use super::super::http::{AuthConfig, Client, Clock};

/// A registry that answers every request 404, as a tree with no discovery,
/// and counts them. While `stall` is set it holds each request unanswered.
struct ListingServer {
    server: Loopback,
    requests: Arc<AtomicUsize>,
    stall: Arc<AtomicBool>,
}

impl ListingServer {
    fn start(stalled: bool) -> ListingServer {
        let requests = Arc::new(AtomicUsize::new(0));
        let stall = Arc::new(AtomicBool::new(stalled));
        let (n, hold) = (requests.clone(), stall.clone());
        let server = Loopback::start(move |mut sock| {
            let (n, hold) = (n.clone(), hold.clone());
            std::thread::spawn(move || {
                let mut buf = [0u8; 4096];
                if sock.read(&mut buf).unwrap_or(0) == 0 {
                    return;
                }
                n.fetch_add(1, Ordering::SeqCst);
                let started = Instant::now();
                while hold.load(Ordering::SeqCst) && started.elapsed().as_secs() < 10 {
                    std::thread::sleep(Duration::from_millis(20));
                }
                let _ = sock.write_all(
                    b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                );
            });
        });
        ListingServer {
            server,
            requests,
            stall,
        }
    }

    fn base(&self, path: &str) -> String {
        format!("http://{}{path}", self.server.address)
    }

    fn count(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }
}

/// A clock that records every sleep instead of sleeping.
struct RecordingClock(Arc<Mutex<Vec<f64>>>);

impl Clock for RecordingClock {
    fn now(&self) -> std::time::SystemTime {
        std::time::SystemTime::now()
    }

    fn sleep(&self, seconds: f64) {
        self.0.lock().unwrap().push(seconds);
    }
}

fn resources_for(root: &Path, bases: Vec<String>, strict: bool, client: Client) -> Resources {
    Resources {
        root: root.to_path_buf(),
        platform: "linux-arm64".to_string(),
        bases,
        system_dirs: Vec::new(),
        strict: false,
        client,
        auth: AuthConfig::default(),
        trust: Vec::new(),
        allow_unsigned: true,
        offline: false,
        allow_revoked: false,
        require_revocation_check: strict,
    }
}

/// Writes the record an install of `resolved` leaves in its directory.
fn record_install(resolved: &Resolved) {
    let record = layout::VerifiedRecord {
        platform: resolved.platform.clone(),
        version: resolved.version.clone(),
        build: resolved.build.clone(),
        channel: None,
        index_digest: None,
        manifest_digest: resolved.digests.manifest.clone(),
        layer_digest: resolved.digests.layer.clone(),
        bundle_digest: None,
        bundle_manifest_digest: None,
        signed_by: resolved.signed_by.clone(),
        library: "libchtypes.so".to_string(),
        library_sha256: "0".repeat(64),
        library_bytes: 0,
        predicate: resolved.predicate.clone(),
    };
    std::fs::write(
        resolved.dir.join(constants::CACHE_VERIFIED_RECORD),
        record.to_json_bytes().unwrap(),
    )
    .unwrap();
}

/// A build installed without a signature in a directory of its own, whose
/// manifest digest is `serial` (so no two tests share a memo key).
fn installed_build(root: &Path, serial: u64) -> Resolved {
    let manifest = format!("sha256:{serial:064x}");
    let dir = root.join(format!("entry-{serial}"));
    std::fs::create_dir_all(&dir).unwrap();
    let resolved = Resolved {
        abi_generation: 2,
        platform: "linux-arm64".to_string(),
        request: "26.13".to_string(),
        version: "26.13.1.1".to_string(),
        channel: None,
        build: "20261013.000001".to_string(),
        library_path: dir.join("libchtypes.so"),
        dir,
        digests: super::super::ensure::Digests {
            index: None,
            manifest,
            layer: format!("sha256:{:064x}", serial + 1),
            bundle: None,
            bundle_manifest: None,
        },
        predicate: serde_json::json!({
            "abi": 2, "os": "linux", "arch": "arm64",
            "clickhouse_version": "26.13.1.1", "build": "20261013.000001",
        }),
        signed_by: String::new(),
        source: String::new(),
        already_installed: true,
        // As the lookup that takes it leaves it.
        warnings: vec![constants::TEXT_WARNING_UNSIGNED.to_string()],
    };
    record_install(&resolved);
    resolved
}

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("revocation-test-{}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// A process keeps nothing of a check that could not be completed: each call
/// checks again, makes its own two requests (the referrers API, then the
/// fallback tag) and warns, and a call that requires the check is refused.
#[test]
fn a_status_that_was_not_checked_is_checked_again_by_every_call() {
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let root = scratch("once");
    let server = ListingServer::start(false);
    let build = installed_build(&root, 0x1001);
    let bases = vec![server.base("/chtypes/v2")];
    let lenient = resources_for(&root, bases.clone(), false, Client::new());
    let strict = resources_for(&root, bases, true, Client::new());

    let first = check(&lenient, &build).expect("a first check fails open");
    assert_eq!(first.len(), 1, "one not-checked warning: {first:?}");
    assert!(
        first[0].contains(&format!(
            "revocation status not checked for manifest {}",
            build.digests.manifest
        )),
        "{first:?}"
    );
    assert_eq!(
        server.count(),
        2,
        "one listing: the referrers API, then the fallback tag"
    );

    let second = check(&lenient, &build).expect("a second check fails open");
    assert_eq!(second, first, "the second call warns again");
    assert_eq!(server.count(), 4, "the second call checked again");

    let err = check(&strict, &build).expect_err("the check is required");
    assert!(
        matches!(&err, Error::SourceUnreachable(m) if m.contains("revocation status not checked")),
        "want SourceUnreachable naming the unchecked status, got {err:?}"
    );
    assert_eq!(server.count(), 6, "the strict call checked again");

    let after = check(&lenient, &build).expect("a lenient call after");
    assert_eq!(after, first, "a call after a refused one warns too");
    assert_eq!(server.count(), 8);
    let _ = std::fs::remove_dir_all(&root);
}

/// A registry that never answers costs the check its one deadline, not the
/// retry table's minutes; the call goes on with a warning that names the
/// deadline, and sleeps never. The deadline is shortened here; the
/// production one is `constants::REVOCATION_CHECK_S`.
#[test]
fn a_stalled_registry_costs_the_check_its_deadline() {
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    assert_eq!(constants::REVOCATION_CHECK_S, 5.0, "the record says 5 s");
    assert_eq!(check_deadline(), Duration::from_secs(5));
    DEADLINE_FOR_TESTS.with(|d| d.set(Some(Duration::from_millis(300))));
    let root = scratch("deadline");
    let server = ListingServer::start(true);
    let _forget = ForgetDeadlines;
    let build = installed_build(&root, 0x2001);
    let sleeps = Arc::new(Mutex::new(Vec::new()));
    let res = resources_for(
        &root,
        vec![
            server.base("/chtypes/v2"),
            server.base("/mirror/chtypes/v2"),
        ],
        false,
        Client::with_clock(Box::new(RecordingClock(sleeps.clone()))),
    );

    let started = Instant::now();
    let result = check(&res, &build);
    let elapsed = started.elapsed();
    server.stall.store(false, Ordering::SeqCst);
    DEADLINE_FOR_TESTS.with(|d| d.set(None));

    let warnings = result.expect("a stalled registry fails open");
    assert_eq!(warnings.len(), 1, "one warning: {warnings:?}");
    assert!(
        warnings[0].contains("passed its"),
        "the warning names the deadline: {warnings:?}"
    );
    assert!(
        elapsed < Duration::from_secs(3),
        "the check took {elapsed:?}, far past its 300ms deadline"
    );
    assert!(
        sleeps.lock().unwrap().is_empty(),
        "the check slept {:?}: it has no backoff",
        sleeps.lock().unwrap()
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---- the shared revocation-statement table -------------------------------
//
// `tests/fixtures/revocation-statement/cases.json`, generated by the
// delivery side's registry tests and read by all four bindings: which signed
// revocation statements count (docs/guides/fetch-v1.md, "Build-level
// revocation", rule 5), and that the first verifying revocation in a listing
// wins. The statement rows call `verify_revocation`; the listing rows drive
// the real candidate loop (`check_listing`, then `check_installed_once`)
// against a local registry.

fn statement_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/revocation-statement")
}

fn read_json(path: &Path) -> serde_json::Value {
    serde_json::from_slice(&std::fs::read(path).unwrap_or_else(|e| panic!("{path:?}: {e}")))
        .unwrap_or_else(|e| panic!("{path:?}: {e}"))
}

fn sha256_digest(bytes: &[u8]) -> String {
    let sum = Sha256::digest(bytes);
    let hex: String = sum.iter().map(|b| format!("{b:02x}")).collect();
    format!("sha256:{hex}")
}

/// The six strings a verified revocation's one advisory carries, in the
/// table's order.
fn advisory_fields(rev: &Revocation) -> Vec<String> {
    assert_eq!(
        rev.advisories.len(),
        1,
        "a signed revocation has one advisory"
    );
    let a = &rev.advisories[0];
    vec![
        a.id.clone(),
        a.url.clone(),
        a.class.clone(),
        a.summary.clone(),
        a.superseded_by.clone(),
        a.revoked_at.clone(),
    ]
}

fn expected_fields(expect: &serde_json::Value) -> Vec<String> {
    [
        "id",
        "url",
        "class",
        "summary",
        "superseded_by",
        "revoked_at",
    ]
    .iter()
    .map(|k| {
        expect[*k]
            .as_str()
            .unwrap_or_else(|| panic!("expect_advisory.{k} is not a string"))
            .to_string()
    })
    .collect()
}

/// The table's trusted key, build and rows, or `None` after a LOUD skip when
/// the table is not beside this checkout.
fn statement_table() -> Option<(TrustedKey, serde_json::Value, serde_json::Value)> {
    let dir = statement_dir();
    if !dir.join("cases.json").is_file() {
        eprintln!(
            "SKIPPED: the shared revocation-statement table is not beside this checkout ({dir:?})"
        );
        return None;
    }
    let table = read_json(&dir.join("cases.json"));
    let build = read_json(&dir.join("build.predicate.json"));
    let key_hex = std::fs::read_to_string(dir.join("key.pub.hex")).expect("key.pub.hex");
    let key = TrustedKey::from_hex(&key_hex).expect("the fixture key");
    let cases = table["cases"].as_array().map_or(0, Vec::len);
    let listings = table["listings"].as_array().map_or(0, Vec::len);
    assert!(
        cases > 0 && listings > 0,
        "the revocation-statement table has {cases} cases and {listings} listings: the comparison would check nothing"
    );
    Some((key, table, build))
}

/// Every single-statement row through `verify_revocation`, under the fixture
/// key alone.
#[test]
fn revocation_statement_table_cases() {
    let Some((key, table, build)) = statement_table() else {
        return;
    };
    let sub = Subject::of_statement(
        Some(&build["predicate"]),
        build["manifest"].as_str().expect("manifest"),
        build["layer"].as_str().expect("layer"),
        "linux-amd64",
        "26.8",
    );
    let dir = statement_dir();
    let mut failures = Vec::new();
    let mut verified = 0;
    for case in table["cases"].as_array().expect("cases") {
        let name = case["name"].as_str().expect("name");
        let bundle = std::fs::read(dir.join(case["bundle"].as_str().expect("bundle")))
            .expect("a bundle file");
        let got = verify_revocation(&bundle, std::slice::from_ref(&key), &sub);
        match (case["expect"].as_str().expect("expect"), got) {
            ("verifies", Ok(rev)) => {
                verified += 1;
                let want = expected_fields(&case["expect_advisory"]);
                if advisory_fields(&rev) != want {
                    failures.push(format!(
                        "{name}: advisory {:?}, want {want:?}",
                        advisory_fields(&rev)
                    ));
                }
                let has_fix = !want[4].is_empty();
                let text = revoked_text(&sub, &rev);
                if text.contains("; superseded by build ") != has_fix {
                    failures.push(format!(
                        "{name}: message {text:?}: the \"superseded by build\" part must appear exactly when there is a fix"
                    ));
                }
            }
            ("verifies", Err(reason)) => {
                failures.push(format!("{name}: does not verify ({reason}), want it to"));
            }
            ("ignored", Ok(_)) => failures.push(format!("{name}: verifies, want it refused")),
            ("ignored", Err(reason)) => {
                if reason.reason.is_empty() {
                    failures.push(format!("{name}: refused with no reason"));
                }
            }
            (other, _) => panic!("{name}: unknown expectation {other:?}"),
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    assert!(
        verified > 0,
        "no row verifies: the comparison checked nothing"
    );
}

/// A registry that serves one build's referrers listing in order, each
/// referrer's manifest and its bundle. `served` maps a bundle file to the
/// manifest digest it is served under.
struct ReferrerRegistry {
    server: Loopback,
    served: HashMap<String, String>,
}

impl ReferrerRegistry {
    fn start(dir: &Path, subject_manifest: &str, referrers: &[String]) -> ReferrerRegistry {
        let mut objects: HashMap<String, Vec<u8>> = HashMap::new();
        let mut served = HashMap::new();
        // The listing must name a signature referrer, or the status is unread.
        let mut manifests = vec![serde_json::json!({
            "mediaType": constants::MEDIA_TYPE_MANIFEST,
            "digest": sha256_digest(b"signature"),
            "size": 9,
            "artifactType": constants::MEDIA_TYPE_BUNDLE,
        })];
        for name in referrers {
            let bundle = std::fs::read(dir.join(name)).expect("a bundle file");
            let layer = serde_json::json!({
                "mediaType": constants::MEDIA_TYPE_BUNDLE,
                "digest": sha256_digest(&bundle),
                "size": bundle.len(),
            });
            let body = serde_json::to_vec(&serde_json::json!({
                "schemaVersion": 2,
                "mediaType": constants::MEDIA_TYPE_MANIFEST,
                "artifactType": constants::REVOCATION_ARTIFACT_TYPE,
                "config": {
                    "mediaType": "application/vnd.oci.empty.v1+json",
                    "digest": sha256_digest(b"{}"),
                    "size": 2,
                },
                "layers": [layer.clone()],
            }))
            .unwrap();
            let digest = sha256_digest(&body);
            served.insert(name.clone(), digest.clone());
            manifests.push(serde_json::json!({
                "mediaType": constants::MEDIA_TYPE_MANIFEST,
                "digest": digest,
                "size": body.len(),
                "artifactType": constants::REVOCATION_ARTIFACT_TYPE,
            }));
            objects.insert(format!("/manifests/{digest}"), body);
            objects.insert(
                format!("/blobs/{}", layer["digest"].as_str().unwrap()),
                bundle,
            );
        }
        objects.insert(
            format!("/referrers/{subject_manifest}"),
            serde_json::to_vec(&serde_json::json!({
                "schemaVersion": 2,
                "mediaType": constants::MEDIA_TYPE_INDEX,
                "manifests": manifests,
            }))
            .unwrap(),
        );
        let objects = Arc::new(objects);
        let server = Loopback::start(move |mut sock| {
            let objects = Arc::clone(&objects);
            std::thread::spawn(move || {
                let mut buf = [0u8; 8192];
                let n = sock.read(&mut buf).unwrap_or(0);
                if n == 0 {
                    return;
                }
                let head = String::from_utf8_lossy(&buf[..n]).to_string();
                let path = head
                    .split_whitespace()
                    .nth(1)
                    .unwrap_or("")
                    .replace("%3A", ":")
                    .replace("%3a", ":");
                let found = objects
                    .iter()
                    .find(|(suffix, _)| path.ends_with(suffix.as_str()));
                match found {
                    Some((_, body)) => {
                        let _ = sock.write_all(
                                format!(
                                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                                    body.len()
                                )
                                .as_bytes(),
                            );
                        let _ = sock.write_all(body);
                    }
                    None => {
                        let _ = sock.write_all(
                                b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                            );
                    }
                }
            });
        });
        ReferrerRegistry { server, served }
    }

    fn base(&self) -> String {
        format!("http://{}/chtypes/v2", self.server.address)
    }
}

/// The warnings of one check, against the row: each `ignored` referrer is
/// named by one "does not verify and is ignored" warning, and nothing else
/// is warned about but a `dont_care` entry.
fn check_ignored_warnings(
    label: &str,
    row: &serde_json::Value,
    registry: &ReferrerRegistry,
    warnings: &[String],
    failures: &mut Vec<String>,
) {
    let digests = |key: &str| -> Vec<String> {
        row[key]
            .as_array()
            .map(|a| {
                a.iter()
                    .map(|f| registry.served[f.as_str().unwrap()].clone())
                    .collect()
            })
            .unwrap_or_default()
    };
    let (ignored, dont_care) = (digests("ignored"), digests("dont_care"));
    for d in &ignored {
        if !warnings
            .iter()
            .any(|w| w.contains(d.as_str()) && w.contains("does not verify and is ignored"))
        {
            failures.push(format!(
                "{label}: no warning names ignored referrer {d}: {warnings:?}"
            ));
        }
    }
    for w in warnings {
        let listed = ignored
            .iter()
            .chain(dont_care.iter())
            .any(|d| w.contains(d.as_str()));
        if !w.contains("does not verify and is ignored") || !listed {
            failures.push(format!("{label}: unexpected warning {w:?}"));
        }
    }
}

/// Every listing row through the real candidate loop: `check_listing` for the
/// outcome and its warnings, then `check_installed_once` for the call's
/// answer. The first verifying revocation wins, each ignored one is warned
/// about, and with none verifying the build is allowed.
#[test]
fn revocation_statement_table_listings() {
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let Some((key, table, build)) = statement_table() else {
        return;
    };
    let dir = statement_dir();
    let manifest = build["manifest"].as_str().expect("manifest").to_string();
    let mut failures = Vec::new();
    let mut revoked_rows = 0;
    for row in table["listings"].as_array().expect("listings") {
        let name = row["name"].as_str().expect("name");
        let referrers: Vec<String> = row["referrers"]
            .as_array()
            .expect("referrers")
            .iter()
            .map(|f| f.as_str().expect("a file name").to_string())
            .collect();
        memo().clear(); // every row checks the same build, as a new process would
        let registry = ReferrerRegistry::start(&dir, &manifest, &referrers);
        let root = scratch(&format!("statement-{name}"));
        let entry = root.join("entry");
        std::fs::create_dir_all(&entry).unwrap();
        let mut res = resources_for(&root, vec![registry.base()], false, Client::new());
        res.trust = vec![key.clone()];
        let resolved = Resolved {
            abi_generation: 2,
            platform: "linux-amd64".to_string(),
            request: "26.8".to_string(),
            version: "26.8.15.10".to_string(),
            channel: None,
            build: "20260101.000000".to_string(),
            library_path: entry.join("libchtypes.so"),
            dir: entry,
            digests: super::super::ensure::Digests {
                index: None,
                manifest: manifest.clone(),
                layer: build["layer"].as_str().expect("layer").to_string(),
                bundle: None,
                bundle_manifest: None,
            },
            predicate: build["predicate"].clone(),
            signed_by: key.keyid.clone(),
            source: String::new(),
            already_installed: true,
            warnings: Vec::new(),
        };
        record_install(&resolved);

        // The candidate loop itself.
        let sub = Subject::of_resolved(&res, &resolved);
        let source = Source {
            bases: &res.bases,
            client: &res.client,
            auth: &res.auth,
            budget: Budget {
                single: false,
                deadline: None,
            },
        };
        let outcome = check_listing(&source, &res.trust, &sub).expect("a listing check");
        check_ignored_warnings(name, row, &registry, &outcome.warnings, &mut failures);
        if outcome.unread.is_some() {
            failures.push(format!(
                "{name}: the status was unread: {:?}",
                outcome.unread
            ));
        }

        // The installed-build check around it.
        let answer = check(&res, &resolved);
        match (row["expect"].as_str().expect("expect"), answer) {
            ("revoked", Err(Error::ArtifactRevoked(rev))) => {
                revoked_rows += 1;
                let want = expected_fields(&row["expect_advisory"]);
                if !rev.signed || advisory_fields(&rev) != want {
                    failures.push(format!(
                        "{name}: revocation {:?} (signed {}), want {want:?}",
                        advisory_fields(&rev),
                        rev.signed
                    ));
                }
                let found = outcome.verified.as_ref().map(|f| advisory_fields(&f.rev));
                if found.as_ref() != Some(&want) {
                    failures.push(format!(
                        "{name}: the candidate loop found {found:?}, want {want:?}"
                    ));
                }
            }
            ("revoked", other) => {
                failures.push(format!(
                    "{name}: got {other:?}, want CHTYPES_ARTIFACT_REVOKED"
                ));
            }
            ("fail-open", Ok(warnings)) => {
                check_ignored_warnings(name, row, &registry, &warnings, &mut failures);
                if outcome.verified.is_some() {
                    failures.push(format!(
                        "{name}: the candidate loop revoked a fail-open listing"
                    ));
                }
            }
            ("fail-open", Err(e)) => {
                failures.push(format!("{name}: got {e:?}, want the build allowed"))
            }
            (other, _) => panic!("{name}: unknown expectation {other:?}"),
        }
        let _ = std::fs::remove_dir_all(&root);
    }
    memo().clear();
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    assert!(
        revoked_rows > 0,
        "no listing revokes: the comparison checked nothing"
    );
}

// ---- a revocation of an unsigned build ---------------------------------------

/// An unsigned build is matched by its manifest and its layer alone: a
/// revocation that names other values than the build's own document still
/// revokes it. Those values must still be an integer and strings, and the
/// message, which has nothing else to go by, prints them made safe. A signed
/// build is still compared member by member.
#[test]
fn an_unsigned_build_is_matched_by_its_digests_alone() {
    use super::super::ensure::entry_trust_support::{Build, Key, PLATFORM};
    let _v2 = channel::use_prod_v2_for_tests();
    let key = Key::new(1);
    let trust = trust::trusted_keys(Some(std::slice::from_ref(&key.hex))).unwrap();
    let build = Build::new("matched-by-digests", "26.8.1.1", "20260801.000001");
    let subject = |signed: bool| {
        let predicate = signed.then_some(&build.predicate);
        Subject::of_statement(predicate, &build.manifest, &build.layer, PLATFORM, "26.8")
    };
    let verify = |member: &str, value: serde_json::Value, signed: bool| {
        let mut named = build.clone();
        named.predicate[member] = value;
        verify_revocation(&named.revocation(&key), &trust, &subject(signed))
    };
    let own = build.predicate["build"].clone();
    for signed in [false, true] {
        let rev = verify("build", own.clone(), signed).expect("the build's own revocation");
        assert_eq!(rev.advisories[0].build, build.build);
    }
    for (member, other, malformed, kind) in [
        (
            "abi",
            serde_json::json!(3),
            serde_json::json!("2"),
            "an integer",
        ),
        (
            "abi_fingerprint",
            "x".into(),
            serde_json::json!(2),
            "a string",
        ),
        ("os", "darwin".into(), serde_json::json!(null), "a string"),
        ("arch", "amd64".into(), serde_json::json!(true), "a string"),
        (
            "clickhouse_version",
            "26.8.1.9".into(),
            serde_json::json!(26.8),
            "a string",
        ),
        (
            "build",
            "20260801.000009".into(),
            serde_json::json!([]),
            "a string",
        ),
    ] {
        verify(member, other.clone(), false).unwrap_or_else(|e| panic!("{member}: {e}"));
        let reason = verify(member, other, true).expect_err(member);
        assert!(
            reason.to_string().contains(", not the build's "),
            "{member}: {reason}"
        );
        for signed in [false, true] {
            let reason = verify(member, malformed.clone(), signed).expect_err(member);
            assert!(
                signed || reason.to_string() == format!("predicate {member} is not {kind}"),
                "{member}: {reason}"
            );
        }
    }
    // The two digests still decide.
    for (manifest, layer) in [
        (&build.layer, &build.layer),
        (&build.manifest, &build.manifest),
    ] {
        let another = Subject::of_statement(None, manifest, layer, PLATFORM, "26.8");
        assert!(verify_revocation(&build.revocation(&key), &trust, &another).is_err());
    }
    // What the revocation names is printed made safe.
    let rev = verify("build", "2026\u{1b}[31m".into(), false).expect("an odd build id");
    assert_eq!(rev.advisories[0].build, "2026[31m");
    assert!(
        revoked_text(&subject(false), &rev).starts_with(&format!(
            "26.8.1.1 linux-arm64 build 2026[31m (manifest {})",
            build.manifest
        )),
        "{}",
        revoked_text(&subject(false), &rev)
    );
    let rev = verify("clickhouse_version", "26\u{202e}8".into(), false).expect("an odd version");
    assert!(revoked_text(&subject(false), &rev).starts_with("268 linux-arm64 build "));
}

/// The answers, the running checks and the remembered deadlines are kept under
/// digests, and nothing of a key or of what went into it is ever printed: not the
/// download token, and not the digest.
#[test]
fn what_is_kept_of_a_check_never_prints_its_key_or_the_token() {
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    memo().clear();
    let root = scratch("debug");
    let build = installed_build(&root, 0x3001);
    let mut res = resources_for(&root, Vec::new(), false, Client::new());
    res.auth.static_token = Some("a-download-token".to_string());
    let sub = installed_subject(&res, &build)
        .unwrap()
        .expect("the installed build");
    let servers = ServersKey::new(&res);
    let key = MemoKey::new(&res, &sub, &servers);
    let printed = {
        let mut memo = memo();
        memo.kept.insert(key, None);
        memo.running.insert(key, Arc::default());
        memo.late.insert(servers, Instant::now());
        let printed = format!("{memo:?} {memo:#?}");
        memo.clear();
        printed
    };
    assert!(printed.contains("MemoKey(..)") && printed.contains("ServersKey(..)"));
    assert!(!printed.contains("a-download-token"), "{printed}");
    for bytes in [key.0, servers.0] {
        let hex: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
        let list = format!("{}, {}, {}", bytes[0], bytes[1], bytes[2]);
        let pretty: String = bytes[..3].iter().map(|b| format!("{b},")).collect();
        let packed: String = printed.split_whitespace().collect();
        assert!(
            !printed.contains(&hex) && !printed.contains(&list),
            "{printed}"
        );
        assert!(!packed.contains(&pretty), "{printed}");
    }
    let _ = std::fs::remove_dir_all(&root);
}

/// The key of a kept answer changes with each thing the answer depends on, and
/// with nothing else.
#[test]
fn the_key_of_a_kept_answer_is_every_input_of_the_check() {
    use super::super::ensure::entry_trust_support::Key;
    let _v2 = channel::use_prod_v2_for_tests();
    let root = scratch("key");
    let trusted = |seed: u8| {
        let hex = Key::new(seed).hex;
        trust::trusted_keys(Some(std::slice::from_ref(&hex)))
            .unwrap()
            .remove(0)
    };
    let mut resolved = installed_build(&root, 0x4001);
    resolved.predicate["abi_fingerprint"] = "f".into();
    let make = |res: &dyn Fn(&mut Resources), sub: &dyn Fn(&mut Subject)| {
        let bases = vec!["https://a/x".to_string(), "https://b/x".to_string()];
        let mut r = resources_for(&root, bases, false, Client::new());
        r.trust = vec![trusted(1)];
        r.auth.static_token = Some("one".to_string());
        res(&mut r);
        let mut s = Subject::of_resolved(&r, &resolved);
        s.predicate = Some(resolved.predicate.clone());
        sub(&mut s);
        MemoKey::new(&r, &s, &ServersKey::new(&r))
    };
    let same = make(&|_| (), &|_| ());
    type OfRes<'a> = &'a dyn Fn(&mut Resources);
    let other: [(&str, OfRes<'_>); 11] = [
        ("another base", &|r| r.bases[1] = "https://c/x".into()),
        ("one base", &|r| r.bases.truncate(1)),
        ("another order", &|r| r.bases.reverse()),
        ("two bases as one", &|r| r.bases = vec![r.bases.concat()]),
        ("another trusted key", &|r| r.trust = vec![trusted(2)]),
        ("a second trusted key", &|r| r.trust.push(trusted(2))),
        ("another second one", &|r| r.trust.push(trusted(3))),
        ("the same key of another algorithm", &|r| {
            let other = constants::SIGNATURE_ALGORITHMS
                .iter()
                .find(|a| a.name != r.trust[0].algorithm.name);
            r.trust[0].algorithm = other.unwrap();
        }),
        ("no trusted key", &|r| r.trust.clear()),
        ("another token", &|r| {
            r.auth.static_token = Some("two".into())
        }),
        ("no token", &|r| r.auth.static_token = None),
    ];
    let mut keys = vec![("as it is", same)];
    keys.extend(other.iter().map(|(what, act)| (*what, make(act, &|_| ()))));
    type OfSub<'a> = &'a dyn Fn(&mut Subject);
    let subjects: [(&str, OfSub<'_>); 3] = [
        ("another manifest", &|s| s.manifest = s.layer.clone()),
        ("another layer", &|s| s.layer = s.manifest.clone()),
        ("taken unsigned", &|s| s.predicate = None),
    ];
    keys.extend(subjects.iter().map(|(w, act)| (*w, make(&|_| (), act))));
    for field in COMPARED {
        let another = |s: &mut Subject| s.predicate.as_mut().unwrap()[field] = "other".into();
        keys.push((field, make(&|_| (), &another)));
        let without = |s: &mut Subject| {
            let predicate = s.predicate.as_mut().and_then(|p| p.as_object_mut());
            predicate.unwrap().remove(field);
        };
        keys.push((field, make(&|_| (), &without)));
    }
    for (i, (what, key)) in keys.iter().enumerate() {
        for (other, earlier) in &keys[..i] {
            assert!(key != earlier, "{what}, and {other}, have one key");
        }
    }
    let unlike: [(&str, OfRes<'_>); 4] = [
        ("strict mode", &|r| r.require_revocation_check = true),
        ("the override", &|r| r.allow_revoked = true),
        ("the cache", &|r| r.root = "/elsewhere".into()),
        ("allow-unsigned", &|r| r.allow_unsigned = false),
    ];
    for (what, act) in unlike {
        assert!(make(act, &|_| ()) == same, "{what} is not an input");
    }
    let _ = std::fs::remove_dir_all(&root);
}

/// A check that panics ends for every call that waits for it, as a status that
/// was not read, and leaves no check running and nothing remembered.
#[test]
fn a_check_that_panics_ends_as_one_that_was_not_completed() {
    struct Broken;
    impl Clock for Broken {
        fn now(&self) -> std::time::SystemTime {
            panic!("a clock that cannot be read")
        }
        fn sleep(&self, _seconds: f64) {}
    }
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    memo().clear();
    let root = scratch("panic");
    let build = installed_build(&root, 0x6001);
    // A Retry-After is weighed against the clock.
    let server = Loopback::start(|mut sock| {
        let _ = sock.read(&mut [0u8; 4096]);
        let _ = sock.write_all(
            b"HTTP/1.1 503 Busy\r\nRetry-After: 1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
        );
    });
    let base = format!("http://{}/chtypes/v2", server.address);
    for strict in [false, true, false] {
        let client = Client::with_clock(Box::new(Broken));
        let res = resources_for(&root, vec![base.clone()], strict, client);
        let text = match check(&res, &build) {
            Ok(warnings) if !strict => warnings.join("; "),
            Err(e @ Error::SourceUnreachable(_)) if strict => e.to_string(),
            other => panic!("strict {strict}: {other:?}"),
        };
        assert!(text.contains("the check ended with a panic"), "{text}");
        assert_nothing_is_left(&res, std::slice::from_ref(&build));
    }
    let _ = std::fs::remove_dir_all(&root);
}

/// The process holds nothing of a check of `builds` with `res`: none runs, and
/// neither an answer nor a deadline is kept. What it holds of another test's
/// builds, which may be checked at the same time, is that test's.
fn assert_nothing_is_left(res: &Resources, builds: &[Resolved]) {
    let servers = ServersKey::new(res);
    let subjects = builds.iter().map(|build| {
        let found = installed_subject(res, build).unwrap();
        found.expect("the installed build")
    });
    let keys: Vec<MemoKey> = subjects
        .map(|sub| MemoKey::new(res, &sub, &servers))
        .collect();
    let memo = memo();
    for key in &keys {
        assert!(!memo.running.contains_key(key), "a check still runs");
        assert!(!memo.kept.contains_key(key), "an answer is kept");
    }
    assert!(!memo.late.contains_key(&servers), "a deadline is kept");
}

/// Many opens at once, of three builds, some of which require the check, over a
/// registry that answers and one that fails: every call returns, calls of one
/// round and one key share checks, and nothing is left running.
#[test]
fn many_opens_at_once_all_end_and_leave_no_check_running() {
    const ROUNDS: usize = 20;
    const THREADS: usize = 12;
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    memo().clear();
    let root = scratch("many");
    let server = ListingServer::start(false); // answers 404: never completed
    let builds: Vec<Resolved> = (0..3).map(|n| installed_build(&root, 0x5001 + n)).collect();
    for _ in 0..ROUNDS {
        let before = server.count();
        let barrier = std::sync::Barrier::new(THREADS);
        std::thread::scope(|s| {
            for t in 0..THREADS {
                let (root, server, builds, barrier) = (&root, &server, &builds, &barrier);
                s.spawn(move || {
                    let bases = vec![server.base("/chtypes/v2")];
                    let strict = t % 4 == 0;
                    let res = resources_for(root, bases, strict, Client::new());
                    barrier.wait();
                    let got = check(&res, &builds[t % builds.len()]);
                    match got {
                        Err(Error::SourceUnreachable(_)) if strict => {}
                        Ok(warnings) if !strict => assert_eq!(warnings.len(), 1),
                        other => panic!("strict {strict}: {other:?}"),
                    }
                });
            }
        });
        let asked = server.count() - before;
        assert!((6..=2 * THREADS).contains(&asked), "{asked} requests");
        let bases = vec![server.base("/chtypes/v2")];
        let res = resources_for(&root, bases, false, Client::new());
        assert_nothing_is_left(&res, &builds);
    }
    let _ = std::fs::remove_dir_all(&root);
}
