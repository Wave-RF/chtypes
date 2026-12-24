//! The Rust runner for the v1 fetch-layer conformance suite (plan §3.3,
//! `docs/guides/fetch-v1.md` §10). `CI` runs this as
//! `cargo test --features fetch-v1 --test ocifetch_conformance`.
//!
//! Unset `CHTYPES_V1_CONFORMANCE`, and this test skips LOUDLY (a clear
//! stderr announcement, a report naming zero cases) rather than silently
//! reporting nothing — the same discipline every other
//! binding's fixture-backed suite in this repository follows.
//!
//! A run produces one row for every (case, transport) pair it has to execute:
//! `file` and `http` always, `registry` only where the corpus's own registry
//! variable (`CHTYPES_V1_REGISTRY_BASE` for fetch-v1,
//! `CHTYPES_V2_REGISTRY_BASE` for fetch-v2) names a registry. A pair that
//! panics is that pair's FAIL row and the run goes on; rows that are not
//! exactly the expected pairs, each once, fail the run. The `plant_*` tests at
//! the end of this file plant each of those, and each rule a pair is judged
//! by, and require the run's own named failure.
//!
//! A corpus with a key this runner does not implement is refused before any
//! pair runs: every corpus struct below denies unknown fields. Each pair is
//! judged against two request logs: the fetch layer's own (every request it
//! sends and every object it reads through a `file://` base, on every
//! transport; `src/ocifetch/http.rs`, `request_log`), and on `http` the
//! fixture server's too.
//!
//! This file recompiles `src/ocifetch/` under its own crate root via
//! `#[path]`: `mod ocifetch;` in `lib.rs` is deliberately private (plan §4
//! "Lane Rust", one line only), so an ordinary integration test — a
//! separate crate that links `chtypes` as a ordinary external dependency —
//! cannot otherwise reach it. See `src/ocifetch/mod.rs`'s module doc for the
//! full reasoning.
#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

use std::collections::HashMap;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::SystemTime;

use ocifetch::ensure::{self, Options};
use serde::Deserialize;

/// The trust list a case asks for: `request.trust: "test"` trusts the SDK
/// fixture key alone; `"release"` names no list, so the binding resolves its
/// own.
fn case_trusted_keys(case: &Case) -> Option<Vec<String>> {
    if case.request.trust != "test" {
        return None;
    }
    Some(
        ocifetch::constants::TEST_KEYS
            .iter()
            .map(|k| k.ed25519_hex.to_string())
            .collect(),
    )
}

/// One conformance run: which corpus, which report, which channel. The v1
/// corpus runs under the v1 contract it specifies; the production-v2 corpus is
/// the same cases regenerated for generation 2 (tests/fixtures/fetch-v2: abi 2
/// predicates, schema-2 records), run under the production generation-2
/// channel (docs/guides/fetch-v1.md, "Generation 2 after the lock").
struct Run {
    label: &'static str,
    env_fixtures: &'static str,
    env_report: &'static str,
    /// Set only by the `v1-network` and staging jobs: the registry base
    /// `{base}` expands to on this corpus's `registry` transport. That
    /// transport is opt-in: unset, its pairs are left out of the run, by name.
    env_registry_base: &'static str,
    channel: &'static str,
    /// Where an explicit cache directory's layout lives (`None` for v1).
    subroot: Option<&'static str>,
}

const RUN_V1: Run = Run {
    label: "v1",
    env_fixtures: "CHTYPES_V1_CONFORMANCE",
    env_report: "CHTYPES_V1_REPORT",
    env_registry_base: "CHTYPES_V1_REGISTRY_BASE",
    channel: "v1",
    subroot: None,
};

const RUN_PROD_V2: Run = Run {
    label: "production-v2",
    env_fixtures: "CHTYPES_V2_CONFORMANCE",
    env_report: "CHTYPES_V2_REPORT",
    env_registry_base: "CHTYPES_V2_REGISTRY_BASE",
    channel: ocifetch::constants::PROD_V2_NAME,
    subroot: Some(ocifetch::constants::PROD_V2_CACHE_DIR),
};

/// An injected `Clock` (`ocifetch::http::Clock`) that never really sleeps —
/// it only records the duration asked for — so a retry/backoff case runs in
/// microseconds instead of real seconds, and `expect.sleeps` can be checked
/// exactly against what it recorded. `now()` stays real: nothing here needs
/// a virtual clock, only a non-blocking `sleep`, and the `Retry-After`-date
/// case computes its delta from the response's own `Date` header, never
/// from `now()`.
struct FakeClock {
    sleeps: Arc<Mutex<Vec<f64>>>,
}

impl ocifetch::http::Clock for FakeClock {
    fn now(&self) -> SystemTime {
        SystemTime::now()
    }

    fn sleep(&self, seconds: f64) {
        self.sleeps.lock().unwrap().push(seconds);
    }
}

// ---- cases.json (spec/fetch-v1/schema/cases.schema.json) -----------------
//
// Every struct here denies unknown fields: a corpus that carries a key this
// runner does not implement, anywhere, is refused before any pair runs, the
// error naming the key. The known keys are these structs' own fields, never
// the schema's. `env` is the one free map.

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CasesFile {
    #[allow(dead_code)]
    schema: u32,
    #[allow(dead_code)]
    source: CorpusSource,
    cases: Vec<Case>,
}

/// Where the corpus was generated from; recorded, not judged.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CorpusSource {
    #[allow(dead_code)]
    generator_commit: String,
    #[allow(dead_code)]
    go_sum_sha256: String,
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct Case {
    id: String,
    tree: String,
    transports: Vec<String>,
    #[allow(dead_code)]
    http_script: Option<String>,
    setup: Setup,
    request: Req,
    env: HashMap<String, String>,
    expect: Expect,
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct Setup {
    cache: String,
    system_dirs: Vec<String>,
    lock: Option<String>,
    before_index_rename_hook: Option<String>,
    /// Installed builds this runner holds before the call (`hold`, the call a
    /// registry makes before a load): another process using them.
    held: Vec<String>,
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct Req {
    spelling: String,
    platform: String,
    offline: bool,
    frozen: bool,
    lock_write: bool,
    update: bool,
    allow_unsigned: bool,
    trust: String,
    bases: Vec<String>,
    /// The dev channel's alias step under this fixture fingerprint
    /// (docs/guides/fetch-v1.md §3); `None` runs the v1 contract as it is.
    own_fingerprint: Option<String>,
    /// A `prune-` case's prune.
    prune: Option<PruneRequest>,
    /// The revocation check's per-call override and strict mode, and, when
    /// set, the registry-open driver: that many opens in one process
    /// (docs/guides/fetch-v1.md §10, "The registry-open driver"). Absent from
    /// the v1 corpus.
    #[serde(default)]
    allow_revoked: bool,
    #[serde(default)]
    require_revocation_check: bool,
    #[serde(default)]
    opens: Option<u32>,
}

/// One `expect.stored_revocations` row: the build whose entry must hold a stored
/// revocation, and the sha256 of its bundle.
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct StoredRevocation {
    manifest: String,
    bundle: String,
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct PruneRequest {
    line: Option<String>,
    keep: usize,
    dry_run: bool,
}

/// One row of a `resolve-build-` case's answer.
#[derive(Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct ResolutionExpect {
    platform: String,
    version: String,
    build: String,
    manifest: String,
}

/// A `prune-` case's report, and what it leaves behind.
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct PruneExpect {
    removed: Vec<String>,
    in_use: Vec<String>,
    gone: Vec<String>,
    index_after: Vec<String>,
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct Expect {
    ok: bool,
    version: Option<String>,
    build: Option<String>,
    manifest: Option<String>,
    library_sha256: Option<String>,
    /// The signer the build a call returns must report: a key id, or null for
    /// none. Present in every case whose call returns a build, and in no other
    /// (`expect_fits_kind`): `None` is a missing member, `Some(None)` is null.
    #[serde(default, deserialize_with = "null_is_a_value")]
    signed_by: Option<Option<String>>,
    /// The signer the build's record on disk must name, where that is not
    /// `signed_by`.
    #[serde(default, deserialize_with = "null_is_a_value")]
    record_signed_by: Option<Option<String>>,
    code: Option<String>,
    sleeps: Vec<f64>,
    warnings: Vec<String>,
    requests: RequestsExpect,
    lock_after: Option<String>,
    /// A `list-tags-` case's listing, in order.
    tags: Option<Vec<String>>,
    /// Installed manifests whose cache directory must be byte for byte the
    /// same after the call as before it.
    records_intact: Vec<String>,
    /// Text a failed call's error must contain exactly (a retired
    /// repository's sanitized message, docs/guides/fetch-v1.md §2).
    message_contains: Option<String>,
    /// Text a failed call's error must not contain anywhere.
    message_excludes: Vec<String>,
    /// A `resolve-build-` case's answer, in platform order.
    resolutions: Option<Vec<ResolutionExpect>>,
    /// A `prune-` case's report and what it leaves behind.
    prune: Option<PruneExpect>,
    /// The most warnings the case may produce in all.
    #[serde(default)]
    warnings_max: Option<usize>,
    /// Builds whose entry must hold the stored revocation afterwards.
    #[serde(default)]
    stored_revocations: Vec<StoredRevocation>,
}

/// Reads a member whose null is a value, so that a missing one (`None`, by
/// `serde(default)`) is never taken for it.
fn null_is_a_value<'de, D: serde::Deserializer<'de>>(
    member: D,
) -> Result<Option<Option<String>>, D::Error> {
    Option::<String>::deserialize(member).map(Some)
}

/// `expect.code`, `expect.message_contains` and `expect.message_excludes`
/// against a failed call's error. `code: null` is a refusal that is
/// deliberately not one of the shared CHTYPES_* codes (a refused spelling):
/// any error is the expected code, exactly as the Go runner reads it.
fn check_failure(expect: &Expect, e: &ocifetch::error::Error) -> Result<(), String> {
    if let Some(want_code) = &expect.code {
        if e.code() != want_code {
            return Err(format!("error code = {}, want {want_code}: {e}", e.code()));
        }
    }
    let text = e.to_string();
    if let Some(want) = &expect.message_contains {
        if !text.contains(want.as_str()) {
            return Err(format!("the error {text:?} does not contain {want:?}"));
        }
    }
    for bad in &expect.message_excludes {
        if text.contains(bad.as_str()) {
            return Err(format!("the error {text:?} contains {bad:?}"));
        }
    }
    Ok(())
}

#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct RequestsExpect {
    max: Option<u64>,
    none_matching: Vec<String>,
    /// Whether any request the registry logged on its second origin carried an
    /// `Authorization` header (the header name compared case-insensitively).
    auth_on_second_origin: bool,
    /// Where the case's scripted redirects go: on `http`, each must appear
    /// in the fixture server's log at least once.
    redirects_followed: Vec<RedirectTarget>,
}

/// One `expect.requests.redirects_followed` entry: a path a redirect points
/// to, as the fixture server logs it, on one of its two origins.
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct RedirectTarget {
    origin: Origin,
    path: String,
}

/// One of the fixture server's two origins.
#[derive(Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum Origin {
    Primary,
    Second,
}

impl Origin {
    /// The name the server's log gives the origin.
    fn label(self) -> &'static str {
        match self {
            Origin::Primary => "primary",
            Origin::Second => "second",
        }
    }
}

/// One `expect.requests.none_matching` entry, parsed. A pattern has exactly
/// one of four forms, matched against log lines of the shape
/// `METHOD <target>`; `<lit>` is `[A-Za-z0-9/._:-]+`, matched literally.
/// Anything else is refused before the call, whether or not a request is
/// made: a pattern the runner cannot read must never read as "nothing
/// matched".
#[derive(Debug, PartialEq, Eq)]
enum RequestPattern {
    /// `GET .*<lit>`: some GET line contains `<lit>`.
    GetContaining(String),
    /// `GET .*<lit>$`: some GET line ends with `<lit>`.
    GetEndingWith(String),
    /// `GET .*/manifests/(?!sha256:)`: some GET of a manifest whose reference
    /// does not start with `sha256:` (a lookup by tag).
    GetManifestNotByDigest,
    /// `<lit>`: some line contains `<lit>`.
    Containing(String),
}

impl RequestPattern {
    const MANIFEST_NOT_BY_DIGEST: &'static str = "GET .*/manifests/(?!sha256:)";

    fn parse(pattern: &str) -> Result<RequestPattern, String> {
        fn literal(s: &str) -> Option<String> {
            let ok = !s.is_empty()
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"/._:-".contains(&b));
            ok.then(|| s.to_string())
        }
        let parsed = if pattern == Self::MANIFEST_NOT_BY_DIGEST {
            Some(RequestPattern::GetManifestNotByDigest)
        } else if let Some(rest) = pattern.strip_prefix("GET .*") {
            match rest.strip_suffix('$') {
                Some(lit) => literal(lit).map(RequestPattern::GetEndingWith),
                None => literal(rest).map(RequestPattern::GetContaining),
            }
        } else {
            literal(pattern).map(RequestPattern::Containing)
        };
        parsed.ok_or_else(|| format!("unparseable request pattern {pattern:?}"))
    }

    /// Whether `line`, `METHOD <target>`, matches.
    fn matches(&self, line: &str) -> bool {
        let get = line.strip_prefix("GET ");
        match self {
            RequestPattern::GetContaining(lit) => get.is_some_and(|t| t.contains(lit.as_str())),
            RequestPattern::GetEndingWith(lit) => get.is_some_and(|t| t.ends_with(lit.as_str())),
            RequestPattern::GetManifestNotByDigest => get.is_some_and(|t| {
                t.match_indices("/manifests/")
                    .any(|(i, m)| !t[i + m.len()..].starts_with("sha256:"))
            }),
            RequestPattern::Containing(lit) => line.contains(lit.as_str()),
        }
    }
}

// ---- the report (spec/fetch-v1/schema/report.schema.json) ----------------

#[derive(serde::Serialize)]
struct ReportFile {
    schema: u32,
    binding: &'static str,
    toolchain: String,
    cases_sha256: String,
    results: Vec<ReportResult>,
}

#[derive(serde::Serialize)]
struct ReportResult {
    id: String,
    transport: String,
    verdict: &'static str,
    detail: String,
}

/// `transport`s this runner drives. `registry` runs only when the corpus's
/// registry variable (`Run::env_registry_base`) names a live registry (the
/// `v1-network` job); otherwise its pairs are left out of the run, by name.
const RUNNER_TRANSPORTS: &[&str] = &["file", "http", "registry"];

/// The mark a process started by `alone` carries: the one test it runs.
const ENV_ALONE: &str = "OCIFETCH_CONFORMANCE_ALONE";

/// A corpus run sets process environment variables for its cases, and this
/// binary also holds the fetch layer's own unit tests, which the test harness
/// runs on other threads at the same time. So every test that runs a corpus
/// runs alone: it starts this binary again for exactly itself, on one thread,
/// and passes when that process does. `true` in that process, which goes on to
/// the test's body; `false` in the first one, which has nothing more to do.
fn alone(test: &str) -> bool {
    let alone_args = [test, "--exact", "--nocapture", "--test-threads=1"];
    if std::env::var(ENV_ALONE).as_deref() == Ok(test) {
        // Set by hand, the mark would run a corpus beside the other tests.
        let args: Vec<String> = std::env::args().skip(1).collect();
        assert!(
            args == alone_args,
            "{ENV_ALONE}={test} is set, and this process was not started by that test \
             (its arguments are {args:?}): unset it"
        );
        return true;
    }
    let exe = std::env::current_exe().expect("the path of this test binary");
    let ran = Command::new(exe)
        .args(alone_args)
        .env(ENV_ALONE, test)
        .output()
        .expect("starting this test binary again");
    // What that process printed is this test's own output.
    let stdout = String::from_utf8_lossy(&ran.stdout);
    print!("{stdout}");
    eprint!("{}", String::from_utf8_lossy(&ran.stderr));
    // Its exit status alone would pass a process that ran no test.
    assert!(
        ran.status.success() && stdout.contains("test result: ok. 1 passed; 0 failed;"),
        "{test}, run alone in a process of its own, did not pass ({}); its output is above",
        ran.status
    );
    false
}

