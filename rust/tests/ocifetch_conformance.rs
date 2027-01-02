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

// The fetch layer's unit tests run in the library's own test program
// (src/lib.rs); here this macro leaves them out.
macro_rules! layer_unit_tests {
    ($($tests:tt)*) => {};
}

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

use std::collections::HashMap;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime};

use ocifetch::ensure::{self, Options};
use serde::Deserialize;

/// The trust list a call is handed (`request.trust`): `test` trusts the corpus's
/// own test key alone, `test-and-other` that and its other key, `listed` hands
/// over `request.trusted_keys` (the caller's to do), and `release` names no list,
/// so the binding resolves its own.
fn trusted_keys_for(trust: &str, fixtures_root: &Path) -> Result<Option<Vec<String>>, String> {
    let names: &[&str] = match trust {
        "test" => &["test-key"],
        "test-and-other" => &["test-key", "other-key"],
        _ => return Ok(None),
    };
    let key = |name: &&str| {
        let path = fixtures_root.join(name).join("public.hex");
        std::fs::read_to_string(&path)
            .map(|text| text.trim().to_string())
            .map_err(|e| format!("reading {}: {e}", path.display()))
    };
    names.iter().map(key).collect::<Result<_, _>>().map(Some)
}

/// The id of a public key: the first 16 hex digits of the sha256 of its bytes.
fn key_id_of_hex(key: &str) -> String {
    let raw: Vec<u8> = (0..key.len() / 2)
        .map(|i| u8::from_str_radix(&key[2 * i..2 * i + 2], 16).expect("hex"))
        .collect();
    ocifetch::oci::sha256_hex(&raw)[..16].to_string()
}

/// The id of a corpus's own test key.
#[cfg(unix)]
fn corpus_key_id(fixtures_root: &Path) -> String {
    let keys = trusted_keys_for("test", fixtures_root).expect("the corpus's key");
    key_id_of_hex(&keys.expect("a list")[0])
}

/// On a channel that says which keys a call trusts instead of the default ones,
/// that line for each list of the harness's own in `trusts`: not what a case is
/// about, so not in its `expect.notices`.
fn own_trust_lines(
    channel: &str,
    trusts: &[&str],
    fixtures_root: &Path,
) -> Result<Vec<String>, String> {
    let mut lines = Vec::new();
    if channel == "v1" {
        return Ok(lines);
    }
    for trust in trusts {
        let Some(keys) = trusted_keys_for(trust, fixtures_root)? else {
            continue;
        };
        let ids: Vec<String> = keys.iter().map(|k| key_id_of_hex(k)).collect();
        lines.push(
            ocifetch::constants::TEXT_WARNING_TRUST_REPLACED
                .replace("{n}", &ids.len().to_string())
                .replace("{source}", ocifetch::constants::TEXT_TRUST_LIST_OPTION)
                .replace("{keyids}", &ids.join(", ")),
        );
    }
    Ok(lines)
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
    /// Once read, what is expected in Rust (`read_corpus`).
    expect: Expect,
    /// The exceptions that were decided, by binding (`DECIDED_EXCEPTIONS`).
    #[serde(default)]
    expect_in: std::collections::BTreeMap<String, Exception>,
}

/// What a case expects in one binding, in place of its `expect`, and why.
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct Exception {
    reason: String,
    expect: Expect,
}

/// Every case in which one binding answers otherwise than the rest: the same
/// list as the generator's (`scripts/fetch-v1/genfixtures/checks.go`), so that a
/// corpus cannot let a difference pass by itself.
const DECIDED_EXCEPTIONS: [(&str, &[&str]); 16] = [
    ("https-proxy", &["python"]),
    ("https-proxy-certificate-expired", &["python"]),
    ("https-proxy-certificate-next-base", &["python"]),
    ("https-proxy-certificate-unknown-ca", &["python"]),
    ("https-proxy-certificate-wrong-name", &["python"]),
    ("https-proxy-http-base", &["python"]),
    ("https-proxy-http-base-certificate-expired", &["python"]),
    ("https-proxy-http-base-certificate-unknown-ca", &["python"]),
    ("https-proxy-http-base-certificate-wrong-name", &["python"]),
    ("https-proxy-http-variable-alone", &["python"]),
    ("https-proxy-https-variable-alone", &["python"]),
    ("https-proxy-password", &["python"]),
    ("https-proxy-realm", &["python"]),
    ("https-proxy-redirect-http-to-https", &["python"]),
    ("https-proxy-redirect-past-no-proxy", &["python"]),
    ("https-proxy-redirect-target", &["python"]),
];

/// What is wrong with a case's `expect_in` against that list.
fn exception_problem(case: &Case) -> Option<String> {
    let id = &case.id;
    let decided = DECIDED_EXCEPTIONS
        .iter()
        .find(|(listed, _)| listed == id)
        .map_or(&[][..], |(_, bindings)| *bindings);
    if let Some(name) = case
        .expect_in
        .keys()
        .find(|name| !decided.contains(&name.as_str()))
    {
        return Some(format!(
            "case {id}: expect_in has an entry for {name}, which is not on the list of decided exceptions"
        ));
    }
    for name in decided {
        let Some(held) = case.expect_in.get(*name) else {
            return Some(format!(
                "case {id}: it is on the list of decided exceptions for {name} and has no expect_in entry for it"
            ));
        };
        if held.reason.trim().is_empty() {
            return Some(format!("case {id}: expect_in for {name} gives no reason"));
        }
        if held.expect == case.expect {
            return Some(format!(
                "case {id}: expect_in for {name} is the same as expect"
            ));
        }
    }
    None
}

/// Reads a corpus: a key this runner does not implement refuses it, and so does
/// an `expect_in` that is not one of the decided exceptions.
fn read_corpus(raw: &[u8]) -> Result<CasesFile, String> {
    let mut doc: CasesFile = serde_json::from_slice(raw).map_err(|e| e.to_string())?;
    for case in &mut doc.cases {
        if let Some(problem) = exception_problem(case) {
            return Err(problem);
        }
        if let Some(own) = case.expect_in.get("rust") {
            case.expect = own.expect.clone();
        }
    }
    Ok(doc)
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
    /// The trust list of `listed`, for the option word for word.
    #[serde(default)]
    trusted_keys: Option<Vec<String>>,
    /// When set, the algorithm the channel verifies for this case.
    #[serde(default)]
    signature_algorithm: Option<String>,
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
    /// When set, an ensure case's call made that many times in one process: the
    /// last is judged, and every call's warnings are counted.
    #[serde(default)]
    calls: Option<u32>,
    /// When set, each open's own request and outcome, one for each of `opens`.
    #[serde(default)]
    steps: Option<Vec<OpenStep>>,
    /// When set, the installed-build revocation check's deadline for this case,
    /// in seconds.
    #[serde(default)]
    revocation_check_s: Option<f64>,
    /// When set, how long a check that ran into its deadline is remembered in this
    /// case, in seconds.
    #[serde(default)]
    revocation_retry_s: Option<f64>,
}

/// One of a case's opens (docs/guides/fetch-v1.md §10, "The registry-open
/// driver"): its request, in the case's own terms, and what it must do.
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct OpenStep {
    spelling: String,
    cache: String,
    bases: Vec<String>,
    trust: String,
    allow_unsigned: bool,
    allow_revoked: bool,
    require_revocation_check: bool,
    #[serde(default)]
    token: Option<String>,
    /// The seconds between the end of the open before this one and its start.
    #[serde(default)]
    wait_s: f64,
    /// The cache whose files replace this open's between its two calls.
    #[serde(default)]
    cache_at_check: Option<String>,
    expect: StepExpect,
}

/// One open's outcome. `warnings` and `requests` are exact: as many as are
/// listed, each containing its entry, and that number of requests.
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct StepExpect {
    ok: bool,
    manifest: Option<String>,
    code: Option<String>,
    message_contains: Option<String>,
    warnings: Vec<String>,
    requests: usize,
    seconds_max: Option<f64>,
}

/// One `expect.stored_revocations` row: the build whose entry must hold a stored
/// revocation, and the sha256 of its bundle.
#[derive(Deserialize, Clone, PartialEq)]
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
#[derive(Deserialize, Clone, PartialEq)]
#[serde(deny_unknown_fields)]
struct PruneExpect {
    removed: Vec<String>,
    in_use: Vec<String>,
    gone: Vec<String>,
    index_after: Vec<String>,
}

#[derive(Deserialize, Clone, PartialEq)]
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
    /// Text a server sent that nothing may repeat: not the error's message,
    /// not a warning, not a dump of the error object.
    #[serde(default)]
    content_excludes: Vec<String>,
    /// Every line written to standard error during the case's calls, whole and
    /// in order; absent, they write nothing.
    #[serde(default)]
    notices: Vec<String>,
    /// The call leaves every directory it was given, the lock file's included,
    /// as it found it: the same names, contents and modes.
    #[serde(default)]
    untouched: bool,
    /// What came to the case's stand-in proxy (`check_proxy`).
    #[serde(default)]
    proxy: Option<String>,
}

/// Reads a member whose null is a value, so that a missing one (`None`, by
/// `serde(default)`) is never taken for it.
fn null_is_a_value<'de, D: serde::Deserializer<'de>>(
    member: D,
) -> Result<Option<Option<String>>, D::Error> {
    Option::<String>::deserialize(member).map(Some)
}

/// `expect.content_excludes` against a failed call's error: none of it is in
/// the message or anywhere in the error object, which is its `Debug` output and
/// that of every error it was caused by. Bytes print as numbers there, so each
/// text is looked for in that form too.
fn check_content(excluded: &[String], e: &(dyn std::error::Error + 'static)) -> Result<(), String> {
    let message = e.to_string();
    for bad in excluded {
        if message.contains(bad.as_str()) {
            let start: String = message.chars().take(300).collect();
            return Err(format!(
                "content_excludes: the error message contains {bad:?}: {start:?}"
            ));
        }
        let numbers = format!("{:?}", bad.as_bytes());
        let numbers = numbers.trim_matches(['[', ']']);
        let mut depth = 0;
        let mut next = Some(e);
        while let Some(held) = next {
            let dump = format!("{held}\n{held:?}");
            if dump.contains(bad.as_str()) || dump.contains(numbers) {
                return Err(format!(
                    "content_excludes: the error object contains {bad:?} (cause {depth})"
                ));
            }
            next = held.source();
            depth += 1;
        }
    }
    Ok(())
}

/// The shared code an error names, if it names one, whether `code()` returns a
/// code or an `Option` of one.
#[allow(clippy::useless_conversion)]
fn shared_code(e: &ocifetch::error::Error) -> Option<&'static str> {
    e.code().into()
}

/// Whether a case's message is one of the shared texts about the trusted-keys
/// option or an empty default list: such an error is taken by its whole text,
/// and carries no code.
fn is_trust_list_text(want: &str) -> bool {
    use ocifetch::constants::{TEXT_TRUST_LIST_OPTION, TEXT_TRUST_NO_DEFAULT};
    want == TEXT_TRUST_NO_DEFAULT
        || want.starts_with(&format!("chtypes: {TEXT_TRUST_LIST_OPTION}: "))
}

/// `expect.code`, `expect.message_contains` and `expect.message_excludes`
/// against a failed call's error, after `expect.content_excludes`. `code: null` is a usage error, a
/// refusal of what the caller asked for, which has none of the shared CHTYPES_* codes: an
/// `InvalidInput` and no other, whose `code()` names none.
fn check_failure(expect: &Expect, e: &ocifetch::error::Error) -> Result<(), String> {
    check_content(&expect.content_excludes, e)?;
    let usage = matches!(e, ocifetch::error::Error::InvalidInput(_));
    let code = shared_code(e);
    let refused_list = expect.message_contains.as_deref();
    match &expect.code {
        None if refused_list.is_some_and(is_trust_list_text) => {
            if code.is_some() || Some(e.to_string().as_str()) != refused_list {
                return Err(format!(
                    "expected the trust list refused with exactly {refused_list:?}, got {code:?} ({e})"
                ));
            }
        }
        None if !usage => {
            return Err(format!(
                "expected a usage error, got {} ({e})",
                code.unwrap_or("an error with no code")
            ));
        }
        None if code.is_some() => {
            return Err(format!("a usage error has no code, got {code:?} ({e})"));
        }
        Some(want_code) if usage => {
            return Err(format!("a usage error, want code {want_code}: {e}"));
        }
        Some(want_code) if code != Some(want_code) => {
            return Err(format!(
                "error code = {}, want {want_code}: {e}",
                code.unwrap_or("none")
            ));
        }
        _ => {}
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

#[derive(Deserialize, Clone, PartialEq)]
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
    /// Requests the case must make, and the whole `Authorization` header every
    /// one of them carries, in the fixture server's log.
    #[serde(default)]
    authorization: Vec<AuthorizationExpect>,
}

/// One `expect.requests.authorization` entry. `value: null` is a request with
/// no such header; a missing one is refused.
#[derive(Deserialize, Clone, PartialEq)]
#[serde(deny_unknown_fields)]
struct AuthorizationExpect {
    origin: Origin,
    path: String,
    #[serde(deserialize_with = "Option::deserialize")]
    value: Option<String>,
}

/// One `expect.requests.redirects_followed` entry: a path a redirect points
/// to, as the fixture server logs it, on one of its origins.
#[derive(Deserialize, Clone, PartialEq)]
#[serde(deny_unknown_fields)]
struct RedirectTarget {
    origin: Origin,
    path: String,
}

/// One of the fixture server's origins; `secure` is the https one.
#[derive(Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum Origin {
    Primary,
    Second,
    Secure,
}

