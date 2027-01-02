//! Build-level revocation (docs/guides/fetch-v1.md, "Build-level revocation";
//! public issue #625). A revocation is a signed referrer of a platform
//! manifest, read from the listing its signature lookup reads; one that
//! verifies refuses the build with `CHTYPES_ARTIFACT_REVOKED` and is stored in
//! the build's cache entry, and one that does not is ignored with one warning,
//! except a statement that repeats a key under a signature a trusted key made,
//! which is `CHTYPES_ARTIFACT_CORRUPT`.
//! A 410 whose body's `errors[0].detail.revoked` is an object is the same code.
//! A status that cannot be read fails open with one warning, or in strict mode
//! is the transport's error. Generation 2 only
//! ([`super::channel::Channel::revocation`]): the v1 contract has none of it.
//!
//! Four paths check, each with its own budget:
//!
//! * an install, signed or not, reads its revocation candidates from the trust
//!   listing it already made (`ensure_online`), under the retry table;
//! * `--frozen` reads one listing, warm or cold, under the retry table;
//! * a build already installed and used without a download (a registry open,
//!   `preload`, an `ensure` that finds it installed) is checked with one attempt
//!   per base, no backoff, and one deadline ([`constants::REVOCATION_CHECK_S`])
//!   for the whole check ([`check_installed_once`]). The process keeps the answer
//!   of a check that completed, by everything it depends on ([`MemoKey`]), and
//!   nothing of one that could not be completed: the next call checks again;
//! * `--lock` and `update` refuse a revoked build on every platform they pin.

use std::collections::BTreeMap;
use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde_json::value::RawValue;
use sha2::{Digest, Sha256};

use super::channel;
use super::checked;
use super::constants;
use super::dsse::{self, BundleCheck, CheckError, VerifiedStatement};
use super::ensure::{Resolved, Resources};
use super::error::{Error, Result};
use super::http::Budget;
use super::layout;
use super::oci::{Descriptor, Search, Source};
use super::printed::{self, Members};
use super::referrers::{self, Listing};
use super::retired;
use super::trust::TrustedKey;
use super::url::{self, Url};

/// One advisory a revocation names, every string made safe to print (the
/// retired message's rule, §2). A signed revocation's carries its
/// `revoked_at`; a 410's carries the `build` it names, newest first.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Advisory {
    /// The advisory's id (a GHSA id).
    pub id: String,
    /// The advisory's URL.
    pub url: String,
    /// `over-accept`, `crash` or `other`.
    pub class: String,
    /// The advisory's summary.
    pub summary: String,
    /// The revoked build.
    pub build: String,
    /// The build that supersedes it.
    pub superseded_by: String,
    /// When the revocation was signed.
    pub revoked_at: String,
}

/// What a `CHTYPES_ARTIFACT_REVOKED` carries, for programs: whether it is
/// signed, the manifest a signed one revokes, and its advisories. Displays as
/// the error's message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Revocation {
    /// True for a verified, signed revocation of `manifest`, whose one advisory
    /// it is, and false for a 410's body, which is unsigned, names no manifest,
    /// and lists one advisory per revoked build.
    pub signed: bool,
    /// The platform manifest a signed revocation revokes; empty for a 410's.
    pub manifest: String,
    /// The advisories, newest build first for a 410's.
    pub advisories: Vec<Advisory>,
    /// The version a signed one says it revokes, made safe to print; empty for a
    /// 410's.
    version: String,
    message: String,
}

impl Revocation {
    /// The error's complete message.
    pub fn message(&self) -> &str {
        &self.message
    }

    pub(super) fn with_message(mut self, message: String) -> Revocation {
        self.message = message;
        self
    }
}

