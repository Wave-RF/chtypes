//! The fetch contract this build speaks. A 2.0.0-dev SDK speaks the ABI v2 dev
//! channel (spec/abi-v2/docs.md, rules r5 and r6), which is the v1 fetch
//! contract (docs/guides/fetch-v1.md) narrowed in five ways:
//!
//! * it fetches ONLY from [`DEV_CHANNEL_BASE`] and trusts ONLY the staging key
//!   ([`DEV_KEY_HEX`], id [`DEV_KEY_ID`]); the release key is not in its trust
//!   list;
//! * it has no override: `CHTYPES_ARTIFACTS_URL`, `CHTYPES_TRUSTED_KEYS` and
//!   `CHTYPES_ALLOW_UNSIGNED`, and the options that set a base, a trust list or
//!   an unsigned fetch, are ignored, each with one loud warning per process;
//! * it refuses `--lock`, `--frozen` and `--update`, and their options, before
//!   any network call: a dev build is replaceable and a superseded one expires,
//!   so nothing may pin one;
//! * its cache is one no released 1.x reader ever reads: `verified.json`
//!   records are schema 2, the default root is
//!   `${XDG_CACHE_HOME:-~/.cache}/chtypes/v2-dev`, and an explicit cache
//!   (`CHTYPES_CACHE`, `--cache`, the `cache_dir` option) is used through its
//!   subroot `<cache>/v2-dev`, never as a whole layout;
//! * a signed predicate must say abi 2.
//!
//! It also resolves one tag the v1 contract never asks for: a version request
//! fetches `<tag>--fp-<its own fingerprint>` first, the newest dev build of the
//! ABI this crate speaks, and falls back to `<tag>` only when no base has that
//! alias (docs/guides/fetch-v1.md §3, "The dev channel's alias step"), so a dev
//! build of a newer fingerprint never strands this one. Its cache lookups
//! (`resolve_installed`, and `ensure`'s offline answer and its monotonic rule)
//! see only the records whose signed `abi_fingerprint` is its own: a build of
//! another fingerprint in a shared cache is never returned and never kept over
//! this one's own, and it is never removed or rewritten either. It is
//! automatic, with no override; the trust checks are unchanged, and a listing
//! never shows an alias.
//! The fingerprint is the generated [`DEV_ABI_FINGERPRINT`], never a
//! hand-written copy.
//!
//! The v1 contract itself stays in this module tree, unchanged, because the
//! fetch-v1 conformance cases (tests/fixtures/fetch-v1) are its specification
//! and the dev channel shares every other rule with it. Only a test build
//! reaches it: the selectors that choose another contract for one test thread
//! are compiled only under `cfg(test)` (a unit test, or a `rust/tests/` suite
//! that recompiles this module with `#[path]`), and their source sits under
//! `rust/tests/unit/`, outside the published crate, so none is an override a
//! user can reach.

use std::collections::BTreeSet;
use std::sync::Mutex;

use super::abi_fingerprint::DEV_ABI_FINGERPRINT;
use super::constants;
use super::ensure::Options;
use super::error::Error;
use super::oci::VersionRequest;
use super::printed;

/// The only base a 2.0.0-dev SDK fetches from (rule r6).
pub const DEV_CHANNEL_BASE: &str = "https://registry-staging.wavehouse.dev/chtypes/v2-dev";
/// The staging key's id (`constants::KEYID_ALGORITHM` over [`DEV_KEY_HEX`]).
pub const DEV_KEY_ID: &str = constants::DEV_V2_KEYS[0].keyid;
/// The staging key, the only key a 2.0.0-dev SDK trusts: the raw public key as
/// lowercase hex.
pub const DEV_KEY_HEX: &str = constants::DEV_V2_KEYS[0].public_key_hex;
/// The dev channel's cache directory name: the default root's last element
/// and an explicit cache's subroot (rule r5).
pub const DEV_CACHE_DIR: &str = "v2-dev";
/// The `verified.json` schema the dev channel writes, and the only one it
/// reads (rule r5).
pub const DEV_RECORD_SCHEMA: u64 = 2;
/// The `abi` a dev predicate must carry.
pub const DEV_ABI_GENERATION: u32 = 2;

/// Joins a tag and a fingerprint into the dev channel's alias tag:
/// `<tag>--fp-<64 lowercase hex>` (docs/guides/fetch-v1.md §3).
pub const ALIAS_SEPARATOR: &str = "--fp-";