/// Both corpora run in this one test, one after the other. Each gives its own
/// verdict: a failing first corpus does not keep the second from running.
#[test]
fn conformance() {
    if !alone("conformance") {
        return;
    }
    // The fetch-v1 cases specify the v1 contract, and this run speaks it: the
    // ABI v2 dev channel this 2.0.0-dev binding ships narrows it (rules r5 and
    // r6), and its own rules are tests/devchannel.rs. The seam is test-only and
    // per thread; every case runs on this one.
    let v1 = {
        let _v1 = ocifetch::channel::use_fetch_v1_for_tests();
        run_corpus(&RUN_V1)
    };
    let prod_v2 = {
        let _prod = ocifetch::channel::use_prod_v2_for_tests();
        run_corpus(&RUN_PROD_V2)
    };
    let failures: Vec<String> = [v1, prod_v2].into_iter().filter_map(Result::err).collect();
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// Runs one (case, transport) pair: `execute_case`, or a plant test's stand-in.
type Execute<'a> = dyn Fn(&Case, &str, &Path, Option<&ServerHandle>, Option<&str>, Option<&str>) -> Result<(), String>
    + 'a;

/// What one run is given, beside which corpus it is (`Run`).
struct Inputs<'a> {
    fixtures_root: PathBuf,
    /// Where the report goes; `None` writes none.
    report_path: Option<PathBuf>,
    /// What `{base}` expands to on the `registry` transport.
    registry_base: Option<String>,
    /// The transports this run leaves out, each with its reason.
    not_run: Vec<(&'static str, String)>,
    /// The two points a plant test replaces: how a pair is run, and whether a
    /// row the run produced is kept.
    execute: &'a Execute<'a>,
    keep_row: &'a dyn Fn(&ReportResult) -> bool,
}

/// What one corpus run did.
struct Outcome {
    /// Its summary and verdict lines, as printed.
    lines: Vec<String>,
    /// Why it failed; `None` is a pass.
    failure: Option<String>,
}

/// One corpus, as the environment names it: a skip, loudly, when its variable
/// is unset, and otherwise the run's own verdict.
fn run_corpus(run: &Run) -> Result<(), String> {
    let env_fixtures = run.env_fixtures;
    let env_report = run.env_report;
    let Ok(fixtures_env) = std::env::var(env_fixtures) else {
        eprintln!(
            "SKIP: {env_fixtures} is not set — the {} conformance suite needs its fixtures \
             (tests/fixtures/fetch-v1/ or fetch-v2/); this run does nothing without it.",
            run.label
        );
        return Ok(());
    };
    // Each corpus reads its own registry base: the two corpora's trees differ,
    // so one registry repository cannot serve both.
    let env_registry_base = run.env_registry_base;
    let registry_base = std::env::var(env_registry_base)
        .ok()
        .filter(|v| !v.is_empty());
    let mut not_run = Vec::new();
    if registry_base.is_none() {
        // the v1-network job produces registry-transport results
        not_run.push(("registry", format!("{env_registry_base} is not set")));
    }
    let report_path = std::env::var(env_report).ok().map(PathBuf::from);
    if report_path.is_none() {
        eprintln!("note: {env_report} is not set; the report below was computed but not written");
    }
    let outcome = run_corpus_in(
        run,
        &Inputs {
            fixtures_root: PathBuf::from(&fixtures_env),
            report_path,
            registry_base,
            not_run,
            execute: &execute_case,
            keep_row: &|_| true,
        },
    );
    match outcome.failure {
        Some(failure) => Err(format!(
            "{} conformance ({env_fixtures}={fixtures_env:?}): {failure}",
            run.label
        )),
        None => Ok(()),
    }
}

/// Runs every pair of one corpus that `inputs` selects, writes the report and
/// gives the run's verdict.
fn run_corpus_in(run: &Run, inputs: &Inputs) -> Outcome {
    let mut lines = Vec::new();
    let mut say = |line: String| {
        eprintln!("{line}");
        lines.push(line);
    };
    say(format!(
        "fetch contract: {} (corpus {})",
        ocifetch::channel::active().name,
        run.label
    ));
    let failure = run_pairs(run, inputs, &mut say).err();
    Outcome { lines, failure }
}

fn run_pairs(run: &Run, inputs: &Inputs, say: &mut dyn FnMut(String)) -> Result<(), String> {
    if ocifetch::channel::active().name != run.channel {
        return Err(format!(
            "the {} conformance cases must run under the {} contract, not {}",
            run.label,
            run.channel,
            ocifetch::channel::active().name
        ));
    }
    let fixtures_root = &inputs.fixtures_root;
    if !fixtures_root.is_dir() {
        return Err(format!("{} is not a directory", fixtures_root.display()));
    }

    let cases_path = fixtures_root.join("cases.json");
    let cases_bytes =
        std::fs::read(&cases_path).map_err(|e| format!("reading {}: {e}", cases_path.display()))?;
    let cases_sha256 = ocifetch::oci::sha256_hex(&cases_bytes);
    let cases_file: CasesFile = serde_json::from_slice(&cases_bytes)
        .map_err(|e| format!("parsing {}: {e}", cases_path.display()))?;
    if cases_file.schema != 1 {
        return Err(format!("cases.json schema {}, want 1", cases_file.schema));
    }

    // Which pairs this run must produce a row for is settled before any runs:
    // the corpus, less the transports left out, each named here with its reason.
    let left_out = |transport: &str| inputs.not_run.iter().any(|(t, _)| *t == transport);
    let expected = expected_pairs(&cases_file.cases, &left_out)?;
    let mut per_transport = std::collections::BTreeMap::new();
    for (_, transport) in &expected {
        *per_transport.entry(transport.as_str()).or_insert(0usize) += 1;
    }
    let counted: Vec<String> = per_transport
        .iter()
        .map(|(t, n)| format!("{t} {n}"))
        .collect();
    say(format!(
        "{} conformance selection: {} pair(s) to run ({})",
        run.label,
        expected.len(),
        if counted.is_empty() {
            "none".to_string()
        } else {
            counted.join(", ")
        }
    ));
    let mut not_run: Vec<&(&'static str, String)> = inputs.not_run.iter().collect();
    not_run.sort();
    for (transport, reason) in not_run {
        let ids: Vec<&str> = cases_file
            .cases
            .iter()
            .filter(|c| c.transports.iter().any(|t| t == transport))
            .map(|c| c.id.as_str())
            .collect();
        say(format!(
            "{} conformance selection: {transport} not run ({reason}): {} pair(s): {}",
            run.label,
            ids.len(),
            ids.join(", ")
        ));
    }

    // The fixture server is needed exactly when an http pair is expected. One
    // that does not start fails every http pair by name (`execute_case`).
    let server = if per_transport.contains_key("http") {
        ServerHandle::start(fixtures_root)
    } else {
        None
    };
    let mut results = Vec::new();

    for case in &cases_file.cases {
        for transport in RUNNER_TRANSPORTS {
            if !case.transports.iter().any(|t| t == transport) {
                continue;
            }
            if left_out(transport) {
                continue; // named in the selection above, and not an expected pair
            }
            let (verdict, detail) = run_case(
                inputs.execute,
                case,
                transport,
                fixtures_root,
                server.as_ref(),
                inputs.registry_base.as_deref(),
                run.subroot,
            );
            let row = ReportResult {
                id: case.id.clone(),
                transport: transport.to_string(),
                verdict,
                detail,
            };
            if (inputs.keep_row)(&row) {
                results.push(row);
            }
        }
    }

    // The rows against the pairs: a run that lost a row, or grew one, fails.
    let produced: Vec<(String, String)> = results
        .iter()
        .map(|r| (r.id.clone(), r.transport.clone()))
        .collect();
    let rows = check_rows(&expected, &produced);
    let failed: Vec<String> = results
        .iter()
        .filter(|r| r.verdict != "pass")
        .map(|r| format!("  {} [{}]: {}\n", r.id, r.transport, r.detail))
        .collect();
    let mut problems = Vec::new();
    if !failed.is_empty() {
        problems.push(format!(
            "{} of {} (case, transport) pairs failed:\n{}",
            failed.len(),
            results.len(),
            failed.concat()
        ));
    }
    if !rows.is_clean() {
        let mut msg = format!(
            "the rows are not the {} expected pair(s), each once:",
            expected.len()
        );
        for (kind, pairs) in [
            ("missing", &rows.missing),
            ("extra", &rows.extra),
            ("duplicated", &rows.duplicated),
        ] {
            if !pairs.is_empty() {
                msg.push_str(&format!("\n  {kind}: {}", name_pairs(pairs)));
            }
        }
        problems.push(msg);
    }
    if results.is_empty() {
        problems.push(
            "0 (case, transport) pairs ran — a suite that ran nothing is not a pass".to_string(),
        );
    }
    // A census that cannot be empty: a run that executed nothing is a failure.
    say(format!(
        "{} conformance: {} result(s) over {} case(s)",
        run.label,
        results.len(),
        cases_file.cases.len()
    ));
    // The run's verdict, in one line that says what the exit code says.
    let counts = format!(
        "{} expected pair(s), {} row(s)",
        expected.len(),
        results.len()
    );
    if problems.is_empty() {
        say(format!(
            "{} conformance verdict: pass ({counts})",
            run.label
        ));
    } else {
        say(format!(
            "{} conformance verdict: FAIL ({counts}: {} failed, {} missing, {} extra, {} duplicated)",
            run.label,
            failed.len(),
            rows.missing.len(),
            rows.extra.len(),
            rows.duplicated.len()
        ));
    }

    if let Some(report_path) = &inputs.report_path {
        // A pair with no row is written as a FAIL row, so a report can never be
        // shorter than the run it stands for and read as a pass.
        for (id, transport) in &rows.missing {
            results.push(ReportResult {
                id: id.clone(),
                transport: transport.clone(),
                verdict: "fail",
                detail: "no result: the run produced no row for this pair".to_string(),
            });
        }
        let report = ReportFile {
            schema: 1,
            binding: "rust",
            toolchain: toolchain_string(),
            cases_sha256,
            results,
        };
        let bytes = serde_json::to_vec_pretty(&report)
            .map_err(|e| format!("serializing the report: {e}"))?;
        std::fs::write(report_path, bytes)
            .map_err(|e| format!("writing the report to {}: {e}", report_path.display()))?;
    }

    if problems.is_empty() {
        Ok(())
    } else {
        Err(problems.join("\n"))
    }
}

/// Every (case id, transport) pair a run must produce one row for, in corpus
/// order: each transport each case lists, less the transports left out. A
/// corpus that names a pair twice is refused.
fn expected_pairs(
    cases: &[Case],
    left_out: &dyn Fn(&str) -> bool,
) -> Result<Vec<(String, String)>, String> {
    let mut pairs = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for case in cases {
        for transport in &case.transports {
            let pair = (case.id.clone(), transport.clone());
            if !seen.insert(pair.clone()) {
                return Err(format!(
                    "cases.json names {} [{transport}] more than once",
                    case.id
                ));
            }
            if !left_out(transport) {
                pairs.push(pair);
            }
        }
    }
    Ok(pairs)
}

/// The rows a run produced against the pairs it had to produce.
#[derive(Debug, Default, PartialEq)]
struct RowCheck {
    /// The pairs with no row.
    missing: Vec<(String, String)>,
    /// The rows for no expected pair.
    extra: Vec<(String, String)>,
    /// The pairs with more than one row.
    duplicated: Vec<(String, String)>,
}

impl RowCheck {
    /// The rows are exactly the expected pairs, each once.
    fn is_clean(&self) -> bool {
        self.missing.is_empty() && self.extra.is_empty() && self.duplicated.is_empty()
    }
}

fn check_rows(expected: &[(String, String)], rows: &[(String, String)]) -> RowCheck {
    let mut counts: HashMap<&(String, String), usize> = HashMap::new();
    let mut order = Vec::new();
    for row in rows {
        let n = counts.entry(row).or_insert(0);
        if *n == 0 {
            order.push(row);
        }
        *n += 1;
    }
    let wanted: std::collections::HashSet<&(String, String)> = expected.iter().collect();
    RowCheck {
        missing: expected
            .iter()
            .filter(|p| !counts.contains_key(p))
            .cloned()
            .collect(),
        extra: order
            .iter()
            .filter(|p| !wanted.contains(*p))
            .map(|p| (*p).clone())
            .collect(),
        duplicated: order
            .iter()
            .filter(|p| counts[*p] > 1)
            .map(|p| (*p).clone())
            .collect(),
    }
}

fn name_pairs(pairs: &[(String, String)]) -> String {
    pairs
        .iter()
        .map(|(id, transport)| format!("{id} [{transport}]"))
        .collect::<Vec<_>>()
        .join(", ")
}

/// The namespace of every variable the fetch layer and its callers read.
const CASE_ENV_PREFIX: &str = "CHTYPES_";

/// One pair's process environment: what its case names, and nothing else of
/// the `CHTYPES_` namespace. `apply` unsets every such variable the process
/// holds, so a run does not depend on the shell it was started from, and then
/// sets the case's `env` map; dropping the value puts the environment back
/// exactly as it was. The runner translates no variable into an option: the
/// fetch layer reads them.
struct CaseEnv {
    before: Vec<(String, Option<std::ffi::OsString>)>,
}

impl CaseEnv {
    fn apply(env: &HashMap<String, String>) -> CaseEnv {
        let names: std::collections::BTreeSet<String> = std::env::vars_os()
            .filter_map(|(name, _)| name.into_string().ok())
            .filter(|name| name.starts_with(CASE_ENV_PREFIX))
            .chain(env.keys().cloned())
            .collect();
        let held = CaseEnv {
            before: names
                .into_iter()
                .map(|name| {
                    let value = std::env::var_os(&name);
                    (name, value)
                })
                .collect(),
        };
        // SAFETY: the process environment is one per process, and no other
        // thread of this process may read it meanwhile. Every test that runs a
        // corpus runs alone in a process of its own, on one thread (`alone`).
        unsafe {
            for (name, _) in &held.before {
                std::env::remove_var(name);
            }
            for (name, value) in env {
                std::env::set_var(name, value);
            }
        }
        held
    }
}

impl Drop for CaseEnv {
    fn drop(&mut self) {
        // SAFETY: as in `apply`.
        unsafe {
            for (name, value) in &self.before {
                match value {
                    Some(value) => std::env::set_var(name, value),
                    None => std::env::remove_var(name),
                }
            }
        }
    }
}

/// Run one (case, transport) pair, catching a panic from inside `ensure()`
/// or an assertion mismatch and turning it into a `fail` verdict rather than
/// aborting the whole suite — one bad case must not hide every other
/// result.
fn run_case(
    execute: &Execute,
    case: &Case,
    transport: &str,
    fixtures_root: &Path,
    server: Option<&ServerHandle>,
    registry_base: Option<&str>,
    subroot: Option<&str>,
) -> (&'static str, String) {
    let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        // Dropped on a return and on a panic alike.
        let _env = CaseEnv::apply(&case.env);
        execute(
            case,
            transport,
            fixtures_root,
            server,
            registry_base,
            subroot,
        )
    }));
    match outcome {
        Ok(Ok(())) => ("pass", String::new()),
        Ok(Err(detail)) => ("fail", detail),
        Err(payload) => {
            let raised = payload
                .downcast_ref::<String>()
                .cloned()
                .or_else(|| payload.downcast_ref::<&str>().map(|s| s.to_string()))
                .unwrap_or_else(|| "a non-string payload".to_string());
            ("fail", format!("the runner panicked: {raised}"))
        }
    }
}

/// Which call a case makes, by its id (and, for the registry-open driver, its
/// `request.opens`), in the order `execute_case_with` dispatches.
#[derive(Clone, Copy, PartialEq, Eq)]
enum CallKind {
    ResolveBuild,
    Prune,
    Goldens,
    Fixtures,
    Open,
    ListTags,
    ResolveInstalled,
    Ensure,
}

impl CallKind {
    fn of(case: &Case) -> CallKind {
        let id = case.id.as_str();
        if id.starts_with("resolve-build-") {
            CallKind::ResolveBuild
        } else if id.starts_with("prune-") {
            CallKind::Prune
        } else if id.starts_with("goldens-") {
            CallKind::Goldens
        } else if id.starts_with("fixtures-") {
            CallKind::Fixtures
        } else if case.request.opens.is_some() {
            CallKind::Open
        } else if id.starts_with("list-tags-") {
            CallKind::ListTags
        } else if id.starts_with("resolve-installed-") {
            CallKind::ResolveInstalled
        } else {
            CallKind::Ensure
        }
    }