impl fmt::Display for Revocation {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

// ---- a 410 on a tag ---------------------------------------------------------

/// `raw` as a JSON object's members, each left as its raw token; `None` for
/// anything that is not an object. A repeated key reads as its last value.
fn object(raw: &str) -> Option<Members> {
    let raw = raw.trim();
    if !raw.starts_with('{') {
        return None;
    }
    serde_json::from_str::<Members>(raw).ok()
}

/// The error for a 410: `CHTYPES_ARTIFACT_REVOKED` when revocation is on and
/// the body's `errors[0].detail.revoked` is an object, else a retired
/// repository's.
pub fn gone_error(url: &str, status: u16, body: &[u8], revocation: bool) -> Error {
    if revocation {
        if let Some((advisories, more)) = revoked_410(body) {
            let message = format!(
                "{url} answered {status} Gone: {}",
                revoked_410_text(&advisories, more)
            );
            return Error::ArtifactRevoked(Revocation {
                signed: false,
                manifest: String::new(),
                advisories,
                version: String::new(),
                message,
            });
        }
    }
    Error::SourceRetired(retired::retired_text(url, status, body))
}

/// Reads a 410 body: `Some` when it is UTF-8 JSON whose
/// `errors[0].detail.revoked` is an object, with that object's first
/// `constants::GONE_ADVISORIES_MAX` advisories and the number after them. Each
/// field is made safe, and one that is absent, not a string, empty once made safe
/// or a lone surrogate escape, or a URL of another form than [`advisory_url`]'s,
/// is left empty. An entry that is not an object, or leaves every field empty, is
/// skipped and not counted. A repeated key reads as its last value. `tests/fixtures/revoked-410/cases.json` is the table all four
/// bindings answer alike.
pub fn revoked_410(body: &[u8]) -> Option<(Vec<Advisory>, usize)> {
    let text = std::str::from_utf8(body).ok()?;
    let doc = object(text)?;
    let errors: Vec<Box<RawValue>> = serde_json::from_str(doc.get("errors")?.get()).ok()?;
    let first = object(errors.first()?.get())?;
    let detail = object(first.get("detail")?.get())?;
    let revoked = object(detail.get("revoked")?.get())?;
    let mut advisories = Vec::new();
    let mut more = 0;
    let Some(entries) = revoked
        .get("advisories")
        .and_then(|raw| serde_json::from_str::<Vec<Box<RawValue>>>(raw.get()).ok())
    else {
        return Some((advisories, 0));
    };
    for entry in entries {
        let Some(obj) = object(entry.get()) else {
            continue;
        };
        let advisory = Advisory {
            id: safe_field(&obj, "id"),
            url: advisory_url(&obj),
            class: safe_field(&obj, "class"),
            summary: safe_field(&obj, "summary"),
            build: safe_field(&obj, "build"),
            superseded_by: safe_field(&obj, "superseded_by"),
            revoked_at: String::new(),
        };
        if advisory == Advisory::default() {
            continue;
        }
        if advisories.len() == constants::GONE_ADVISORIES_MAX {
            more += 1;
            continue;
        }
        advisories.push(advisory);
    }
    Some((advisories, more))
}

/// A 410 advisory's URL, made safe to print, when it is https and has no user
/// information and no query; empty otherwise. It is judged whole, before it is
/// cut.
fn advisory_url(obj: &Members) -> String {
    let whole = obj
        .get("url")
        .and_then(|raw| serde_json::from_str::<String>(raw.get()).ok())
        .and_then(|text| Url::parse(&text).ok());
    match whole {
        Some(url) if url.scheme == "https" && !url.path.contains('?') => safe_field(obj, "url"),
        _ => String::new(),
    }
}

/// `obj[key]` when it is a JSON string with no lone surrogate escape, made
/// safe to print; empty otherwise.
fn safe_field(obj: &Members, key: &str) -> String {
    let Some(raw) = obj.get(key) else {
        return String::new();
    };
    let raw = raw.get().trim();
    if !raw.starts_with('"') || has_lone_surrogate_escape(raw.as_bytes()) {
        return String::new();
    }
    match serde_json::from_str::<String>(raw) {
        Ok(s) => retired::sanitize(&s),
        Err(_) => String::new(),
    }
}

/// Whether a JSON string token holds a `\u` escape of a UTF-16 surrogate that
/// is not half of a high-then-low pair.
fn has_lone_surrogate_escape(token: &[u8]) -> bool {
    fn hex4(token: &[u8], i: usize) -> Option<u32> {
        if i + 6 > token.len() || token[i] != b'\\' || token[i + 1] != b'u' {
            return None;
        }
        let mut v = 0u32;
        for &c in &token[i + 2..i + 6] {
            v = (v << 4) | char::from(c).to_digit(16)?;
        }
        Some(v)
    }
    let mut i = 0;
    while i < token.len() {
        if token[i] != b'\\' {
            i += 1;
            continue;
        }
        let Some(v) = hex4(token, i) else {
            // A two-character escape such as \\ or \".
            i += 2;
            continue;
        };
        match v {
            0xd800..=0xdbff => match hex4(token, i + 6) {
                Some(low) if (0xdc00..=0xdfff).contains(&low) => i += 12,
                _ => return true,
            },
            0xdc00..=0xdfff => return true,
            _ => i += 6,
        }
    }
    false
}

/// What follows `"<url> answered 410 Gone: "`.
fn revoked_410_text(advisories: &[Advisory], more: usize) -> String {
    let mut parts: Vec<String> = advisories
        .iter()
        .map(advisory_text)
        .filter(|t| !t.is_empty())
        .collect();
    if more > 0 {
        parts.push(format!("and {more} more"));
    }
    if parts.is_empty() {
        "revoked, and the registry names no advisory".to_string()
    } else {
        format!("revoked: {}", parts.join("; "))
    }
}

/// One 410 advisory: `<id> <url> (<class>) build <build>, superseded by build
/// <superseded_by>: <summary>`, a part whose field is empty left out with the
/// separator before it, and the first part present taking none.
fn advisory_text(a: &Advisory) -> String {
    let mut s = String::new();
    let mut join = |sep: &str, part: String| {
        if !s.is_empty() {
            s.push_str(sep);
        }
        s.push_str(&part);
    };
    for p in [&a.id, &a.url] {
        if !p.is_empty() {
            join(" ", p.clone());
        }
    }
    if !a.class.is_empty() {
        join(" ", format!("({})", a.class));
    }
    if !a.build.is_empty() {
        join(" ", format!("build {}", a.build));
    }
    if !a.superseded_by.is_empty() {
        join(", ", format!("superseded by build {}", a.superseded_by));
    }
    if !a.summary.is_empty() {
        join(": ", a.summary.clone());
    }
    s
}

// ---- the build a check concerns ---------------------------------------------

/// The build a check concerns: its own digests, its signed predicate, and its
/// installed entry (`dir`) when it has one, writable when that entry is in the
/// user cache.
pub struct Subject {
    pub manifest: String,
    pub layer: String,
    /// The predicate a key this call trusts signed. `None` for a build this call
    /// takes unsigned: nobody it trusts vouches for that build's own document, so
    /// its two digests alone say which build it is.
    pub predicate: Option<serde_json::Value>,
    pub platform: String,
    pub request: String,
    pub dir: Option<PathBuf>,
    pub writable: bool,
}

impl Subject {
    /// The subject an installed build's [`Resolved`] names, as this call sees it:
    /// signed only when its signer is one this call trusts, whatever its record
    /// says.
    pub(super) fn of_resolved(res: &Resources, resolved: &Resolved) -> Subject {
        Subject {
            manifest: resolved.digests.manifest.clone(),
            layer: resolved.digests.layer.clone(),
            predicate: res
                .policy()
                .trusts(&resolved.signed_by)
                .then(|| resolved.predicate.clone()),
            platform: resolved.platform.clone(),
            request: resolved.request.clone(),
            dir: Some(resolved.dir.clone()),
            writable: under_dir(&res.root, &resolved.dir),
        }
    }