/// What every lock, frozen or update request gets from a 2.0.0-dev SDK,
/// before any network call (rule r6).
pub const PINNING_REFUSED: &str = "--lock, --frozen and --update are refused by a 2.0.0-dev SDK: a dev build is replaceable, \
and a superseded one expires after 14 days, so nothing may pin one (spec/abi-v2/docs.md, rule r6)";

/// One fetch contract.
#[derive(Clone, Copy)]
pub struct Channel {
    /// `v2-dev`, or `v1` (test builds only).
    pub name: &'static str,
    /// A predicate's `abi`, a lock's `abi`, and `Resolved::abi_generation`.
    pub abi: u32,
    /// The `verified.json` schema written, and the only one read.
    pub record_schema: u64,
    /// The default root is `${XDG_CACHE_HOME:-~/.cache}/chtypes/<root_leaf>`.
    pub root_leaf: &'static str,
    /// An explicit cache is used as `<cache>/<subroot>`; `None` uses it whole.
    pub subroot: Option<&'static str>,
    /// The read-only system cache directories searched after the cache.
    pub system_dirs: &'static [&'static str],
    /// The default bases.
    pub bases: &'static [&'static str],
    /// The one signature algorithm this contract verifies: a signature or a key
    /// of any other never counts.
    pub signature_algorithm: &'static str,
    /// The default trust list, every key of that algorithm.
    pub keys: &'static [constants::TrustEntry],
    /// The v1 contract: `CHTYPES_TRUSTED_KEYS` is read, and a list that replaces
    /// the default one is not named.
    pub v1_contract: bool,
    /// Whether the base, trust and unsigned overrides are honored.
    pub overridable: bool,
    /// Whether lock, frozen and update are honored.
    pub pinnable: bool,
    /// The fingerprint this contract's SDK speaks (64 lowercase hex, a
    /// `sha256:` prefix ignored): a version request resolves its alias tag
    /// before the tag itself, and the cache lookups see only records signed
    /// with it. `None` does neither (the v1 contract and every production
    /// channel).
    pub own_fingerprint: Option<&'static str>,
    /// Whether build-level revocation is on (revocation.rs;
    /// docs/guides/fetch-v1.md, "Build-level revocation"): generation 2, the
    /// dev channel and the production one. The v1 contract has none of it.
    pub revocation: bool,
}

/// What a 2.0.0-dev SDK speaks.
pub const DEV_CHANNEL: Channel = Channel {
    name: "v2-dev",
    abi: DEV_ABI_GENERATION,
    record_schema: DEV_RECORD_SCHEMA,
    root_leaf: DEV_CACHE_DIR,
    subroot: Some(DEV_CACHE_DIR),
    system_dirs: &["/usr/local/share/chtypes/v2-dev", "/opt/chtypes/v2-dev"],
    bases: &[DEV_CHANNEL_BASE],
    signature_algorithm: constants::DEV_V2_SIGNATURE_ALGORITHM,
    keys: constants::DEV_V2_KEYS,
    v1_contract: false,
    overridable: false,
    pinnable: false,
    // The generated constant (abi_fingerprint.rs), never a hand-written one.
    own_fingerprint: Some(DEV_ABI_FINGERPRINT),
    revocation: true,
};

/// The production generation-2 channel (docs/guides/fetch-v1.md, "Generation 2
/// after the lock"): it honors every override and pin and has no alias step. Its
/// default trust list is the constants', which name no key yet. No build speaks
/// it: only a test selects it.
pub const PROD_V2_CHANNEL: Channel = Channel {
    name: constants::PROD_V2_NAME,
    abi: constants::PROD_V2_ABI_GENERATION,
    record_schema: constants::PROD_V2_RECORD_SCHEMA as u64,
    root_leaf: constants::PROD_V2_CACHE_DIR,
    subroot: Some(constants::PROD_V2_CACHE_DIR),
    system_dirs: constants::PROD_V2_SYSTEM_DIRS,
    bases: constants::PROD_V2_BASES,
    signature_algorithm: constants::PROD_V2_SIGNATURE_ALGORITHM,
    keys: constants::PROD_V2_KEYS,
    v1_contract: false,
    overridable: true,
    pinnable: true,
    own_fingerprint: None,
    revocation: true,
};

// The selectors a test uses to speak another contract on its own thread, and
// the warnings capture: compiled only under `cfg(test)`, from a file under
// tests/unit/ outside the published crate.
#[cfg(test)]
#[path = "../../tests/unit/channel_support.rs"]
mod test_support;
#[cfg(test)]
#[allow(unused_imports)]
pub use test_support::*;