    fn name(self) -> &'static str {
        match self {
            CallKind::ResolveBuild => "resolve-build",
            CallKind::Prune => "prune",
            CallKind::Goldens => "goldens",
            CallKind::Fixtures => "fixtures",
            CallKind::Open => "open",
            CallKind::ListTags => "list-tags",
            CallKind::ResolveInstalled => "resolve-installed",
            CallKind::Ensure => "ensure",
        }
    }

    /// Whether the call returns a build, and with it a version: an ensure, an
    /// open and a resolve-installed do; nothing else does.
    fn returns_a_build(self) -> bool {
        matches!(
            self,
            CallKind::Open | CallKind::ResolveInstalled | CallKind::Ensure
        )
    }
}

/// `expect.version`, `expect.build` and the signers are judged only on a call
/// that returns a build. Set on any other call, they would be judged against
/// nothing, so the pair fails instead, naming the field. So does a case whose
/// call returns a build and that does not say who signed it.
fn expect_fits_kind(expect: &Expect, kind: CallKind) -> Result<(), String> {
    if kind.returns_a_build() && expect.ok {
        if expect.signed_by.is_none() {
            return Err(
                "expect.signed_by is missing on a case whose call returns a build".to_string(),
            );
        }
        return Ok(());
    }
    for (field, set) in [
        ("signed_by", expect.signed_by.is_some()),
        ("record_signed_by", expect.record_signed_by.is_some()),
    ] {
        if set {
            return Err(format!(
                "expect.{field} is set on a case whose call returns no build"
            ));
        }
    }
    if kind.returns_a_build() {
        return Ok(());
    }
    for (field, set) in [
        ("version", expect.version.is_some()),
        ("build", expect.build.is_some()),
    ] {
        if set {
            return Err(format!(
                "expect.{field} is set on a {} call, which returns no {field}",
                kind.name()
            ));
        }
    }
    Ok(())
}

/// What a plant test does around one pair's call (`execute_case_with`).
/// `execute_case` runs with neither.
#[derive(Default)]
struct Hooks<'a> {
    /// Runs once the pair is staged and the fetch layer's request log is open,
    /// just before the call, as if the binding did it first: its error is the
    /// pair's.
    before_call: Option<&'a BeforeCall<'a>>,
    /// Runs as soon as a call returns a build, with the library path the build
    /// names, before anything is judged.
    after_call: Option<&'a dyn Fn(&Path)>,
}

/// A plant's step just before a pair's call (`Hooks::before_call`).
type BeforeCall<'a> = dyn Fn(&Staged) -> Result<(), String> + 'a;

/// Builds the options of one call, given the index-rename race hook, if any.
type BuildOptions<'a> = dyn Fn(Option<Box<dyn Fn()>>) -> Options + 'a;

/// What a pair's call is given, as `Hooks::before_call` sees it.
struct Staged<'a> {
    bases: &'a [String],
    system_dirs: &'a [PathBuf],
}

fn execute_case(
    case: &Case,
    transport: &str,
    fixtures_root: &Path,
    server: Option<&ServerHandle>,
    registry_base: Option<&str>,
    subroot: Option<&str>,
) -> Result<(), String> {
    execute_case_with(
        &Hooks::default(),
        case,
        transport,
        fixtures_root,
        server,
        registry_base,
        subroot,
    )
}

fn execute_case_with(
    hooks: &Hooks,
    case: &Case,
    transport: &str,
    fixtures_root: &Path,
    server: Option<&ServerHandle>,
    registry_base: Option<&str>,
    subroot: Option<&str>,
) -> Result<(), String> {
    // What the case expects is read before anything is staged: a request
    // pattern this runner cannot parse, or an expectation the call cannot
    // produce, fails the pair whatever the call would have done.
    let patterns = case
        .expect
        .requests
        .none_matching
        .iter()
        .map(|p| RequestPattern::parse(p))
        .collect::<Result<Vec<_>, _>>()?;
    let kind = CallKind::of(case);
    expect_fits_kind(&case.expect, kind)?;

    // Every case starts as a new process would: no kept revocation outcome (the
    // cases reuse manifests across cache directories).
    ocifetch::revocation::reset_revocation_memo_for_tests();

    // `{base}`/`{base2}`'s per-transport expansion (docs/guides/fetch-v1.md
    // §10, "{base2}" decided 2026-10-02 by lane 0B). `{base}` is the primary
    // origin; `{base2}` (http transport only) is server.py's SECOND origin,
    // with its own response-sequence cursor keyed on `(case id, origin,
    // method, path)` — used by a case needing two genuinely independent
    // bases over the same id (`mirror-failover-5xx`,
    // `mirror-failover-digest-404`: base[0]'s scripted failures exhaust,
    // base[1]/`{base2}` serves the real content from a cursor that never
    // shared state with base[0]'s). `mirror-no-failover-on-verify-fail` uses
    // `{base}` twice with a literal suffix on the second
    // (`{base}-never-contacted`) — same origin, deliberately never reached —
    // which is why the two tokens are substituted independently rather than
    // by counting `{base}` occurrences. For file, both tokens resolve to the
    // one tree per case.
    let (primary_base, second_base) = match transport {
        "file" => {
            let b = format!(
                "file://{}/trees/{}/v2/chtypes/v1",
                fixtures_root.display(),
                case.tree
            );
            (b.clone(), b)
        }
        "http" => {
            let server =
                server.ok_or_else(|| "http transport but the server did not start".to_string())?;
            (
                format!("http://127.0.0.1:{}/s-{}/chtypes/v1", server.port, case.id),
                format!(
                    "http://127.0.0.1:{}/s-{}/chtypes/v1",
                    server.second_port, case.id
                ),
            )
        }
        "registry" => {
            let b = registry_base
                .ok_or_else(|| "registry transport with no registry base set".to_string())?
                .to_string();
            (b.clone(), b)
        }
        other => return Err(format!("unsupported transport {other:?}")),
    };
    let bases: Vec<String> = case
        .request
        .bases
        .iter()
        .map(|template| {
            template
                .replace("{base2}", &second_base)
                .replace("{base}", &primary_base)
        })
        .collect();

    let cache_dir = stage_cache(fixtures_root, &case.setup.cache, subroot)
        .map_err(|e| format!("staging cache {:?}: {e}", case.setup.cache))?;
    // An explicit cache directory is used through the contract's subroot, so
    // that is where a seeded layout lives (none for the v1 contract).
    let layout_dir: PathBuf = match subroot {
        Some(s) => cache_dir.path().join(s),
        None => cache_dir.path().to_path_buf(),
    };
    // Each system directory is a scratch copy of `layouts/<name>`, never the
    // repository's own: pre-installed below, then read-only for the call.
    let mut system_dirs = Vec::new();
    for name in &case.setup.system_dirs {
        system_dirs.push(
            SystemDir::stage(fixtures_root, name)
                .map_err(|e| format!("staging system dir {name:?}: {e}"))?,
        );
    }
    let lock_path = cache_dir.path().join("chtypes.lock");
    if let Some(lock_name) = &case.setup.lock {
        let src = fixtures_root
            .join("locks")
            .join("inputs")
            .join(format!("{lock_name}.json"));
        std::fs::copy(&src, &lock_path)
            .map_err(|e| format!("staging lock {:?}: {e} (from {})", lock_name, src.display()))?;
    }
    // `before_index_rename_hook` (docs/guides/fetch-v1.md §10): the name of a
    // race hook the RUNNER installs. `index-race-reapply` is the only one in
    // use: it simulates a second process completing its own `index.json`
    // write between this fetch's read and its own rename, so the
    // read-check-rename loop must observe the change and re-merge onto it
    // rather than clobber it.
    let competing_digest = format!("sha256:{}", "c0ffee00".repeat(8));
    let before_index_rename: Option<Box<dyn Fn()>> = match case.setup.before_index_rename_hook {
        None => None,
        Some(ref name) if name == "index-race-reapply" => {
            let root = layout_dir.clone();
            let digest = competing_digest.clone();
            let fired = std::cell::Cell::new(false);
            Some(Box::new(move || {
                if fired.replace(true) {
                    return;
                }
                let _ = ocifetch::layout::record_in_index(
                    &root,
                    &digest,
                    1,
                    ocifetch::constants::MEDIA_TYPE_MANIFEST,
                    None,
                    None,
                );
            }))
        }
        Some(ref other) => return Err(format!("unknown before_index_rename_hook {other:?}")),
    };
    let mut before_index_rename = before_index_rename;

    // The `installed.json` test-setup convention (docs/guides/fetch-v1.md
    // §10, "Cache fixtures and `installed.json`"): the cache and every system
    // directory are pre-installed from their own installed.json, then each
    // system directory is made read-only.
    pre_install(&layout_dir, case)?;
    for dir in &system_dirs {
        pre_install(dir.path(), case)?;
    }
    for dir in &mut system_dirs {
        dir.make_read_only()
            .map_err(|e| format!("making {} read-only: {e}", dir.path().display()))?;
    }
    let system_dir_paths: Vec<PathBuf> =
        system_dirs.iter().map(|d| d.path().to_path_buf()).collect();

    // records_intact: each named install's directory, as the pre-install left
    // it, compared after the call.
    let mut intact_before = Vec::new();
    for d in &case.expect.records_intact {
        let snap = snapshot_install(&layout_dir, d);
        if snap.is_empty() {
            return Err(format!(
                "records_intact: {d} is not installed before the call"
            ));
        }
        intact_before.push((d.clone(), snap));
    }

    // setup.held: each named build held by this process, as a process using
    // it holds it, through the very call a registry makes before a load.
    for d in &case.setup.held {
        let hex = d.strip_prefix("sha256:").unwrap_or(d);
        let dir = layout_dir
            .join(ocifetch::constants::CACHE_UNPACKED_DIR)
            .join(hex);
        let got = ocifetch::hold::hold(&dir);
        if got != ocifetch::hold::HoldState::Held {
            return Err(format!("held: holding {d} = {got:?}, want Held"));
        }
    }
    // A prune- case compares every file of the layout before and after.
    let files_before = if kind == CallKind::Prune {
        layout_files(&layout_dir)
    } else {
        Vec::new()
    };

    // The case's `env` map is in the process environment for this pair
    // (`CaseEnv`, in `run_case`): the fetch layer reads each variable itself.

    // A real Clock would make every retry/backoff case actually sleep its
    // real duration — seconds per case, and the suite has a few dozen
    // retry-shaped ones, which is how a CI job's timeout gets hit. The
    // plan's own seam takes an injected sleep(seconds)/now() specifically
    // "so retry cases run instantly" (plan §1.1.1); FakeClock is that
    // injection, and it doubles as the exact collector `expect.sleeps`
    // checks against.
    let recorded_sleeps = Arc::new(Mutex::new(Vec::new()));
    let fake_clock = || -> Box<dyn ocifetch::http::Clock> {
        Box::new(FakeClock {
            sleeps: recorded_sleeps.clone(),
        })
    };

    // The dev channel's alias step (docs/guides/fetch-v1.md §3), under the
    // case's fixture fingerprint, until this case returns; `None` leaves the v1
    // contract as it is.
    let _alias = case
        .request
        .own_fingerprint
        .as_deref()
        .map(ocifetch::channel::use_own_fingerprint_for_tests);

    // The options of one call: a case that opens a build more than once makes
    // a call (a lookup, then a check) per open.
    let build_options = |before_index_rename: Option<Box<dyn Fn()>>| Options {
        platform: Some(case.request.platform.clone()),
        bases: Some(bases.clone()),
        cache_dir: Some(cache_dir.path().to_string_lossy().to_string()),
        system_dirs: system_dir_paths.clone(),
        offline: case.request.offline,
        frozen: case.request.frozen,
        lock_path: Some(lock_path.clone()),
        lock_write: case.request.lock_write,
        update: case.request.update,
        allow_unsigned: case.request.allow_unsigned,
        strict_cache: None,
        allow_revoked: case.request.allow_revoked,
        require_revocation_check: case.request.require_revocation_check,
        trusted_keys: case_trusted_keys(case),
        token: None,
        clock: Some(fake_clock()),
        before_index_rename,
    };
    // A build a call returned, to the plant that tampers with it.
    let returned = |result: &Result<ensure::Resolved, ocifetch::error::Error>| {
        if let (Some(after), Ok(resolved)) = (hooks.after_call, result) {
            after(&resolved.library_path);
        }
    };

    // The fetch layer's own request log, from here until the call returns:
    // every request it sends and every object it reads through a `file://`
    // base, on every transport. It is one per process, and this runner runs
    // its pairs one at a time on one thread, in a process of its own
    // (`alone`): `RequestLog::open` refuses a second log while one is open.
    let client_log = ocifetch::http::request_log::RequestLog::open();
    if let Some(before) = hooks.before_call {
        before(&Staged {
            bases: &bases,
            system_dirs: &system_dir_paths,
        })?;
    }
    // Each call's outcome, judged, and the warnings of every call that
    // returned: a call that failed returns none, so contributes none.
    let (mut outcome, warnings): (Result<(), String>, Vec<String>) = match kind {
        CallKind::ResolveBuild => {
            // What a request resolves to on every platform, never a layer
            // (docs/guides/fetch-v1.md §10). resolve-build- and prune- cases
            // read nothing else of the request first (a prune case's spelling
            // is empty).
            let result = ocifetch::resolve::resolve(&case.request.spelling, build_options(None));
            let warnings = match &result {
                Ok((_, warnings)) => warnings.clone(),
                Err(_) => Vec::new(),
            };
            (check_resolutions(&case.expect, result), warnings)
        }
        CallKind::Prune => {
            let outcome = match &case.request.prune {
                Some(p) => check_prune(
                    &case.expect,
                    ocifetch::prune::prune(
                        build_options(None),
                        p.line.as_deref(),
                        p.keep,
                        p.dry_run,
                    ),
                    &layout_dir,
                    &files_before,
                ),
                None => Err("a prune- case without request.prune".to_string()),
            };
            (outcome, Vec::new())
        }
        CallKind::Goldens | CallKind::Fixtures => {
            let predicate_type = if kind == CallKind::Goldens {
                ocifetch::constants::PREDICATE_TYPE_GOLDENS
            } else {
                ocifetch::constants::PREDICATE_TYPE_FIXTURES
            };
            let mut options = build_options(None);
            let result = run_generic_fetch(case, &bases, predicate_type, &mut options);
            // A signed fetch's warnings are its result's own, counted as an
            // ensure's are.
            let warnings = match &result {
                Ok(signed) => signed.warnings.clone(),
                Err(_) => Vec::new(),
            };
            (check_generic_expectation(&case.expect, result), warnings)
        }
        CallKind::Open => {
            // The registry-open driver (docs/guides/fetch-v1.md §10): the two
            // calls a registry makes before it loads a build, N times in one
            // process; the last open is judged and every open's warnings are
            // counted.
            let opens = case.request.opens.unwrap_or_default();
            let (result, warnings) = run_opens(case, opens, &build_options);
            returned(&result);
            (check_expectation(&case.expect, &result), warnings)
        }
        CallKind::ListTags => {
            // The listing (docs/guides/fetch-v1.md §10): what `chtypes list`
            // names as published, from the registry's tags/list.
            let options = build_options(before_index_rename.take());
            (
                check_listing(&case.expect, ocifetch::tags::published_versions(&options)),
                Vec::new(),
            )
        }
        CallKind::ResolveInstalled | CallKind::Ensure => {
            let options = build_options(before_index_rename.take());
            let result = if kind == CallKind::ResolveInstalled {
                // The cache-only seam entry (docs/guides/fetch-v1.md §10): a miss
                // is reported as CHTYPES_ARTIFACT_MISSING, the code --offline gives.
                ensure::resolve_installed(&case.request.spelling, &case.request.platform, options)
                    .and_then(|found| {
                        found.ok_or_else(|| {
                            ocifetch::error::Error::ArtifactMissing(format!(
                                "no installed artifact satisfies {}",
                                case.request.spelling
                            ))
                        })
                    })
            } else {
                ensure::ensure(&case.request.spelling, options)
            };
            returned(&result);
            let warnings = match &result {
                Ok(resolved) => resolved.warnings.clone(),
                Err(_) => Vec::new(),
            };
            let outcome = check_expectation(&case.expect, &result)
                .and_then(|()| match &case.expect.lock_after {
                    Some(name) => check_lock_after(fixtures_root, name, &lock_path),
                    None => Ok(()),
                })
                .and_then(|()| {
                    if case.setup.before_index_rename_hook.is_some() {
                        check_index_has_both(&layout_dir, &competing_digest)
                    } else {
                        Ok(())
                    }
                });
            (outcome, warnings)
        }
    };
    let client_lines = client_log.lines();
    drop(client_log);

    // expect.warnings and expect.warnings_max, on every outcome.
    if outcome.is_ok() {
        outcome = check_warnings(&case.expect, &warnings);
    }

    if outcome.is_ok() {
        let got_sleeps = recorded_sleeps.lock().unwrap().clone();
        if got_sleeps != case.expect.sleeps {
            outcome = Err(format!(
                "sleeps = {got_sleeps:?}, want {:?}",
                case.expect.sleeps
            ));
        }
    }

    // `requests.max` and `none_matching` against the fetch layer's own log,
    // on every transport.
    if outcome.is_ok() {
        outcome = check_request_lines("client", &case.expect.requests, &patterns, &client_lines);
    }

    // On http, the fixture server's log as well: `requests.max`,
    // `none_matching`, `auth_on_second_origin` and `redirects_followed`.
    if transport == "http" {
        if let Some(server) = server {
            match fetch_request_log(server.port, &case.id) {
                Ok(log) if outcome.is_ok() => {
                    outcome = check_server_log(&case.expect.requests, &patterns, &log)
                }
                Ok(_) => {}
                Err(e) if outcome.is_ok() => outcome = Err(format!("reading the request log: {e}")),
                Err(_) => {}
            }
        }
    }

    // expect.stored_revocations: each named build's entry holds the stored
    // revocation, whose sha256 is the bundle digest named.
    if outcome.is_ok() {
        for stored in &case.expect.stored_revocations {
            let hex = stored
                .manifest
                .strip_prefix("sha256:")
                .unwrap_or(&stored.manifest);
            let path = layout_dir
                .join(ocifetch::constants::CACHE_UNPACKED_DIR)
                .join(hex)
                .join(ocifetch::constants::CACHE_REVOCATION_RECORD);
            let got = std::fs::read(&path)
                .map(|bytes| ocifetch::oci::sha256_hex(&bytes))
                .unwrap_or_default();
            if format!("sha256:{got}") != stored.bundle {
                outcome = Err(format!(
                    "stored_revocations: {} holds sha256 {got:?}, want {}",
                    path.display(),
                    stored.bundle
                ));
                break;
            }
        }
    }

    if outcome.is_ok() {
        for (d, before) in &intact_before {
            if snapshot_install(&layout_dir, d) != *before {
                outcome = Err(format!("records_intact: the install of {d} changed"));
                break;
            }
        }
    }

    outcome
}