    /// The subject of a build not yet installed: the signed `predicate`
    /// verified for it, or `None` for one taken unsigned.
    pub fn of_statement(
        predicate: Option<&serde_json::Value>,
        manifest: &str,
        layer: &str,
        platform: &str,
        request: &str,
    ) -> Subject {
        Subject {
            manifest: manifest.to_string(),
            layer: layer.to_string(),
            predicate: predicate.cloned(),
            platform: platform.to_string(),
            request: request.to_string(),
            dir: None,
            writable: false,
        }
    }
}

fn under_dir(root: &Path, dir: &Path) -> bool {
    dir != root && dir.starts_with(root)
}

// ---- verifying a revocation -------------------------------------------------

/// A JSON number as an integer: an integer token, or a float that is one.
fn as_int(v: Option<&serde_json::Value>) -> Option<i64> {
    let n = v?.as_number()?;
    if let Some(i) = n.as_i64() {
        return Some(i);
    }
    let f = n.as_f64()?;
    (f.fract() == 0.0 && f.abs() < 9.0e15).then_some(f as i64)
}

/// Why a revocation bundle is not a revocation of the build.
#[derive(Debug)]
pub struct NotVerified {
    pub reason: String,
    /// Whether it is a statement that a trusted key signed and that repeats a
    /// key. What such a revocation says depends on the reader, so it is not
    /// ignored: it is the call's error (docs/guides/fetch-v1.md §4).
    pub repeats_key: bool,
    /// The error of a build that cannot check the signature, which is the
    /// call's error too.
    pub cannot_verify: Option<Box<Error>>,
}

impl fmt::Display for NotVerified {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.reason)
    }
}

impl From<String> for NotVerified {
    fn from(reason: String) -> NotVerified {
        NotVerified {
            reason,
            repeats_key: false,
            cannot_verify: None,
        }
    }
}

impl NotVerified {
    /// The call's error for a revocation no call goes past, named by where it
    /// was read.
    fn corrupt(&self, name: &str, sub: &Subject) -> Option<Error> {
        if self.cannot_verify.is_some() {
            return self.cannot_verify.as_deref().cloned();
        }
        self.repeats_key.then(|| {
            Error::ArtifactCorrupt(format!(
                "revocation {name} for manifest {}: {}",
                sub.manifest, self.reason
            ))
        })
    }
}

/// Checks one revocation bundle against `sub` (the guide's five rules): the
/// signature under `trust`, the statement and predicate types, the subject and
/// manifest, the build's identity, and the advisory's shape. The identity (its
/// abi, fingerprint, platform, version and build) is compared with the build's
/// signed predicate; an unsigned build has none, and is matched by its manifest
/// and layer alone, but the revocation must still name one. Returns the
/// revocation, or why it does not verify.
pub fn verify_revocation(
    body: &[u8],
    trust: &[TrustedKey],
    sub: &Subject,
) -> std::result::Result<Revocation, NotVerified> {
    let stmt = match dsse::check_bundle(body, trust, constants::STATEMENT_TYPE) {
        Ok(BundleCheck::Verified(stmt)) => stmt,
        Ok(BundleCheck::NotVerified) => {
            let reason = "no signature verifies under a trusted key";
            return Err(reason.to_string().into());
        }
        Ok(BundleCheck::Unreadable(_)) => {
            return Err("its bundle could not be read".to_string().into());
        }
        Err(CheckError::Statement(bad)) => {
            return Err(NotVerified {
                reason: bad.detail,
                repeats_key: bad.repeats_key,
                cannot_verify: None,
            });
        }
        Err(CheckError::CannotVerify(e)) => {
            return Err(NotVerified {
                reason: "this build cannot check its signature".to_string(),
                repeats_key: false,
                cannot_verify: Some(Box::new(e)),
            });
        }
    };
    Ok(read_revocation(&stmt, sub)?)
}

/// [`verify_revocation`] once a trusted key's signature over `stmt` is known:
/// its rules two to five.
fn read_revocation(
    stmt: &VerifiedStatement,
    sub: &Subject,
) -> std::result::Result<Revocation, String> {
    if stmt.predicate_type != constants::PREDICATE_TYPE_REVOCATION {
        return Err(format!(
            "predicateType is {}, expected {}",
            printed::signed_text("predicateType", &stmt.predicate_type),
            constants::PREDICATE_TYPE_REVOCATION
        ));
    }
    if format!("sha256:{}", stmt.subject_sha256) != sub.layer {
        return Err(format!(
            "no subject digest is the build's layer {}",
            sub.layer
        ));
    }
    let pred = &stmt.predicate;
    let manifest = pred.get("manifest");
    if manifest.and_then(serde_json::Value::as_str) != Some(sub.manifest.as_str()) {
        return Err(format!(
            "predicate manifest is {}, not the build's {}",
            printed::signed("manifest", manifest),
            sub.manifest
        ));
    }
    let signed = sub.predicate.as_ref();
    let got = as_int(pred.get("abi"));
    if got.is_none() || signed.is_some_and(|build| as_int(build.get("abi")) != got) {
        return Err(not_the_builds(pred, signed, "abi", "an integer"));
    }
    for f in &COMPARED[1..] {
        let got = pred.get(f).and_then(serde_json::Value::as_str);
        let differs =
            |build: &serde_json::Value| build.get(f).and_then(serde_json::Value::as_str) != got;
        if got.is_none() || signed.is_some_and(differs) {
            return Err(not_the_builds(pred, signed, f, "a string"));
        }
    }
    let advisory = pred.get("advisory").and_then(serde_json::Value::as_object);
    let (id, url) = (advisory_str(advisory, "id"), advisory_str(advisory, "url"));
    if id.is_empty() || url.is_empty() {
        return Err("predicate advisory does not name an id and a URL".to_string());
    }
    let mut strings = [""; 4];
    for (slot, f) in strings
        .iter_mut()
        .zip(["class", "summary", "superseded_by", "revoked_at"])
    {
        match pred.get(f).and_then(serde_json::Value::as_str) {
            Some(v) => *slot = v,
            None => return Err(format!("predicate {f} is not a string")),
        }
    }
    let [class, summary, superseded_by, revoked_at] = strings;
    // What the revocation says it revokes. For a signed build that was compared
    // with the build's own above; an unsigned build has nothing else to go by.
    let names = |f: &str| retired::sanitize(pred.get(f).and_then(|v| v.as_str()).unwrap_or(""));
    Ok(Revocation {
        signed: true,
        manifest: sub.manifest.clone(),
        advisories: vec![Advisory {
            id: retired::sanitize(id),
            url: retired::sanitize(url),
            class: retired::sanitize(class),
            summary: retired::sanitize(summary),
            build: names("build"),
            superseded_by: retired::sanitize(superseded_by),
            revoked_at: retired::sanitize(revoked_at),
        }],
        version: names("clickhouse_version"),
        message: String::new(),
    })
}