/// The contract this thread fetches under: this version's channel, the dev one in
/// a development version and the production one in a released version, unless a
/// test selected another.
pub fn active() -> Channel {
    test_channel().unwrap_or(DEV_CHANNEL)
}

#[cfg(test)]
fn test_channel() -> Option<Channel> {
    test_support::selected()
}

#[cfg(not(test))]
fn test_channel() -> Option<Channel> {
    None
}

/// The alias a version request resolves first under the active contract, or
/// `None` when it resolves its tag alone: under the v1 contract and every
/// production channel, and for a request that is not a version spelling (an
/// arbitrary tag has no alias).
pub fn alias_tag(request: &VersionRequest) -> Option<String> {
    let fingerprint = active().own_fingerprint?;
    if request.is_literal() {
        return None;
    }
    let hex = fingerprint.strip_prefix("sha256:").unwrap_or(fingerprint);
    Some(format!("{}{ALIAS_SEPARATOR}{hex}", request.tag()))
}

/// Whether a cache record (or a pre-seeded entry) whose SIGNED predicate is
/// `predicate` may answer a request under the active contract: under one with
/// an own fingerprint (the dev channel), only when the predicate's
/// `abi_fingerprint` is that fingerprint; under every other, always. A record
/// it cannot see is never returned and never kept by the monotonic rule, and
/// nothing removes or rewrites it: another SDK of another fingerprint owns it.
pub fn visible(predicate: &serde_json::Value) -> bool {
    let Some(fingerprint) = active().own_fingerprint else {
        return true;
    };
    let hex = fingerprint.strip_prefix("sha256:").unwrap_or(fingerprint);
    let own = format!("sha256:{hex}");
    predicate["abi_fingerprint"].as_str() == Some(own.as_str())
}

/// The dev channel's answer for an SDK whose fingerprint no published build
/// carries yet (docs/guides/fetch-v1.md §3; public issue #578): when every base
/// answered its own alias 404 (`alias_absent`) and the build the tag names is
/// signed for another fingerprint (`predicate`, the SIGNED predicate, the field
/// [`visible`] keys on), it is `Error::ArtifactUnpublished`, the code a request
/// no build answers gets, naming both fingerprints. Nothing is installed and an
/// install of that build is never reported, because the lookup this SDK opens
/// through would refuse it. `Ok` in every other case: the alias answered, the
/// tag's build is this SDK's own, or the contract has no own fingerprint.
///
/// The expired alias with a usable cache (public issue #581): `cached_own_build`
/// looks up, through the filter open uses, the cache's verified record of this
/// SDK's OWN fingerprint for the request, and returns its build id (empty for
/// a record that names none) or `None` for no record. When there is one the
/// message grows by [`cached_own_suffix`]; the code does not change.
pub fn ahead_of_registry(
    alias_absent: bool,
    predicate: &serde_json::Value,
    cached_own_build: impl FnOnce() -> Option<String>,
) -> Result<(), Error> {
    if !alias_absent || visible(predicate) {
        return Ok(());
    }
    let Some(fingerprint) = active().own_fingerprint else {
        return Ok(());
    };
    let own = fingerprint.strip_prefix("sha256:").unwrap_or(fingerprint);
    let mut message = ahead_message(own, predicate);
    if let Some(build) = cached_own_build() {
        message.push_str(&cached_own_suffix(&build));
    }
    Err(Error::ArtifactUnpublished(message))
}

/// The clause [`ahead_of_registry`] appends when the cache holds an
/// own-fingerprint build: "; a cached build for this fingerprint (build <id>)
/// is still usable by open; upgrade the SDK to get newer builds", the
/// parenthesis dropped when the record names no build.
fn cached_own_suffix(build: &str) -> String {
    let named = if build.is_empty() {
        String::new()
    } else {
        format!(" (build {build})")
    };
    format!(
        "; a cached build for this fingerprint{named} is still usable by open; upgrade the SDK to get newer builds"
    )
}