/// `expect.warnings` (each must be contained in some warning) and
/// `expect.warnings_max`, against the warnings of every call in the case that
/// returned, whatever the outcome.
fn check_warnings(expect: &Expect, warnings: &[String]) -> Result<(), String> {
    for want in &expect.warnings {
        if !warnings.iter().any(|got| got.contains(want.as_str())) {
            return Err(format!(
                "warnings {warnings:?} do not contain a warning matching {want:?}"
            ));
        }
    }
    if let Some(max) = expect.warnings_max {
        if warnings.len() > max {
            return Err(format!(
                "{} warnings, want at most {max}: {warnings:?}",
                warnings.len()
            ));
        }
    }
    Ok(())
}

/// The `installed.json` convention (docs/guides/fetch-v1.md §10): a layout
/// that carries one names manifest digests that must already be INSTALLED
/// (unpacked, with a verified.json record), not merely present as blobs,
/// before the call. Each is installed from the layout's own local blobs,
/// offline. Only a missing installed.json means there is nothing to install:
/// any other failure to read, parse or install fails the pair, naming the
/// file.
fn pre_install(layout_dir: &Path, case: &Case) -> Result<(), String> {
    let marker_path = layout_dir.join("installed.json");
    let failed = |what: String| format!("pre-installing {}: {what}", marker_path.display());
    let bytes = match std::fs::read(&marker_path) {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(failed(format!("reading it: {e}"))),
    };
    let marker: InstalledMarker =
        serde_json::from_slice(&bytes).map_err(|e| failed(format!("parsing it: {e}")))?;
    let trust = ocifetch::dsse::trusted_keys(case_trusted_keys(case).as_deref())
        .map_err(|e| failed(format!("building the trust list: {e}")))?;
    for digest in &marker.installed {
        // Each build is installed for the platform its own index entry names
        // (a layout may hold several platforms' builds), else the case's.
        let platform =
            indexed_platform(layout_dir, digest).unwrap_or_else(|| case.request.platform.clone());
        ocifetch::ensure::install_from_local_blobs(
            layout_dir, layout_dir, digest, &platform, &trust,
        )
        .map_err(|e| failed(format!("installing {digest}: {e}")))?;
    }
    Ok(())
}

/// A system directory as a pair hands it to the call: a scratch copy of
/// `layouts/<name>`, pre-installed, then read-only (directories 0555, files
/// 0444). Dropping it gives write back before its scratch directory is
/// removed.
struct SystemDir {
    dir: tempdir::TempDir,
}

impl SystemDir {
    fn stage(fixtures_root: &Path, name: &str) -> std::io::Result<SystemDir> {
        let dir = tempdir::TempDir::new("ocifetch-conformance-system")?;
        copy_dir_all(&fixtures_root.join("layouts").join(name), dir.path())?;
        Ok(SystemDir { dir })
    }

    fn path(&self) -> &Path {
        self.dir.path()
    }

    fn make_read_only(&mut self) -> std::io::Result<()> {
        set_tree_writable(self.dir.path(), false)
    }
}

impl Drop for SystemDir {
    fn drop(&mut self) {
        // The scratch directory (dropped right after this) cannot be removed
        // from under read-only directories.
        let _ = set_tree_writable(self.dir.path(), true);
    }
}

/// Every directory and file under `root`, `root` included, read-only or
/// writable by its owner again. Links are left as they are.
fn set_tree_writable(root: &Path, writable: bool) -> std::io::Result<()> {
    let meta = std::fs::symlink_metadata(root)?;
    if meta.file_type().is_symlink() {
        return Ok(());
    }
    let is_dir = meta.is_dir();
    // A directory is opened for writing before its entries are walked, and
    // closed after: either way its entries can be listed.
    if is_dir && writable {
        set_writable(root, true, true)?;
    }
    if is_dir {
        for entry in std::fs::read_dir(root)? {
            set_tree_writable(&entry?.path(), writable)?;
        }
    }
    if !(is_dir && writable) {
        set_writable(root, is_dir, writable)?;
    }
    Ok(())
}

#[cfg(unix)]
fn set_writable(path: &Path, is_dir: bool, writable: bool) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let mode = match (is_dir, writable) {
        (true, true) => 0o755,
        (true, false) => 0o555,
        (false, true) => 0o644,
        (false, false) => 0o444,
    };
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
}

#[cfg(not(unix))]
fn set_writable(path: &Path, _is_dir: bool, writable: bool) -> std::io::Result<()> {
    let mut permissions = std::fs::metadata(path)?.permissions();
    permissions.set_readonly(!writable);
    std::fs::set_permissions(path, permissions)
}

/// The registry-open driver (docs/guides/fetch-v1.md §10): `opens` times,
/// `resolve_installed` then `check_installed`, in one process. The last open is
/// the answer. Beside it, the warnings of every call that returned: each
/// open's lookup, and each check that passed. A check that fails returns no
/// warnings, so contributes none; the opens before it still count.
fn run_opens(
    case: &Case,
    opens: u32,
    build_options: &BuildOptions,
) -> (
    Result<ensure::Resolved, ocifetch::error::Error>,
    Vec<String>,
) {
    let mut warnings: Vec<String> = Vec::new();
    let mut last = Err(ocifetch::error::Error::ArtifactMissing(
        "the case opens nothing".to_string(),
    ));
    for _ in 0..opens {
        let found = ensure::resolve_installed(
            &case.request.spelling,
            &case.request.platform,
            build_options(None),
        )
        .and_then(|found| {
            found.ok_or_else(|| {
                ocifetch::error::Error::ArtifactMissing(format!(
                    "no installed artifact satisfies {}",
                    case.request.spelling
                ))
            })
        });
        last = found.and_then(|resolved| {
            warnings.extend(resolved.warnings.clone());
            let checked = ensure::check_installed(&resolved, build_options(None))?;
            warnings.extend(checked);
            Ok(resolved)
        });
    }
    (last, warnings)
}

/// The platform key `layout_dir`'s own `index.json` gives `digest`, if any.
fn indexed_platform(layout_dir: &Path, digest: &str) -> Option<String> {
    let bytes = std::fs::read(layout_dir.join("index.json")).ok()?;
    let index: serde_json::Value = serde_json::from_slice(&bytes).ok()?;
    let entry = index["manifests"]
        .as_array()?
        .iter()
        .find(|d| d["digest"].as_str() == Some(digest))?;
    let (os, arch) = (
        entry["platform"]["os"].as_str()?,
        entry["platform"]["architecture"].as_str()?,
    );
    ocifetch::constants::PLATFORMS
        .iter()
        .find(|p| p.os == os && p.architecture == arch)
        .map(|p| p.key.to_string())
}

/// A `resolve-build-` case: the call's outcome, and when it succeeded its
/// answer, row by row, against `expect.resolutions`. Its warnings are judged
/// by the caller (`check_warnings`).
fn check_resolutions(
    expect: &Expect,
    result: Result<(Vec<ocifetch::resolve::Resolution>, Vec<String>), ocifetch::error::Error>,
) -> Result<(), String> {
    match (expect.ok, result) {
        (true, Ok((resolutions, _))) => {
            if let Some(want) = &expect.resolutions {
                let got: Vec<ResolutionExpect> = resolutions
                    .into_iter()
                    .map(|r| ResolutionExpect {
                        platform: r.platform,
                        version: r.version,
                        build: r.build,
                        manifest: r.manifest,
                    })
                    .collect();
                if got != *want {
                    return Err(format!("resolved {got:?}, want {want:?}"));
                }
            }
            Ok(())
        }
        (false, Err(e)) => check_failure(expect, &e),
        (true, Err(e)) => Err(format!("expected ok, got {e} ({})", e.code())),
        (false, Ok((resolutions, _))) => Err(format!(
            "expected failure {:?}, got {} resolutions",
            expect.code,
            resolutions.len()
        )),
    }
}

/// A `prune-` case: the call's outcome, and when it succeeded its report, then
/// the layout it left: every path in `expect.prune.gone` is gone, every other
/// file the layout held before the call is still there, and `index.json` lists
/// exactly `expect.prune.index_after`.
fn check_prune(
    expect: &Expect,
    result: Result<Vec<ocifetch::prune::Superseded>, ocifetch::error::Error>,
    layout_dir: &Path,
    before: &[String],
) -> Result<(), String> {
    let pruned = match (expect.ok, result) {
        (true, Ok(pruned)) => pruned,
        (false, Err(e)) => return check_failure(expect, &e),
        (true, Err(e)) => return Err(format!("expected ok, got {e} ({})", e.code())),
        (false, Ok(pruned)) => {
            return Err(format!(
                "expected failure {:?}, got {} reported",
                expect.code,
                pruned.len()
            ));
        }
    };
    let Some(want) = &expect.prune else {
        return Ok(());
    };
    let (in_use, removed): (Vec<_>, Vec<_>) = pruned.into_iter().partition(|s| s.in_use);
    let removed: Vec<String> = removed.into_iter().map(|s| s.manifest).collect();
    let in_use: Vec<String> = in_use.into_iter().map(|s| s.manifest).collect();
    if removed != want.removed {
        return Err(format!(
            "prune reported removed {removed:?}, want {:?}",
            want.removed
        ));
    }
    if in_use != want.in_use {
        return Err(format!(
            "prune reported in use {in_use:?}, want {:?}",
            want.in_use
        ));
    }
    let under_gone = |rel: &str| {
        want.gone
            .iter()
            .any(|g| rel == g || rel.starts_with(&format!("{g}/")))
    };
    let want_files: Vec<String> = before
        .iter()
        .filter(|rel| !under_gone(rel.as_str()))
        .cloned()
        .collect();
    let after = layout_files(layout_dir);
    if after != want_files {
        return Err(format!(
            "the layout after the prune holds {after:?}, want {want_files:?}"
        ));
    }
    for g in &want.gone {
        if std::fs::symlink_metadata(layout_dir.join(g)).is_ok() {
            return Err(format!("{g} is still there after the prune"));
        }
    }
    let index: Vec<String> = match std::fs::read(layout_dir.join("index.json")) {
        Ok(bytes) => {
            let doc: serde_json::Value = serde_json::from_slice(&bytes)
                .map_err(|e| format!("index.json after the prune: {e}"))?;
            doc["manifests"]
                .as_array()
                .map(|m| {
                    m.iter()
                        .filter_map(|d| d["digest"].as_str().map(str::to_string))
                        .collect()
                })
                .unwrap_or_default()
        }
        Err(_) => Vec::new(),
    };
    if index != want.index_after {
        return Err(format!(
            "index.json lists {index:?} after the prune, want {:?}",
            want.index_after
        ));
    }
    Ok(())
}

/// Every file under `dir`, as `/`-separated relative paths, sorted. index.json,
/// whose bytes a prune rewrites, is one of them, and its entries are compared
/// on their own.
fn layout_files(dir: &Path) -> Vec<String> {
    fn walk(dir: &Path, root: &Path, out: &mut Vec<String>) {
        let Ok(entries) = std::fs::read_dir(dir) else {
            return;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            let Ok(meta) = std::fs::symlink_metadata(&path) else {
                continue;
            };
            if meta.is_dir() {
                walk(&path, root, out);
            } else if let Ok(rel) = path.strip_prefix(root) {
                out.push(rel.to_string_lossy().into_owned());
            }
        }
    }
    let mut out = Vec::new();
    walk(dir, dir, &mut out);
    out.sort();
    out
}

/// Every file under `<cache>/unpacked/sha256/<hex>/`, by relative path, as its
/// sha256: what `expect.records_intact` compares before and after a call.
fn snapshot_install(
    cache_root: &Path,
    manifest_digest: &str,
) -> std::collections::BTreeMap<String, String> {
    fn walk(dir: &Path, root: &Path, out: &mut std::collections::BTreeMap<String, String>) {
        let Ok(entries) = std::fs::read_dir(dir) else {
            return;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                walk(&path, root, out);
            } else if let Ok(bytes) = std::fs::read(&path) {
                let rel = path
                    .strip_prefix(root)
                    .unwrap_or(&path)
                    .display()
                    .to_string();
                out.insert(rel, ocifetch::oci::sha256_hex(&bytes));
            }
        }
    }
    let hex = manifest_digest
        .strip_prefix("sha256:")
        .unwrap_or(manifest_digest);
    let root = cache_root.join("unpacked").join("sha256").join(hex);
    let mut out = std::collections::BTreeMap::new();
    walk(&root, &root, &mut out);
    out
}

/// A `list-tags-` case: the listing must equal `expect.tags`, in order.
fn check_listing(
    expect: &Expect,
    result: std::result::Result<Vec<String>, ocifetch::error::Error>,
) -> Result<(), String> {
    match (expect.ok, result) {
        (true, Ok(listed)) => match &expect.tags {
            Some(want) if listed != *want => Err(format!("listed {listed:?}, want {want:?}")),
            _ => Ok(()),
        },
        (false, Ok(listed)) => Err(format!(
            "expected failure {:?}, got the listing {listed:?}",
            expect.code
        )),
        (true, Err(e)) => Err(format!("expected ok, got {e} ({})", e.code())),
        (false, Err(e)) => check_failure(expect, &e),
    }
}

/// After an `index-race-reapply` case: the cache's `index.json` must list
/// BOTH the competing writer's entry and this fetch's own — the loser of the
/// race re-merged onto the winner's file instead of clobbering it.
fn check_index_has_both(cache_root: &Path, competing_digest: &str) -> Result<(), String> {
    let path = cache_root.join("index.json");
    let bytes = std::fs::read(&path).map_err(|e| format!("reading {}: {e}", path.display()))?;
    let index: serde_json::Value =
        serde_json::from_slice(&bytes).map_err(|e| format!("parsing {}: {e}", path.display()))?;
    let digests: Vec<&str> = index["manifests"]
        .as_array()
        .map(|m| m.iter().filter_map(|d| d["digest"].as_str()).collect())
        .unwrap_or_default();
    if !digests.contains(&competing_digest) {
        return Err(format!(
            "index.json lost the competing writer's entry {competing_digest}: {digests:?}"
        ));
    }
    if digests.len() < 2 {
        return Err(format!(
            "index.json lacks this fetch's own entry beside the competing one: {digests:?}"
        ));
    }
    Ok(())
}