/// Why a revocation's `pred[member]` does not verify: it is not the signed
/// build's, or, for an unsigned one, not `kind` at all.
fn not_the_builds(
    pred: &serde_json::Value,
    signed: Option<&serde_json::Value>,
    member: &str,
    kind: &str,
) -> String {
    match signed {
        Some(build) => format!(
            "predicate {member} is {}, not the build's {}",
            printed::signed(member, pred.get(member)),
            printed::signed(member, build.get(member))
        ),
        None => format!("predicate {member} is not {kind}"),
    }
}

/// `advisory[key]` when it is a string, else empty.
fn advisory_str<'a>(
    advisory: Option<&'a serde_json::Map<String, serde_json::Value>>,
    key: &str,
) -> &'a str {
    advisory
        .and_then(|a| a.get(key))
        .and_then(serde_json::Value::as_str)
        .unwrap_or("")
}

/// The guide's message for a verified revocation: `<version> <platform> build
/// <build> (manifest <digest>) is revoked: <id> <url> (<class>); superseded by
/// build <superseded_by>: <summary>`, a part whose field is empty left out. The
/// version and the build are the revocation's own.
pub fn revoked_text(sub: &Subject, rev: &Revocation) -> String {
    let a = &rev.advisories[0];
    let mut msg = format!(
        "{} {} build {} (manifest {}) is revoked: {} {}",
        rev.version, sub.platform, a.build, sub.manifest, a.id, a.url
    );
    if !a.class.is_empty() {
        msg.push_str(&format!(" ({})", a.class));
    }
    if !a.superseded_by.is_empty() {
        msg.push_str(&format!("; superseded by build {}", a.superseded_by));
    }
    if !a.summary.is_empty() {
        msg.push_str(&format!(": {}", a.summary));
    }
    msg
}

// ---- reading a status -------------------------------------------------------

/// One verified revocation: the bundle, for the stored record, and what it says.
#[derive(Debug, Clone)]
pub struct Found {
    pub bundle: Vec<u8>,
    pub rev: Revocation,
}

/// Which error a status that could not be read becomes in strict mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UnreadKind {
    Unauthorized,
    Forbidden,
    Unreachable,
}

/// Why a status could not be read.
#[derive(Debug, Clone)]
pub struct Unread {
    pub kind: UnreadKind,
    pub cause: String,
}

impl Unread {
    fn of(e: &Error, cause: String) -> Unread {
        let kind = match e {
            Error::SourceUnauthorized(_) => UnreadKind::Unauthorized,
            Error::SourceForbidden(_) => UnreadKind::Forbidden,
            _ => UnreadKind::Unreachable,
        };
        Unread { kind, cause }
    }
}

/// What one check learned: a verified revocation, the warnings for the
/// candidates it ignored, and, when it could not read the status, why.
#[derive(Debug, Clone, Default)]
pub struct Outcome {
    pub verified: Option<Found>,
    pub warnings: Vec<String>,
    pub unread: Option<Unread>,
}

impl Outcome {
    /// The status could not be read, for a reason that is no server's refusal.
    fn unread(cause: String) -> Outcome {
        Outcome {
            unread: Some(Unread {
                kind: UnreadKind::Unreachable,
                cause,
            }),
            ..Outcome::default()
        }
    }

    /// The answer, when there is one: the verified revocation, or that there is
    /// none. A verified revocation is an answer whatever could not be read.
    fn completed(&self) -> Option<Option<Found>> {
        (self.verified.is_some() || self.unread.is_none()).then(|| self.verified.clone())
    }
}

/// Fetches and verifies each revocation candidate in turn; the first that
/// verifies is the answer. Its error is a 410's, or that of a statement no call
/// goes past ([`NotVerified::repeats_key`]).
pub fn check_candidates(
    source: &Source<'_>,
    candidates: &[Descriptor],
    sub: &Subject,
    trust: &[TrustedKey],
) -> Result<Outcome> {
    let mut out = Outcome::default();
    for cand in candidates {
        let digest = printed::shown_digest(&cand.digest);
        let reason = match referrers::fetch_bundle(source, cand, Search::Signature) {
            Ok((bytes, _)) => match verify_revocation(&bytes, trust, sub) {
                Ok(rev) => {
                    out.verified = Some(Found { bundle: bytes, rev });
                    return Ok(out);
                }
                Err(not) => match not.corrupt(&digest, sub) {
                    Some(e) => return Err(e),
                    None => not.reason,
                },
            },
            Err(miss) if miss.ends_call() => return Err(*miss.error),
            Err(miss) => match (miss.unreadable, *miss.error) {
                (Some(class), _) => format!("its manifest could not be read: {class}"),
                // The revocation's own bytes, and they are none.
                (None, Error::ArtifactCorrupt(reason)) if miss.answered => reason,
                // Other bytes than the listed ones say nothing of it.
                (None, e) => {
                    let cause = format!("revocation {digest} could not be read: {e}");
                    out.unread = Some(Unread::of(&e, cause));
                    continue;
                }
            },
        };
        out.warnings.push(format!(
            "chtypes: revocation {digest} for manifest {} does not verify and is ignored: {reason}",
            sub.manifest
        ));
    }
    Ok(out)
}

