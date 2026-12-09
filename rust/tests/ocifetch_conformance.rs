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
//! `file` and `http` always, `registry` only where `CHTYPES_V1_REGISTRY_BASE`
//! names a registry. A pair that panics is that pair's FAIL row and the run
//! goes on; rows that are not exactly the expected pairs, each once, fail the
//! run. The `plant_*` tests at the end of this file plant each of those and
//! require the run's own named failure.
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
/// fixture key IN ADDITION to the release key (an explicit list replaces the
/// default, so both are named); anything else is the default.
fn case_trusted_keys(case: &Case) -> Option<Vec<String>> {
    if case.request.trust != "test" {
        return None;
    }
    let mut keys: Vec<String> = ocifetch::constants::RELEASE_KEYS
        .iter()
        .map(|k| k.ed25519_hex.to_string())
        .collect();
    keys.extend(
        ocifetch::constants::TEST_KEYS
            .iter()
            .map(|k| k.ed25519_hex.to_string()),
    );
    Some(keys)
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
    channel: &'static str,
    /// Where an explicit cache directory's layout lives (`None` for v1).
    subroot: Option<&'static str>,
}

const RUN_V1: Run = Run {
    label: "v1",
    env_fixtures: "CHTYPES_V1_CONFORMANCE",
    env_report: "CHTYPES_V1_REPORT",
    channel: "v1",
    subroot: None,
};

const RUN_PROD_V2: Run = Run {
    label: "production-v2",
    env_fixtures: "CHTYPES_V2_CONFORMANCE",
    env_report: "CHTYPES_V2_REPORT",
    channel: ocifetch::constants::PROD_V2_NAME,
    subroot: Some(ocifetch::constants::PROD_V2_CACHE_DIR),
};
/// Set only by the `v1-network` and staging jobs: the registry base `{base}`
/// expands to on the `registry` transport. That transport is opt-in: unset,
/// its pairs are left out of the run, by name.
const ENV_REGISTRY_BASE: &str = "CHTYPES_V1_REGISTRY_BASE";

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

#[derive(Deserialize)]
struct CasesFile {
    #[allow(dead_code)]
    schema: u32,
    cases: Vec<Case>,
}

#[derive(Deserialize, Clone)]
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
struct StoredRevocation {
    manifest: String,
    bundle: String,
}

#[derive(Deserialize, Clone)]
struct PruneRequest {
    line: Option<String>,
    keep: usize,
    dry_run: bool,
}

/// One row of a `resolve-build-` case's answer.
#[derive(Deserialize, Clone, Debug, PartialEq, Eq)]
struct ResolutionExpect {
    platform: String,
    version: String,
    build: String,
    manifest: String,
}

/// A `prune-` case's report, and what it leaves behind.
#[derive(Deserialize, Clone)]
struct PruneExpect {
    removed: Vec<String>,
    in_use: Vec<String>,
    gone: Vec<String>,
    index_after: Vec<String>,
}