/// A `goldens-`/`fixtures-` case's fetch (docs/guides/fetch-v1.md §10, "the
/// generic-fetch convention"). For goldens, `request.spelling` is the SUBJECT
/// (a platform manifest) the goldens object is a referrer of: find its
/// goldens-`artifactType` referrer first, then `fetch_signed` on that
/// referrer's digest. For fixtures, the repository is the sibling
/// `FIXTURES_REPO_SUFFIX` path under each base, reached by digest directly.
fn run_generic_fetch(
    case: &Case,
    bases: &[String],
    predicate_type: &str,
    options: &mut Options,
) -> Result<ensure::SignedArtifact, ocifetch::error::Error> {
    if case.id.starts_with("goldens-") {
        // `request.spelling` is the SUBJECT (a platform manifest):
        // `fetch_signed` itself discovers its goldens referrers, verifies each
        // and returns the highest revision (docs/guides/fetch-v1.md §9).
        ensure::fetch_signed(bases, &case.request.spelling, predicate_type, options)
    } else {
        let fixture_bases: Vec<String> = bases
            .iter()
            .map(|b| {
                format!(
                    "{}{}",
                    b.trim_end_matches('/'),
                    ocifetch::constants::FIXTURES_REPO_SUFFIX
                )
            })
            .collect();
        ensure::fetch_signed(
            &fixture_bases,
            &case.request.spelling,
            predicate_type,
            options,
        )
    }
}

#[derive(Deserialize)]
struct InstalledMarker {
    installed: Vec<String>,
}

/// A call that returns a build: its outcome, and when it succeeded the build
/// against `expect`. `expect.library_sha256` is the sha256 of the file at the
/// library path the call returned, read now, never what the build's signed
/// statement claims. Its warnings are judged by the caller
/// (`check_warnings`).
fn check_expectation(
    expect: &Expect,
    result: &Result<ensure::Resolved, ocifetch::error::Error>,
) -> Result<(), String> {
    match (expect.ok, result) {
        (true, Ok(resolved)) => {
            if let Some(want) = &expect.version {
                if &resolved.version != want {
                    return Err(format!("version = {:?}, want {want:?}", resolved.version));
                }
            }
            if let Some(want) = &expect.build {
                if &resolved.build != want {
                    return Err(format!("build = {:?}, want {want:?}", resolved.build));
                }
            }
            if let Some(want) = &expect.manifest {
                if &resolved.digests.manifest != want {
                    return Err(format!(
                        "manifest digest = {:?}, want {want:?}",
                        resolved.digests.manifest
                    ));
                }
            }
            if let Some(want) = &expect.library_sha256 {
                let path = &resolved.library_path;
                let bytes = std::fs::read(path)
                    .map_err(|e| format!("library_sha256: reading {}: {e}", path.display()))?;
                let got = ocifetch::oci::sha256_hex(&bytes);
                if &got != want {
                    return Err(format!(
                        "library_sha256 = {got:?}, want {want:?} (the file at {})",
                        path.display()
                    ));
                }
            }
            // expect.lock_after is checked by the caller (execute_case),
            // which has the fixtures root and the staged lock path; this
            // function only sees the resolve outcome.
            check_signer(expect, resolved)
        }
        (false, Err(e)) => check_failure(expect, e),
        (true, Err(e)) => Err(format!("expected ok, got {e} ({})", e.code())),
        (false, Ok(resolved)) => Err(format!(
            "expected failure {:?}, got ok (version {})",
            expect.code, resolved.version
        )),
    }
}

/// The build a call returned against `expect.signed_by`, and the record of that
/// build on disk, verified.json in the directory the call returned, against
/// `expect.record_signed_by`, which is `signed_by` where the case does not say
/// otherwise.
fn check_signer(expect: &Expect, resolved: &ensure::Resolved) -> Result<(), String> {
    /// A signer as the corpus writes it, null for none.
    fn text(signer: Option<&str>) -> &str {
        signer.unwrap_or("null")
    }
    let want = expect.signed_by.as_ref().and_then(|s| s.as_deref());
    let got = Some(resolved.signed_by.as_str()).filter(|s| !s.is_empty());
    if got != want {
        return Err(format!(
            "the returned build's signed_by = {}, want {}",
            text(got),
            text(want)
        ));
    }
    let want = match &expect.record_signed_by {
        Some(signer) => signer.as_deref(),
        None => want,
    };
    let path = resolved
        .library_path
        .with_file_name(ocifetch::constants::CACHE_VERIFIED_RECORD);
    let bytes = std::fs::read(&path)
        .map_err(|e| format!("the record's signed_by: {}: {e}", path.display()))?;
    let record: serde_json::Value = serde_json::from_slice(&bytes)
        .map_err(|e| format!("the record's signed_by: {}: {e}", path.display()))?;
    let got = match record.get("signed_by") {
        Some(serde_json::Value::Null) => None,
        Some(serde_json::Value::String(signer)) => Some(signer.as_str()),
        Some(other) => {
            return Err(format!(
                "the record's signed_by: {} holds {other}, neither a key id nor null",
                path.display()
            ));
        }
        None => {
            return Err(format!(
                "the record's signed_by: {} has no such member",
                path.display()
            ));
        }
    };
    if got != want {
        return Err(format!(
            "the record's signed_by = {}, want {} ({})",
            text(got),
            text(want),
            path.display()
        ));
    }
    Ok(())
}

/// `expect.lock_after`: the lock file the case just wrote must equal
/// `locks/expected/<name>.json` byte-for-structure (key order does not
/// matter — both are parsed as JSON before comparing).
fn check_lock_after(fixtures_root: &Path, name: &str, lock_path: &Path) -> Result<(), String> {
    let expected_path = fixtures_root
        .join("locks")
        .join("expected")
        .join(format!("{name}.json"));
    let expected_bytes = std::fs::read(&expected_path)
        .map_err(|e| format!("reading {}: {e}", expected_path.display()))?;
    let expected: serde_json::Value = serde_json::from_slice(&expected_bytes)
        .map_err(|e| format!("parsing {}: {e}", expected_path.display()))?;
    let got_bytes = std::fs::read(lock_path)
        .map_err(|e| format!("reading the written lock {}: {e}", lock_path.display()))?;
    let got: serde_json::Value = serde_json::from_slice(&got_bytes)
        .map_err(|e| format!("parsing the written lock {}: {e}", lock_path.display()))?;
    if got != expected {
        return Err(format!(
            "the written lock does not match {}:\n  got:      {got}\n  expected: {expected}",
            expected_path.display()
        ));
    }
    Ok(())
}

/// The "generic-fetch convention" (docs/guides/fetch-v1.md §10): a
/// `goldens-`/`fixtures-` case exercises `fetch_signed` instead of
/// `ensure()`. `expect.manifest`/`expect.library_sha256` name the fetched
/// artifact's OWN manifest digest and content hash — there is no "library"
/// file at all for this content, so `library_sha256` is checked against the
/// fetched bytes themselves, not against a predicate field. Its warnings are
/// judged by the caller (`check_warnings`).
fn check_generic_expectation(
    expect: &Expect,
    result: Result<ensure::SignedArtifact, ocifetch::error::Error>,
) -> Result<(), String> {
    match (expect.ok, result) {
        (true, Ok(signed)) => {
            if let Some(want) = &expect.manifest {
                if &signed.digests.manifest != want {
                    return Err(format!(
                        "manifest digest = {:?}, want {want:?}",
                        signed.digests.manifest
                    ));
                }
            }
            if let Some(want) = &expect.library_sha256 {
                let got = ocifetch::oci::sha256_hex(&signed.bytes);
                if &got != want {
                    return Err(format!("content sha256 = {got:?}, want {want:?}"));
                }
            }
            Ok(())
        }
        (false, Err(e)) => check_failure(expect, &e),
        (true, Err(e)) => Err(format!("expected ok, got {e} ({})", e.code())),
        (false, Ok(_)) => Err(format!("expected failure {:?}, got ok", expect.code)),
    }
}

/// One entry of the scripted server's per-case request log
/// (`GET /_log/s-<case-id>`, docs/guides/fetch-v1.md §10).
#[derive(Deserialize)]
struct RequestLogEntry {
    method: String,
    /// The path asked for, without its query.
    path: String,
    /// `primary` or `second`: which of the server's two origins was asked.
    origin: String,
    /// The request's headers, by the name the client sent.
    headers: HashMap<String, String>,
}

/// Read a case's request log from the scripted server's primary origin (the
/// log is shared process-wide, so either origin answers it the same way).
/// Only the `http` transport has one; every transport has the fetch layer's
/// own log beside it.
fn fetch_request_log(primary_port: u16, case_id: &str) -> Result<Vec<RequestLogEntry>, String> {
    let url = format!("http://127.0.0.1:{primary_port}/_log/s-{case_id}");
    let agent = ureq::Agent::new_with_defaults();
    let mut resp = agent
        .get(&url)
        .call()
        .map_err(|e| format!("GET {url}: {e}"))?;
    let body = resp
        .body_mut()
        .read_to_vec()
        .map_err(|e| format!("GET {url}: reading body: {e}"))?;
    serde_json::from_slice(&body).map_err(|e| format!("GET {url}: parsing JSON: {e}"))
}

/// `expect.requests.max` and `none_matching` against one request log, a line
/// `METHOD <target>` per request. `which` names the log in a failure:
/// `client`, the fetch layer's own (absolute URLs), or `server`, the fixture
/// server's (paths). `patterns` are `none_matching`, parsed, in order.
fn check_request_lines(
    which: &str,
    expect: &RequestsExpect,
    patterns: &[RequestPattern],
    lines: &[String],
) -> Result<(), String> {
    if let Some(max) = expect.max {
        if lines.len() as u64 > max {
            return Err(format!(
                "{which} log: {} request(s) logged, want at most {max}: {}",
                lines.len(),
                lines.join(", ")
            ));
        }
    }
    for (pattern, text) in patterns.iter().zip(&expect.none_matching) {
        let matched: Vec<&str> = lines
            .iter()
            .filter(|line| pattern.matches(line))
            .map(String::as_str)
            .collect();
        if !matched.is_empty() {
            return Err(format!(
                "{which} log: a logged request matched the forbidden pattern {text:?}: {}",
                matched.join(", ")
            ));
        }
    }
    Ok(())
}

/// `expect.requests` against the fixture server's log of one case (`http`
/// only): `max` and `none_matching` as on the fetch layer's own log, then
/// `auth_on_second_origin`, whether any request logged on the second origin
/// carried an `Authorization` header (by a case-insensitive name), then
/// `redirects_followed`: each target must have been asked for at least once,
/// on its origin, at its path (queries ignored). No other check stands in for
/// that one: a case whose redirect was never followed fails here, whatever
/// else it got right.
fn check_server_log(
    expect: &RequestsExpect,
    patterns: &[RequestPattern],
    log: &[RequestLogEntry],
) -> Result<(), String> {
    let lines: Vec<String> = log
        .iter()
        .map(|e| format!("{} {}", e.method, e.path))
        .collect();
    check_request_lines("server", expect, patterns, &lines)?;
    let auth_on_second = log.iter().any(|e| {
        e.origin == Origin::Second.label()
            && e.headers
                .keys()
                .any(|name| name.eq_ignore_ascii_case("authorization"))
    });
    if auth_on_second != expect.auth_on_second_origin {
        return Err(format!(
            "auth_on_second_origin = {auth_on_second}, want {}",
            expect.auth_on_second_origin
        ));
    }
    let without_query = |path: &str| path.split('?').next().unwrap_or_default().to_string();
    for want in &expect.redirects_followed {
        let origin = want.origin.label();
        let path = without_query(&want.path);
        if !log
            .iter()
            .any(|e| e.origin == origin && without_query(&e.path) == path)
        {
            return Err(format!(
                "redirect not followed: no request logged on the {origin} origin for {}",
                want.path
            ));
        }
    }
    Ok(())
}

/// `setup.cache`: `"empty"` is a fresh temp directory; any other name is a
/// pre-seeded layout (`layouts/<name>/`, e.g. `layouts/oras-preseed/`)
/// copied into a fresh temp directory, since `ensure()` writes into its
/// cache and a fixture tree must never be mutated in place.
fn stage_cache(
    fixtures_root: &Path,
    name: &str,
    subroot: Option<&str>,
) -> std::io::Result<tempdir::TempDir> {
    let dir = tempdir::TempDir::new("ocifetch-conformance-cache")?;
    if name != "empty" {
        let layout = match subroot {
            Some(s) => dir.path().join(s),
            None => dir.path().to_path_buf(),
        };
        copy_dir_all(&fixtures_root.join("layouts").join(name), &layout)?;
    }
    Ok(dir)
}

fn copy_dir_all(src: &Path, dst: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(dst)?;
    for entry in std::fs::read_dir(src)? {
        let entry = entry?;
        let dst_path = dst.join(entry.file_name());
        if entry.file_type()?.is_dir() {
            copy_dir_all(&entry.path(), &dst_path)?;
        } else {
            std::fs::copy(entry.path(), &dst_path)?;
        }
    }
    Ok(())
}

/// The scripted HTTP server (`scripts/fetch-v1/server.py`), invoked as
/// `--fixtures … --port 0`, started once and reused for every
/// `http`-transport case (plan §3.3: "It starts … once"). Prints `LISTENING
/// <port> <port2>` on stdout once ready. `<port2>` (`second_port`) is a
/// true second origin: used for cross-origin-redirect cases, and also as
/// what a mirror-failover case's `{base2}` resolves to — see
/// `execute_case`'s doc.
struct ServerHandle {
    child: Child,
    port: u16,
    second_port: u16,
}

impl ServerHandle {
    /// `None` if the script cannot be started (e.g. no `python3` on PATH) —
    /// callers then fail every `http`-transport case with a clear detail
    /// rather than aborting the whole suite, so `file`-transport cases still
    /// report their real verdicts.
    fn start(fixtures_root: &Path) -> Option<ServerHandle> {
        let script = locate_server_script()?;
        let mut child = Command::new("python3")
            .arg(script)
            .arg("--fixtures")
            .arg(fixtures_root)
            .arg("--port")
            .arg("0")
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()
            .ok()?;
        let stdout = child.stdout.take()?;
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        reader.read_line(&mut line).ok()?;
        let mut parts = line.split_whitespace();
        if parts.next()? != "LISTENING" {
            return None;
        }
        let port: u16 = parts.next()?.parse().ok()?;
        let second_port: u16 = parts.next().unwrap_or("0").parse().unwrap_or(0);
        // Keep draining stdout so the child never blocks on a full pipe.
        std::thread::spawn(move || {
            let mut sink = std::io::sink();
            let _ = std::io::copy(&mut reader.into_inner(), &mut sink);
        });
        Some(ServerHandle {
            child,
            port,
            second_port,
        })
    }
}

impl Drop for ServerHandle {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn locate_server_script() -> Option<PathBuf> {
    let candidate = repo_root()?
        .join("scripts")
        .join("fetch-v1")
        .join("server.py");
    candidate.is_file().then_some(candidate)
}

fn repo_root() -> Option<PathBuf> {
    // `rust/` is a direct child of the repository root.
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .map(Path::to_path_buf)
}

/// `"rust1.87.0"`-shaped, read from the compiler that actually built this
/// binary (`rustc --version`) rather than this crate's `rust-version`
/// floor, so the `1.87` and `stable` matrix legs report distinctly.
fn toolchain_string() -> String {
    if let Ok(v) = std::env::var("CHTYPES_V1_TOOLCHAIN") {
        return v;
    }
    // The parity gate (scripts/fetch-v1/parity.py) names Rust's two legs by
    // the matrix's own labels: the manifest's MSRV (`rust-version`) and
    // `stable`. The label is derived, not typed: a compiler whose
    // `major.minor` equals the manifest's `rust-version` is the MSRV leg,
    // anything else is `stable`.
    let output = Command::new("rustc").arg("--version").output();
    let version = output
        .ok()
        .filter(|o| o.status.success())
        .and_then(|o| String::from_utf8(o.stdout).ok())
        .and_then(|s| s.split_whitespace().nth(1).map(str::to_string));
    let Some(version) = version else {
        return "unknown".to_string();
    };
    let major_minor: Vec<&str> = version.split('.').take(2).collect();
    let msrv = env!("CARGO_PKG_RUST_VERSION");
    if !msrv.is_empty() && major_minor.join(".") == msrv {
        msrv.to_string()
    } else {
        "stable".to_string()
    }
}

/// A minimal `TempDir`: create-on-new, remove-on-drop. `src/ocifetch` has no
/// dependency on a temp-dir crate, and adding one is outside this lane's
/// `Cargo.toml` scope (plan §4 "Lane Rust"), so the test provides its own.
mod tempdir {
    use std::path::{Path, PathBuf};