/// One network check of `sub`: its listing, then its candidates.
pub fn check_listing(source: &Source<'_>, trust: &[TrustedKey], sub: &Subject) -> Result<Outcome> {
    let listing = referrers::read_listing(source, &sub.manifest)?;
    check_read_listing(source, trust, sub, &listing)
}

/// [`check_listing`] over a listing already read, at no request for it: the one
/// an install's signature lookup read.
///
/// The first base whose listing names a signature decides, and a verified
/// revocation it lists always counts. Without one the status is unread when no
/// listing names a signature, and when a base asked before gave no answer
/// ([`Listing::skipped`]): what that one lists is not known.
pub fn check_read_listing(
    source: &Source<'_>,
    trust: &[TrustedKey],
    sub: &Subject,
    listing: &Listing,
) -> Result<Outcome> {
    let Some(decided) = &listing.decided else {
        return Ok(match listing.failure() {
            Some(e) => Outcome {
                unread: Some(Unread::of(e, not_asked_text(listing, e))),
                ..Outcome::default()
            },
            None => Outcome::unread("the listing names no signature".to_string()),
        });
    };
    let mut out = check_candidates(source, &listing.revocations, sub, trust)?;
    if let (None, None, Some(e)) = (&out.verified, &out.unread, listing.failure()) {
        out.unread = Some(Unread::of(e, skipped_text(listing, decided, e)));
    }
    Ok(out)
}

/// The bases a listing skipped, as a message names them.
fn skipped_bases(listing: &Listing) -> String {
    let shown: Vec<String> = listing
        .skipped
        .iter()
        .map(|(base, _)| url::shown(base))
        .collect();
    shown.join(", ")
}

/// Why a status is unread when no listing names a signature and a base gave none.
fn not_asked_text(listing: &Listing, failure: &Error) -> String {
    let skipped = skipped_bases(listing);
    format!("{skipped} could not be asked for its listing: {failure}")
}

/// Why a status is unread when the base that `decided` was asked after one that
/// gave no listing. When it is itself such a base (its fallback tag answered, its
/// referrers API did not), no other order of the bases helps, and the failure is
/// all there is to say.
fn skipped_text(listing: &Listing, decided: &str, failure: &Error) -> String {
    if listing.skipped.iter().any(|(base, _)| base == decided) {
        return failure.to_string();
    }
    let (skipped, decided) = (skipped_bases(listing), url::shown(decided));
    format!(
        "{skipped} gave no listing, and {decided}, asked after it, shows no valid revocation; \
         try again, take {skipped} out of the list, or put {decided} first: {failure}"
    )
}

/// The guide's fail-open warning, without the `chtypes: ` every warning starts
/// with: `revocation status not checked for manifest <digest> (bases: <base>,
/// <base>): <cause>`.
fn not_checked_text(sub: &Subject, bases: &[String], cause: &str) -> String {
    let shown: Vec<String> = bases.iter().map(|b| url::shown(b)).collect();
    format!(
        "revocation status not checked for manifest {} (bases: {}): {cause}",
        sub.manifest,
        shown.join(", ")
    )
}

/// Turns an outcome into the call's answer: a verified revocation is stored in
/// an installed, writable entry (when `store`) and refuses the build, or with
/// the override becomes one warning; an unread status is one warning, or in
/// strict mode the transport's error.
pub(super) fn settle(
    res: &Resources,
    sub: &Subject,
    out: &Outcome,
    store: bool,
) -> Result<Vec<String>> {
    let mut warnings = out.warnings.clone();
    if let Some(found) = &out.verified {
        if store && sub.writable {
            if let Some(dir) = &sub.dir {
                // A read-only cache still refuses, for this call and process.
                let _ = write_record(dir, &found.bundle);
            }
        }
        let text = revoked_text(sub, &found.rev);
        if res.allow_revoked {
            warnings.push(format!("chtypes: allowing a revoked build: {text}"));
            return Ok(warnings);
        }
        return Err(Error::ArtifactRevoked(found.rev.clone().with_message(text)));
    }
    if let Some(unread) = &out.unread {
        let text = not_checked_text(sub, &res.bases, &unread.cause);
        if res.require_revocation_check {
            return Err(match unread.kind {
                UnreadKind::Unauthorized => Error::SourceUnauthorized(text),
                UnreadKind::Forbidden => Error::SourceForbidden(text),
                UnreadKind::Unreachable => Error::SourceUnreachable(text),
            });
        }
        warnings.push(format!("chtypes: {text}"));
    }
    Ok(warnings)
}

// ---- the stored record ------------------------------------------------------

/// Stores a verified revocation's bundle, byte for byte, in an installed
/// build's entry: a temporary file, then a rename.
pub fn write_record(dir: &Path, bundle: &[u8]) -> Result<()> {
    let dest = dir.join(constants::CACHE_REVOCATION_RECORD);
    if std::fs::read(&dest).is_ok_and(|b| b == bundle) {
        return Ok(());
    }
    layout::write_atomic(&dest, bundle)
}

/// Stores the revocation an override let a call install past, in the entry it
/// installed.
pub(super) fn store_pending(res: &Resources, resolved: &Resolved, pending: Option<&Found>) {
    if let Some(found) = pending {
        if under_dir(&res.root, &resolved.dir) {
            let _ = write_record(&resolved.dir, &found.bundle);
        }
    }
}

/// What the stored records of one build say: the first that verifies, and a
/// warning for each one read before it that does not.
pub(super) struct Stored {
    pub(super) found: Option<Found>,
    pub(super) ignored: Vec<String>,
}