/// [`ahead_of_registry`]'s message: "no published build for this SDK's
/// fingerprint <own>; newest published on this channel is <fp> (build <id>)",
/// each fingerprint 64 lowercase hex without its `sha256:` prefix, the
/// parenthesis dropped when the predicate names no build, and "unnamed" for a
/// predicate that names no fingerprint.
fn ahead_message(own: &str, predicate: &serde_json::Value) -> String {
    let named = predicate["abi_fingerprint"].as_str().unwrap_or("");
    let theirs = printed::signed_text("abi_fingerprint", named);
    let theirs = if named.is_empty() {
        "unnamed"
    } else {
        theirs.strip_prefix("sha256:").unwrap_or(&theirs)
    };
    let message = format!(
        "no published build for this SDK's fingerprint {own}; newest published on this channel is {theirs}"
    );
    match predicate["build"].as_str().filter(|b| !b.is_empty()) {
        Some(build) => format!("{message} (build {})", printed::signed_text("build", build)),
        None => message,
    }
}

/// The settings already warned about in this process.
static WARNED: Mutex<BTreeSet<String>> = Mutex::new(BTreeSet::new());

/// The one warning for an ignored setting (rule r6: "a dev SDK says so, once
/// and loudly").
pub fn warning_text(setting: &str) -> String {
    format!(
        "chtypes: WARNING: {setting} is set and IGNORED: this is a 2.0.0-dev SDK, which fetches only from \
         {DEV_CHANNEL_BASE} and trusts only the staging key {DEV_KEY_ID} (spec/abi-v2/docs.md, rule r6)"
    )
}

/// Warn, once per process per setting, that a dev SDK ignores `setting`.
pub fn warn_ignored(setting: &str) {
    warn_once(setting, &warning_text(setting));
}

/// Warn, once per process, that the active contract, which honors overrides,
/// does not read the environment variable `name`.
fn warn_not_read(name: &str) {
    let text = constants::TEXT_WARNING_VARIABLE_NOT_READ.replace("{name}", name);
    warn_once(name, &text);
}

/// Print `text` on standard error, once per process for `setting`.
fn warn_once(setting: &str, text: &str) {
    if captured(setting, text) {
        return;
    }
    let mut warned = WARNED.lock().unwrap_or_else(|e| e.into_inner());
    if warned.insert(setting.to_string()) {
        eprintln!("{text}");
    }
}

/// Print `text` on standard error, each time.
pub(super) fn notice(text: &str) {
    if !captured_notice(text) {
        eprintln!("{text}");
    }
}

#[cfg(test)]
fn captured_notice(text: &str) -> bool {
    test_support::capture_notice(text)
}

#[cfg(not(test))]
fn captured_notice(_text: &str) -> bool {
    false
}

#[cfg(test)]
fn captured(setting: &str, text: &str) -> bool {
    test_support::capture(setting, text)
}

#[cfg(not(test))]
fn captured(_setting: &str, _text: &str) -> bool {
    false
}

/// Under a contract with no override, name once each override `options` or the
/// environment sets; it is then ignored by [`bases`], the trust list
/// (`trust.rs`) and [`allow_unsigned`]. Under a contract that honors them, name
/// only the variables it does not read: `CHTYPES_ALLOW_UNSIGNED`, which none
/// reads, since an unsigned artifact is allowed by a call's own option, and
/// `CHTYPES_TRUSTED_KEYS`, which the v1 contract alone does. Any value but the
/// empty one counts for these, a space included.
pub fn warn_overrides(options: &Options) {
    let not_empty = |name: &str| std::env::var_os(name).is_some_and(|v| !v.is_empty());
    let unsigned_set = not_empty(constants::ENV_ALLOW_UNSIGNED_NAME);
    if active().overridable {
        if !active().v1_contract && not_empty(constants::ENV_TRUSTED_KEYS_NAME) {
            warn_not_read(constants::ENV_TRUSTED_KEYS_NAME);
        }
        if unsigned_set {
            warn_not_read(constants::ENV_ALLOW_UNSIGNED_NAME);
        }
        return;
    }
    let env_set = |name: &str| std::env::var(name).is_ok_and(|v| !v.trim().is_empty());
    if options.bases.as_ref().is_some_and(|b| !b.is_empty()) {
        warn_ignored("the bases option");
    }
    if !bases_from_env().is_empty() {
        warn_ignored(constants::ENV_BASES_NAME);
    }
    let keys_given = options.trusted_keys.as_ref().is_some_and(|k| !k.is_empty());
    if keys_given || options.trusted_keys_file.is_some() {
        warn_ignored("the trusted_keys option");
    }
    if env_set(constants::ENV_TRUSTED_KEYS_NAME) {
        warn_ignored(constants::ENV_TRUSTED_KEYS_NAME);
    }
    if options.allow_unsigned {
        warn_ignored("the allow_unsigned option");
    }
    if unsigned_set {
        warn_ignored(constants::ENV_ALLOW_UNSIGNED_NAME);
    }
}