    pub struct TempDir(PathBuf);

    impl TempDir {
        pub fn new(prefix: &str) -> std::io::Result<TempDir> {
            let mut path = std::env::temp_dir();
            let unique = format!(
                "{prefix}-{}-{:?}",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_nanos()
            );
            path.push(unique);
            std::fs::create_dir_all(&path)?;
            Ok(TempDir(path))
        }

        pub fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
}

// ---------------------------------------------------------------------------
// The runner's own guards, planted. Each `plant_*` test below runs the runner
// itself (`run_corpus_in`, the function `conformance` runs for each corpus)
// over the repository's own corpus, or one case of it, with one thing planted,
// and passes only when the run fails by its own named verdict. A plant that did
// not happen fails the test, and so does a run that merely panicked: neither is
// a caught plant. They need no variable set and no network: the corpus is found
// by path, and an `http` plant starts the fixture server on loopback.
// ---------------------------------------------------------------------------

const NOT_SELECTED: &str = "not selected by this test";

/// The repository's own fetch-v1 corpus. A copy of this crate without the
/// repository around it has none: the plants then skip by name, and fail
/// instead where `CHTYPES_REQUIRE_FIXTURES` is "1" (the repository's main CI).
fn repo_corpus(plant: &str) -> Option<PathBuf> {
    repo_corpus_of(&RUN_V1, plant)
}

/// The repository's own corpus of `run`: `tests/fixtures/fetch-v1` or
/// `fetch-v2`, absent as `repo_corpus` says.
fn repo_corpus_of(run: &Run, plant: &str) -> Option<PathBuf> {
    let name = if run.label == RUN_V1.label {
        "fetch-v1"
    } else {
        "fetch-v2"
    };
    let root = repo_root()?.join("tests").join("fixtures").join(name);
    if root.join("cases.json").is_file() {
        return Some(root);
    }
    assert!(
        std::env::var("CHTYPES_REQUIRE_FIXTURES").as_deref() != Ok("1"),
        "CHTYPES_REQUIRE_FIXTURES=1 and the {name} corpus is absent: {}",
        root.display()
    );
    eprintln!(
        "SKIP: {plant}: the {name} corpus is absent ({}); this plant did not run",
        root.display()
    );
    None
}

/// What one planted run did.
struct Planted {
    /// The run's own verdict, when it failed.
    failure: Option<String>,
    /// What the run panicked with, when it aborted instead.
    aborted: Option<String>,
    /// The rows of the report the run wrote: (id, transport, verdict, detail).
    rows: Vec<(String, String, String, String)>,
    /// The pairs the corpus names, less the transports left out; empty when
    /// this runner refuses the corpus.
    expected: Vec<(String, String)>,
    /// The run's summary and verdict lines.
    lines: Vec<String>,
    /// The run's label, which starts its summary lines.
    label: &'static str,
}

impl Planted {
    /// The row count on the run's summary line.
    fn produced(&self) -> Option<usize> {
        let prefix = format!("{} conformance: ", self.label);
        self.lines.iter().find_map(|line| {
            line.strip_prefix(prefix.as_str())?
                .split_once(" result(s) over ")?
                .0
                .parse()
                .ok()
        })
    }

    fn pairs(&self) -> Vec<(String, String)> {
        self.rows
            .iter()
            .map(|r| (r.0.clone(), r.1.clone()))
            .collect()
    }
}

/// Runs `run_corpus_in` over the repository's v1 corpus on the `file`
/// transport alone, with the plant the two closures carry, and reads back what
/// the run did.
fn planted_run(
    fixtures_root: PathBuf,
    execute: &Execute,
    keep_row: &dyn Fn(&ReportResult) -> bool,
) -> Planted {
    planted_run_on(&["http", "registry"], fixtures_root, execute, keep_row)
}

/// `planted_run`, leaving out the transports `left_out` names instead.
fn planted_run_on(
    left_out: &[&'static str],
    fixtures_root: PathBuf,
    execute: &Execute,
    keep_row: &dyn Fn(&ReportResult) -> bool,
) -> Planted {
    planted_run_in(&RUN_V1, left_out, fixtures_root, execute, keep_row)
}

/// `planted_run_on` for either corpus: `run` names which, and the contract its
/// cases run under.
fn planted_run_in(
    run: &Run,
    left_out: &[&'static str],
    fixtures_root: PathBuf,
    execute: &Execute,
    keep_row: &dyn Fn(&ReportResult) -> bool,
) -> Planted {
    let _contract = if run.label == RUN_V1.label {
        ocifetch::channel::use_fetch_v1_for_tests()
    } else {
        ocifetch::channel::use_prod_v2_for_tests()
    };
    let scratch = tempdir::TempDir::new("ocifetch-conformance-plant").expect("a scratch directory");
    let report_path = scratch.path().join("report.json");
    let inputs = Inputs {
        fixtures_root: fixtures_root.clone(),
        report_path: Some(report_path.clone()),
        registry_base: None,
        not_run: left_out
            .iter()
            .map(|transport| (*transport, NOT_SELECTED.to_string()))
            .collect(),
        execute,
        keep_row,
    };
    // A corpus this runner refuses has no pairs to expect.
    let cases: Option<CasesFile> = serde_json::from_slice(
        &std::fs::read(fixtures_root.join("cases.json")).expect("reading the corpus"),
    )
    .ok();
    let expected = match &cases {
        Some(cases) => expected_pairs(&cases.cases, &|transport| {
            inputs.not_run.iter().any(|(t, _)| *t == transport)
        })
        .expect("the corpus's pairs"),
        None => Vec::new(),
    };

    let ran =
        std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| run_corpus_in(run, &inputs)));
    let (failure, lines, aborted) = match ran {
        Ok(outcome) => (outcome.failure, outcome.lines, None),
        Err(payload) => {
            let raised = payload
                .downcast_ref::<String>()
                .cloned()
                .or_else(|| payload.downcast_ref::<&str>().map(|s| s.to_string()))
                .unwrap_or_else(|| "a non-string payload".to_string());
            (None, Vec::new(), Some(raised))
        }
    };
    let rows = match std::fs::read(&report_path) {
        Ok(bytes) => {
            let report: serde_json::Value =
                serde_json::from_slice(&bytes).expect("the run's report is JSON");
            let text = |row: &serde_json::Value, key: &str| {
                row[key]
                    .as_str()
                    .unwrap_or_else(|| panic!("a report row has no {key}"))
                    .to_string()
            };
            report["results"]
                .as_array()
                .expect("the report's results")
                .iter()
                .map(|row| {
                    (
                        text(row, "id"),
                        text(row, "transport"),
                        text(row, "verdict"),
                        text(row, "detail"),
                    )
                })
                .collect()
        }
        Err(_) => Vec::new(),
    };
    Planted {
        failure,
        aborted,
        rows,
        expected,
        lines,
        label: run.label,
    }
}

/// A corpus of its own for one plant, at `dir`: the real corpus's case `id`
/// alone, edited by `edit`, and every other entry of the real corpus linked
/// beside it. The directories `own` names are made here, each entry of the
/// real one linked inside, so the plant can add or replace one. (Unix only:
/// it links the corpus's entries.)
#[cfg(unix)]
fn one_case_corpus(
    real: &Path,
    dir: &Path,
    id: &str,
    edit: &dyn Fn(&mut serde_json::Value),
    own: &[&str],
) -> PathBuf {
    let short = dir
        .join("fixtures")
        .join(real.file_name().expect("the corpus's name"));
    std::fs::create_dir_all(&short).expect("the plant's corpus directory");
    let mut doc: serde_json::Value = serde_json::from_slice(
        &std::fs::read(real.join("cases.json")).expect("reading the corpus"),
    )
    .expect("parsing the corpus");
    let cases = doc["cases"].as_array_mut().expect("the corpus's cases");
    cases.retain(|c| c["id"] == id);
    assert_eq!(cases.len(), 1, "the corpus's cases named {id}");
    edit(&mut cases[0]);
    std::fs::write(
        short.join("cases.json"),
        serde_json::to_vec(&doc).expect("the plant's corpus"),
    )
    .expect("writing the plant's corpus");
    let link_all = |from: &Path, to: &Path, except: &[&str]| {
        for entry in std::fs::read_dir(from).expect("reading the corpus") {
            let entry = entry.expect("a corpus entry");
            let name = entry.file_name();
            if !except.iter().any(|e| name == **e) {
                std::os::unix::fs::symlink(entry.path(), to.join(&name))
                    .expect("linking the corpus");
            }
        }
    };
    let mut except = vec!["cases.json"];
    except.extend_from_slice(own);
    link_all(real, &short, &except);
    for name in own {
        std::fs::create_dir(short.join(name)).expect("the plant's own directory");
        link_all(&real.join(name), &short.join(name), &[]);
    }
    short
}

/// One plant on one (case, transport) pair of a repository corpus. The pair
/// runs twice, each time as a corpus of that one case: first as the
/// repository has it (the control, which must pass), then with the case
/// edited by `edit_case`, the plant's own corpus files written by
/// `edit_files` (into the directories `own` names), and `hooks` around the
/// call. The planted run must fail with `want()`'s text in the pair's row and
/// in the run's verdict; or, where `refused` is set, be refused before any
/// row, the refusal naming it.
struct OneCasePlant<'a> {
    test: &'static str,
    run: &'a Run,
    case: &'static str,
    transport: &'static str,
    edit_case: &'a dyn Fn(&mut serde_json::Value),
    own: &'a [&'a str],
    edit_files: &'a dyn Fn(&Path),
    hooks: Hooks<'a>,
    want: &'a dyn Fn() -> String,
    refused: bool,
}

impl Default for OneCasePlant<'_> {
    fn default() -> Self {
        OneCasePlant {
            test: "",
            run: &RUN_V1,
            case: "",
            transport: "file",
            edit_case: &|_| {},
            own: &[],
            edit_files: &|_| {},
            hooks: Hooks::default(),
            want: &String::new,
            refused: false,
        }
    }
}

/// Runs a `OneCasePlant` (in the test's own process, `alone`) and asserts it
/// was caught. Unix only, as `one_case_corpus`.
#[cfg(unix)]
fn caught(plant: OneCasePlant) {
    if !alone(plant.test) {
        return;
    }
    let Some(real) = repo_corpus_of(plant.run, plant.test) else {
        return;
    };
    let left_out: Vec<&'static str> = RUNNER_TRANSPORTS
        .iter()
        .copied()
        .filter(|t| *t != plant.transport)
        .collect();
    let pair = vec![(plant.case.to_string(), plant.transport.to_string())];
    let scratch = tempdir::TempDir::new("ocifetch-conformance-plant").expect("a scratch directory");

    // The control: the pair as the repository has it passes.
    let control_root = one_case_corpus(
        &real,
        &scratch.path().join("control"),
        plant.case,
        &|_| {},
        &[],
    );
    let control = planted_run_in(plant.run, &left_out, control_root, &execute_case, &|_| true);
    assert!(
        control.aborted.is_none() && control.failure.is_none(),
        "the control did not pass, so the plant cannot be judged: {:?} {:?}",
        control.aborted,
        control.failure
    );
    assert_eq!(control.expected, pair, "the control's pairs");
    assert_eq!(control.pairs(), pair, "the control's rows");
    assert_eq!(control.rows[0].2, "pass", "the control's verdict");
    eprintln!(
        "{}: control {} [{}]: {}",
        plant.test, plant.case, plant.transport, control.rows[0].2
    );

    // The plant.
    let planted_root = one_case_corpus(
        &real,
        &scratch.path().join("planted"),
        plant.case,
        plant.edit_case,
        plant.own,
    );
    (plant.edit_files)(&planted_root);
    let hooks = &plant.hooks;
    let run = planted_run_in(
        plant.run,
        &left_out,
        planted_root,
        &|case, transport, root, server, registry, subroot| {
            execute_case_with(hooks, case, transport, root, server, registry, subroot)
        },
        &|_| true,
    );
    let want = (plant.want)();
    assert!(!want.is_empty(), "the plant names no text to fail with");
    assert!(
        run.aborted.is_none(),
        "the run aborted, so the plant cannot be judged: {:?}",
        run.aborted
    );
    let failure = run.failure.as_deref().unwrap_or_else(|| {
        panic!(
            "NOT CAUGHT: the run passed with the plant in it: {:?}",
            run.rows
        )
    });
    if plant.refused {
        assert!(
            run.rows.is_empty() && run.produced().is_none(),
            "NOT CAUGHT: the run was not refused before any row: {:?}",
            run.rows
        );
        assert!(
            failure.contains(&want),
            "NOT CAUGHT: the run's refusal does not name {want:?}: {failure}"
        );
        eprintln!("{}: planted run refused: {failure}", plant.test);
        return;
    }
    assert_eq!(run.pairs(), pair, "the planted run's rows");
    let (_, _, verdict, detail) = &run.rows[0];
    assert!(
        verdict == "fail" && detail.contains(&want),
        "NOT CAUGHT: the row of {} [{}] does not fail with {want:?}: {verdict} {detail:?}",
        plant.case,
        plant.transport
    );
    assert!(
        failure.contains(&want),
        "NOT CAUGHT: the run failed without naming {want:?}: {failure}"
    );
    eprintln!(
        "{}: planted {} [{}]: {verdict}: {detail}",
        plant.test, plant.case, plant.transport
    );
}

/// A pair that panics reads FAIL: the run fails, the pair's row names what was
/// raised, and the pairs after it still run and have their rows.
#[test]
fn plant_panic_is_a_fail_row() {
    const MESSAGE: &str = "planted by plant_panic_is_a_fail_row";
    if !alone("plant_panic_is_a_fail_row") {
        return;
    }
    let Some(fixtures_root) = repo_corpus("plant_panic_is_a_fail_row") else {
        return;
    };
    let calls = std::cell::Cell::new(0usize);
    let raised = std::cell::Cell::new(false);
    let run = planted_run(
        fixtures_root,
        &|case, transport, root, server, registry, subroot| {
            calls.set(calls.get() + 1);
            if calls.get() == 2 {
                // not the first pair: one before it has passed
                raised.set(true);
                panic!("{MESSAGE}");
            }
            execute_case(case, transport, root, server, registry, subroot)
        },
        &|_| true,
    );

    assert!(
        raised.get(),
        "the plant did not happen: {} pair(s) ran, never a second",
        calls.get()
    );
    assert!(
        run.aborted.is_none(),
        "NOT CAUGHT: the run aborted on the planted panic and recorded no row: {:?}",
        run.aborted
    );
    let failure = run
        .failure
        .as_deref()
        .expect("NOT CAUGHT: the run passed with the planted panic in it");
    let planted: Vec<usize> = run
        .rows
        .iter()
        .enumerate()
        .filter(|(_, r)| r.3.contains(MESSAGE))
        .map(|(i, _)| i)
        .collect();
    assert_eq!(planted.len(), 1, "the rows that name the planted panic");
    let at = planted[0];
    let (id, transport, verdict, detail) = &run.rows[at];
    assert_eq!(verdict, "fail", "the planted pair's verdict");
    assert!(
        detail.contains("panicked"),
        "the row does not say it panicked: {detail:?}"
    );
    // The run went on: every expected pair has its row, and each pair after the
    // planted one passed, as it does with nothing planted.
    assert_eq!(run.pairs(), run.expected);
    assert_eq!(run.produced(), Some(run.expected.len()));
    let after = &run.rows[at + 1..];
    assert!(
        after.len() > 100,
        "only {} pair(s) ran after the planted one",
        after.len()
    );
    let not_passed: Vec<_> = after.iter().filter(|r| r.2 != "pass").collect();
    assert!(
        not_passed.is_empty(),
        "pairs after the planted one did not pass: {not_passed:?}"
    );
    assert!(
        failure.contains(&format!("  {id} [{transport}]: {detail}\n")),
        "NOT CAUGHT: the run failed without naming the planted pair: {failure}"
    );
    assert!(
        run.lines
            .iter()
            .any(|l| l.starts_with("v1 conformance verdict: FAIL")),
        "the run failed and its verdict line does not say so: {:?}",
        run.lines
    );
}