/// Reads `sub`'s stored revocation from every directory this call searches: its
/// own entry first, then the entry of the same manifest in the cache and in
/// each system directory, in the one root order ([`layout::search_roots`]). The
/// first that verifies is the answer. A system directory may hold the only
/// copy, beside an entry this call does not use, and it is read there: nothing
/// is copied out of it. Each is verified against `sub`, the build being used,
/// never against the record that lies beside it, which this call may not trust.
/// The error is that of a statement no call goes past
/// ([`NotVerified::repeats_key`]).
pub(super) fn stored_revocation(res: &Resources, sub: &Subject) -> Result<Stored> {
    let mut dirs: Vec<PathBuf> = sub.dir.iter().cloned().collect();
    if checked::is_digest(&sub.manifest) {
        for root in layout::search_roots(&res.root, &res.system_dirs) {
            match layout::unpacked_dir(&root, &sub.manifest) {
                Ok(dir) if !dirs.contains(&dir) => dirs.push(dir),
                _ => {}
            }
        }
    }
    let mut ignored = Vec::new();
    for dir in dirs {
        let path = dir.join(constants::CACHE_REVOCATION_RECORD);
        let Ok(body) = std::fs::read(&path) else {
            continue;
        };
        match verify_revocation(&body, &res.trust, sub) {
            Ok(rev) => {
                return Ok(Stored {
                    found: Some(Found { bundle: body, rev }),
                    ignored,
                });
            }
            Err(not) => {
                let name = format!("record {}", path.display());
                if let Some(e) = not.corrupt(&name, sub) {
                    return Err(e);
                }
                ignored.push(format!(
                    "chtypes: revocation {name} for manifest {} does not verify and is ignored: {}",
                    sub.manifest, not.reason
                ));
            }
        }
    }
    Ok(Stored {
        found: None,
        ignored,
    })
}

/// Checks `sub` against its stored revocation ([`stored_revocation`]), with no
/// request: one that verifies decides the call (`decided` is true; an error is
/// the refusal); one that does not is a warning, and the call goes on. A fetch
/// asks it of a build it has verified and not yet downloaded, too.
pub(super) fn check_stored(res: &Resources, sub: &Subject) -> Result<(Vec<String>, bool)> {
    let stored = stored_revocation(res, sub)?;
    let mut warnings = stored.ignored;
    let decided = stored.found.is_some();
    if decided {
        let out = Outcome {
            verified: stored.found,
            ..Outcome::default()
        };
        warnings.extend(settle(res, sub, &out, false)?);
    }
    Ok((warnings, decided))
}

/// Refuses `sub`, a build this call takes for untrusted, as revoked when a stored
/// revocation of it verifies, or one that `listing`, already read, names: that is
/// the more important thing to know of it. Whatever else is found, or cannot be,
/// changes nothing for a call that is refused either way, except that a failure
/// after the source's deadline is returned as itself, and so is a signature this
/// build cannot check.
pub(super) fn refuse_if_revoked(
    res: &Resources,
    source: &Source<'_>,
    sub: &Subject,
    listing: &Listing,
) -> Result<()> {
    if !channel::active().revocation {
        return Ok(());
    }
    let stored = match stored_revocation(res, sub) {
        Ok(stored) => stored.found,
        Err(e) if e.is_cannot_verify() => return Err(e),
        Err(_) => None,
    };
    let found = match stored {
        Some(found) => Some(found),
        None => match check_candidates(source, &listing.revocations, sub, &res.trust) {
            Ok(out) if out.verified.is_some() => out.verified,
            Ok(Outcome {
                unread: Some(unread),
                ..
            }) if source.budget.passed() => return Err(Error::SourceUnreachable(unread.cause)),
            Err(e) if source.budget.passed() || e.is_cannot_verify() => return Err(e),
            _ => None,
        },
    };
    let out = Outcome {
        verified: found,
        ..Outcome::default()
    };
    settle(res, sub, &out, false).map(|_| ())
}

/// The check every call that answers from the cache with no request makes
/// (`--offline`, `--frozen --offline`): the stored record.
pub(super) fn check_installed_stored(res: &Resources, resolved: &mut Resolved) -> Result<()> {
    if !channel::active().revocation {
        return Ok(());
    }
    let sub = Subject::of_resolved(res, resolved);
    let (warnings, _) = check_stored(res, &sub)?;
    resolved.warnings.extend(warnings);
    Ok(())
}

/// `--frozen`'s check of the build installed under its pin: the stored record,
/// then one listing under the retry table.
pub(super) fn check_frozen_installed(res: &Resources, resolved: &mut Resolved) -> Result<()> {
    if !channel::active().revocation {
        return Ok(());
    }
    let sub = Subject::of_resolved(res, resolved);
    let (warnings, decided) = check_stored(res, &sub)?;
    resolved.warnings.extend(warnings);
    if decided {
        return Ok(());
    }
    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: Budget::default(),
    };
    let out = check_listing(&source, &res.trust, &sub)?;
    resolved.warnings.extend(settle(res, &sub, &out, true)?);
    Ok(())
}

// ---- the installed-build check ----------------------------------------------

/// Everything the answer of one check depends on, as one SHA-256: the build (its
/// manifest, its layer and, when this call takes it as signed, what its predicate
/// says that a revocation is compared with), the bases in order, the trusted
/// keys, and the download token. Whatever a check comes to depend on goes in
/// here. What a call does with an answer (strict mode, the override) and where
/// the build was found stay out.
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
struct MemoKey([u8; 32]);

/// The servers a check asks, as one SHA-256: the bases in order, and the download
/// token.
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
struct ServersKey([u8; 32]);

// A key is made of the token among other things, so nothing prints it.
impl fmt::Debug for MemoKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("MemoKey(..)")
    }
}

impl fmt::Debug for ServersKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("ServersKey(..)")
    }
}

/// The fields of a build's predicate that a revocation of it repeats.
const COMPARED: [&str; 6] = [
    "abi",
    "abi_fingerprint",
    "os",
    "arch",
    "clickhouse_version",
    "build",
];

