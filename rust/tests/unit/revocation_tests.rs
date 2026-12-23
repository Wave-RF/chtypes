//! Unit tests of `src/ocifetch/revocation.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::revocation::tests`). The source sits under `tests/`, with the
//! rest of the test code, outside the published crate.

use super::*;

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
        if err.code() != want_code {
            failures.push(format!(
                "{name}: code {}, want {want_code}: {err}",
                err.code()
            ));
            continue;
        }
        if gone_error(URL, 410, &body, false).code() != "CHTYPES_SOURCE_RETIRED" {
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
fn a_password_in_a_base_is_redacted() {
    assert_eq!(
        redact("https://user:secret@registry.example/chtypes/v2"),
        "https://user:xxxxx@registry.example/chtypes/v2"
    );
    assert_eq!(
        redact("https://registry.example/chtypes/v2"),
        "https://registry.example/chtypes/v2"
    );
    assert_eq!(
        redact("https://user@registry.example/chtypes/v2"),
        "https://user@registry.example/chtypes/v2"
    );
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
        revoked_410_text(&[]),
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
use std::net::TcpListener;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use super::super::http::{AuthConfig, Client, Clock};

/// A registry that answers every request 404, as a tree with no discovery,
/// and counts them. While `stall` is set it holds each request unanswered.
struct ListingServer {
    port: u16,
    requests: Arc<AtomicUsize>,
    stall: Arc<AtomicBool>,
}

impl ListingServer {
    fn start(stalled: bool) -> ListingServer {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let requests = Arc::new(AtomicUsize::new(0));
        let stall = Arc::new(AtomicBool::new(stalled));
        let (n, hold) = (requests.clone(), stall.clone());
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut sock) = stream else { continue };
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
            }
        });
        ListingServer {
            port,
            requests,
            stall,
        }
    }

    fn base(&self, path: &str) -> String {
        format!("http://127.0.0.1:{}{path}", self.port)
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
        allow_unsigned: false,
        offline: false,
        allow_revoked: false,
        require_revocation_check: strict,
    }
}

/// A build "installed" in a directory of its own, whose manifest digest is
/// `serial` (so no two tests share a memo key).
fn installed_build(root: &Path, serial: u64) -> Resolved {
    let manifest = format!("sha256:{serial:064x}");
    let dir = root.join(format!("entry-{serial}"));
    std::fs::create_dir_all(&dir).unwrap();
    Resolved {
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
        warnings: Vec::new(),
    }
}

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("revocation-test-{}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// Two checks of one build make one listing and one warning; a strict call
/// never reuses the kept "not checked", checks for itself and fails; a later
/// call without strict mode is answered from what was kept.
#[test]
fn an_installed_build_is_checked_once_per_process() {
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let root = scratch("once");
    let server = ListingServer::start(false);
    let build = installed_build(&root, 0x1001);
    let bases = vec![server.base("/chtypes/v2")];
    let lenient = resources_for(&root, bases.clone(), false, Client::new());
    let strict = resources_for(&root, bases, true, Client::new());

    let first = check_installed_once(&lenient, &build).expect("a first check fails open");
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

    let second = check_installed_once(&lenient, &build).expect("a second check fails open");
    assert!(
        second.is_empty(),
        "the second check says nothing: {second:?}"
    );
    assert_eq!(server.count(), 2, "the second check made no request");

    let err = check_installed_once(&strict, &build)
        .expect_err("a strict call never takes a kept \"not checked\"");
    assert!(
        matches!(&err, Error::SourceUnreachable(m) if m.contains("revocation status not checked")),
        "want SourceUnreachable naming the unchecked status, got {err:?}"
    );
    assert_eq!(server.count(), 4, "the strict call checked for itself");

    let after = check_installed_once(&lenient, &build).expect("a lenient call after");
    assert!(after.is_empty(), "answered from what was kept: {after:?}");
    assert_eq!(
        server.count(),
        4,
        "the kept outcome survived the strict failure"
    );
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
    let result = check_installed_once(&res, &build);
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

use sha2::{Digest as _, Sha256};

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
        &build["predicate"],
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
                if reason.is_empty() {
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
    port: u16,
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
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut sock) = stream else { continue };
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
            }
        });
        ReferrerRegistry { port, served }
    }

    fn base(&self) -> String {
        format!("http://127.0.0.1:{}/chtypes/v2", self.port)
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
            signed_by: String::new(),
            source: String::new(),
            already_installed: true,
            warnings: Vec::new(),
        };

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
        let answer = check_installed_once(&res, &resolved);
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