/// A run that loses a row fails, names the pair with no row, and cannot leave
/// a shorter report that reads as a pass.
#[test]
fn plant_dropped_row_fails_the_run() {
    if !alone("plant_dropped_row_fails_the_run") {
        return;
    }
    let Some(fixtures_root) = repo_corpus("plant_dropped_row_fails_the_run") else {
        return;
    };
    let kept = std::cell::Cell::new(0usize);
    let dropped = std::cell::RefCell::new(Vec::new());
    let run = planted_run(fixtures_root, &execute_case, &|row| {
        if kept.get() == 1 && dropped.borrow().is_empty() {
            // the second row the run produces
            dropped
                .borrow_mut()
                .push((row.id.clone(), row.transport.clone()));
            return false;
        }
        kept.set(kept.get() + 1);
        true
    });
    let dropped = dropped.into_inner();

    assert_eq!(
        dropped.len(),
        1,
        "the plant did not happen: no row was dropped"
    );
    assert!(
        run.aborted.is_none(),
        "the run aborted, so the plant cannot be judged: {:?}",
        run.aborted
    );
    assert_eq!(
        run.produced(),
        Some(run.expected.len() - 1),
        "the plant did not happen: the run did not produce one row fewer"
    );
    let failure = run
        .failure
        .as_deref()
        .expect("NOT CAUGHT: a run that lost a row passed");
    assert!(
        failure.contains(&format!("missing: {}", name_pairs(&dropped))),
        "NOT CAUGHT: the run failed without naming the missing pair: {failure}"
    );
    // The report holds the pair as a FAIL row, so it is no shorter than the run.
    let of_pair: Vec<_> = run
        .rows
        .iter()
        .filter(|r| (r.0.clone(), r.1.clone()) == dropped[0])
        .collect();
    assert_eq!(of_pair.len(), 1, "the report's rows for the dropped pair");
    assert_eq!(of_pair[0].2, "fail");
    assert!(of_pair[0].3.starts_with("no result"), "{:?}", of_pair[0].3);
    assert_eq!(run.rows.len(), run.expected.len());
    assert!(
        run.lines
            .iter()
            .any(|l| l.starts_with("v1 conformance verdict: FAIL") && l.contains(" 1 missing,")),
        "the run failed and its verdict line does not say so: {:?}",
        run.lines
    );
}

/// A pair runs in its case's environment and in nothing else of that
/// namespace. With two stray variables in the process environment, and one
/// case given a variable of its own: no pair sees a stray one, only that case's
/// pair sees its variable, the strays are back when the run ends, and no
/// verdict moves. (Unix only: it links the corpus's entries.)
#[cfg(unix)]
#[test]
fn plant_case_environment() {
    const OWN_NAME: &str = "CHTYPES_DOWNLOAD_TOKEN";
    const OWN_VALUE: &str = "set for one pair";
    if !alone("plant_case_environment") {
        return;
    }
    let Some(real) = repo_corpus("plant_case_environment") else {
        return;
    };
    let stray = [
        ("CHTYPES_ALLOW_UNSIGNED", "1".to_string()),
        ("CHTYPES_TRUSTED_KEYS", "0".repeat(64)),
    ];
    // SAFETY: this process runs this one test, on one thread (`alone`).
    unsafe {
        for (name, value) in &stray {
            std::env::set_var(name, value);
        }
        std::env::remove_var(OWN_NAME);
    }

    // The corpus's first cases as a corpus of its own, the second of them given
    // a variable; every other entry of the corpus is linked beside them.
    let scratch = tempdir::TempDir::new("ocifetch-conformance-plant").expect("a scratch directory");
    let short = scratch.path().join("fixtures").join("fetch-v1");
    std::fs::create_dir_all(&short).expect("the plant's corpus directory");
    let mut doc: serde_json::Value = serde_json::from_slice(
        &std::fs::read(real.join("cases.json")).expect("reading the corpus"),
    )
    .expect("parsing the corpus");
    let cases = doc["cases"].as_array_mut().expect("the corpus's cases");
    cases.truncate(26);
    let own_case = cases[1]["id"].as_str().expect("a case id").to_string();
    cases[1]["env"] = serde_json::json!({ OWN_NAME: OWN_VALUE });
    std::fs::write(
        short.join("cases.json"),
        serde_json::to_vec(&doc).expect("the plant's corpus"),
    )
    .expect("writing the plant's corpus");
    for entry in std::fs::read_dir(&real).expect("reading the corpus") {
        let entry = entry.expect("a corpus entry");
        if entry.file_name() != "cases.json" {
            std::os::unix::fs::symlink(entry.path(), short.join(entry.file_name()))
                .expect("linking the corpus");
        }
    }

    // What each pair found in its environment: the strays, and the variable.
    type Seen = (String, String, Vec<String>, Option<String>);
    let saw: std::cell::RefCell<Vec<Seen>> = std::cell::RefCell::new(Vec::new());
    let run = planted_run(
        short,
        &|case, transport, root, server, registry, subroot| {
            let strays = stray
                .iter()
                .filter_map(|(name, _)| Some(format!("{name}={}", std::env::var(name).ok()?)))
                .collect();
            saw.borrow_mut().push((
                case.id.clone(),
                transport.to_string(),
                strays,
                std::env::var(OWN_NAME).ok(),
            ));
            execute_case(case, transport, root, server, registry, subroot)
        },
        &|_| true,
    );
    let saw = saw.into_inner();

    // The plant happened: the strays were in the process environment around the
    // run, and the run reached pairs before and after the case with a variable.
    for (name, value) in &stray {
        assert_eq!(
            std::env::var(name).ok().as_ref(),
            Some(value),
            "{name} after the run: the run did not put the environment back"
        );
    }
    assert_eq!(
        std::env::var(OWN_NAME).ok(),
        None,
        "NOT HELD: {OWN_NAME} is still set after the run: a case's variable outlived its case"
    );
    assert!(
        run.aborted.is_none(),
        "the run aborted, so the plant cannot be judged: {:?}",
        run.aborted
    );
    let ran: Vec<(String, String)> = saw.iter().map(|s| (s.0.clone(), s.1.clone())).collect();
    assert!(
        ran == run.expected && ran.len() >= 20,
        "the plant did not happen: {} pair(s) ran of {} expected",
        ran.len(),
        run.expected.len()
    );
    for (id, transport, strays, own) in &saw {
        assert!(
            strays.is_empty(),
            "NOT HELD: {id} [{transport}] ran with {strays:?} in its environment"
        );
        if *id == own_case {
            assert_eq!(
                own.as_deref(),
                Some(OWN_VALUE),
                "NOT HELD: {id} [{transport}] did not run with the case's own {OWN_NAME}"
            );
        } else {
            assert_eq!(
                own.as_deref(),
                None,
                "NOT HELD: {id} [{transport}] ran with {OWN_NAME}, which belongs to {own_case}"
            );
        }
    }
    assert_eq!(
        saw.iter().filter(|s| s.0 == own_case).count(),
        1,
        "the plant did not happen: the pairs of {own_case} that ran"
    );
    // No verdict moved: every pair has its row, and every row passes.
    assert!(
        run.failure.is_none(),
        "NOT HELD: the run failed with the stray variables set: {:?}",
        run.failure
    );
    let verdicts: Vec<(String, String, String)> = run
        .rows
        .iter()
        .map(|r| (r.0.clone(), r.1.clone(), r.2.clone()))
        .collect();
    let all_pass: Vec<(String, String, String)> = run
        .expected
        .iter()
        .map(|(id, transport)| (id.clone(), transport.clone(), "pass".to_string()))
        .collect();
    assert_eq!(verdicts, all_pass, "the rows of the run");
}

/// A binding that keeps its token across the cross-origin redirect of
/// `redirect-cross-origin-drops-auth` fails that case: with a request to the
/// redirect's target on the second origin, carrying the case's token, planted
/// in the registry's log, the case's `http` row fails and names
/// `auth_on_second_origin`. (Unix only: it links the corpus's entries.)
#[cfg(unix)]
#[test]
fn plant_auth_on_second_origin() {
    const CASE: &str = "redirect-cross-origin-drops-auth";
    const WANT: &str = "auth_on_second_origin = true, want false";
    if !alone("plant_auth_on_second_origin") {
        return;
    }
    let Some(real) = repo_corpus("plant_auth_on_second_origin") else {
        return;
    };

    // The one case as a corpus of its own; every other entry of the corpus is
    // linked beside it.
    let scratch = tempdir::TempDir::new("ocifetch-conformance-plant").expect("a scratch directory");
    let short = scratch.path().join("fixtures").join("fetch-v1");
    std::fs::create_dir_all(&short).expect("the plant's corpus directory");
    let mut doc: serde_json::Value = serde_json::from_slice(
        &std::fs::read(real.join("cases.json")).expect("reading the corpus"),
    )
    .expect("parsing the corpus");
    let cases = doc["cases"].as_array_mut().expect("the corpus's cases");
    cases.retain(|c| c["id"] == CASE);
    assert_eq!(cases.len(), 1, "the corpus's cases named {CASE}");
    std::fs::write(
        short.join("cases.json"),
        serde_json::to_vec(&doc).expect("the plant's corpus"),
    )
    .expect("writing the plant's corpus");
    for entry in std::fs::read_dir(&real).expect("reading the corpus") {
        let entry = entry.expect("a corpus entry");
        if entry.file_name() != "cases.json" {
            std::os::unix::fs::symlink(entry.path(), short.join(entry.file_name()))
                .expect("linking the corpus");
        }
    }

    // What a binding that kept its token across the redirect sends: the
    // redirect's target, on the second origin, with the case's token.
    let planted: std::cell::RefCell<Vec<Result<u16, String>>> = std::cell::RefCell::new(Vec::new());
    let run = planted_run_on(
        &["registry"],
        short,
        &|case, transport, root, server, registry, subroot| {
            if case.id == CASE && transport == "http" {
                if let Some(server) = server {
                    let token = case
                        .env
                        .get(ocifetch::constants::ENV_TOKEN_NAME)
                        .cloned()
                        .unwrap_or_default();
                    let url = format!(
                        "http://127.0.0.1:{}/v2/s-{CASE}/chtypes/v1/manifests/{}",
                        server.second_port, case.request.spelling
                    );
                    let sent = ureq::Agent::new_with_defaults()
                        .get(&url)
                        .header("User-Agent", ocifetch::http::user_agent())
                        .header("Authorization", format!("Bearer {token}"))
                        .call()
                        .map(|resp| resp.status().as_u16())
                        .map_err(|e| format!("GET {url}: {e}"));
                    planted.borrow_mut().push(sent);
                }
            }
            execute_case(case, transport, root, server, registry, subroot)
        },
        &|_| true,
    );
    let planted = planted.into_inner();

    assert_eq!(
        planted,
        vec![Ok::<u16, String>(200)],
        "the plant did not happen: the planted request(s) and their answers"
    );
    assert!(
        run.aborted.is_none(),
        "the run aborted, so the plant cannot be judged: {:?}",
        run.aborted
    );
    assert_eq!(
        run.expected,
        vec![(CASE.to_string(), "http".to_string())],
        "the plant's pairs"
    );
    assert_eq!(run.pairs(), run.expected, "the rows of the run");
    let failure = run
        .failure
        .as_deref()
        .expect("NOT CAUGHT: the run passed with Authorization sent to the second origin");
    let (_, _, verdict, detail) = &run.rows[0];
    assert!(
        verdict == "fail" && detail.contains(WANT),
        "NOT CAUGHT: the row of {CASE} [http] does not fail on {WANT:?}: {verdict} {detail:?}"
    );
    assert!(
        failure.contains(WANT),
        "NOT CAUGHT: the run failed without naming {WANT:?}: {failure}"
    );
}

/// The row check on its own: a missing pair, a row for no pair and a pair with
/// two rows are each named, and rows that are exactly the pairs are not.
#[test]
fn row_check_names_each_kind() {
    let pair = |id: &str, transport: &str| (id.to_string(), transport.to_string());
    let expected = vec![pair("a", "file"), pair("a", "http"), pair("b", "file")];
    let with = |more: (String, String)| {
        let mut rows = expected.clone();
        rows.push(more);
        rows
    };
    assert_eq!(check_rows(&expected, &expected), RowCheck::default());
    assert_eq!(
        check_rows(&expected, &[pair("a", "file"), pair("b", "file")]),
        RowCheck {
            missing: vec![pair("a", "http")],
            ..RowCheck::default()
        }
    );
    assert_eq!(
        check_rows(&expected, &with(pair("c", "file"))),
        RowCheck {
            extra: vec![pair("c", "file")],
            ..RowCheck::default()
        }
    );
    assert_eq!(
        check_rows(&expected, &with(pair("b", "file"))),
        RowCheck {
            duplicated: vec![pair("b", "file")],
            ..RowCheck::default()
        }
    );
    assert_eq!(
        check_rows(&expected, &[]),
        RowCheck {
            missing: expected.clone(),
            ..RowCheck::default()
        }
    );
}

/// The four request-pattern forms parse to what they say, every pattern shape
/// the corpora use is one of them, and anything else is refused by name.
#[test]
fn request_patterns_parse_and_match() {
    use RequestPattern::*;
    let parsed = |p: &str| RequestPattern::parse(p).unwrap_or_else(|e| panic!("{e}"));
    assert_eq!(parsed("GET .*/mirror/"), GetContaining("/mirror/".into()));
    assert_eq!(
        parsed("GET .*/manifests/26.8$"),
        GetEndingWith("/manifests/26.8".into())
    );
    assert_eq!(
        parsed("GET .*/manifests/(?!sha256:)"),
        GetManifestNotByDigest
    );
    assert_eq!(
        parsed("never-contacted"),
        Containing("never-contacted".into())
    );
    assert_eq!(parsed("--fp-"), Containing("--fp-".into()));
    assert_eq!(
        parsed("GET .*/blobs/sha256:0123abcd"),
        GetContaining("/blobs/sha256:0123abcd".into())
    );
    for bad in [
        "GET .*/manifests/(26",
        "GET .*",
        "GET .*$",
        "",
        "GET .*/manifests/26.8$$",
        "GET .*/manifests/[0-9]+",
        "GET /manifests/26.8",
        "GET .*/manifests/(?!sha256:)$",
        "never contacted",
    ] {
        assert_eq!(
            RequestPattern::parse(bad),
            Err(format!("unparseable request pattern {bad:?}")),
            "{bad:?}"
        );
    }

    let url = "GET http://127.0.0.1:1/v2/s-x/chtypes/v1/manifests/26.8";
    assert!(parsed("GET .*/manifests/26.8$").matches(url));
    assert!(!parsed("GET .*/manifests/26.8$").matches(&format!("{url}--fp-0a")));
    assert!(parsed("--fp-").matches(&format!("{url}--fp-0a")));
    assert!(parsed("GET .*/manifests/(?!sha256:)").matches(url));
    assert!(
        !parsed("GET .*/manifests/(?!sha256:)")
            .matches("GET file:///t/v2/chtypes/v1/manifests/sha256:0a")
    );
    assert!(!parsed("GET .*/manifests/26.8$").matches("HEAD /v2/chtypes/v1/manifests/26.8"));
    assert!(parsed("chtypes/v1").matches("HEAD /v2/chtypes/v1/manifests/26.8"));
    assert!(!parsed("GET .*/mirror/").matches(url));
}