/// Hashes parts so that no two lists of parts are one text: each is preceded by
/// its length, a part that is not there by a mark of its own, and a list by its
/// count.
#[derive(Default)]
struct KeyOf(Sha256);

impl KeyOf {
    fn count(&mut self, n: usize) {
        self.0.update((n as u64).to_le_bytes());
    }

    fn part(&mut self, part: Option<&[u8]>) {
        match part {
            Some(bytes) => {
                self.0.update([1]);
                self.count(bytes.len());
                self.0.update(bytes);
            }
            None => self.0.update([0]),
        }
    }

    fn end(self) -> [u8; 32] {
        self.0.finalize().into()
    }
}

impl ServersKey {
    fn new(res: &Resources) -> ServersKey {
        let mut key = KeyOf::default();
        key.count(res.bases.len());
        for base in &res.bases {
            key.part(Some(base.as_bytes()));
        }
        key.part(res.auth.static_token.as_deref().map(str::as_bytes));
        ServersKey(key.end())
    }
}

impl MemoKey {
    fn new(res: &Resources, sub: &Subject, servers: &ServersKey) -> MemoKey {
        let mut key = KeyOf::default();
        key.part(Some(&servers.0));
        key.part(Some(sub.manifest.as_bytes()));
        key.part(Some(sub.layer.as_bytes()));
        match &sub.predicate {
            Some(signed) => {
                key.count(COMPARED.len());
                for field in COMPARED {
                    let value = signed.get(field).map(ToString::to_string);
                    key.part(value.as_deref().map(str::as_bytes));
                }
            }
            None => key.count(0), // taken unsigned
        }
        key.count(res.trust.len());
        for trusted in &res.trust {
            key.part(Some(trusted.algorithm.name.as_bytes()));
            key.part(Some(trusted.keyid.as_bytes()));
            key.part(Some(&trusted.key));
        }
        MemoKey(key.end())
    }
}

/// One check that runs now, and the calls that wait for it.
#[derive(Debug, Default)]
struct Running {
    /// `None` until the check has ended.
    ended: Mutex<Option<Result<Outcome>>>,
    done: Condvar,
}

impl Running {
    fn end(&self, answer: Result<Outcome>) {
        *self.ended.lock().unwrap_or_else(|e| e.into_inner()) = Some(answer);
        self.done.notify_all();
    }

    fn wait(&self) -> Result<Outcome> {
        let mut ended = self.ended.lock().unwrap_or_else(|e| e.into_inner());
        loop {
            match &*ended {
                Some(answer) => return answer.clone(),
                None => ended = self.done.wait(ended).unwrap_or_else(|e| e.into_inner()),
            }
        }
    }
}

/// What this process holds of its installed-build checks.
#[derive(Debug)]
struct Memo {
    /// The answers of the checks that completed: the verified revocation, or that
    /// there is none. A check that could not be completed leaves nothing here.
    kept: BTreeMap<MemoKey, Option<Found>>,
    running: BTreeMap<MemoKey, Arc<Running>>,
    /// The servers a check ran into its deadline with, and until when a call that
    /// does not require the check goes on without asking them.
    late: BTreeMap<ServersKey, Instant>,
}

impl Memo {
    /// Forgets everything, as a new process would.
    #[cfg(test)]
    fn clear(&mut self) {
        self.kept.clear();
        self.running.clear();
        self.late.clear();
    }
}

static MEMO: Mutex<Memo> = Mutex::new(Memo {
    kept: BTreeMap::new(),
    running: BTreeMap::new(),
    late: BTreeMap::new(),
});

fn memo() -> MutexGuard<'static, Memo> {
    MEMO.lock().unwrap_or_else(|e| e.into_inner())
}

// The memo reset a conformance runner calls before every case, and the
// per-thread deadline a unit test shortens: compiled only under `cfg(test)`,
// from a file under tests/unit/ outside the published crate.
#[cfg(test)]
#[path = "../../tests/unit/revocation_support.rs"]
mod test_support;
#[cfg(test)]
#[allow(unused_imports)]
pub use test_support::*;

/// The installed-build check's one deadline: [`constants::REVOCATION_CHECK_S`],
/// unless a unit test on this thread shortened it.
fn check_deadline() -> Duration {
    #[cfg(test)]
    {
        if let Some(shortened) = test_support::shortened_deadline() {
            return shortened;
        }
    }
    Duration::from_secs_f64(constants::REVOCATION_CHECK_S)
}

/// How long a check that ran into its deadline is remembered:
/// [`constants::REVOCATION_RETRY_S`], unless a test on this thread shortened it.
fn check_retry() -> Duration {
    #[cfg(test)]
    {
        if let Some(shortened) = test_support::shortened_retry() {
            return shortened;
        }
    }
    Duration::from_secs_f64(constants::REVOCATION_RETRY_S)
}

/// The installed build `resolved` names is not installed any more: its record is
/// gone, cannot be read or is another manifest's.
#[derive(Debug)]
pub(super) struct Lost(String);

impl Lost {
    pub(super) fn of(resolved: &Resolved) -> Lost {
        Lost(format!(
            "the build of {} for {} is not installed any more: {} holds no record of manifest {}",
            resolved.request,
            resolved.platform,
            resolved.dir.display(),
            resolved.digests.manifest
        ))
    }
}

impl From<Lost> for Error {
    fn from(lost: Lost) -> Error {
        Error::ArtifactMissing(lost.0)
    }
}