/// The bases a value of `$CHTYPES_ARTIFACTS_URL` names: its parts between the
/// commas, each without the spaces, tabs, carriage returns and line feeds at its
/// ends. A part with nothing left is no base, and a value without a base counts as
/// not set.
fn bases_of(setting: &str) -> Vec<String> {
    setting
        .split(constants::BASE_SEPARATOR)
        .map(|part| part.trim_matches([' ', '\t', '\r', '\n']))
        .filter(|part| !part.is_empty())
        .map(str::to_string)
        .collect()
}

/// [`bases_of`] the variable. A byte that is no UTF-8 stands in its base as a
/// character no address has, so that base is not left out unsaid.
fn bases_from_env() -> Vec<String> {
    std::env::var_os(constants::ENV_BASES_NAME)
        .map(|value| bases_of(&value.to_string_lossy()))
        .unwrap_or_default()
}

/// The ordered base list one call uses: under a contract that honors the
/// override, the options' own when it has any, else those of `$CHTYPES_ARTIFACTS_URL`
/// ([`bases_of`]), else the contract's default; under the dev channel, its one
/// base, always.
pub fn bases(explicit: Option<&[String]>) -> Vec<String> {
    let c = active();
    let default = || c.bases.iter().map(|s| s.to_string()).collect::<Vec<_>>();
    if !c.overridable {
        return default();
    }
    if let Some(list) = explicit.filter(|l| !l.is_empty()) {
        return list.to_vec();
    }
    let named = bases_from_env();
    if named.is_empty() { default() } else { named }
}

/// The keys `$CHTYPES_TRUSTED_KEYS` lists, between its commas: only the v1
/// contract reads it.
pub fn trusted_keys_from_env() -> Vec<String> {
    let value = std::env::var(constants::ENV_TRUSTED_KEYS_NAME).unwrap_or_default();
    value
        .split(constants::BASE_SEPARATOR)
        .map(|key| key.trim().to_string())
        .filter(|key| !key.is_empty())
        .collect()
}

/// Whether one call may take an unsigned artifact: its option, under a contract
/// that honors the override; never under the dev channel. The environment allows
/// nothing under any contract ([`warn_overrides`]).
pub fn allow_unsigned(option: bool) -> bool {
    active().overridable && option
}

/// What the refusal of a build none of whose signatures verifies adds, for a
/// call with `options`: how to take the build unsigned, in parentheses. Empty
/// where that would not help: under a contract that ignores the option, and on a
/// call that writes or updates a lock, which never pins an unsigned build.
pub fn unsigned_hint(options: &Options) -> String {
    if !active().overridable || options.lock_write || options.update {
        return String::new();
    }
    format!(" ({})", constants::TEXT_HINT_ALLOW_UNSIGNED)
}

/// The environment twin of the `offline` option (public issue #528):
/// `CHTYPES_OFFLINE=1` reads the cache only and makes no request. It names no
/// source, so rule r6 holds. Not a generated constant: the generated set is the
/// v1 fetch contract's.
pub const ENV_OFFLINE_NAME: &str = "CHTYPES_OFFLINE";

/// Whether a call is offline: the option, or `CHTYPES_OFFLINE=1`. The option is a
/// plain `bool`, so it can only turn the mode on; the variable is read per call,
/// with the other environment variables.
pub fn offline_mode(option: bool) -> bool {
    option || std::env::var(ENV_OFFLINE_NAME).is_ok_and(|v| v == "1")
}

/// The pinning options `options` sets, if any, by name.
pub fn pinning_requested(options: &Options) -> Vec<&'static str> {
    let mut set = Vec::new();
    if options.frozen {
        set.push("frozen");
    }
    if options.lock_write {
        set.push("lock");
    }
    if options.update {
        set.push("update");
    }
    if options.lock_path.is_some() {
        set.push("a lock path");
    }
    set
}

/// The refusal of every pinning request `options` makes, under a contract that
/// refuses them (the dev channel: rule r6), before anything else is done.
pub fn refuse_pinning(options: &Options) -> Option<String> {
    if active().pinnable {
        return None;
    }
    let set = pinning_requested(options);
    if set.is_empty() {
        return None;
    }
    Some(format!("{PINNING_REFUSED} (requested: {})", set.join(", ")))
}