/// The fetch layer's request log holds one line for every request it sends,
/// each redirect hop its own, and one for every object it reads through a
/// `file://` base, whether the object is there or not.
#[test]
fn request_log_has_every_hop_and_file_read() {
    use std::io::{Read, Write};
    use std::net::TcpListener;

    if !alone("request_log_has_every_hop_and_file_read") {
        return;
    }
    let listener = TcpListener::bind("127.0.0.1:0").expect("a loopback listener");
    let port = listener.local_addr().expect("its address").port();
    let server = std::thread::spawn(move || {
        for hop in 0..2 {
            let (mut sock, _) = listener.accept().expect("a connection");
            let mut buf = [0u8; 4096];
            let _ = sock.read(&mut buf).expect("a request");
            let resp = if hop == 0 {
                "HTTP/1.1 302 Found\r\nLocation: /end\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            } else {
                "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            };
            sock.write_all(resp.as_bytes()).expect("an answer");
        }
    });
    let scratch = tempdir::TempDir::new("ocifetch-conformance-log").expect("a scratch directory");
    std::fs::write(scratch.path().join("present"), b"x").expect("a file to read");
    let file_base = format!("file://{}", scratch.path().display());

    let log = ocifetch::http::request_log::RequestLog::open();
    let client = ocifetch::http::Client::new();
    let auth = ocifetch::http::AuthConfig::default();
    let resp = client
        .get(&format!("http://127.0.0.1:{port}/start"), &[], &auth, 1024)
        .expect("the redirect chain");
    let bases = [file_base.clone()];
    let source = ocifetch::oci::Source {
        bases: &bases,
        client: &client,
        auth: &auth,
        budget: ocifetch::http::Budget::default(),
    };
    let present = ocifetch::oci::get_from_base(&source, &file_base, "present", &[], 1024)
        .expect("reading a file");
    let absent = ocifetch::oci::get_from_base(&source, &file_base, "absent", &[], 1024)
        .expect("reading no file");
    let lines = log.lines();
    drop(log);
    server.join().expect("the server thread");

    assert_eq!((resp.status, present.0, absent.0), (200, 200, 404));
    assert_eq!(
        lines,
        vec![
            format!("GET http://127.0.0.1:{port}/start"),
            format!("GET http://127.0.0.1:{port}/end"),
            format!("GET {file_base}/present"),
            format!("GET {file_base}/absent"),
        ]
    );
    // Closed, it records nothing.
    ocifetch::http::request_log::record("GET", "http://127.0.0.1:1/after");
    let reopened = ocifetch::http::request_log::RequestLog::open();
    assert!(reopened.lines().is_empty(), "{:?}", reopened.lines());
}

/// P1. A binding that never follows `redirect-cross-origin-drops-auth`'s
/// redirect fails that case: with the primary origin planted to answer the
/// manifest itself instead of redirecting, the call still succeeds, nothing
/// reaches the second origin, and the `http` row names the redirect not
/// followed. (Unix only: it links the corpus's entries.)
#[cfg(unix)]
#[test]
fn plant_redirect_not_followed() {
    const CASE: &str = "redirect-cross-origin-drops-auth";
    caught(OneCasePlant {
        test: "plant_redirect_not_followed",
        case: CASE,
        transport: "http",
        own: &["http"],
        edit_files: &|root| {
            let script = root.join("http").join(format!("{CASE}.json"));
            let mut doc: serde_json::Value =
                serde_json::from_slice(&std::fs::read(&script).expect("reading the script"))
                    .expect("parsing the script");
            let route = &mut doc["routes"][0];
            assert_eq!(
                route["responses"][0]["status"], 302,
                "the script's first answer"
            );
            route["responses"] = serde_json::json!([{ "from_tree": true }]);
            assert!(
                std::fs::symlink_metadata(&script)
                    .expect("the script's link")
                    .file_type()
                    .is_symlink(),
                "the plant replaces a link, never the repository's script"
            );
            std::fs::remove_file(&script).expect("unlinking the script");
            std::fs::write(
                &script,
                serde_json::to_vec_pretty(&doc).expect("the script"),
            )
            .expect("writing the planted script");
        },
        want: &|| {
            format!(
                "redirect not followed: no request logged on the second origin for \
                 /v2/s-{CASE}/chtypes/v1/manifests/26.12"
            )
        },
        ..OneCasePlant::default()
    });
}

/// P2. `expect.library_sha256` is the hash of the file the call returned: with
/// one byte appended to `line-ok`'s library once the call has returned, the
/// row fails and names the tampered file's hash.
#[cfg(unix)]
#[test]
fn plant_library_file_tampered() {
    let tampered: std::cell::RefCell<Option<String>> = std::cell::RefCell::new(None);
    caught(OneCasePlant {
        test: "plant_library_file_tampered",
        case: "line-ok",
        hooks: Hooks {
            after_call: Some(&|path: &Path| {
                use std::io::Write;
                if std::fs::metadata(path)
                    .expect("the library")
                    .permissions()
                    .readonly()
                {
                    set_writable(path, false, true).expect("making the library writable");
                }
                std::fs::OpenOptions::new()
                    .append(true)
                    .open(path)
                    .and_then(|mut f| f.write_all(b"\0"))
                    .expect("appending to the library");
                let bytes = std::fs::read(path).expect("reading the tampered library");
                *tampered.borrow_mut() = Some(ocifetch::oci::sha256_hex(&bytes));
            }),
            ..Hooks::default()
        },
        want: &|| {
            let hex = tampered
                .borrow()
                .clone()
                .expect("the plant did not happen: the library was never tampered with");
            format!("library_sha256 = \"{hex}\"")
        },
        ..OneCasePlant::default()
    });
}

/// P3. Every object a call reads through a `file://` base counts against
/// `requests.max`: with one read of the tree's tags/list planted before
/// `spelling-refused`'s call (which may make none), the `file` row fails on
/// the fetch layer's own log.
#[cfg(unix)]
#[test]
fn plant_unseen_file_read() {
    caught(OneCasePlant {
        test: "plant_unseen_file_read",
        case: "spelling-refused",
        hooks: Hooks {
            before_call: Some(&|staged: &Staged| {
                let client = ocifetch::http::Client::new();
                let auth = ocifetch::http::AuthConfig::default();
                let source = ocifetch::oci::Source {
                    bases: staged.bases,
                    client: &client,
                    auth: &auth,
                    budget: ocifetch::http::Budget::default(),
                };
                ocifetch::oci::get_from_base(&source, &staged.bases[0], "tags/list", &[], 1 << 20)
                    .map_err(|e| format!("the planted read: {e}"))?;
                Ok(())
            }),
            ..Hooks::default()
        },
        want: &|| "client log: 1 request(s) logged, want at most 0".to_string(),
        ..OneCasePlant::default()
    });
}

/// P4a. A corpus with a key this runner does not implement, in a case's
/// `expect`, is refused before any pair runs, the refusal naming the key.
#[cfg(unix)]
#[test]
fn plant_unknown_key_in_expect() {
    caught(OneCasePlant {
        test: "plant_unknown_key_in_expect",
        case: "line-ok",
        edit_case: &|case| case["expect"]["planted_unknown"] = serde_json::json!(true),
        want: &|| "unknown field `planted_unknown`".to_string(),
        refused: true,
        ..OneCasePlant::default()
    });
}

/// P4b. As P4a, one level down: in `expect.requests`.
#[cfg(unix)]
#[test]
fn plant_unknown_key_in_expect_requests() {
    caught(OneCasePlant {
        test: "plant_unknown_key_in_expect_requests",
        case: "line-ok",
        edit_case: &|case| case["expect"]["requests"]["planted_unknown"] = serde_json::json!(true),
        want: &|| "unknown field `planted_unknown`".to_string(),
        refused: true,
        ..OneCasePlant::default()
    });
}

/// Whether a read-only directory refuses this process a new file. It does not
/// for a privileged process (root), which no read-only plant can catch.
#[cfg(unix)]
fn read_only_binds() -> bool {
    let scratch =
        tempdir::TempDir::new("ocifetch-conformance-read-only").expect("a scratch directory");
    let dir = scratch.path().join("read-only");
    std::fs::create_dir(&dir).expect("a directory");
    set_writable(&dir, true, false).expect("making it read-only");
    let refused = std::fs::write(dir.join("written"), b"").is_err();
    set_writable(&dir, true, true).expect("making it writable again");
    refused
}

/// P6b. A system directory is read-only for the call: a binding that writes
/// into one (planted: a file created in `system-dir-readonly`'s system
/// directory before the call) gets the write refused, and the row fails with
/// it. The directory written is the pair's scratch copy, never the
/// repository's.
#[cfg(unix)]
#[test]
fn plant_system_dir_written() {
    if !read_only_binds() {
        eprintln!(
            "SKIP: plant_system_dir_written: a read-only directory does not refuse this \
             process a write (a privileged user), so this plant cannot run"
        );
        return;
    }
    caught(OneCasePlant {
        test: "plant_system_dir_written",
        case: "system-dir-readonly",
        hooks: Hooks {
            before_call: Some(&|staged: &Staged| {
                let dir = staged
                    .system_dirs
                    .first()
                    .ok_or("the case hands the call no system directory")?;
                if repo_root().is_some_and(|repo| dir.starts_with(repo)) {
                    return Err(format!(
                        "the system directory {} is inside the repository: the plant writes nothing there",
                        dir.display()
                    ));
                }
                let planted = dir.join("planted");
                std::fs::write(&planted, b"planted")
                    .map_err(|e| format!("creating {}: {e}", planted.display()))
            }),
            ..Hooks::default()
        },
        want: &|| "Permission denied".to_string(),
        ..OneCasePlant::default()
    });
}

/// P6b'. A system directory is pre-installed from its own installed.json under
/// the cache's rule: one that cannot be parsed fails the pair, naming the
/// file.
#[cfg(unix)]
#[test]
fn plant_system_dir_pre_install_error() {
    caught(OneCasePlant {
        test: "plant_system_dir_pre_install_error",
        case: "resolve-installed-root-order-system-newer",
        edit_case: &|case| case["setup"]["system_dirs"] = serde_json::json!(["planted-system"]),
        own: &["layouts"],
        edit_files: &|root| {
            let layouts = root.join("layouts");
            let planted = layouts.join("planted-system");
            copy_dir_all(&layouts.join("root-order-older"), &planted)
                .expect("copying the planted layout");
            std::fs::write(planted.join("installed.json"), b"{")
                .expect("writing the planted installed.json");
        },
        want: &|| "installed.json: parsing it: ".to_string(),
        ..OneCasePlant::default()
    });
}

/// P6c. A request pattern outside the four forms is refused before the call,
/// whether or not the call makes a request.
#[cfg(unix)]
#[test]
fn plant_unparseable_pattern() {
    caught(OneCasePlant {
        test: "plant_unparseable_pattern",
        case: "spelling-refused",
        edit_case: &|case| {
            case["expect"]["requests"]["none_matching"] =
                serde_json::json!(["GET .*/manifests/(26"])
        },
        want: &|| r#"unparseable request pattern "GET .*/manifests/(26""#.to_string(),
        ..OneCasePlant::default()
    });
}

/// P7a. `expect.build` is judged on an ensure: a wrong one fails the row.
#[cfg(unix)]
#[test]
fn plant_wrong_build() {
    caught(OneCasePlant {
        test: "plant_wrong_build",
        case: "line-ok",
        edit_case: &|case| case["expect"]["build"] = serde_json::json!("19700101.000000"),
        want: &|| r#"build = "20261001.183455", want "19700101.000000""#.to_string(),
        ..OneCasePlant::default()
    });
}

/// P8a. Warnings are judged on an expected failure too: `open-warm-revoked`
/// fails as it should, and a warning it never gave fails the row.
#[cfg(unix)]
#[test]
fn plant_warning_on_expected_failure() {
    caught(OneCasePlant {
        test: "plant_warning_on_expected_failure",
        run: &RUN_PROD_V2,
        case: "open-warm-revoked",
        edit_case: &|case| case["expect"]["warnings"] = serde_json::json!(["planted-warning"]),
        want: &|| r#"do not contain a warning matching "planted-warning""#.to_string(),
        ..OneCasePlant::default()
    });
}

/// P8c. `expect.version` on a call that returns no version fails the pair.
#[cfg(unix)]
#[test]
fn plant_version_on_a_listing() {
    caught(OneCasePlant {
        test: "plant_version_on_a_listing",
        case: "list-tags-empty-repository",
        edit_case: &|case| case["expect"]["version"] = serde_json::json!("26.8"),
        want: &|| "expect.version is set on a list-tags call, which returns no version".to_string(),
        ..OneCasePlant::default()
    });
}

/// P8d. `expect.build` on a call that returns no build fails the pair.
#[cfg(unix)]
#[test]
fn plant_build_on_a_listing() {
    caught(OneCasePlant {
        test: "plant_build_on_a_listing",
        case: "list-tags-empty-repository",
        edit_case: &|case| case["expect"]["build"] = serde_json::json!("20261001.183455"),
        want: &|| "expect.build is set on a list-tags call, which returns no build".to_string(),
        ..OneCasePlant::default()
    });
}

/// P8e. A signed fetch's warnings are counted as an ensure's are: under
/// allow-unsigned, a goldens fetch of one unsigned document and an unsigned
/// fixtures fetch each return exactly one warning, the no-signature text, so
/// `warnings_max: 0` fails each row naming that warning, whole.
#[cfg(unix)]
#[test]
fn plant_signed_fetch_warning_counted() {
    const TEST: &str = "plant_signed_fetch_warning_counted";
    const NO_SIGNATURE: &str =
        "chtypes: no signature found; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned";
    if !alone(TEST) {
        return;
    }
    for case in ["goldens-allow-unsigned", "fixtures-allow-unsigned"] {
        caught(OneCasePlant {
            test: TEST,
            case,
            edit_case: &|c| {
                c["expect"]["warnings"] = serde_json::json!([]);
                c["expect"]["warnings_max"] = serde_json::json!(0);
            },
            want: &|| format!("1 warnings, want at most 0: [{NO_SIGNATURE:?}]"),
            ..OneCasePlant::default()
        });
    }
}

/// No key's id.
const PLANTED_SIGNER: &str = "0000000000000000";

/// P9a. A case whose call returns a build and that does not say who signed it
/// fails by name, for each call that returns one: a missing member is never
/// read as null.
#[cfg(unix)]
#[test]
fn plant_signer_missing() {
    const TEST: &str = "plant_signer_missing";
    if !alone(TEST) {
        return;
    }
    for (run, case) in [
        (&RUN_V1, "line-ok"),
        (&RUN_V1, "no-bundle-allow-unsigned"),
        (&RUN_V1, "resolve-installed-cache-record-canonical"),
        (&RUN_PROD_V2, "open-warm-offline-zero"),
    ] {
        caught(OneCasePlant {
            test: TEST,
            run,
            case,
            edit_case: &|c| {
                c["expect"]
                    .as_object_mut()
                    .expect("the case's expect")
                    .remove("signed_by")
                    .expect("the case's signed_by");
            },
            want: &|| {
                "expect.signed_by is missing on a case whose call returns a build".to_string()
            },
            ..OneCasePlant::default()
        });
    }
}

/// P9b. A signer on a case whose call returns no build could never be judged.
#[cfg(unix)]
#[test]
fn plant_signer_where_no_build_is_returned() {
    const TEST: &str = "plant_signer_where_no_build_is_returned";
    if !alone(TEST) {
        return;
    }
    for (case, field) in [
        ("no-bundle", "signed_by"),
        ("list-tags-empty-repository", "record_signed_by"),
    ] {
        caught(OneCasePlant {
            test: TEST,
            case,
            edit_case: &|c| c["expect"][field] = serde_json::Value::Null,
            want: &|| format!("expect.{field} is set on a case whose call returns no build"),
            ..OneCasePlant::default()
        });
    }
}

/// P9c. The signer a call returns with a build is judged, and null and a key id
/// are never taken for each other.
#[cfg(unix)]
#[test]
fn plant_wrong_signer() {
    const TEST: &str = "plant_wrong_signer";
    if !alone(TEST) {
        return;
    }
    let fixture = ocifetch::constants::TEST_KEYS[0].keyid;
    for (run, case, signer, got) in [
        (&RUN_V1, "line-ok", Some(PLANTED_SIGNER), Some(fixture)),
        (&RUN_V1, "line-ok", None, Some(fixture)),
        (
            &RUN_V1,
            "resolve-installed-cache-record-canonical",
            None,
            Some(fixture),
        ),
        (&RUN_PROD_V2, "open-warm-offline-zero", None, Some(fixture)),
        (&RUN_V1, "no-bundle-allow-unsigned", Some(fixture), None),
    ] {
        caught(OneCasePlant {
            test: TEST,
            run,
            case,
            edit_case: &|c| c["expect"]["signed_by"] = serde_json::json!(signer),
            want: &|| {
                format!(
                    "the returned build's signed_by = {}, want {}",
                    got.unwrap_or("null"),
                    signer.unwrap_or("null")
                )
            },
            ..OneCasePlant::default()
        });
    }
}

/// P9d. The record on disk is judged beside what the call returned.
#[cfg(unix)]
#[test]
fn plant_wrong_record_signer() {
    const TEST: &str = "plant_wrong_record_signer";
    if !alone(TEST) {
        return;
    }
    let fixture = ocifetch::constants::TEST_KEYS[0].keyid;
    for (case, signer, got) in [
        ("line-ok", Some(PLANTED_SIGNER), Some(fixture)),
        ("line-ok", None, Some(fixture)),
        ("no-bundle-allow-unsigned", Some(PLANTED_SIGNER), None),
    ] {
        caught(OneCasePlant {
            test: TEST,
            case,
            edit_case: &|c| c["expect"]["record_signed_by"] = serde_json::json!(signer),
            want: &|| {
                format!(
                    "the record's signed_by = {}, want {}",
                    got.unwrap_or("null"),
                    signer.unwrap_or("null")
                )
            },
            ..OneCasePlant::default()
        });
    }
}