/// The installed build `resolved` names as its record says now: a kept answer is
/// about the build that is there, not the one a lookup saw earlier. A record whose
/// signer this call may not use is `CHTYPES_ARTIFACT_UNTRUSTED`.
fn installed_subject(
    res: &Resources,
    resolved: &Resolved,
) -> Result<std::result::Result<Subject, Lost>> {
    let Some(record) = layout::read_verified_again(&resolved.dir)?
        .filter(|record| record.manifest_digest == resolved.digests.manifest)
    else {
        return Ok(Err(Lost::of(resolved)));
    };
    let policy = res.policy();
    policy.check(&record.signed_by, &resolved.request, &resolved.platform)?;
    Ok(Ok(Subject {
        manifest: record.manifest_digest,
        layer: record.layer_digest,
        predicate: policy.trusts(&record.signed_by).then_some(record.predicate),
        platform: resolved.platform.clone(),
        request: resolved.request.clone(),
        dir: Some(resolved.dir.clone()),
        writable: under_dir(&res.root, &resolved.dir),
    }))
}

/// The installed-build check: the build's record, its stored revocation, then,
/// unless offline, the answer this process kept or a check, with one attempt per
/// base, no backoff and one deadline. Returns the warnings of the call, or that
/// the build is [`Lost`]: a fetch installs it again, and for every other call that
/// is `CHTYPES_ARTIFACT_MISSING`.
///
/// Only the answer of a check that completed is kept. Calls with one key share
/// the check that runs, and what it came to, whatever that is: each then warns or
/// is refused by its own options. A check that panics could not be completed.
pub(super) fn check_installed_once(
    res: &Resources,
    resolved: &Resolved,
) -> Result<std::result::Result<Vec<String>, Lost>> {
    if !channel::active().revocation {
        return Ok(Ok(Vec::new()));
    }
    let sub = match installed_subject(res, resolved)? {
        Ok(sub) => sub,
        Err(lost) => return Ok(Err(lost)),
    };
    // The entry may have been replaced since the lookup by one this call takes
    // only unsigned: no build is used so without a warning.
    let mut warnings = res
        .policy()
        .unsigned_warning(resolved, sub.predicate.is_some());
    let (stored, decided) = check_stored(res, &sub)?;
    warnings.extend(stored);
    if decided || res.offline {
        return Ok(Ok(warnings));
    }
    let out = shared_answer(res, &sub)?;
    warnings.extend(settle(res, &sub, &out, true)?);
    Ok(Ok(warnings))
}

/// What a call does for its answer.
enum Turn {
    /// It takes this one.
    Answer(Outcome),
    /// It waits for a check that runs.
    Wait(Arc<Running>),
    /// It makes the check.
    Check(Arc<Running>),
}

fn shared_answer(res: &Resources, sub: &Subject) -> Result<Outcome> {
    let servers = ServersKey::new(res);
    let key = MemoKey::new(res, sub, &servers);
    let running = match turn(res, key, servers) {
        Turn::Answer(out) => return Ok(out),
        Turn::Wait(running) => return running.wait(),
        Turn::Check(running) => running,
    };
    // The check is every waiting call's, so it ends for all of them, a panic of
    // its own included.
    let check = std::panic::AssertUnwindSafe(|| check_with_deadline(res, sub));
    let (answer, ended) = match std::panic::catch_unwind(check) {
        Ok((answer, late)) => (answer, if late { Ended::Late } else { Ended::InTime }),
        Err(_) => {
            let cause = "the check ended with a panic".to_string();
            (Ok(Outcome::unread(cause)), Ended::Crashed)
        }
    };
    let mut memo = memo();
    // Not this check's any more only after a test's reset.
    if memo
        .running
        .get(&key)
        .is_some_and(|r| Arc::ptr_eq(r, &running))
    {
        memo.running.remove(&key);
        if let Some(found) = answer.as_ref().ok().and_then(Outcome::completed) {
            memo.kept.insert(key, found);
        }
        match ended {
            Ended::InTime => {
                memo.late.remove(&servers);
            }
            Ended::Late => {
                let now = Instant::now();
                memo.late.retain(|_, until| *until > now);
                memo.late.insert(servers, now + check_retry());
            }
            Ended::Crashed => {}
        }
    }
    drop(memo);
    running.end(answer.clone());
    answer
}

/// The kept answer, then a check that runs, then, for a call that does not
/// require the check, a deadline these servers let pass a short time ago; else
/// the check is this call's.
fn turn(res: &Resources, key: MemoKey, servers: ServersKey) -> Turn {
    let mut memo = memo();
    if let Some(found) = memo.kept.get(&key) {
        return Turn::Answer(Outcome {
            verified: found.clone(),
            ..Outcome::default()
        });
    }
    if let Some(running) = memo.running.get(&key) {
        return Turn::Wait(Arc::clone(running));
    }
    let late = memo.late.get(&servers).is_some_and(|t| *t > Instant::now());
    if late && !res.require_revocation_check {
        return Turn::Answer(Outcome::unread(
            "an earlier check ran into its deadline, and these servers are not asked again yet"
                .to_string(),
        ));
    }
    let running = Arc::new(Running::default());
    memo.running.insert(key, Arc::clone(&running));
    Turn::Check(running)
}

/// How a check ended, which decides what is remembered of its servers.
enum Ended {
    InTime,
    /// It ran into its deadline without an answer.
    Late,
    /// It panicked, which says nothing of the servers.
    Crashed,
}

/// One network check under the installed-build check's budget, and whether it ran
/// into its deadline, which is an unread status.
fn check_with_deadline(res: &Resources, sub: &Subject) -> (Result<Outcome>, bool) {
    let allowed = check_deadline();
    let deadline = Instant::now() + allowed;
    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: Budget {
            single: true,
            deadline: Some(deadline),
        },
    };
    let mut answer = check_listing(&source, &res.trust, sub);
    let mut late = false;
    if let Ok(out) = &mut answer {
        if out.verified.is_none() && Instant::now() >= deadline {
            if let Some(unread) = &mut out.unread {
                late = true;
                unread.cause = format!(
                    "the check passed its {}s deadline: {}",
                    allowed.as_secs_f64(),
                    unread.cause
                );
            }
        }
    }
    (answer, late)
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/revocation_tests.rs"]
    mod tests;
}