impl Origin {
    /// The name the server's log gives the origin.
    fn label(self) -> &'static str {
        match self {
            Origin::Primary => "primary",
            Origin::Second => "second",
            Origin::Secure => "secure",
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
const RUNNER_TRANSPORTS: &[&str] = &["file", "http", "https", "registry"];

/// The mark a process started by `alone` carries: the one test it runs.
const ENV_ALONE: &str = "OCIFETCH_CONFORMANCE_ALONE";

/// A corpus run sets process environment variables for its cases, and the test
/// harness runs this binary's other tests on other threads at the same time. So
/// every test that runs a corpus runs alone: it starts this binary again for
/// exactly itself, on one thread, and passes when that process does. `true` in
/// that process, which goes on to the test's body; `false` in the first one,
/// which has nothing more to do.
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
    let (status, stdout) = start_alone(test, &[]);
    // Its exit status alone would pass a process that ran no test.
    assert!(
        status.success() && stdout.contains("test result: ok. 1 passed; 0 failed;"),
        "{test}, run alone in a process of its own, did not pass ({status}); its output is above"
    );
    false
}

/// Starts this binary again for one test, which finds itself `alone` there, and
/// shows everything it printed: its exit status and its standard output, to
/// which what a case's calls had printed when it was killed is added.
fn start_alone(test: &str, env: &[(&str, &str)]) -> (std::process::ExitStatus, String) {
    let exe = std::env::current_exe().expect("the path of this test binary");
    // Its streams are files, not pipes: a fixture server it left behind when it
    // was killed would hold a pipe open, and this process would wait for ever.
    let work = tempdir::TempDir::new("ocifetch-conformance-alone").expect("a scratch directory");
    let (out, err) = (work.path().join("stdout"), work.path().join("stderr"));
    let create = |path: &Path| std::fs::File::create(path).expect("a file for its output");
    let status = Command::new(exe)
        .args([test, "--exact", "--nocapture", "--test-threads=1"])
        .env(ENV_ALONE, test)
        .env(ENV_PRINTED, work.path())
        .envs(env.iter().copied())
        .stdout(create(&out))
        .stderr(create(&err))
        .status()
        .expect("starting this test binary again");
    let read = |path: &Path| {
        String::from_utf8_lossy(&std::fs::read(path).unwrap_or_default()).into_owned()
    };
    let mut stdout = read(&out);
    for fd in [1, 2] {
        let left = read(&leftover(work.path(), fd));
        if !left.is_empty() {
            stdout.push_str(&format!(
                "{test}: a case's calls had printed this on descriptor {fd} when the process ended:\n{left}"
            ));
        }
    }
    // What that process printed is this test's own output.
    print!("{stdout}");
    eprint!("{}", read(&err));
    (status, stdout)
}

/// Names the directory where such a process keeps what a case's calls print.
const ENV_PRINTED: &str = "OCIFETCH_CONFORMANCE_PRINTED";

/// The file there for one descriptor, gone once the calls have returned.
fn leftover(dir: &Path, fd: i32) -> PathBuf {
    dir.join(format!("printed-{fd}"))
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
    if !cfg!(target_os = "linux") {
        // The test CA is trusted through SSL_CERT_FILE, which the platform
        // verifier reads on Linux.
        not_run.push(("https", "the https pairs run on Linux only".to_string()));
    }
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
    let cases_file =
        read_corpus(&cases_bytes).map_err(|e| format!("parsing {}: {e}", cases_path.display()))?;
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

    // The fixture server is needed exactly when an http or https pair is
    // expected. One that does not start fails every such pair by name
    // (`execute_case`).
    let mut server = None;
    if per_transport.contains_key("http") || per_transport.contains_key("https") {
        server = ServerHandle::start(fixtures_root);
    }
    if per_transport.contains_key("https") {
        if let Some(server) = &mut server {
            match secure_origin(server.port) {
                Ok(at) => {
                    let dir = tempdir::TempDir::new("ocifetch-conformance-ca")
                        .expect("a scratch directory");
                    let ca_file = dir.path().join("ca.pem");
                    std::fs::write(&ca_file, &at.ca).expect("writing the test CA");
                    server.ca_dir = Some(dir);
                    // SAFETY: as in `CaseEnv::apply`; the variable stays set for
                    // the rest of this process, which runs this corpus alone.
                    unsafe { std::env::set_var("SSL_CERT_FILE", &ca_file) };
                    server.secure = Some(at.origin);
                }
                Err(e) => say(format!("{}: the https origin: {e}", run.label)),
            }
        }
    }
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
/// holds, and every one that names a proxy, so a run does not depend on the shell it was started from, and then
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
            .filter(|name| {
                name.starts_with(CASE_ENV_PREFIX) || name.to_lowercase().ends_with("_proxy")
            })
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

/// A case's `env` with `{second-origin}` as in a script: the fixture server's
/// second origin, for a case whose proxy is one that logs what it is asked.
/// `{proxy}` is the host and port of the case's stand-in proxy, opened here.
fn expand_env(case: &Case, server: Option<&ServerHandle>) -> HashMap<String, String> {
    let env = &case.env;
    let mut at = String::new();
    if env.values().any(|value| value.contains("{proxy}")) {
        let port = server
            .expect("a stand-in proxy with no fixture server")
            .port;
        let opened: serde_json::Value = ask_server(port, &format!("/_proxy/open/s-{}", case.id))
            .expect("opening the stand-in proxy");
        at = opened["at"].as_str().expect("where it is").to_string();
    }
    let second = format!(
        "http://127.0.0.1:{}",
        server.map_or(0, |server| server.second_port)
    );
    env.iter()
        .map(|(name, value)| {
            let value = value
                .replace("{second-origin}", &second)
                .replace("{proxy}", &at);
            (name.clone(), value)
        })
        .collect()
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
        let _env = CaseEnv::apply(&expand_env(case, server));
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
    /// Stands for `check_installed` in the registry-open driver.
    check_installed: Option<&'a CheckInstalled<'a>>,
    /// How many of a case's steps the driver makes, given how many there are.
    opens_made: Option<&'a dyn Fn(usize) -> usize>,
    /// Drops the warnings the last call of an ensure case returned.
    drop_last_warnings: bool,
}

/// The driver's `check_installed` call (`Hooks::check_installed`).
type CheckInstalled<'a> =
    dyn Fn(&ensure::Resolved, Options) -> Result<Vec<String>, ocifetch::error::Error> + 'a;

/// A plant's step just before a pair's call (`Hooks::before_call`).
type BeforeCall<'a> = dyn Fn(&Staged) -> Result<(), String> + 'a;

/// Builds the options of one call, given the index-rename race hook, if any.
type BuildOptions<'a> = dyn Fn(Option<Box<dyn Fn()>>) -> Options + 'a;

/// What a pair's call is given, as `Hooks::before_call` sees it.
struct Staged<'a> {
    bases: &'a [String],
    cache_dir: &'a Path,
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

/// The case, with the addresses that `{base}` and `{base2}` stand for in the
/// texts it expects: a message or a warning of the case or of one of its steps.
fn expand_texts(case: &Case, expand: &dyn Fn(&[String]) -> Vec<String>) -> Case {
    let mut case = case.clone();
    let message = |text: &mut Option<String>| {
        *text = text.take().and_then(|t| expand(&[t]).pop());
    };
    message(&mut case.expect.message_contains);
    case.expect.warnings = expand(&case.expect.warnings);
    for step in case.request.steps.iter_mut().flatten() {
        message(&mut step.expect.message_contains);
        step.expect.warnings = expand(&step.expect.warnings);
    }
    case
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
    let calls = case.request.calls.unwrap_or(1);
    if case.request.calls.is_some() && (kind != CallKind::Ensure || calls < 1) {
        return Err(format!(
            "request.calls is {calls} on a {} call",
            kind.name()
        ));
    }
    steps_fit(case, kind)?;
    // The case's own deadline for the installed-build check, until it returns.
    let _deadline = case
        .request
        .revocation_check_s
        .map(|s| ocifetch::revocation::use_check_deadline_for_tests(Duration::from_secs_f64(s)));
    let _retry = case
        .request
        .revocation_retry_s
        .map(|s| ocifetch::revocation::use_check_retry_for_tests(Duration::from_secs_f64(s)));
    // What is installed before the call is no part of it, and is verified against
    // the corpus's own keys where the harness hands the call none.
    let own_keys = trusted_keys_for(&case.request.trust, fixtures_root)?;
    let preinstall_keys = match own_keys.clone() {
        None => trusted_keys_for("test-and-other", fixtures_root)?,
        keys => keys,
    };
    let trusted_keys = own_keys.or_else(|| case.request.trusted_keys.clone());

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
        "https" => {
            let origin = server
                .and_then(|server| server.secure.as_deref())
                .ok_or_else(|| "https transport but no https origin".to_string())?;
            let b = format!("{origin}/s-{}/chtypes/v1", case.id);
            (b.clone(), b)
        }
        "registry" => {
            let b = registry_base
                .ok_or_else(|| "registry transport with no registry base set".to_string())?
                .to_string();
            (b.clone(), b)
        }
        other => return Err(format!("unsupported transport {other:?}")),
    };
    // An https pair whose chain starts at the first http origin.
    let http_base = format!(
        "http://127.0.0.1:{}/s-{}/chtypes/v1",
        server.map_or(0, |server| server.port),
        case.id
    );
    // The same, at this machine's address that is not loopback.
    let wildcard_base = http_base.replace("127.0.0.1", "0.0.0.0");
    // `{BASE}` is `{base}` with its scheme in capitals.
    let (scheme, rest) = primary_base.split_once(':').unwrap_or_default();
    let capitals = format!("{}:{rest}", scheme.to_uppercase());
    let expand = |templates: &[String]| -> Vec<String> {
        templates
            .iter()
            .map(|template| {
                template
                    .replace("{http-base}", &http_base)
                    .replace("{wildcard-base}", &wildcard_base)
                    .replace("{base2}", &second_base)
                    .replace("{BASE}", &capitals)
                    .replace("{base}", &primary_base)
            })
            .collect()
    };
    let bases = expand(&case.request.bases);
    // A variable that holds an address is written as one of request.bases is.
    for (name, value) in case.env.iter().filter(|(_, v)| v.contains("{base")) {
        // SAFETY: as in `CaseEnv::apply`, which puts the environment back.
        unsafe { std::env::set_var(name, &expand(std::slice::from_ref(value))[0]) };
    }
    let case = &expand_texts(case, &expand);

    // The pair's own directory. The cache lies three folders down in it, so that
    // a path that climbs out of the cache still ends where `wrote_outside` looks.
    let pair_dir = tempdir::TempDir::new("ocifetch-conformance-pair")
        .map_err(|e| format!("the pair's directory: {e}"))?;
    let given = pair_dir.path().join("a").join("b");
    let cache_dir = given.join("cache");
    stage_cache(&cache_dir, fixtures_root, &case.setup.cache, subroot)
        .map_err(|e| format!("staging cache {:?}: {e}", case.setup.cache))?;
    // An explicit cache directory is used through the contract's subroot, so
    // that is where a seeded layout lives (none for the v1 contract).
    let layout_dir: PathBuf = match subroot {
        Some(s) => cache_dir.join(s),
        None => cache_dir.clone(),
    };
    // Each system directory is a scratch copy of `layouts/<name>`, never the
    // repository's own: pre-installed below, then read-only for the call.
    let mut system_dirs = Vec::new();
    for (i, name) in case.setup.system_dirs.iter().enumerate() {
        system_dirs.push(
            SystemDir::stage(given.join(format!("system-{i}")), fixtures_root, name)
                .map_err(|e| format!("staging system dir {name:?}: {e}"))?,
        );
    }
    let lock_path = cache_dir.join("chtypes.lock");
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
    pre_install(&layout_dir, case, preinstall_keys.as_deref())?;
    for dir in &system_dirs {
        pre_install(dir.path(), case, preinstall_keys.as_deref())?;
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

    // untouched: everything under the cache directory (the lock file is in it)
    // and each system directory, compared after the call.
    let mut trees_before = Vec::new();
    if case.expect.untouched {
        for dir in std::iter::once(cache_dir.as_path()).chain(system_dirs.iter().map(|d| d.path()))
        {
            let tree = snapshot_tree(dir)
                .map_err(|e| format!("untouched: before the call: {}: {e}", dir.display()))?;
            trees_before.push((dir.to_path_buf(), tree));
        }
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
    let _algorithm = case
        .request
        .signature_algorithm
        .as_deref()
        .map(ocifetch::channel::use_signature_algorithm_for_tests);

    // The options of one call: a case that opens a build more than once makes
    // a call (a lookup, then a check) per open.
    let build_options = |before_index_rename: Option<Box<dyn Fn()>>| Options {
        platform: Some(case.request.platform.clone()),
        // A case that names no base has them in its environment's variable.
        bases: (!bases.is_empty()).then(|| bases.clone()),
        cache_dir: Some(cache_dir.to_string_lossy().to_string()),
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
        trusted_keys: trusted_keys.clone(),
        trusted_keys_file: None,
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
    // Everything printed from here until the calls return goes to the case, and
    // no setting is warned about yet in this process, as a new one would start.
    ocifetch::channel::forget_warnings_for_tests();
    let stdio =
        captured::Stdio::start().map_err(|e| format!("capturing what the call prints: {e}"))?;
    if let Some(before) = hooks.before_call {
        before(&Staged {
            bases: &bases,
            cache_dir: &cache_dir,
            system_dirs: &system_dir_paths,
        })?;
    }
    // Each call's outcome, judged, and the warnings of every call that
    // returned: a call that failed returns none, so contributes none.
    // Of a repeated call, the last one's own warnings are what it is judged by.
    let mut judged_warnings: Option<Vec<String>> = None;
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
            // counted. A case with steps has each of them judged.
            let mut opened = match &case.request.steps {
                Some(steps) => {
                    // What the server logged, over http: the fetch layer's own
                    // log may hold a request that was never sent, its deadline
                    // having passed.
                    let served = || match (transport, server) {
                        ("http" | "https", Some(s)) => {
                            fetch_request_log(s.port, &case.id).map(|l| l.len())
                        }
                        _ => Ok(client_log.lines().len()),
                    };
                    let context = OpenContext {
                        given: &given,
                        fixtures_root,
                        subroot,
                        expand: &expand,
                        served: &served,
                        hooks,
                    };
                    open_steps(case, steps, &build_options, &context)?
                }
                None => {
                    let options = || build_options(None);
                    let (spelling, platform) = (&case.request.spelling, &case.request.platform);
                    let opened: Vec<Opened> = (0..case.request.opens.unwrap_or_default())
                        .map(|_| open_once(spelling, platform, &options, hooks, &|| ()))
                        .collect();
                    opened
                }
            };
            let judged = judge_steps(case.request.steps.as_deref().unwrap_or_default(), &opened);
            let warnings = opened.iter().flat_map(|o| o.warnings.clone()).collect();
            let result = match opened.pop() {
                Some(last) => last.result,
                None => return Err("the case opens nothing".to_string()),
            };
            returned(&result);
            let outcome = judged.and_then(|()| check_expectation(&case.expect, &result));
            (outcome, warnings)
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
            let mut warnings: Vec<String> = Vec::new();
            // Every call but the last: only its warnings are kept.
            for _ in 1..calls {
                if let Ok(resolved) = ensure::ensure(&case.request.spelling, build_options(None)) {
                    warnings.extend(resolved.warnings);
                }
            }
            let options = build_options(before_index_rename.take());
            let mut result = if kind == CallKind::ResolveInstalled {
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
            if let (true, Ok(resolved)) = (hooks.drop_last_warnings, &mut result) {
                resolved.warnings.clear();
            }
            let last = match &result {
                Ok(resolved) => resolved.warnings.clone(),
                Err(_) => Vec::new(),
            };
            warnings.extend(last.iter().cloned());
            if calls > 1 {
                judged_warnings = Some(last);
            }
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
    let printed = stdio
        .finish()
        .map_err(|e| format!("reading what the call printed: {e}"))?;
    let client_lines = client_log.lines();
    drop(client_log);

    // expect.warnings and expect.warnings_max, on every outcome.
    if outcome.is_ok() {
        outcome = check_warnings(
            &case.expect,
            &warnings,
            judged_warnings.as_ref().unwrap_or(&warnings),
        );
    }
    if !piped() {
        let steps = case.request.steps.iter().flatten();
        let trusts: Vec<&str> = std::iter::once(case.request.trust.as_str())
            .chain(steps.map(|s| s.trust.as_str()))
            .collect();
        let own = own_trust_lines(ocifetch::channel::active().name, &trusts, fixtures_root)?;
        if let Err(notices) = check_notices(&case.expect, &printed, &own) {
            // A pair that fails for another reason says what was wrongly
            // printed too.
            outcome = Err(match outcome {
                Ok(()) => notices,
                Err(detail) => format!("{detail}; {notices}"),
            });
        }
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

    // On http and https, the fixture server's log as well: `requests.max`,
    // `none_matching`, `auth_on_second_origin`, `redirects_followed`
    // and `authorization`.
    if transport == "http" || transport == "https" {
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

    // What came to the stand-in proxy of a case that has one.
    if let (true, Some(want), Some(server)) = (outcome.is_ok(), &case.expect.proxy, server) {
        outcome = ask_server(server.port, &format!("/_proxy/s-{}", case.id))
            .map_err(|e| format!("reading what the stand-in proxy saw: {e}"))
            .and_then(|seen| check_proxy(want, &case.expect.content_excludes, &seen));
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
        for (dir, before) in &trees_before {
            let changed = match snapshot_tree(dir) {
                Ok(after) => tree_difference(before, &after),
                Err(e) => Some(format!("reading it after the call: {e}")),
            };
            if let Some(changed) = changed {
                outcome = Err(format!(
                    "untouched: the call changed {}: {changed}",
                    dir.display()
                ));
                break;
            }
        }
    }

    if outcome.is_ok() {
        let mut dirs = vec![cache_dir.clone()];
        let steps = case.request.steps.as_deref().unwrap_or_default();
        dirs.extend((0..steps.len()).map(|i| step_cache(&given, i)));
        dirs.extend(system_dir_paths.iter().cloned());
        outcome = match wrote_outside(pair_dir.path(), &dirs) {
            Ok(None) => Ok(()),
            Ok(Some(path)) => Err(format!("wrote outside the cache: {}", path.display())),
            Err(e) => Err(format!(
                "looking for what the call wrote outside the cache: {e}"
            )),
        };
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

/// `expect.warnings` (each must be contained in some warning of `judged`: the
/// last call's where the case repeats its call, else every call's) and
/// `expect.warnings_max`, against the warnings of every call in the case that
/// returned, whatever the outcome.
fn check_warnings(expect: &Expect, warnings: &[String], judged: &[String]) -> Result<(), String> {
    for bad in &expect.content_excludes {
        if let Some(hit) = warnings.iter().find(|w| w.contains(bad.as_str())) {
            let start: String = hit.chars().take(300).collect();
            return Err(format!(
                "content_excludes: a warning contains {bad:?}: {start:?}"
            ));
        }
    }
    for want in &expect.warnings {
        if !judged.iter().any(|got| got.contains(want.as_str())) {
            return Err(format!(
                "warnings {judged:?} do not contain a warning matching {want:?}"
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

/// What was printed as its lines, such that two texts give the same lines only
/// if they are the same: a carriage return stays in its line, and a last line
/// with no newline says so.
fn printed_lines(text: &str) -> Vec<String> {
    let mut lines: Vec<String> = text.split('\n').map(str::to_string).collect();
    if let Some(last) = lines.pop().filter(|last| !last.is_empty()) {
        lines.push(format!("{last} (with no newline at its end)"));
    }
    lines
}

/// What the case's calls printed against `expect.notices`: those lines on
/// standard error, whole and in order, no others, and nothing on standard
/// output, which is a program's own. `own` are lines about the harness's own
/// trust list, which no case names (`own_trust_lines`).
fn check_notices(
    expect: &Expect,
    printed: &captured::Printed,
    own: &[String],
) -> Result<(), String> {
    let mut got = printed_lines(&printed.stderr);
    got.retain(|line| !own.contains(line));
    if got != expect.notices {
        return Err(format!("printed {got:?}, want {:?}", expect.notices));
    }
    if !printed.stdout.is_empty() {
        return Err(format!(
            "printed on standard output {:?}, want nothing",
            printed.stdout
        ));
    }
    Ok(())
}

/// This process's standard output and standard error while a case's calls run:
/// descriptors 1 and 2 themselves, each on a file of its own, so a line reaches
/// the case however it was printed. It is safe because the corpus and every
/// plant run `alone`: one test, one pair at a time, in a process of its own,
/// under `--nocapture`, without which the test harness would keep what the
/// print macros write from reaching a descriptor. The runner prints nothing
/// during a call.
#[cfg(unix)]
mod captured {
    use std::fs::File;
    use std::io::{Read, Result, Seek, SeekFrom, Write};
    use std::os::fd::{AsRawFd, BorrowedFd, OwnedFd, RawFd};

    /// What was printed on each stream.
    pub struct Printed {
        pub stdout: String,
        pub stderr: String,
    }

    pub struct Stdio {
        stdout: Option<Redirected>,
        stderr: Option<Redirected>,
    }

    impl Stdio {
        /// Captures nothing in a process whose own streams are judged (`piped`).
        pub fn start() -> Result<Stdio> {
            let start = |fd| {
                if super::piped() {
                    Ok(None)
                } else {
                    Redirected::start(fd).map(Some)
                }
            };
            Ok(Stdio {
                stdout: start(1)?,
                stderr: start(2)?,
            })
        }

        pub fn finish(self) -> Result<Printed> {
            let finish = |captured: Option<Redirected>| match captured {
                Some(mut captured) => captured.finish(),
                None => Ok(String::new()),
            };
            Ok(Printed {
                stdout: finish(self.stdout)?,
                stderr: finish(self.stderr)?,
            })
        }
    }

    /// One descriptor sent to a file, until `finish` or the drop puts it back.
    struct Redirected {
        fd: RawFd,
        saved: Option<OwnedFd>,
        file: File,
        path: std::path::PathBuf,
    }

    impl Redirected {
        fn start(fd: RawFd) -> Result<Redirected> {
            // In the directory of the process that started this one, which shows
            // what is left there if this one ends before it could.
            let dir = std::env::var_os(super::ENV_PRINTED).ok_or_else(|| {
                std::io::Error::other(format!("{} names no directory", super::ENV_PRINTED))
            })?;
            let path = super::leftover(std::path::Path::new(&dir), fd);
            let file = File::options()
                .read(true)
                .write(true)
                .create_new(true)
                .open(&path)?;
            // SAFETY: descriptors 1 and 2 are open for the life of a test process.
            let saved = unsafe { BorrowedFd::borrow_raw(fd) }.try_clone_to_owned()?;
            redirect(file.as_raw_fd(), fd)?;
            Ok(Redirected {
                fd,
                saved: Some(saved),
                file,
                path,
            })
        }

        fn finish(&mut self) -> Result<String> {
            if let Some(saved) = self.saved.take() {
                redirect(saved.as_raw_fd(), self.fd)?;
            }
            let mut printed = Vec::new();
            self.file.seek(SeekFrom::Start(0))?;
            self.file.read_to_end(&mut printed)?;
            std::fs::remove_file(&self.path)?;
            Ok(String::from_utf8_lossy(&printed).into_owned())
        }
    }

    /// A pair that ends early, by a panic above all, still shows what it printed.
    impl Drop for Redirected {
        fn drop(&mut self) {
            if self.saved.is_some() {
                if let Ok(printed) = self.finish() {
                    eprint!("{printed}");
                }
            }
        }
    }

    /// Makes descriptor `to` a copy of `from`, once what the print macros and
    /// the C library hold back for standard output is written where it belongs.
    fn redirect(from: RawFd, to: RawFd) -> Result<()> {
        std::io::stdout().flush()?;
        // SAFETY: a null stream means every open one.
        if unsafe { libc::fflush(std::ptr::null_mut()) } != 0 {
            return Err(std::io::Error::last_os_error());
        }
        // SAFETY: dup2 reads and writes no memory, and both are open descriptors.
        if unsafe { libc::dup2(from, to) } == -1 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(())
    }
}

/// The runner judges what a call prints, so where it cannot capture that, every
/// pair fails by name rather than passing unjudged.
#[cfg(not(unix))]
mod captured {
    pub struct Printed {
        pub stdout: String,
        pub stderr: String,
    }

    pub struct Stdio;

    impl Stdio {
        pub fn start() -> std::io::Result<Stdio> {
            Err(std::io::ErrorKind::Unsupported.into())
        }

        pub fn finish(self) -> std::io::Result<Printed> {
            Err(std::io::ErrorKind::Unsupported.into())
        }
    }
}

/// The `installed.json` convention (docs/guides/fetch-v1.md §10): a layout
/// that carries one names manifest digests that must already be INSTALLED
/// (unpacked, with a verified.json record), not merely present as blobs,
/// before the call. Each is installed from the layout's own local blobs,
/// offline. Only a missing installed.json means there is nothing to install:
/// any other failure to read, parse or install fails the pair, naming the
/// file.
fn pre_install(
    layout_dir: &Path,
    case: &Case,
    trusted_keys: Option<&[String]>,
) -> Result<(), String> {
    let marker_path = layout_dir.join("installed.json");
    let failed = |what: String| format!("pre-installing {}: {what}", marker_path.display());
    let bytes = match std::fs::read(&marker_path) {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(failed(format!("reading it: {e}"))),
    };
    let marker: InstalledMarker =
        serde_json::from_slice(&bytes).map_err(|e| failed(format!("parsing it: {e}")))?;
    let trust = ocifetch::trust::trusted_keys(trusted_keys)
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
/// `layouts/<name>` in the pair's directory, pre-installed, then read-only
/// (directories 0555, files 0444). Dropping it gives write back before the
/// pair's directory is removed.
struct SystemDir {
    dir: PathBuf,
}

impl SystemDir {
    fn stage(dir: PathBuf, fixtures_root: &Path, name: &str) -> std::io::Result<SystemDir> {
        copy_dir_all(&fixtures_root.join("layouts").join(name), &dir)?;
        Ok(SystemDir { dir })
    }

    fn path(&self) -> &Path {
        &self.dir
    }

    fn make_read_only(&mut self) -> std::io::Result<()> {
        set_tree_writable(&self.dir, false)
    }
}

impl Drop for SystemDir {
    fn drop(&mut self) {
        // The scratch directory (dropped right after this) cannot be removed
        // from under read-only directories.
        let _ = set_tree_writable(&self.dir, true);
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

/// What one open of the registry-open driver did.
struct Opened {
    result: Result<ensure::Resolved, ocifetch::error::Error>,
    warnings: Vec<String>,
    requests: usize,
    took: Duration,
}

/// One open: the two calls a registry makes before it loads a build,
/// `resolve_installed` then `check_installed`. Its warnings are those of every
/// call that returned: a check that fails returns none, and the lookup's still
/// count. `between` runs between the two calls.
fn open_once(
    spelling: &str,
    platform: &str,
    options: &dyn Fn() -> Options,
    hooks: &Hooks,
    between: &dyn Fn(),
) -> Opened {
    let mut warnings: Vec<String> = Vec::new();
    let result = ensure::resolve_installed(spelling, platform, options())
        .and_then(|found| {
            found.ok_or_else(|| {
                ocifetch::error::Error::ArtifactMissing(format!(
                    "no installed artifact satisfies {spelling}"
                ))
            })
        })
        .and_then(|resolved| {
            between();
            warnings.extend(resolved.warnings.clone());
            warnings.extend(match hooks.check_installed {
                Some(check) => check(&resolved, options())?,
                None => ensure::check_installed(&resolved, options())?,
            });
            Ok(resolved)
        });
    Opened {
        result,
        warnings,
        requests: 0,
        took: Duration::ZERO,
    }
}

/// What is wrong with a case's steps, or its deadline, before any call: the
/// driver makes one open for each step, so their number is the case's opens, and
/// the deadline it replaces is the contract's.
fn steps_fit(case: &Case, kind: CallKind) -> Result<(), String> {
    let request = &case.request;
    if let Some(steps) = &request.steps {
        if kind != CallKind::Open || Some(steps.len()) != request.opens.map(|n| n as usize) {
            return Err(format!(
                "request.steps has {} entries, and request.opens does not say so ({})",
                steps.len(),
                kind.name()
            ));
        }
    }
    if let Some(retry) = request.revocation_retry_s {
        if kind != CallKind::Open || retry <= 0.0 {
            return Err(format!(
                "request.revocation_retry_s is {retry} on a {} call",
                kind.name()
            ));
        }
        if let Some(was) = ocifetch::revocation::shortened_retry() {
            return Err(format!(
                "a check that ran into its deadline is remembered for {was:?} before the case"
            ));
        }
    }
    if let Some(deadline) = request.revocation_check_s {
        if kind != CallKind::Open || deadline <= 0.0 {
            return Err(format!(
                "request.revocation_check_s is {deadline} on a {} call",
                kind.name()
            ));
        }
        let was = ocifetch::revocation::check_deadline_for_tests();
        let contract = Duration::from_secs_f64(ocifetch::constants::REVOCATION_CHECK_S);
        if was != contract {
            return Err(format!(
                "the revocation check's deadline is {was:?} before the case, want {contract:?}"
            ));
        }
    }
    Ok(())
}

/// What the driver needs to make a case's steps.
struct OpenContext<'a> {
    /// Where the caches of the steps lie, beside the case's own.
    given: &'a Path,
    fixtures_root: &'a Path,
    subroot: Option<&'a str>,
    expand: &'a dyn Fn(&[String]) -> Vec<String>,
    /// How many requests the case has made so far.
    served: &'a dyn Fn() -> Result<usize, String>,
    hooks: &'a Hooks<'a>,
}

/// The cache of a case's step `i`, beside the case's own.
fn step_cache(given: &Path, i: usize) -> PathBuf {
    given.join(format!("cache-of-open-{}", i + 1))
}

/// A case's steps, opened in order. Each has a fresh copy of its cache in a
/// directory of its own, so that what an earlier open wrote on disk answers no
/// later one: only this process's memory is shared.
fn open_steps(
    case: &Case,
    steps: &[OpenStep],
    build_options: &BuildOptions,
    context: &OpenContext,
) -> Result<Vec<Opened>, String> {
    let made = context
        .hooks
        .opens_made
        .map_or(steps.len(), |n| n(steps.len()));
    let mut opened = Vec::new();
    for (i, step) in steps[..made].iter().enumerate() {
        let cache_dir = step_cache(context.given, i);
        stage_cache(
            &cache_dir,
            context.fixtures_root,
            &step.cache,
            context.subroot,
        )
        .map_err(|e| format!("staging cache {:?}: {e}", step.cache))?;
        let trusted_keys = trusted_keys_for(&step.trust, context.fixtures_root)?;
        let bases = (context.expand)(&step.bases);
        let options = || {
            let base = build_options(None);
            step_options(step, &cache_dir, &bases, &trusted_keys, base)
        };
        std::thread::sleep(Duration::from_secs_f64(step.wait_s));
        let before = (context.served)()?;
        let start = Instant::now();
        let mut open = open_once(
            &step.spelling,
            &case.request.platform,
            &options,
            context.hooks,
            &|| {
                if let Some(name) = &step.cache_at_check {
                    stage_cache(&cache_dir, context.fixtures_root, name, context.subroot)
                        .expect("replacing the cache");
                }
            },
        );
        open.took = start.elapsed();
        open.requests = (context.served)()? - before;
        opened.push(open);
    }
    Ok(opened)
}

/// One step's options, over its own cache.
fn step_options(
    step: &OpenStep,
    cache_dir: &Path,
    bases: &[String],
    trusted_keys: &Option<Vec<String>>,
    base: Options,
) -> Options {
    Options {
        bases: Some(bases.to_vec()),
        cache_dir: Some(cache_dir.to_string_lossy().to_string()),
        trusted_keys: trusted_keys.clone(),
        allow_unsigned: step.allow_unsigned,
        allow_revoked: step.allow_revoked,
        require_revocation_check: step.require_revocation_check,
        token: step.token.clone(),
        ..base
    }
}

/// Every open against its step, each that differs by its number: an open that
/// was not made is one.
fn judge_steps(steps: &[OpenStep], opened: &[Opened]) -> Result<(), String> {
    let mut wrong: Vec<String> = Vec::new();
    for (i, step) in steps.iter().enumerate() {
        match opened.get(i) {
            None => wrong.push(format!("open {} was not made", i + 1)),
            Some(open) => {
                let judged = judge_step(&step.expect, open).into_iter();
                for w in judged.chain(says_its_token(step, open)) {
                    wrong.push(format!("open {}: {w}", i + 1));
                }
            }
        }
    }
    if wrong.is_empty() {
        Ok(())
    } else {
        Err(wrong.join("; "))
    }
}

/// Each text an open gives, a warning or its error, as printed and as a debugger
/// prints it, that holds the token it was called with or that token's SHA-256.
fn says_its_token(step: &OpenStep, got: &Opened) -> Vec<String> {
    let Some(token) = &step.token else {
        return Vec::new();
    };
    let mut texts = got.warnings.clone();
    if let Err(e) = &got.result {
        texts.extend([e.to_string(), format!("{e:?}")]);
    }
    let digest = ocifetch::oci::sha256_hex(token.as_bytes());
    texts.retain(|text| text.contains(token.as_str()) || text.contains(&digest));
    let said = texts.iter();
    said.map(|text| format!("says its token: {text:?}"))
        .collect()
}

fn judge_step(want: &StepExpect, got: &Opened) -> Vec<String> {
    let mut wrong: Vec<String> = Vec::new();
    let or_null = |s: &Option<String>| s.clone().unwrap_or_else(|| "null".to_string());
    match &got.result {
        Ok(resolved) if want.ok => {
            if Some(&resolved.digests.manifest) != want.manifest.as_ref() {
                wrong.push(format!(
                    "returned {}, want {}",
                    resolved.digests.manifest,
                    or_null(&want.manifest)
                ));
            }
        }
        Ok(resolved) => wrong.push(format!(
            "returned {}, want {}",
            resolved.digests.manifest,
            or_null(&want.code)
        )),
        Err(e) if want.ok => wrong.push(format!("failed with {e}, want the build")),
        Err(e) if shared_code(e) != want.code.as_deref() => {
            wrong.push(format!("failed with {e}, want {}", or_null(&want.code)));
        }
        Err(e) => {
            let text = e.to_string();
            if !matches!(&want.message_contains, Some(part) if text.contains(part.as_str())) {
                wrong.push(format!(
                    "failed with {text:?}, want a message that contains {:?}",
                    or_null(&want.message_contains)
                ));
            }
        }
    }
    let same = got.warnings.len() == want.warnings.len()
        && want
            .warnings
            .iter()
            .zip(&got.warnings)
            .all(|(part, text)| text.contains(part));
    if !same {
        wrong.push(format!(
            "warned {:?}, want {:?}",
            got.warnings, want.warnings
        ));
    }
    if got.requests != want.requests {
        wrong.push(format!(
            "made {} requests, want {}",
            got.requests, want.requests
        ));
    }
    if let Some(max) = want.seconds_max {
        if got.took.as_secs_f64() > max {
            wrong.push(format!(
                "took {:.2} s, want at most {max} s",
                got.took.as_secs_f64()
            ));
        }
    }
    wrong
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
        (true, Err(e)) => Err(format!("expected ok, got {e} ({:?})", shared_code(&e))),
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
        (true, Err(e)) => return Err(format!("expected ok, got {e} ({:?})", shared_code(&e))),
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

/// Everything under `root` by relative path, itself included: its mode, and a
/// file's sha256 or a link's target. What `expect.untouched` compares before and
/// after a call.
fn snapshot_tree(root: &Path) -> std::io::Result<std::collections::BTreeMap<String, String>> {
    fn walk(
        path: &Path,
        root: &Path,
        out: &mut std::collections::BTreeMap<String, String>,
    ) -> std::io::Result<()> {
        let meta = std::fs::symlink_metadata(path)?;
        #[cfg(unix)]
        let mode = std::os::unix::fs::PermissionsExt::mode(&meta.permissions());
        #[cfg(not(unix))]
        let mode = u32::from(meta.permissions().readonly());
        let mut entry = format!("{mode:o}");
        if meta.is_symlink() {
            entry = format!("{entry} {}", std::fs::read_link(path)?.display());
        } else if meta.is_file() {
            let sum = ocifetch::oci::sha256_hex(&std::fs::read(path)?);
            entry = format!("{entry} {sum}");
        }
        let name = path.strip_prefix(root).unwrap_or(path).display();
        out.insert(name.to_string(), entry);
        if meta.is_dir() {
            for child in std::fs::read_dir(path)? {
                walk(&child?.path(), root, out)?;
            }
        }
        Ok(())
    }
    let mut out = std::collections::BTreeMap::new();
    walk(root, root, &mut out)?;
    Ok(out)
}

/// The first thing in a pair's directory that lies in none of the directories
/// the call was given (the lock file is in the cache's), by its path there.
fn wrote_outside(pair_dir: &Path, given: &[PathBuf]) -> std::io::Result<Option<PathBuf>> {
    fn walk(folder: &Path, given: &[PathBuf]) -> std::io::Result<Option<PathBuf>> {
        let mut paths = std::fs::read_dir(folder)?
            .map(|entry| entry.map(|e| e.path()))
            .collect::<std::io::Result<Vec<_>>>()?;
        paths.sort();
        for path in paths {
            if given.contains(&path) {
                continue;
            }
            if !given.iter().any(|dir| dir.starts_with(&path)) {
                return Ok(Some(path));
            }
            // On the way to what the call was given.
            if let Some(found) = walk(&path, given)? {
                return Ok(Some(found));
            }
        }
        Ok(None)
    }
    let found = walk(pair_dir, given)?;
    Ok(found.map(|path| path.strip_prefix(pair_dir).unwrap_or(&path).to_path_buf()))
}

/// The first entry, by name, that two snapshots of one directory do not share.
fn tree_difference(
    before: &std::collections::BTreeMap<String, String>,
    after: &std::collections::BTreeMap<String, String>,
) -> Option<String> {
    let names: std::collections::BTreeSet<&String> = before.keys().chain(after.keys()).collect();
    names
        .into_iter()
        .find_map(|name| match (before.get(name), after.get(name)) {
            (None, _) => Some(format!("{name:?} is new")),
            (_, None) => Some(format!("{name:?} is gone")),
            (Some(was), Some(is)) if was != is => Some(format!("{name:?} was {was} and is {is}")),
            _ => None,
        })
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
        (true, Err(e)) => Err(format!("expected ok, got {e} ({:?})", shared_code(&e))),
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
        (true, Err(e)) => Err(format!("expected ok, got {e} ({:?})", shared_code(e))),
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
        (true, Err(e)) => Err(format!("expected ok, got {e} ({:?})", shared_code(&e))),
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
    ask_server(primary_port, &format!("/_log/s-{case_id}"))
}

/// What a case's stand-in proxy saw (server.py: `GET /_proxy/s-<case-id>`).
#[derive(Deserialize)]
struct ProxySeen {
    listening: bool,
    connections: Vec<ProxyConnection>,
}

#[derive(Deserialize, Clone)]
struct ProxyConnection {
    tls: bool,
    first: String,
    /// Bytes inside TLS.
    sent: usize,
}

/// Holds what the stand-in proxy saw to `expect.proxy`.
fn check_proxy(want: &str, excluded: &[String], seen: &ProxySeen) -> Result<(), String> {
    if !seen.listening {
        return Err("proxy: the stand-in proxy was not listening".to_string());
    }
    let came = &seen.connections;
    if let Some(text) = excluded
        .iter()
        .find(|text| came.iter().any(|c| c.first.contains(text.as_str())))
    {
        return Err(format!(
            "proxy: the first bytes of a connection contain {text:?}"
        ));
    }
    let wrong = match want {
        "unasked" if !came.is_empty() => format!("{} connection(s), want none", came.len()),
        "unasked" => return Ok(()),
        "tls" | "plain" | "untrusted" if came.is_empty() => format!("no connection, want {want}"),
        "tls" | "untrusted" if came.iter().any(|c| !c.tls) => {
            "a connection began in the clear, want a TLS handshake".to_string()
        }
        "plain" if came.iter().any(|c| c.tls) => {
            "a connection began with a TLS handshake, want one in the clear".to_string()
        }
        "untrusted" if came.iter().any(|c| c.sent > 0) => format!(
            "{} byte(s) sent to a proxy whose certificate does not verify",
            came.iter().map(|c| c.sent).max().unwrap_or_default()
        ),
        "tls" | "plain" | "untrusted" => return Ok(()),
        _ => format!("expect.proxy is {want:?}, not unasked, tls, plain or untrusted"),
    };
    Err(format!("proxy: {wrong}"))
}

/// A JSON answer of the fixture server's primary origin.
fn ask_server<T: serde::de::DeserializeOwned>(
    primary_port: u16,
    target: &str,
) -> Result<T, String> {
    let url = format!("http://127.0.0.1:{primary_port}{target}");
    // Never through a proxy: the case's own variables name one, for the call.
    let agent: ureq::Agent = ureq::Agent::config_builder().proxy(None).build().into();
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
    for want in &expect.authorization {
        let place = format!("the {} origin for {}", want.origin.label(), want.path);
        let mut requests = 0;
        for e in log {
            if e.origin != want.origin.label() || without_query(&e.path) != want.path {
                continue;
            }
            requests += 1;
            let got = e
                .headers
                .iter()
                .find(|(name, _)| name.eq_ignore_ascii_case("authorization"))
                .map(|(_, value)| value.as_str());
            if got != want.value.as_deref() {
                return Err(format!(
                    "authorization: a request to {place} carried {got:?}, want {:?}",
                    want.value
                ));
            }
        }
        if requests == 0 {
            return Err(format!("authorization: no request logged on {place}"));
        }
    }
    Ok(())
}

/// Fills `dir` from `setup.cache`: `"empty"` is a new directory; any other name is a
/// pre-seeded layout (`layouts/<name>/`, e.g. `layouts/oras-preseed/`)
/// copied into a new directory, since `ensure()` writes into its
/// cache and a fixture tree must never be mutated in place.
fn stage_cache(
    dir: &Path,
    fixtures_root: &Path,
    name: &str,
    subroot: Option<&str>,
) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    let layout = match subroot {
        Some(s) => dir.join(s),
        None => dir.to_path_buf(),
    };
    if subroot.is_some() && layout.exists() {
        std::fs::remove_dir_all(&layout)?;
    }
    if name != "empty" {
        copy_dir_all(&fixtures_root.join("layouts").join(name), &layout)?;
    }
    Ok(())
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
    /// The https origin, set when a run has an https pair.
    secure: Option<String>,
    /// Where the CA that signs for it is, for as long as the server runs.
    ca_dir: Option<tempdir::TempDir>,
}

/// The fixture server's https origin, and the CA that signs for it, as
/// PEM (server.py: `GET /_secure`).
#[derive(Deserialize)]
struct SecureOrigin {
    origin: String,
    ca: String,
}

fn secure_origin(primary_port: u16) -> Result<SecureOrigin, String> {
    let url = format!("http://127.0.0.1:{primary_port}/_secure");
    let body = ureq::Agent::new_with_defaults()
        .get(&url)
        .call()
        .and_then(|mut resp| resp.body_mut().read_to_vec())
        .map_err(|e| format!("GET {url}: {e}"))?;
    serde_json::from_slice(&body).map_err(|e| format!("GET {url}: parsing JSON: {e}"))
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
            secure: None,
            ca_dir: None,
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

/// A minimal `TempDir`: create-on-new, remove-on-drop. A counter is in the name, as
/// two tests of one process can read the same time from a clock. `src/ocifetch` has no
/// dependency on a temp-dir crate, and adding one is outside this lane's
/// `Cargo.toml` scope (plan §4 "Lane Rust"), so the test provides its own.
mod tempdir {
    use std::path::{Path, PathBuf};

    pub struct TempDir(PathBuf);

    impl TempDir {
        pub fn new(prefix: &str) -> std::io::Result<TempDir> {
            static MADE: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
            let mut path = std::env::temp_dir();
            let unique = format!(
                "{prefix}-{}-{}-{:?}",
                std::process::id(),
                MADE.fetch_add(1, std::sync::atomic::Ordering::Relaxed),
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
    planted_run_on(
        &["http", "https", "registry"],
        fixtures_root,
        execute,
        keep_row,
    )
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
    let cases: Option<CasesFile> =
        read_corpus(&std::fs::read(fixtures_root.join("cases.json")).expect("reading the corpus"))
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
    const OWN_VALUE: &str = "set-for-one-pair";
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
        &["https", "registry"],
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

/// P8f. A line a case expects and its call never prints fails the row.
#[cfg(unix)]
#[test]
fn plant_notice_not_printed() {
    caught(OneCasePlant {
        test: "plant_notice_not_printed",
        case: "line-ok",
        edit_case: &|case| case["expect"]["notices"] = serde_json::json!(["planted notice"]),
        want: &|| r#"printed [], want ["planted notice"]"#.to_string(),
        ..OneCasePlant::default()
    });
}

/// P8g. A line the fetch layer prints and the case does not expect fails the
/// row, on a call that succeeds as on one that is refused.
#[cfg(unix)]
#[test]
fn plant_notice_not_expected() {
    const TEST: &str = "plant_notice_not_expected";
    if !alone(TEST) {
        return;
    }
    let print = |_: &Staged| {
        ocifetch::channel::warn_ignored("a planted setting");
        Ok(())
    };
    for case in ["line-ok", "no-bundle"] {
        caught(OneCasePlant {
            test: TEST,
            case,
            hooks: Hooks {
                before_call: Some(&print),
                ..Hooks::default()
            },
            want: &|| {
                r#"printed ["chtypes: WARNING: a planted setting is set and IGNORED"#.to_string()
            },
            ..OneCasePlant::default()
        });
    }
}

/// Has a process of its own print, on the standard error it inherits.
#[cfg(unix)]
fn stray_child() {
    let status = Command::new("sh")
        .args(["-c", "echo a stray line >&2"])
        .status()
        .expect("starting sh");
    assert!(status.success(), "sh: {status}");
}

/// P8k. What a call had printed when its process was killed under it is shown,
/// and what the runtime itself says of a stack overflow.
#[cfg(unix)]
#[test]
fn plant_killed_process_shows_what_it_printed() {
    const TEST: &str = "plant_killed_process_shows_what_it_printed";
    const ENV_DEATH: &str = "OCIFETCH_CONFORMANCE_DEATH";
    #[allow(unconditional_recursion)]
    fn overflow(n: u64) -> u64 {
        std::hint::black_box(overflow(std::hint::black_box(n + 1))) + 1
    }
    let Ok(death) = std::env::var(ENV_DEATH) else {
        if repo_corpus_of(&RUN_V1, TEST).is_none() {
            return;
        }
        for (death, said) in [
            ("abort", "last words"),
            ("overflow", "has overflowed its stack"),
        ] {
            let (status, stdout) = start_alone(TEST, &[(ENV_DEATH, death)]);
            assert!(
                !status.success(),
                "the process planted with {death} ended well"
            );
            assert!(
                stdout.contains("last words") && stdout.contains(said),
                "NOT SHOWN: {death}: {stdout:?}"
            );
        }
        return;
    };
    let die = move |_: &Staged| {
        eprintln!("last words");
        if death == "overflow" {
            return Err(overflow(0).to_string());
        }
        std::process::abort()
    };
    caught(OneCasePlant {
        test: TEST,
        case: "line-ok",
        hooks: Hooks {
            before_call: Some(&die),
            ..Hooks::default()
        },
        ..OneCasePlant::default()
    });
}

/// P8j. A line that does not go through the fetch layer's own printer fails the
/// row too, whatever printed it, on standard error or standard output.
#[cfg(unix)]
#[test]
#[allow(clippy::dbg_macro)]
fn plant_stray_print() {
    const TEST: &str = "plant_stray_print";
    if !alone(TEST) {
        return;
    }
    let on_stderr = r#"printed ["a stray line"], want []"#;
    let strays: [(&dyn Fn(), &str); 8] = [
        (&stray_child, on_stderr),
        (
            &|| eprint!("a stray line"),
            r#"printed ["a stray line (with no newline at its end)"], want []"#,
        ),
        (
            &|| eprint!("a stray line\r\n"),
            r#"printed ["a stray line\r"], want []"#,
        ),
        (&|| eprintln!("a stray line"), on_stderr),
        (
            &|| {
                let mut stderr = std::io::stderr();
                std::io::Write::write_all(&mut stderr, b"a stray line\n").expect("writing");
            },
            on_stderr,
        ),
        (
            &|| {
                dbg!("a stray line");
            },
            "a stray line",
        ),
        (
            &|| println!("a stray line"),
            r#"printed on standard output "a stray line\n", want nothing"#,
        ),
        (
            &stray_puts,
            r#"printed on standard output "a stray line\n", want nothing"#,
        ),
    ];
    for (stray, want) in strays {
        let print = |_: &Staged| {
            stray();
            Ok(())
        };
        caught(OneCasePlant {
            test: TEST,
            case: "line-ok",
            hooks: Hooks {
                before_call: Some(&print),
                ..Hooks::default()
            },
            want: &|| want.to_string(),
            ..OneCasePlant::default()
        });
    }
}

/// P8h. `request.calls` makes the call that many times and counts every call's
/// warnings: a case whose one call returns one warning returns two in two.
#[cfg(unix)]
#[test]
fn plant_calls_are_made() {
    caught(OneCasePlant {
        test: "plant_calls_are_made",
        case: "no-bundle-allow-unsigned",
        edit_case: &|case| {
            case["request"]["calls"] = serde_json::json!(2);
            case["expect"]["warnings_max"] = serde_json::json!(1);
        },
        want: &|| "2 warnings, want at most 1".to_string(),
        ..OneCasePlant::default()
    });
}

/// P8l. A warning the first call returns and the last does not fails the row: a
/// result says how it was taken every time, not once per process.
#[cfg(unix)]
#[test]
fn plant_warning_only_once() {
    caught(OneCasePlant {
        test: "plant_warning_only_once",
        case: "no-bundle-allow-unsigned",
        edit_case: &|case| {
            case["request"]["calls"] = serde_json::json!(2);
            case["expect"]["warnings_max"] = serde_json::json!(2);
        },
        hooks: Hooks {
            drop_last_warnings: true,
            ..Hooks::default()
        },
        want: &|| "warnings [] do not contain a warning matching".to_string(),
        ..OneCasePlant::default()
    });
}

/// P8i. `request.calls` on a call the runner does not repeat fails the pair.
#[cfg(unix)]
#[test]
fn plant_calls_on_a_listing() {
    caught(OneCasePlant {
        test: "plant_calls_on_a_listing",
        case: "list-tags-empty-repository",
        edit_case: &|case| case["request"]["calls"] = serde_json::json!(2),
        want: &|| "request.calls is 2 on a list-tags call".to_string(),
        ..OneCasePlant::default()
    });
}

/// P9. `request.steps`: every open is made, and judged against its own step.
#[cfg(unix)]
#[test]
fn plant_steps() {
    const TEST: &str = "plant_steps";
    if !alone(TEST) {
        return;
    }
    const KEPT: &str = "open-kept-same-call";
    const KEPT_REVOKED: &str = "open-kept-same-call-revoked";
    use serde_json::{Value, json};
    let run = &RUN_PROD_V2;
    let same = |_: &mut Value| {};
    let expect = |step: usize, key: &'static str, value: Value| {
        move |case: &mut Value| case["request"]["steps"][step]["expect"][key] = value.clone()
    };
    let deadline = |case: &mut Value| case["request"]["revocation_check_s"] = json!(1);
    let plant = |name: &str,
                 case: &'static str,
                 transport: &'static str,
                 edit_case: &dyn Fn(&mut Value),
                 hooks: Hooks,
                 refused: bool,
                 want: &str| {
        eprintln!("{TEST}: {name}");
        caught(OneCasePlant {
            test: TEST,
            run,
            case,
            transport,
            edit_case,
            hooks,
            refused,
            want: &|| want.to_string(),
            ..OneCasePlant::default()
        });
    };
    let edited = |name: &str, case, edit: &dyn Fn(&mut Value), want: &str| {
        plant(name, case, "file", edit, Hooks::default(), false, want);
    };
    edited(
        "another number of requests",
        KEPT,
        &expect(1, "requests", json!(1)),
        "open 2: made 0 requests, want 1",
    );
    edited(
        "a refused build returned",
        KEPT_REVOKED,
        &|case| {
            let refused = case["request"]["steps"][1]["expect"].clone();
            case["request"]["steps"][2]["expect"] = refused;
        },
        "want CHTYPES_ARTIFACT_REVOKED",
    );
    edited(
        "another code",
        KEPT_REVOKED,
        &expect(1, "code", json!("CHTYPES_SOURCE_UNREACHABLE")),
        "want CHTYPES_SOURCE_UNREACHABLE",
    );
    edited(
        "another message",
        KEPT_REVOKED,
        &expect(1, "message_contains", json!("planted text")),
        r#"want a message that contains "planted text""#,
    );
    edited(
        "no warning",
        KEPT,
        &expect(1, "warnings", json!(["planted"])),
        r#"open 2: warned [], want ["planted"]"#,
    );
    edited(
        "fewer opens than steps",
        KEPT,
        &|case| case["request"]["opens"] = json!(2),
        "request.steps has 3 entries, and request.opens does not say so (open)",
    );
    plant(
        "an unknown key",
        KEPT,
        "file",
        &expect(1, "planted_unknown", json!(true)),
        Hooks::default(),
        true,
        "unknown field `planted_unknown`",
    );
    let one_less = |n: usize| n - 1;
    let hooks = Hooks {
        opens_made: Some(&one_less),
        ..Hooks::default()
    };
    plant(
        "an open not made",
        KEPT,
        "file",
        &same,
        hooks,
        false,
        "open 3 was not made",
    );
    let checked =
        |name: &str, transport, edit: &dyn Fn(&mut Value), check: &CheckInstalled, want: &str| {
            let hooks = Hooks {
                check_installed: Some(check),
                ..Hooks::default()
            };
            plant(name, KEPT, transport, edit, hooks, false, want);
        };
    checked(
        "a warning",
        "file",
        &same,
        &|resolved, options| {
            let mut warnings = ensure::check_installed(resolved, options)?;
            warnings.push("planted".to_string());
            Ok(warnings)
        },
        r#"open 2: warned ["planted"], want []"#,
    );
    let says_it = |resolved: &_, options: Options| {
        let token = options.token.clone().unwrap_or_default();
        let warnings = ensure::check_installed(resolved, options)?;
        Ok(warnings.iter().map(|w| format!("{w} {token}")).collect())
    };
    plant(
        "an open that says its token",
        "open-unread-token-refused",
        "http",
        &same,
        Hooks {
            check_installed: Some(&says_it),
            ..Hooks::default()
        },
        false,
        "open 1: says its token: ",
    );
    checked(
        "an open that takes too long",
        "file",
        &expect(1, "seconds_max", json!(0.01)),
        &|resolved, options| {
            std::thread::sleep(Duration::from_millis(30));
            ensure::check_installed(resolved, options)
        },
        "s, want at most 0.01 s",
    );
    checked(
        "a request the binding does not report",
        "http",
        &same,
        &|resolved, options| {
            let base = options.bases.clone().unwrap_or_default().remove(0);
            let served = base.replacen("/s-", "/v2/s-", 1);
            let _ = ureq::get(format!("{served}/planted")).call();
            ensure::check_installed(resolved, options)
        },
        "open 2: made 1 requests, want 0",
    );
    checked(
        "the case's deadline reaches the check",
        "file",
        &deadline,
        &|_, _| {
            let seen = ocifetch::revocation::check_deadline_for_tests();
            Ok(vec![format!("planted: the deadline is {seen:?}")])
        },
        "planted: the deadline is 1s",
    );
    // A deadline that is not the contract's before the case. The control sets
    // none, so it does not see this one.
    let _other = ocifetch::revocation::use_check_deadline_for_tests(Duration::from_secs(7));
    edited(
        "a deadline that is not the contract's",
        KEPT,
        &deadline,
        "the revocation check's deadline is 7s before the case, want 5s",
    );
}

/// P11a. A call that writes fails a case that asks it to leave everything as it
/// was.
#[cfg(unix)]
#[test]
fn plant_touched() {
    caught(OneCasePlant {
        test: "plant_touched",
        case: "line-ok",
        edit_case: &|case| case["expect"]["untouched"] = serde_json::json!(true),
        want: &|| "untouched: the call changed ".to_string(),
        ..OneCasePlant::default()
    });
}

/// P11b. A name, a content, a mode, a link's target and an entry that goes are
/// each seen, and an unchanged tree has no difference.
#[cfg(unix)]
#[test]
fn plant_touched_names_each_change() {
    use std::os::unix::fs::{PermissionsExt, symlink};
    let scratch = tempdir::TempDir::new("ocifetch-conformance-tree").expect("a scratch directory");
    let dir = scratch.path();
    let (file, link) = (dir.join("file"), dir.join("link"));
    std::fs::write(&file, "a").unwrap();
    symlink("file", &link).unwrap();
    let mut before = snapshot_tree(dir).unwrap();
    assert_eq!(tree_difference(&before, &snapshot_tree(dir).unwrap()), None);
    let steps: [(&str, &dyn Fn()); 5] = [
        ("content", &|| std::fs::write(&file, "b").unwrap()),
        ("mode", &|| {
            std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o400)).unwrap()
        }),
        ("new entry", &|| {
            std::fs::create_dir(dir.join("new")).unwrap()
        }),
        ("link", &|| {
            std::fs::remove_file(&link).unwrap();
            symlink("new", &link).unwrap();
        }),
        ("entry gone", &|| std::fs::remove_file(&link).unwrap()),
    ];
    for (name, step) in steps {
        step();
        let after = snapshot_tree(dir).unwrap();
        assert!(
            tree_difference(&before, &after).is_some(),
            "NOT CAUGHT: {name}"
        );
        before = after;
    }
}

/// P11d. A call that makes a directory two folders above its cache fails a case
/// that asks nothing about it.
#[cfg(unix)]
#[test]
fn plant_wrote_outside() {
    caught(OneCasePlant {
        test: "plant_wrote_outside",
        case: "line-ok",
        hooks: Hooks {
            before_call: Some(&|staged: &Staged| {
                let planted = staged.cache_dir.join("../../checked-names-outside");
                std::fs::create_dir(&planted).map_err(|e| format!("the planted directory: {e}"))
            }),
            ..Hooks::default()
        },
        want: &|| "wrote outside the cache: a/checked-names-outside".to_string(),
        ..OneCasePlant::default()
    });
}

/// P12. The line about the harness's own trust list alone is left out, and a
/// refused list is taken only by its whole text.
#[cfg(unix)]
#[test]
fn plant_trust_list_rules() {
    let Some(root) = repo_corpus_of(&RUN_PROD_V2, "plant_trust_list_rules") else {
        return;
    };
    let own = own_trust_lines("v2", &["listed", "release", "test"], &root).expect("the keys");
    assert_eq!(own.len(), 1, "{own:?}");
    assert!(own[0].contains(&corpus_key_id(&root)), "{own:?}");
    let v1 = own_trust_lines("v1", &["test"], &root).expect("the keys");
    assert!(v1.is_empty(), "{v1:?}");
    let cases = std::fs::read(root.join("cases.json")).expect("the corpus");
    let cases: serde_json::Value = serde_json::from_slice(&cases).expect("the corpus is JSON");
    let expect = |text: &str| -> Expect {
        let mut case = cases["cases"][0].clone();
        case["expect"]["code"] = serde_json::Value::Null;
        case["expect"]["message_contains"] = text.into();
        case["expect"]["notices"] = serde_json::json!([]);
        serde_json::from_value(case["expect"].take()).expect("a case's expect")
    };
    let want = ocifetch::constants::TEXT_TRUST_NO_DEFAULT;
    let printed = |line: String| captured::Printed {
        stdout: String::new(),
        stderr: line,
    };
    check_notices(&expect(want), &printed(format!("{}\n", own[0])), &own).expect("its own line");
    check_notices(&expect(want), &printed(format!("{} more\n", own[0])), &own)
        .expect_err("NOT CAUGHT: a longer line");
    use ocifetch::error::Error;
    let refused = |text: String| check_failure(&expect(want), &Error::InvalidInput(text));
    refused(want.to_string()).expect("the shared text");
    refused(format!("{want} more")).expect_err("NOT CAUGHT: a longer text");
    refused(format!("fetch: {want}")).expect_err("NOT CAUGHT: a wrapped text");
    check_failure(&expect(want), &Error::ArtifactUntrusted(want.to_string()))
        .expect_err("NOT CAUGHT: an error with a code");
}

/// P11c. A failure with a code is not the usage error `code: null` asks for, and
/// a usage error does not meet a case that expects a code.
#[cfg(unix)]
#[test]
fn plant_not_a_usage_error() {
    const TEST: &str = "plant_not_a_usage_error";
    if !alone(TEST) {
        return;
    }
    caught(OneCasePlant {
        test: TEST,
        case: "tampered-layer",
        edit_case: &|case| case["expect"]["code"] = serde_json::Value::Null,
        want: &|| "expected a usage error, got CHTYPES_ARTIFACT_CORRUPT".to_string(),
        ..OneCasePlant::default()
    });
    caught(OneCasePlant {
        test: TEST,
        case: "spelling-refused",
        edit_case: &|case| {
            case["expect"]["code"] = serde_json::json!("CHTYPES_SOURCE_INCOMPATIBLE");
        },
        want: &|| "a usage error, want code CHTYPES_SOURCE_INCOMPATIBLE".to_string(),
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
/// fixtures fetch each return exactly one warning, the unsigned text, so
/// `warnings_max: 0` fails each row naming that warning, whole.
#[cfg(unix)]
#[test]
fn plant_signed_fetch_warning_counted() {
    const TEST: &str = "plant_signed_fetch_warning_counted";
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
            want: &|| {
                format!(
                    "1 warnings, want at most 0: [{:?}]",
                    ocifetch::constants::TEXT_WARNING_UNSIGNED
                )
            },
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
    let signer_of = |run: &Run| {
        let dir = repo_corpus_of(run, TEST).expect("the corpus");
        corpus_key_id(&dir)
    };
    let (v1, v2) = (signer_of(&RUN_V1), signer_of(&RUN_PROD_V2));
    let (fixture, fixture_v2) = (v1.as_str(), v2.as_str());
    for (run, case, signer, got) in [
        (&RUN_V1, "line-ok", Some(PLANTED_SIGNER), Some(fixture)),
        (&RUN_V1, "line-ok", None, Some(fixture)),
        (
            &RUN_V1,
            "resolve-installed-cache-record-canonical",
            None,
            Some(fixture),
        ),
        (
            &RUN_PROD_V2,
            "open-warm-offline-zero",
            None,
            Some(fixture_v2),
        ),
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
    let v1 = corpus_key_id(&repo_corpus_of(&RUN_V1, TEST).expect("the corpus"));
    let fixture = v1.as_str();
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

/// An edit that makes `download-token-sent` say its requests for `reference`
/// carry no `Authorization`.
#[cfg(unix)]
fn without_authorization(case: &mut serde_json::Value, reference: &str) {
    case["expect"]["requests"]["authorization"] = serde_json::json!([{
        "origin": "primary",
        "path": format!("/v2/s-download-token-sent/chtypes/v1/manifests/{reference}"),
        "value": null,
    }]);
}

/// A request that carries another `Authorization` header than the case names
/// fails the row.
#[cfg(unix)]
#[test]
fn plant_wrong_authorization() {
    caught(OneCasePlant {
        test: "plant_wrong_authorization",
        case: "download-token-sent",
        transport: "http",
        edit_case: &|case| without_authorization(case, "26.12"),
        want: &|| "carried Some(\"Bearer test-static-token\"), want None".to_string(),
        ..OneCasePlant::default()
    });
}

/// A place nothing was requested from says nothing about a header, and fails.
#[cfg(unix)]
#[test]
fn plant_authorization_never_requested() {
    caught(OneCasePlant {
        test: "plant_authorization_never_requested",
        case: "download-token-sent",
        transport: "http",
        edit_case: &|case| without_authorization(case, "never"),
        want: &|| "authorization: no request logged on the primary origin for".to_string(),
        ..OneCasePlant::default()
    });
}

/// A corpus that lets a difference pass that nobody decided is refused, and so
/// is one that has lost a decided one.
#[test]
fn plant_exceptions() {
    type Edit = fn(&mut serde_json::Value);
    let Some(root) = repo_corpus("plant_exceptions") else {
        return;
    };
    let raw = std::fs::read(root.join("cases.json")).expect("the corpus");
    let plants: [(&str, Edit, &str); 5] = [
        ("https-proxy", |_| {}, ""),
        (
            "line-ok",
            |c| {
                c["expect_in"] =
                    serde_json::json!({"python": {"reason": "planted", "expect": c["expect"]}})
            },
            "case line-ok: expect_in has an entry for python, which is not on the list of decided exceptions",
        ),
        (
            "https-proxy",
            |c| drop(c.as_object_mut().unwrap().remove("expect_in")),
            "case https-proxy: it is on the list of decided exceptions for python and has no expect_in entry for it",
        ),
        (
            "https-proxy",
            |c| c["expect_in"]["python"]["reason"] = " ".into(),
            "case https-proxy: expect_in for python gives no reason",
        ),
        (
            "https-proxy",
            |c| c["expect_in"]["python"]["expect"] = c["expect"].clone(),
            "case https-proxy: expect_in for python is the same as expect",
        ),
    ];
    for (id, edit, want) in plants {
        let mut doc: serde_json::Value = serde_json::from_slice(&raw).expect("the corpus parses");
        let mut case = doc["cases"]
            .as_array()
            .and_then(|cases| cases.iter().find(|c| c["id"] == id))
            .expect("the case")
            .clone();
        edit(&mut case);
        doc["cases"] = serde_json::json!([case]);
        let got = read_corpus(doc.to_string().as_bytes()).err();
        assert_eq!(got.unwrap_or_default(), want, "NOT CAUGHT: {id}");
    }
}

/// Each thing a stand-in proxy can have seen, against each a case can expect.
#[test]
fn plant_proxy_seen() {
    let came = |tls, first: &str| ProxyConnection {
        tls,
        first: first.to_string(),
        sent: 0,
    };
    let over = came(true, "\u{16}\u{3}\u{1}");
    let clear = came(false, "CONNECT registry.invalid:443 HTTP/1.1\r\n\r\n");
    let told = came(false, "Proxy-Authorization: Basic planted");
    for (want, listening, connections, found) in [
        ("unasked", true, vec![], ""),
        ("tls", true, vec![over.clone(), over.clone()], ""),
        ("plain", true, vec![clear.clone()], ""),
        (
            "unasked",
            false,
            vec![],
            "proxy: the stand-in proxy was not listening",
        ),
        (
            "unasked",
            true,
            vec![came(false, "")],
            "proxy: 1 connection(s), want none",
        ),
        ("tls", true, vec![], "proxy: no connection, want tls"),
        ("untrusted", true, vec![over.clone()], ""),
        (
            "untrusted",
            true,
            vec![clear.clone()],
            "proxy: a connection began in the clear, want a TLS handshake",
        ),
        (
            "untrusted",
            true,
            vec![ProxyConnection {
                sent: 9,
                ..over.clone()
            }],
            "proxy: 9 byte(s) sent to a proxy whose certificate does not verify",
        ),
        (
            "tls",
            true,
            vec![over.clone(), clear],
            "proxy: a connection began in the clear, want a TLS handshake",
        ),
        (
            "plain",
            true,
            vec![over],
            "proxy: a connection began with a TLS handshake, want one in the clear",
        ),
        (
            "plain",
            true,
            vec![told],
            "proxy: the first bytes of a connection contain \"planted\"",
        ),
        (
            "",
            true,
            vec![],
            "proxy: expect.proxy is \"\", not unasked, tls, plain or untrusted",
        ),
    ] {
        let seen = ProxySeen {
            listening,
            connections,
        };
        let got = check_proxy(want, &["planted".to_string()], &seen).err();
        assert_eq!(got.unwrap_or_default(), found, "NOT CAUGHT: {want:?}");
    }
}

/// The same with a call and a stand-in proxy: a proxy asked in the clear, one
/// that is told a password in the clear, and one that is asked at all. The https
/// pairs run on Linux only.
#[cfg(target_os = "linux")]
fn caught_proxy(test: &'static str, edit: &dyn Fn(&mut serde_json::Value), want: &str) {
    caught(OneCasePlant {
        test,
        case: "https-proxy-other-variable",
        transport: "https",
        edit_case: edit,
        want: &|| want.to_string(),
        ..OneCasePlant::default()
    });
}

#[cfg(target_os = "linux")]
#[test]
fn plant_proxy_in_the_clear() {
    caught_proxy(
        "plant_proxy_in_the_clear",
        &|case| case["expect"]["proxy"] = "tls".into(),
        "proxy: a connection began in the clear, want a TLS handshake",
    );
}

#[cfg(target_os = "linux")]
#[test]
fn plant_proxy_password_in_the_clear() {
    caught_proxy(
        "plant_proxy_password_in_the_clear",
        &|case| case["env"]["HTTPS_PROXY"] = "http://proxyuser:Zq7Marker@{proxy}".into(),
        "proxy: the first bytes of a connection contain",
    );
}

#[cfg(target_os = "linux")]
#[test]
fn plant_proxy_asked_at_all() {
    caught_proxy(
        "plant_proxy_asked_at_all",
        &|case| case["expect"]["proxy"] = "unasked".into(),
        "connection(s), want none",
    );
}

/// Text a case excludes is looked for in the message of a call that failed.
#[cfg(unix)]
#[test]
fn plant_content_in_the_message() {
    caught(OneCasePlant {
        test: "plant_content_in_the_message",
        case: "unsigned-config-wrong-version",
        edit_case: &|case| {
            case["expect"]["content_excludes"] = serde_json::json!(["26.7.1.1"]);
        },
        want: &|| "content_excludes: the error message contains \"26.7.1.1\"".to_string(),
        ..OneCasePlant::default()
    });
}

/// And in the warnings of one that returned.
#[cfg(unix)]
#[test]
fn plant_content_in_a_warning() {
    caught(OneCasePlant {
        test: "plant_content_in_a_warning",
        case: "config-unknown-member-allow-unsigned",
        edit_case: &|case| {
            case["expect"]["content_excludes"] = serde_json::json!(["unsigned"]);
        },
        want: &|| "content_excludes: a warning contains \"unsigned\"".to_string(),
        ..OneCasePlant::default()
    });
}

/// And in the error object, where the message does not show it: a field, bytes,
/// and the error it was caused by.
#[test]
fn plant_content_in_the_error_object() {
    #[derive(Debug)]
    struct Held {
        #[allow(dead_code)] // read by Debug
        body: Vec<u8>,
        #[allow(dead_code)] // read by Debug
        text: &'static str,
        cause: Option<Box<Held>>,
    }
    impl std::fmt::Display for Held {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("corrupt")
        }
    }
    impl std::error::Error for Held {
        fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
            self.cause
                .as_deref()
                .map(|c| c as &(dyn std::error::Error + 'static))
        }
    }
    let held = |body: &str, text, cause| Held {
        body: body.as_bytes().to_vec(),
        text,
        cause,
    };
    let excluded = ["planted".to_string()];
    let clean = held("nothing", "nothing", None);
    assert_eq!(check_content(&excluded, &clean), Ok(()));
    let inner = Box::new(held("nothing", "a planted cause", None));
    for (planted, depth) in [
        (held("a planted body", "nothing", None), 0),
        (held("nothing", "planted", None), 0),
        (held("nothing", "nothing", Some(inner)), 0),
    ] {
        assert_eq!(
            check_content(&excluded, &planted),
            Err(format!(
                "content_excludes: the error object contains \"planted\" (cause {depth})"
            )),
            "NOT CAUGHT: {planted:?}"
        );
    }
}

// ---- cases in a process of their own --------------------------------------
//
// A few cases whose calls run with nothing between them and the process's
// standard output and standard error: both are pipes, compared byte for byte
// (docs/guides/fetch-v1.md §10, item 13). Every binding's runner has the same
// cases and the same plants. The capture inside the runner's own process judges
// every case; this judges that the shipped printer writes where a user reads it.

/// The mark a process started by `run_piped` carries: the `PipedSpec` it runs.
/// It is outside the namespace a case's environment clears.
const ENV_PIPED: &str = "OCIFETCH_CONFORMANCE_PIPED";

/// The arguments `run_piped` starts such a process with.
const PIPED_ARGS: [&str; 4] = ["piped_child", "--exact", "--nocapture", "--test-threads=1"];

/// How long such a process may take.
#[cfg(unix)]
const PIPED_LIMIT: std::time::Duration = std::time::Duration::from_secs(60);

/// Whether this process's own streams are judged, by the one that started it.
fn piped() -> bool {
    let set = std::env::var_os(ENV_PIPED).is_some();
    // Set by hand, the mark would leave what is printed unjudged.
    assert!(
        !set || std::env::args().skip(1).eq(PIPED_ARGS),
        "{ENV_PIPED} is set, and this process was not started by run_piped: unset it"
    );
    set
}

/// What such a process is asked to do.
#[derive(serde::Serialize, Deserialize)]
struct PipedSpec {
    corpus: String,
    dir: PathBuf,
    case: String,
    /// A plant of `piped_plant`, or empty.
    plant: String,
    /// Where its verdict goes: never a stream.
    verdict: PathBuf,
}

/// Written to both descriptors once the test harness has printed what it prints
/// before a test, so that what is judged starts after it.
const PIPED_START: &str = "\n--- the case starts here ---\n";

/// What a planted process does just before its call.
#[cfg(unix)]
fn piped_plant(plant: &str) {
    use ocifetch::channel;
    const SETTING: &str = "a planted setting";
    match plant {
        "" => {}
        "printer" => channel::warn_ignored(SETTING),
        "printer-silent" => {
            channel::capture_warnings_for_tests();
            channel::warn_ignored(SETTING);
        }
        "printer-stdout" => println!("{}", channel::warning_text(SETTING)),
        "line" => eprintln!("a stray line"),
        "stdout-line" => println!("a stray line"),
        "c-library" => stray_puts(),
        "thread" => std::thread::spawn(|| eprintln!("a stray line"))
            .join()
            .expect("the planted thread"),
        "child" => stray_child(),
        "descriptor" => write_descriptor(2, "a stray line\n"),
        other => panic!("no plant is called {other}"),
    }
}

/// A line the C library holds back when standard output is a pipe or a file.
#[cfg(unix)]
fn stray_puts() {
    // SAFETY: the text ends with a NUL.
    let n = unsafe { libc::puts(c"a stray line".as_ptr()) };
    assert!(n >= 0, "puts");
}

#[cfg(unix)]
fn write_descriptor(fd: i32, text: &str) {
    // SAFETY: the pointer and length are one live string's.
    let n = unsafe { libc::write(fd, text.as_ptr().cast(), text.len()) };
    assert_eq!(n, text.len() as isize, "writing to descriptor {fd}");
}

/// Not a test of its own: the body of the process `run_piped` starts, which is
/// this binary running this one test. Anywhere else it has nothing to do.
#[cfg(unix)]
#[test]
fn piped_child() {
    if !piped() {
        return;
    }
    let spec = std::env::var(ENV_PIPED).expect("the spec");
    let spec: PipedSpec = serde_json::from_str(&spec).expect("the spec");
    let run = if spec.corpus == "fetch-v1" {
        &RUN_V1
    } else {
        &RUN_PROD_V2
    };
    let _channel = if spec.corpus == "fetch-v1" {
        ocifetch::channel::use_fetch_v1_for_tests()
    } else {
        ocifetch::channel::use_prod_v2_for_tests()
    };
    let doc = std::fs::read(spec.dir.join("cases.json")).expect("the corpus");
    let doc = read_corpus(&doc).expect("the corpus parses");
    let case = doc
        .cases
        .iter()
        .find(|c| c.id == spec.case)
        .expect("the case");
    let before_call = |_: &Staged| {
        piped_plant(&spec.plant);
        Ok(())
    };
    let hooks = Hooks {
        before_call: Some(&before_call),
        ..Hooks::default()
    };

    std::io::Write::flush(&mut std::io::stdout()).expect("flushing");
    write_descriptor(1, PIPED_START);
    write_descriptor(2, PIPED_START);
    let row = run_case(
        &|case, transport, root, server, registry, subroot| {
            execute_case_with(&hooks, case, transport, root, server, registry, subroot)
        },
        case,
        "file",
        &spec.dir,
        None,
        None,
        run.subroot,
    );
    std::io::Write::flush(&mut std::io::stdout()).expect("flushing");
    std::fs::write(&spec.verdict, serde_json::to_vec(&row).expect("the row"))
        .expect("writing the verdict");
    // SAFETY: nothing of this process is needed after its verdict; the harness
    // would print its own result. What the C library holds back is written first.
    unsafe {
        libc::fflush(std::ptr::null_mut());
        libc::_exit(0)
    }
}

/// Runs one case in a process of its own: what is wrong with its verdict and
/// with both its streams, byte for byte, or empty.
#[cfg(unix)]
fn run_piped(dir: &Path, corpus: &str, case: &str, plant: &str, want_stderr: &str) -> String {
    let work = tempdir::TempDir::new("ocifetch-conformance-piped").expect("a scratch directory");
    let spec = PipedSpec {
        corpus: corpus.to_string(),
        dir: dir.to_path_buf(),
        case: case.to_string(),
        plant: plant.to_string(),
        verdict: work.path().join("verdict.json"),
    };
    let child = Command::new(std::env::current_exe().expect("the path of this test binary"))
        .args(PIPED_ARGS)
        .env(ENV_PIPED, serde_json::to_string(&spec).expect("the spec"))
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("starting this test binary again");
    let pid = child.id() as libc::pid_t;
    let (done, ran) = std::sync::mpsc::channel();
    std::thread::spawn(move || done.send(child.wait_with_output()));
    let mut problems = Vec::new();
    let ran = ran.recv_timeout(PIPED_LIMIT).unwrap_or_else(|_| {
        problems.push(format!("the process took longer than {PIPED_LIMIT:?}"));
        // SAFETY: the child has not been waited for, so the pid is still its own.
        unsafe { libc::kill(pid, libc::SIGKILL) };
        ran.recv().expect("the thread that waits for it")
    });
    let ran = ran.expect("the output of this test binary");
    if !ran.status.success() {
        problems.push(format!("the process: {}", ran.status));
    }
    let verdict: Option<(String, String)> = std::fs::read(&spec.verdict)
        .ok()
        .and_then(|v| serde_json::from_slice(&v).ok());
    match verdict {
        Some((verdict, _)) if verdict == "pass" => {}
        Some((verdict, detail)) => problems.push(format!("verdict {verdict}: {detail}")),
        None => problems.push("the process wrote no verdict".to_string()),
    }
    // Without the lines about the harness's own trust list.
    let channel = if corpus == "fetch-v1" { "v1" } else { "v2" };
    let own = own_trust_lines(channel, &["test", "test-and-other"], dir).expect("the keys");
    let stderr: String = String::from_utf8_lossy(&ran.stderr)
        .split_inclusive('\n')
        .filter(|line| !own.iter().any(|o| line.strip_suffix('\n') == Some(o)))
        .collect();
    let stderr = stderr.into_bytes();
    for (name, got, want) in [
        ("standard error", &stderr, want_stderr),
        ("standard output", &ran.stdout, ""),
    ] {
        let got = String::from_utf8_lossy(got);
        match got.split_once(PIPED_START) {
            Some((_, got)) if got == want => {}
            Some((_, got)) => problems.push(format!("{name} {got:?}, want {want:?}")),
            None => problems.push(format!("{name} {got:?} never came to the case")),
        }
    }
    problems.join("; ")
}

#[cfg(unix)]
#[test]
fn piped_cases() {
    let mut problems = Vec::new();
    for (run, corpus, id) in [
        (&RUN_V1, "fetch-v1", "line-ok"),
        (&RUN_V1, "fetch-v1", "spelling-refused"),
        (&RUN_V1, "fetch-v1", "variable-1-signed-two-calls"),
        (&RUN_PROD_V2, "fetch-v2", "line-ok"),
        (&RUN_PROD_V2, "fetch-v2", "open-revoked-record"),
        (&RUN_PROD_V2, "fetch-v2", "variable-1-signed-two-calls"),
    ] {
        let Some(dir) = repo_corpus_of(run, "piped_cases") else {
            return;
        };
        let doc = std::fs::read(dir.join("cases.json")).expect("the corpus");
        let doc = read_corpus(&doc).expect("the corpus parses");
        let case = doc.cases.iter().find(|c| c.id == id).expect("the case");
        let want: String = case
            .expect
            .notices
            .iter()
            .map(|line| format!("{line}\n"))
            .collect();
        let problem = run_piped(&dir, corpus, id, "", &want);
        eprintln!(
            "piped {corpus} {id}: {}",
            if problem.is_empty() { "pass" } else { "FAIL" }
        );
        if !problem.is_empty() {
            problems.push(format!("{corpus} {id}: {problem}"));
        }
    }
    assert!(problems.is_empty(), "{}", problems.join("\n"));
}

/// P10b. The mark on a run that a person started is refused, never a run whose
/// prints nothing judges.
#[cfg(unix)]
#[test]
fn plant_piped_mark_set_by_hand() {
    let ran = Command::new(std::env::current_exe().expect("the path of this test binary"))
        .args(["piped_child", "--exact"])
        .env(ENV_PIPED, "{}")
        .output()
        .expect("starting this test binary again");
    let printed = String::from_utf8_lossy(&ran.stdout) + String::from_utf8_lossy(&ran.stderr);
    let want = "is set, and this process was not started by run_piped: unset it";
    assert!(
        !ran.status.success() && printed.contains(want),
        "NOT CAUGHT: {}: {printed}",
        ran.status
    );
    eprintln!("caught: {}: {ENV_PIPED} {want}", ran.status);
}

/// P10. The shipped printer's line is on standard error, whole and alone; and
/// every other way to print, or a printer that prints nothing or elsewhere, is
/// caught.
#[cfg(unix)]
#[test]
fn plant_piped() {
    let Some(dir) = repo_corpus_of(&RUN_V1, "plant_piped") else {
        return;
    };
    let notice = format!("{}\n", ocifetch::channel::warning_text("a planted setting"));
    let own = run_piped(&dir, "fetch-v1", "line-ok", "printer", &notice);
    assert_eq!(own, "", "the printer's own line");
    let stray = r#"standard error "a stray line\n", want """#;
    for (plant, want_stderr, caught) in [
        (
            "printer-silent",
            notice.as_str(),
            r#"standard error "", want "chtypes: WARNING"#,
        ),
        (
            "printer-stdout",
            notice.as_str(),
            r#"standard output "chtypes: WARNING"#,
        ),
        ("line", "", stray),
        (
            "stdout-line",
            "",
            r#"standard output "a stray line\n", want """#,
        ),
        (
            "c-library",
            "",
            r#"standard output "a stray line\n", want """#,
        ),
        ("thread", "", stray),
        ("child", "", stray),
        ("descriptor", "", stray),
    ] {
        let problem = run_piped(&dir, "fetch-v1", "line-ok", plant, want_stderr);
        assert!(problem.contains(caught), "NOT CAUGHT: {plant}: {problem:?}");
        eprintln!("caught: {plant}: {problem}");
    }
}

// ---------------------------------------------------------------------------
// Two opens at once of an installed build (docs/guides/fetch-v1.md, "What a
// process keeps of a check"). The opens are the first two steps of a corpus
// case, and the fixture server's gate holds the first one's request while the
// second begins. What each open must answer is what the case says of its step.
// ---------------------------------------------------------------------------

/// Turns a hang into a failure.
const TOGETHER_BOUND: Duration = Duration::from_secs(30);

/// A case's first two steps, over http.
struct PairOfOpens<'a> {
    case: &'a Case,
    cases: &'a [Case],
    steps: [OpenStep; 2],
    /// The check's own deadline.
    deadline: Duration,
    fixtures_root: &'a Path,
    server: &'a ServerHandle,
}

/// One open on a thread of its own: `None` when it panicked.
struct OpenOnAThread {
    answer: std::sync::mpsc::Receiver<Option<Opened>>,
    _cache: tempdir::TempDir,
}

/// Runs `f` over the cases whose id starts with `prefix`, each with nothing kept
/// from the one before it, and fails when there is none or when `f` names
/// anything wrong.
fn at_once(test: &str, prefix: &str, f: impl Fn(&mut PairOfOpens) -> Vec<String>) {
    if !alone(test) {
        return;
    }
    let Some(root) = repo_corpus_of(&RUN_PROD_V2, test) else {
        return;
    };
    let raw = std::fs::read(root.join("cases.json")).expect("the corpus");
    let doc = read_corpus(&raw).expect("the corpus");
    let server = ServerHandle::start(&root).expect("the fixture server");
    let (mut ran, mut wrong) = (0, Vec::new());
    for case in doc.cases.iter().filter(|c| c.id.starts_with(prefix)) {
        let Some([first, second, ..]) = case.request.steps.as_deref() else {
            continue;
        };
        ran += 1;
        ocifetch::revocation::reset_revocation_memo_for_tests();
        let mut pair = PairOfOpens {
            case,
            cases: &doc.cases,
            steps: [first.clone(), second.clone()],
            deadline: 2 * TOGETHER_BOUND,
            fixtures_root: &root,
            server: &server,
        };
        wrong.extend(f(&mut pair).iter().map(|w| format!("{}: {w}", case.id)));
    }
    assert!(ran > 0, "no case with steps starts {prefix:?}");
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

impl PairOfOpens<'_> {
    /// One of the gate's endpoints. Its count comes with a 504 when the wait for
    /// it passed.
    fn gate(&self, endpoint: &str, query: &str) -> serde_json::Value {
        let url = format!(
            "http://127.0.0.1:{}/_gate/{endpoint}/s-{}{query}",
            self.server.port, self.case.id
        );
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .build()
            .into();
        let mut answer = agent.get(&url).call().expect("the fixture server's gate");
        let body = answer
            .body_mut()
            .read_to_string()
            .expect("the gate's answer");
        serde_json::from_str(&body).expect("the gate's answer")
    }

    /// Waits until `n` of the case's requests are held at the registry, for at
    /// most `wait`, and returns how many are.
    fn held(&self, n: usize, wait: Duration) -> u64 {
        let query = format!("?n={n}&wait={}", wait.as_secs_f64());
        self.gate("parked", &query)["parked"].as_u64().unwrap_or(0)
    }

    fn requests(&self) -> usize {
        fetch_request_log(self.server.port, &self.case.id)
            .expect("the request log")
            .len()
    }

    /// Starts one step's open. The check's own deadline is far off, unless a test
    /// sets another: what ends a check here is the registry's answer, or a crash of
    /// its own.
    fn open(&self, step: &OpenStep) -> OpenOnAThread {
        let step = step.clone();
        let cache =
            tempdir::TempDir::new("ocifetch-conformance-cache").expect("the cache's directory");
        stage_cache(
            cache.path(),
            self.fixtures_root,
            &step.cache,
            RUN_PROD_V2.subroot,
        )
        .expect("staging the cache");
        let trusted_keys = trusted_keys_for(&step.trust, self.fixtures_root).expect("the keys");
        let base = |port: u16| format!("http://127.0.0.1:{port}/s-{}/chtypes/v1", self.case.id);
        let (first, second) = (base(self.server.port), base(self.server.second_port));
        let expand = |b: &String| b.replace("{base2}", &second).replace("{base}", &first);
        let bases: Vec<String> = step.bases.iter().map(expand).collect();
        let platform = self.case.request.platform.clone();
        let deadline = self.deadline;
        let dir = cache.path().to_path_buf();
        let (send, answer) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let _prod = ocifetch::channel::use_prod_v2_for_tests();
            let _deadline = ocifetch::revocation::use_check_deadline_for_tests(deadline);
            let options = || step_options(&step, &dir, &bases, &trusted_keys, Options::default());
            let open = || {
                open_once(
                    &step.spelling,
                    &platform,
                    &options,
                    &Hooks::default(),
                    &|| (),
                )
            };
            let opened = std::panic::catch_unwind(std::panic::AssertUnwindSafe(open));
            let _ = send.send(opened.ok());
        });
        OpenOnAThread {
            answer,
            _cache: cache,
        }
    }

    /// An open against its step, whose requests are counted apart.
    fn judge(&self, n: usize, step: &OpenStep, open: &OpenOnAThread) -> Vec<String> {
        self.judge_by(Instant::now() + TOGETHER_BOUND, n, step, open)
    }

    /// `judge`, where an open with no answer at `deadline` hangs.
    fn judge_by(
        &self,
        deadline: Instant,
        n: usize,
        step: &OpenStep,
        open: &OpenOnAThread,
    ) -> Vec<String> {
        let mut want = step.expect.clone();
        want.seconds_max = None;
        let left = deadline.saturating_duration_since(Instant::now());
        let wrong = match open.answer.recv_timeout(left) {
            Err(_) => vec![format!("no answer after {TOGETHER_BOUND:?}")],
            Ok(None) => vec!["panicked".to_string()],
            Ok(Some(mut opened)) => {
                opened.requests = want.requests;
                let mut wrong = judge_step(&want, &opened);
                wrong.extend(says_its_token(step, &opened));
                wrong
            }
        };
        let name = |w: &String| format!("open {n} at once: {w}");
        wrong.iter().map(name).collect()
    }

    /// Opens the two steps at once and judges both, and their requests. `shares`
    /// is whether the second waits for the first one's check, or makes its own.
    fn both(&self, shares: bool, requests: usize) -> Vec<String> {
        let before = self.requests();
        self.gate("close", "");
        let first = self.open(&self.steps[0]);
        if self.held(1, TOGETHER_BOUND) != 1 {
            return vec!["the first open's request is not at the registry".to_string()];
        }
        let second = self.open(&self.steps[1]);
        let (want, wait) = if shares {
            (1, Duration::from_millis(500))
        } else {
            (2, TOGETHER_BOUND / 6)
        };
        let held = self.held(2, wait);
        self.gate("open", "");
        let mut wrong = self.judge(1, &self.steps[0], &first);
        wrong.extend(self.judge(2, &self.steps[1], &second));
        if held != want {
            wrong.push(format!(
                "{held} requests were at the registry with both opens begun, want {want}"
            ));
        }
        let made = self.requests() - before;
        if made != requests {
            wrong.push(format!("the two made {made} requests, want {requests}"));
        }
        wrong
    }
}

/// Two opens with one key at once make one check, and each has its answer.
#[test]
fn two_opens_share_one_check() {
    at_once("two_opens_share_one_check", "open-kept-same-call", |p| {
        p.both(true, p.steps[0].expect.requests)
    });
}

/// Two opens at once whose keys differ in one part each make their own check.
#[test]
fn two_opens_of_other_keys_share_no_check() {
    const TEST: &str = "two_opens_of_other_keys_share_no_check";
    at_once(TEST, "open-kept-by-", |p| {
        let each = p.steps.iter().map(|s| s.expect.requests);
        p.both(false, each.sum())
    });
}

/// Two opens at once share a check that could not be completed. Each warns, a
/// strict one is refused whichever began the check, and the next open checks
/// again.
#[test]
fn two_opens_share_a_check_that_could_not_be_made() {
    const TEST: &str = "two_opens_share_a_check_that_could_not_be_made";
    at_once(TEST, "open-unread-server-error-check-required", |p| {
        let one_check = p.steps[0].expect.requests;
        let mut wrong = p.both(true, one_check);
        p.steps.reverse();
        wrong.extend(p.both(true, one_check));
        wrong
    });
}

/// A check that panics, at whichever of its requests, could not be made for every
/// open that waits for it, the one that began it among them. Each warns, or is
/// refused where the check is required, none asks again, and none waits without
/// end. Nothing is kept: the next open checks.
///
/// No test here ends an open before its check, because nothing can: an open is a
/// call that returns when it has its answer. It takes no signal and no deadline of
/// its caller's, and a thread cannot be ended from outside.
#[test]
fn a_check_that_crashes_could_not_be_made() {
    const TEST: &str = "a_check_that_crashes_could_not_be_made";
    const SHARED: &str = "open-kept-same-call-revoked";
    const UNREAD: &str = "open-unread-server-error-check-required";
    // The listing, the revocation's manifest, its bundle.
    const LAST_REQUEST: usize = 3;
    at_once(TEST, SHARED, |p| {
        if p.case.id != SHARED {
            return Vec::new();
        }
        let steps_of = |c: &Case| c.request.steps.clone().expect("steps");
        let unread = p.cases.iter().find(|c| c.id == UNREAD).map(steps_of);
        let unread = unread.expect("the case of a check that cannot be made");
        let (lax, strict) = (&unread[0], &unread[1]);
        let next = &steps_of(p.case)[0];
        let mut wrong = Vec::new();
        for request in 1..=LAST_REQUEST {
            for began in [lax, strict] {
                ocifetch::revocation::reset_revocation_memo_for_tests();
                let before = p.requests();
                let made = std::sync::atomic::AtomicUsize::new(0);
                let (reached, is_reached) = std::sync::mpsc::channel();
                let (crash, crashes) = std::sync::mpsc::channel::<()>();
                let crashes = std::sync::Mutex::new(crashes);
                let _acting = ocifetch::http::request_log::before_requests(move || {
                    if made.fetch_add(1, std::sync::atomic::Ordering::SeqCst) + 1 == request {
                        let _ = reached.send(());
                        let _ = crashes.lock().unwrap().recv_timeout(TOGETHER_BOUND);
                        panic!("planted: the check crashes");
                    }
                });
                let steps = [began, lax, strict, lax];
                let mut opens = vec![p.open(began)];
                if is_reached.recv_timeout(TOGETHER_BOUND).is_err() {
                    wrong.push(format!("the check did not come to request {request}"));
                    continue;
                }
                opens.extend(steps[1..].iter().map(|s| p.open(s)));
                std::thread::sleep(Duration::from_millis(300)); // they wait for the check by now
                let _ = crash.send(());
                let deadline = Instant::now() + TOGETHER_BOUND;
                let mut here = Vec::new();
                for (i, (step, open)) in steps.iter().zip(&opens).enumerate() {
                    here.extend(p.judge_by(deadline, i + 1, step, open));
                }
                let made = p.requests() - before;
                if made != request - 1 {
                    here.push(format!("{made} requests, want {}", request - 1));
                }
                here.extend(p.judge_by(deadline, steps.len() + 1, next, &p.open(next)));
                let made = p.requests() - before;
                if made != request - 1 + next.expect.requests {
                    here.push(format!("{made} requests with the next open's"));
                }
                let when = format!(
                    "a crash at request {request}, began by one that {}",
                    if began.require_revocation_check {
                        "requires the check"
                    } else {
                        "warns"
                    }
                );
                wrong.extend(here.iter().map(|w| format!("{when}: {w}")));
            }
        }
        wrong
    });
}

/// Opens that wait for one check when it runs into its deadline each warn, or are
/// refused where the check is required, and it is remembered once: the next open
/// asks nothing and warns. A strict one asks, and an open that starts meanwhile
/// has its answer too.
#[test]
fn a_check_that_runs_into_its_deadline_is_shared_and_remembered() {
    const TEST: &str = "a_check_that_runs_into_its_deadline_is_shared_and_remembered";
    const TIMED_OUT: &str = "open-unread-timeout";
    const REQUIRED: &str = "open-unread-timeout-check-required";
    at_once(TEST, TIMED_OUT, |p| {
        if p.case.id != TIMED_OUT {
            return Vec::new();
        }
        p.deadline = Duration::from_secs(3); // time for the others to begin
        let steps_of = |c: &Case| c.request.steps.clone().expect("steps");
        let own = steps_of(p.case);
        let lax = &own[0];
        let required = p.cases.iter().find(|c| c.id == REQUIRED).map(steps_of);
        let strict = &required.expect("the case with the check required")[0];
        let steps = [lax, strict, lax];
        let before = p.requests();
        let mut opens = vec![p.open(lax)];
        let limit = Instant::now() + TOGETHER_BOUND;
        while p.requests() == before && Instant::now() < limit {
            std::thread::sleep(Duration::from_millis(20));
        }
        opens.extend(steps[1..].iter().map(|s| p.open(s)));
        let mut wrong = Vec::new();
        for (i, (step, open)) in steps.iter().zip(&opens).enumerate() {
            wrong.extend(p.judge(i + 1, step, open));
        }
        let made = |want: usize, wrong: &mut Vec<String>, of: &str| {
            let made = p.requests() - before;
            if made != want {
                wrong.push(format!("{made} requests, want {want}: {of}"));
            }
        };
        made(1, &mut wrong, "one check's");
        wrong.extend(p.judge(steps.len() + 1, lax, &p.open(lax)));
        made(1, &mut wrong, "the next open asks nothing");
        p.steps = [own[2].clone(), own[3].clone()];
        wrong.extend(p.both(true, own[2].expect.requests));
        wrong
    });
}