#[derive(Deserialize, Clone)]
struct Expect {
    ok: bool,
    version: Option<String>,
    build: Option<String>,
    manifest: Option<String>,
    library_sha256: Option<String>,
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
struct RequestsExpect {
    max: Option<u64>,
    none_matching: Vec<String>,
    /// Whether any request the registry logged on its second origin carried an
    /// `Authorization` header (the header name compared case-insensitively).
    auth_on_second_origin: bool,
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

/// `transport`s this runner drives. `registry` runs only when
/// `CHTYPES_V1_REGISTRY_BASE` names a live registry (the `v1-network` job);
/// otherwise its pairs are left out of the run, by name.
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
    let registry_base = std::env::var(ENV_REGISTRY_BASE)
        .ok()
        .filter(|v| !v.is_empty());
    let mut not_run = Vec::new();
    if registry_base.is_none() {
        // the v1-network job produces registry-transport results
        not_run.push(("registry", format!("{ENV_REGISTRY_BASE} is not set")));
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

fn execute_case(
    case: &Case,
    transport: &str,
    fixtures_root: &Path,
    server: Option<&ServerHandle>,
    registry_base: Option<&str>,
    subroot: Option<&str>,
) -> Result<(), String> {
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
                .ok_or_else(|| format!("registry transport with no {ENV_REGISTRY_BASE} set"))?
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
    let system_dirs: Vec<PathBuf> = case
        .setup
        .system_dirs
        .iter()
        .map(|name| fixtures_root.join("layouts").join(name))
        .collect();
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
    // §10, "Cache fixtures and `installed.json`"): some cache fixtures need
    // one or more manifests already INSTALLED (unpacked, with a
    // verified.json record), not merely present as blobs, before the case
    // begins. Install each listed digest from the staged cache's own local
    // blobs, offline, before starting the case proper.
    let installed_marker = layout_dir.join("installed.json");
    if let Ok(bytes) = std::fs::read(&installed_marker) {
        let marker: InstalledMarker = serde_json::from_slice(&bytes)
            .map_err(|e| format!("parsing {}: {e}", installed_marker.display()))?;
        let trust = ocifetch::dsse::trusted_keys(case_trusted_keys(case).as_deref())
            .map_err(|e| format!("building the pre-seed trust list: {e}"))?;
        for digest in &marker.installed {
            // Each build is installed for the platform its own index entry
            // names (a layout may hold several platforms' builds), else the
            // case's.
            let platform = indexed_platform(&layout_dir, digest)
                .unwrap_or_else(|| case.request.platform.clone());
            ocifetch::ensure::install_from_local_blobs(
                &layout_dir,
                &layout_dir,
                digest,
                &platform,
                &trust,
            )
            .map_err(|e| format!("pre-seeding installed digest {digest}: {e}"))?;
        }
    }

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
    let files_before = if case.request.prune.is_some() {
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

    let is_generic_fetch = case.id.starts_with("goldens-") || case.id.starts_with("fixtures-");
    // resolve-build- and prune- cases are dispatched before any other prefix,
    // and before anything reads request.spelling (a prune case's is empty).
    let mut outcome = if case.id.starts_with("resolve-build-") || case.id.starts_with("prune-") {
        let options = Options {
            platform: Some(case.request.platform.clone()),
            bases: Some(bases),
            cache_dir: Some(cache_dir.path().to_string_lossy().to_string()),
            system_dirs,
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
            before_index_rename: None,
        };
        if case.id.starts_with("resolve-build-") {
            // What a request resolves to on every platform, never a layer
            // (docs/guides/fetch-v1.md §10).
            check_resolutions(
                &case.expect,
                ocifetch::resolve::resolve(&case.request.spelling, options),
            )
        } else {
            match &case.request.prune {
                Some(p) => check_prune(
                    &case.expect,
                    ocifetch::prune::prune(options, p.line.as_deref(), p.keep, p.dry_run),
                    &layout_dir,
                    &files_before,
                ),
                None => Err("a prune- case without request.prune".to_string()),
            }
        }
    } else if is_generic_fetch {
        let predicate_type = if case.id.starts_with("goldens-") {
            ocifetch::constants::PREDICATE_TYPE_GOLDENS
        } else {
            ocifetch::constants::PREDICATE_TYPE_FIXTURES
        };
        let mut options = Options {
            platform: Some(case.request.platform.clone()),
            bases: Some(bases.clone()),
            cache_dir: Some(cache_dir.path().to_string_lossy().to_string()),
            system_dirs: system_dirs.clone(),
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
            before_index_rename: None,
        };
        let result = run_generic_fetch(case, &bases, predicate_type, &mut options);
        check_generic_expectation(&case.expect, result)
    } else {
        // The options of one call: a case that opens a build more than once
        // makes a call (a lookup, then a check) per open.
        let build_options = |before_index_rename: Option<Box<dyn Fn()>>| Options {
            platform: Some(case.request.platform.clone()),
            bases: Some(bases.clone()),
            cache_dir: Some(cache_dir.path().to_string_lossy().to_string()),
            system_dirs: system_dirs.clone(),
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
        let options = build_options(before_index_rename.take());
        if let Some(opens) = case.request.opens {
            // The registry-open driver (docs/guides/fetch-v1.md §10): the two
            // calls a registry makes before it loads a build, N times in one
            // process; the last open is judged and every open's warnings are
            // counted.
            check_expectation(&case.expect, run_opens(case, opens, &build_options))
        } else if case.id.starts_with("list-tags-") {
            // The listing (docs/guides/fetch-v1.md §10): what `chtypes list`
            // names as published, from the registry's tags/list.
            check_listing(&case.expect, ocifetch::tags::published_versions(&options))
        } else {
            let result = if case.id.starts_with("resolve-installed-") {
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
            check_expectation(&case.expect, result)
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
                })
        }
    };

    if outcome.is_ok() {
        let got_sleeps = recorded_sleeps.lock().unwrap().clone();
        if got_sleeps != case.expect.sleeps {
            outcome = Err(format!(
                "sleeps = {got_sleeps:?}, want {:?}",
                case.expect.sleeps
            ));
        }
    }

    // `requests.max`/`none_matching`/`auth_on_second_origin` (http transport
    // only — there is no request log for `file://`; see `fetch_request_log`'s
    // doc).
    if transport == "http" {
        if let Some(server) = server {
            match fetch_request_log(server.port, &case.id) {
                Ok(log) if outcome.is_ok() => {
                    outcome = check_request_log(&case.expect.requests, &log)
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

/// The registry-open driver (docs/guides/fetch-v1.md §10): `opens` times,
/// `resolve_installed` then `check_installed`, in one process. The last open is
/// the answer, and its `warnings` are every open's, so `expect.warnings` and
/// `expect.warnings_max` count them all.
fn run_opens(
    case: &Case,
    opens: u32,
    build_options: &dyn Fn(Option<Box<dyn Fn()>>) -> Options,
) -> Result<ensure::Resolved, ocifetch::error::Error> {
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
    last.map(|resolved| ensure::Resolved {
        warnings,
        ..resolved
    })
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
/// answer, row by row, against `expect.resolutions`.
fn check_resolutions(
    expect: &Expect,
    result: Result<(Vec<ocifetch::resolve::Resolution>, Vec<String>), ocifetch::error::Error>,
) -> Result<(), String> {
    match (expect.ok, result) {
        (true, Ok((resolutions, warnings))) => {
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
            for want in &expect.warnings {
                if !warnings.iter().any(|got| got.contains(want.as_str())) {
                    return Err(format!(
                        "warnings {warnings:?} do not contain a warning matching {want:?}"
                    ));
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
) -> Result<(Vec<u8>, serde_json::Value, ensure::Digests), ocifetch::error::Error> {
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

fn check_expectation(
    expect: &Expect,
    result: Result<ensure::Resolved, ocifetch::error::Error>,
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
                let predicate_sha = resolved
                    .predicate
                    .get("library_sha256")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                if predicate_sha != want {
                    return Err(format!("library_sha256 = {predicate_sha:?}, want {want:?}"));
                }
            }
            for want in &expect.warnings {
                if !resolved
                    .warnings
                    .iter()
                    .any(|got| got.contains(want.as_str()))
                {
                    return Err(format!(
                        "warnings {:?} do not contain a warning matching {want:?}",
                        resolved.warnings
                    ));
                }
            }
            if let Some(max) = expect.warnings_max {
                if resolved.warnings.len() > max {
                    return Err(format!(
                        "{} warnings, want at most {max}: {:?}",
                        resolved.warnings.len(),
                        resolved.warnings
                    ));
                }
            }
            // expect.lock_after is checked by the caller (execute_case),
            // which has the fixtures root and the staged lock path; this
            // function only sees the resolve outcome.
            Ok(())
        }
        (false, Err(e)) => check_failure(expect, &e),
        (true, Err(e)) => Err(format!("expected ok, got {e} ({})", e.code())),
        (false, Ok(resolved)) => Err(format!(
            "expected failure {:?}, got ok (version {})",
            expect.code, resolved.version
        )),
    }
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
/// fetched bytes themselves, not against a predicate field.
fn check_generic_expectation(
    expect: &Expect,
    result: Result<(Vec<u8>, serde_json::Value, ensure::Digests), ocifetch::error::Error>,
) -> Result<(), String> {
    match (expect.ok, result) {
        (true, Ok((bytes, _predicate, digests))) => {
            if let Some(want) = &expect.manifest {
                if &digests.manifest != want {
                    return Err(format!(
                        "manifest digest = {:?}, want {want:?}",
                        digests.manifest
                    ));
                }
            }
            if let Some(want) = &expect.library_sha256 {
                let got = ocifetch::oci::sha256_hex(&bytes);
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
    path: String,
    /// `primary` or `second`: which of the server's two origins was asked.
    origin: String,
    /// The request's headers, by the name the client sent.
    headers: HashMap<String, String>,
}

/// Read a case's request log from the scripted server's primary origin
/// (the log is shared process-wide, so either origin answers it the same
/// way). `file://` cases never call this — there is no request log for a
/// filesystem read, so `requests.max`/`none_matching` are vacuously true
/// there (the schema's default expectation: unset `max`, an empty
/// `none_matching`).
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

/// `expect.requests` against one case's logged HTTP requests. `none_matching`
/// is a small, fixed vocabulary of patterns this fixture set actually uses
/// (a `GET .*<suffix>` wildcard, a bare substring, or the one negative-
/// lookahead pattern `fixtures-digest-pin-no-tag-fallback` needs) — never a
/// general regex engine, which this crate has no dependency on.
/// `auth_on_second_origin` is whether any request logged on the second origin
/// carried an `Authorization` header, by a case-insensitive name.
fn check_request_log(expect: &RequestsExpect, log: &[RequestLogEntry]) -> Result<(), String> {
    if let Some(max) = expect.max {
        if log.len() as u64 > max {
            return Err(format!(
                "{} request(s) logged, want at most {max}: {}",
                log.len(),
                log.iter()
                    .map(|e| format!("{} {}", e.method, e.path))
                    .collect::<Vec<_>>()
                    .join(", ")
            ));
        }
    }
    for pattern in &expect.none_matching {
        if pattern_matches_any(log, pattern) {
            return Err(format!(
                "a logged request matched the forbidden pattern {pattern:?}: {}",
                log.iter()
                    .map(|e| format!("{} {}", e.method, e.path))
                    .collect::<Vec<_>>()
                    .join(", ")
            ));
        }
    }
    let auth_on_second = log.iter().any(|e| {
        e.origin == "second"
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
    Ok(())
}

fn pattern_matches_any(log: &[RequestLogEntry], pattern: &str) -> bool {
    if pattern.contains("(?!") {
        // "GET .*/manifests/(?!sha256:)": a GET to a manifest route whose
        // reference is NOT a digest (i.e. a tag-shaped lookup happened when
        // none should have).
        return log.iter().any(|e| {
            e.method == "GET"
                && e.path
                    .find("/manifests/")
                    .is_some_and(|i| !e.path[i + "/manifests/".len()..].starts_with("sha256:"))
        });
    }
    if let Some(rest) = pattern.strip_prefix("GET .*") {
        // A trailing `$` anchors the end of the path: "GET .*/manifests/26.8$"
        // is a GET of that tag, never of its alias `26.8--fp-<hex>`.
        if let Some(suffix) = rest.strip_suffix('$') {
            return log
                .iter()
                .any(|e| e.method == "GET" && e.path.ends_with(suffix));
        }
        return log
            .iter()
            .any(|e| e.method == "GET" && e.path.contains(rest));
    }
    log.iter()
        .any(|e| format!("{} {}", e.method, e.path).contains(pattern) || e.path.contains(pattern))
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
// over the repository's own fetch-v1 corpus with one thing planted, and passes
// only when the run fails by its own named verdict. A plant that did not happen
// fails the test, and so does a run that merely panicked: neither is a caught
// plant. They need no variable set and no network: the corpus is found by
// path, and only a transport that needs no server is run.
// ---------------------------------------------------------------------------

const NOT_SELECTED: &str = "not selected by this test";

/// The repository's own fetch-v1 corpus. A copy of this crate without the
/// repository around it has none: the plants then skip by name, and fail
/// instead where `CHTYPES_REQUIRE_FIXTURES` is "1" (the repository's main CI).
fn repo_corpus(plant: &str) -> Option<PathBuf> {
    let root = repo_root()?.join("tests").join("fixtures").join("fetch-v1");
    if root.join("cases.json").is_file() {
        return Some(root);
    }
    assert!(
        std::env::var("CHTYPES_REQUIRE_FIXTURES").as_deref() != Ok("1"),
        "CHTYPES_REQUIRE_FIXTURES=1 and the fetch-v1 corpus is absent: {}",
        root.display()
    );
    eprintln!(
        "SKIP: {plant}: the fetch-v1 corpus is absent ({}); this plant did not run",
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
    expected: Vec<(String, String)>,
    /// The run's summary and verdict lines.
    lines: Vec<String>,
}

impl Planted {
    /// The row count on the run's summary line.
    fn produced(&self) -> Option<usize> {
        self.lines.iter().find_map(|line| {
            line.strip_prefix("v1 conformance: ")?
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
    let _v1 = ocifetch::channel::use_fetch_v1_for_tests();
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
    let cases: CasesFile = serde_json::from_slice(
        &std::fs::read(fixtures_root.join("cases.json")).expect("reading the corpus"),
    )
    .expect("parsing the corpus");
    let expected = expected_pairs(&cases.cases, &|transport| {
        inputs.not_run.iter().any(|(t, _)| *t == transport)
    })
    .expect("the corpus's pairs");

    let ran = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        run_corpus_in(&RUN_V1, &inputs)
    }));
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
    }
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
