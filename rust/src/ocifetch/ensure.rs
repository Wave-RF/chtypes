//! The seam (plan §1.3): `ensure`, `resolve_installed`, `list_installed`,
//! `verify_installed`, `fetch_signed`, and the `Resolved` type they return.
//! This is the only module other crates reach through — `mod.rs` is the
//! whole public surface, everything else here is `pub(crate)`.

use std::path::{Path, PathBuf};

use super::channel;
use super::checked;
use super::constants;
use super::dsse;
use super::entrypolicy::{EntryPolicy, PassedOver};
use super::error::{Error, Result};
use super::faults;
use super::http::{AuthConfig, Client, Clock};
use super::json;
use super::layout::{self, VerifiedRecord};
use super::lock::{self, Lock, LockEntry};
use super::oci::{self, Search, Source, VersionRequest};
use super::printed::{self, Members, shown_digest, shown_member, shown_text, signed};
use super::referrers;
use super::revocation::{self, Found, Lost, Revocation, Subject};
use super::trust::{self, TrustedKey};
use super::unpack;

/// Every digest this module checked, for diagnostics and the lock file.
#[derive(Clone, Debug)]
pub struct Digests {
    pub index: Option<String>,
    pub manifest: String,
    pub layer: String,
    /// The bundle's own layer digest — the signed bytes a trust check
    /// verified (`dsse::verify_bundle`'s input).
    pub bundle: Option<String>,
    /// The referrer manifest that carried the bundle layer above.
    pub bundle_manifest: Option<String>,
}

/// What a refusal names when the library's fields come from a verified
/// statement.
pub(super) const WHAT_SIGNED: &str = "signed predicate";

/// What a refusal names when, under allow-unsigned, the library's fields come
/// from the platform manifest's own config blob, which nothing vouches for.
pub(super) const WHAT_CONFIG: &str = "config blob";

/// The refusal of an unsigned platform manifest with no config blob to read
/// the library's fields from: no config member, an empty digest, or the OCI
/// empty config. The same text in all four bindings.
pub(super) const NO_CONFIG_BLOB: &str =
    "no trusted signature and no config blob to identify the library";

/// A value's text by the config blob's rule (§4, [`shown_text`]), for a pin and
/// the document it disagrees with: a string's contents, or the compact JSON of
/// anything else, with an absent value as `null`.
pub(super) fn shown(value: Option<&serde_json::Value>) -> String {
    match value {
        None => "null".to_string(),
        Some(serde_json::Value::String(s)) => shown_text(s),
        Some(other) => shown_text(&other.to_string()),
    }
}

/// What [`fetch_signed`] returns: the content's bytes, the predicate of the
/// statement that verified them, the digests checked, and the call's
/// warnings.
#[derive(Clone, Debug)]
pub struct SignedArtifact {
    /// The content: the fetched manifest's single layer.
    pub bytes: Vec<u8>,
    /// The verified statement's predicate; `Null` when nothing verified and
    /// allow-unsigned let the fetch go on.
    pub statement: serde_json::Value,
    /// The manifest and layer fetched, and the bundle that verified them
    /// (`bundle` and `bundle_manifest` are `None` when nothing verified).
    pub digests: Digests,
    /// [`constants::TEXT_WARNING_UNSIGNED`] when the content was taken unsigned; empty
    /// when it verified.
    pub warnings: Vec<String>,
}

/// The result of a successful [`ensure`], [`resolve_installed`] or one entry
/// of [`list_installed`] (plan §1.3).
#[derive(Clone, Debug)]
pub struct Resolved {
    pub abi_generation: u32,
    pub platform: String,
    pub request: String,
    pub version: String,
    pub channel: Option<String>,
    pub build: String,
    pub library_path: PathBuf,
    pub dir: PathBuf,
    pub digests: Digests,
    pub predicate: serde_json::Value,
    pub signed_by: String,
    pub source: String,
    /// True when the call downloaded no layer, because the build was already on
    /// the machine: installed, or pre-seeded and unpacked by this call. False
    /// when the call downloaded the layer, even if the build it answers with is
    /// an entry another process put in place meanwhile.
    pub already_installed: bool,
    pub warnings: Vec<String>,
}

/// One entry of [`verify_installed`]'s report. `revocation` is set, and
/// `detail` is its message, when the entry holds a stored revocation that
/// verifies (docs/guides/fetch-v1.md, "Build-level revocation"): `chtypes
/// verify` reports the build as revoked and exits 11.
pub struct VerifyResult {
    pub platform: String,
    pub version: String,
    pub dir: PathBuf,
    pub ok: bool,
    pub detail: String,
    pub revocation: Option<Revocation>,
}

/// Options shared by every entry point. A library caller builds one per
/// call; nothing here is read from `std::env` except where documented. Under
/// the dev channel (channel.rs; spec/abi-v2/docs.md, rule
/// r6), the base, trust and unsigned fields and their variables are ignored
/// with one warning each, and the four pinning fields are refused.
/// `CHTYPES_ALLOW_UNSIGNED` is ignored with one warning under every contract.
pub struct Options {
    /// The platform key (`"linux-arm64"`, …). Defaults to the host platform.
    pub platform: Option<String>,
    /// Base URLs, most-preferred first. Defaults to `$CHTYPES_ARTIFACTS_URL`
    /// (comma-separated) or the contract's default; ignored by the dev channel,
    /// which fetches only from `channel::DEV_CHANNEL_BASE`.
    pub bases: Option<Vec<String>>,
    /// The cache. Defaults to `$CHTYPES_CACHE`, else the contract's default
    /// root; the dev channel uses an explicit cache through its subroot
    /// `<cache>/v2-dev` and defaults to `${XDG_CACHE_HOME:-~/.cache}/chtypes/v2-dev`
    /// (rule r5).
    pub cache_dir: Option<String>,
    /// Read-only system directories, searched after the cache.
    pub system_dirs: Vec<PathBuf>,
    /// Never touch the network; read the cache only.
    pub offline: bool,
    /// Perform no discovery: fetch exactly the lock's pinned digests. Refused
    /// by the dev channel.
    pub frozen: bool,
    /// Where the lock lives. `frozen`/`lock_write` without one is a
    /// configuration error (`SourceIncompatible`). Refused by the dev channel.
    pub lock_path: Option<PathBuf>,
    /// After a successful online resolve, record it in the lock. Refused by
    /// the dev channel.
    pub lock_write: bool,
    /// Re-resolve even if the lock already pins this request. Refused by the
    /// dev channel.
    pub update: bool,
    /// Proceed, with a warning, when no bundle verifies, and use an installed
    /// build whose record names no key this call trusts when nothing trusted
    /// answers. Ignored by the dev channel.
    pub allow_unsigned: bool,
    /// Strict mode (public issue #486): every fault of the cache and of an
    /// existing system dir is `CHTYPES_CACHE_UNUSABLE`, never "not
    /// installed", and never a fall-through to a system dir. `None` reads
    /// `CHTYPES_CACHE_STRICT` (`1` is on), else off.
    pub strict_cache: Option<bool>,
    /// Use a build a verified revocation refuses, with one warning naming the
    /// advisory (docs/guides/fetch-v1.md, "Build-level revocation"). Per call,
    /// never an environment variable; ignored with `lock_write` or `update`.
    pub allow_revoked: bool,
    /// A revocation status that cannot be read is the transport's error rather
    /// than one warning. The check asks the first server that lists a signature
    /// for this build. A mirror that lags behind can miss a newer revocation; list
    /// the registry first if that matters to you.
    pub require_revocation_check: bool,
    /// The trust list: public keys, each `[<algorithm>:]<hex>`; one without an
    /// algorithm is of the channel's. Non-empty REPLACES the channel's default
    /// list; it never appends to it. Ignored by the dev channel, which trusts
    /// only the staging key.
    pub trusted_keys: Option<Vec<String>>,
    /// The command line's `--trusted-keys` file, which is that list too
    /// (`trust.rs`). Ignored, and never opened, by the dev channel.
    pub trusted_keys_file: Option<PathBuf>,
    /// `$CHTYPES_DOWNLOAD_TOKEN` override.
    pub token: Option<String>,
    /// An injected clock, for the conformance suite's exact-sleep assertions.
    pub clock: Option<Box<dyn Clock>>,
    /// Test seam: runs between the read and the rename of this call's
    /// `index.json` update, to play a competing writer
    /// (`before_index_rename_hook`, docs/guides/fetch-v1.md §10).
    pub before_index_rename: Option<Box<dyn Fn()>>,
}

impl Default for Options {
    fn default() -> Self {
        Options {
            platform: None,
            bases: None,
            cache_dir: None,
            system_dirs: channel::active()
                .system_dirs
                .iter()
                .map(PathBuf::from)
                .collect(),
            offline: false,
            frozen: false,
            lock_path: None,
            lock_write: false,
            update: false,
            allow_unsigned: false,
            strict_cache: None,
            allow_revoked: false,
            require_revocation_check: false,
            trusted_keys: None,
            trusted_keys_file: None,
            token: None,
            clock: None,
            before_index_rename: None,
        }
    }
}

/// One call's shared state, which `resolve` and `prune` build the same way.
pub(super) struct Resources {
    pub(super) root: PathBuf,
    pub(super) platform: String,
    pub(super) bases: Vec<String>,
    pub(super) system_dirs: Vec<PathBuf>,
    pub(super) strict: bool,
    pub(super) client: Client,
    pub(super) auth: AuthConfig,
    pub(super) trust: Vec<TrustedKey>,
    /// The option, where the contract honors it ([`channel::allow_unsigned`]).
    pub(super) allow_unsigned: bool,
    /// Offline (the option, or `CHTYPES_OFFLINE=1`): no request is made.
    pub(super) offline: bool,
    /// The override, dropped with `lock_write` or `update`: it never lets a
    /// lock or an update pin a revoked build.
    pub(super) allow_revoked: bool,
    pub(super) require_revocation_check: bool,
}

impl Resources {
    /// Which installed entries this call may use.
    pub(super) fn policy(&self) -> EntryPolicy<'_> {
        EntryPolicy {
            trust: &self.trust,
            allow_unsigned: self.allow_unsigned,
        }
    }

    /// Which entries may answer a request a lock pins: trusted ones alone. A lock
    /// never pins an unsigned build, so allow-unsigned is dropped for the whole
    /// call, the entry another process puts in place during its install included.
    fn pinned_policy(&self) -> EntryPolicy<'_> {
        EntryPolicy {
            allow_unsigned: false,
            ..self.policy()
        }
    }
}

/// The ordered base list one call uses: the options' own, else
/// `$CHTYPES_ARTIFACTS_URL` (comma-separated), else the contract's default;
/// under the dev channel, `channel::DEV_CHANNEL_BASE` alone, always.
pub fn configured_bases(options: &Options) -> Vec<String> {
    channel::bases(options.bases.as_deref())
}

/// One call's shared state. It creates nothing: a lookup is read-only, and
/// only a fetch makes the layout (`ensure`, past its offline branch;
/// docs/guides/fetch-v1.md §6, public issue #486). For a call that judges a
/// signature or a record: its trust list is ready to use ([`trust::for_call`]).
pub(super) fn resources(options: &mut Options) -> Result<Resources> {
    resources_trusting(options, trust::for_call)
}

/// [`resources`] of a call that judges neither ([`trust::listed`]).
fn resources_judging_nothing(options: &mut Options) -> Result<Resources> {
    resources_trusting(options, trust::listed)
}

/// Every refusal of a [`resources`] call, for a command that asks a server
/// something else before its first one.
pub fn check_resources(mut options: Options) -> Result<()> {
    resources(&mut options).map(|_| ())
}

fn resources_trusting(
    options: &mut Options,
    trusted: fn(&Options) -> Result<Vec<TrustedKey>>,
) -> Result<Resources> {
    // The dev channel refuses every pinning request before anything else, the
    // network above all (rule r6), and names each ignored override once.
    if let Some(refusal) = channel::refuse_pinning(options) {
        return Err(Error::InvalidInput(refusal));
    }
    channel::warn_overrides(options);
    // What was asked for, then every address, and only then the cache.
    let platform = options
        .platform
        .clone()
        .unwrap_or_else(default_host_platform);
    checked::asked_platform(&platform)?;
    let (auth, bases) =
        AuthConfig::configured(options.token.as_deref(), &configured_bases(options))?;
    let root = layout::cache_root(options.cache_dir.as_deref())?;
    let clock = options
        .clock
        .take()
        .unwrap_or_else(|| Box::new(super::http::RealClock));
    let client = Client::with_clock(clock);
    let trust = trusted(options)?;
    Ok(Resources {
        root,
        platform,
        bases,
        system_dirs: options.system_dirs.clone(),
        strict: faults::strict_mode(options.strict_cache),
        client,
        auth,
        trust,
        allow_unsigned: channel::allow_unsigned(options.allow_unsigned),
        offline: channel::offline_mode(options.offline),
        allow_revoked: options.allow_revoked && !options.lock_write && !options.update,
        require_revocation_check: options.require_revocation_check,
    })
}

fn default_host_platform() -> String {
    let os = if cfg!(target_os = "macos") {
        "darwin"
    } else {
        "linux"
    };
    let arch = if cfg!(target_arch = "aarch64") {
        "arm64"
    } else {
        "amd64"
    };
    format!("{os}-{arch}")
}

/// `ensure(request, options)`: the full online-or-cached resolve (plan
/// §1.3). On success, the library file exists on disk and every guarantee
/// in §1.3 holds.
pub fn ensure(request: &str, mut options: Options) -> Result<Resolved> {
    let version_request = VersionRequest::parse(request)?;
    let res = resources(&mut options)?;
    let mut resolved = ensure_with(&res, &version_request, request, &options)?;
    resolved.warnings.extend(res.client.take_warnings());
    Ok(resolved)
}

fn ensure_with(
    res: &Resources,
    version_request: &VersionRequest,
    request: &str,
    options: &Options,
) -> Result<Resolved> {
    let lock = match &options.lock_path {
        Some(p) => lock::read(p)?,
        None => None,
    };

    if res.offline {
        let mut resolved = if options.frozen {
            resolve_frozen_offline(res, request, options, lock.as_ref())?
        } else {
            resolve_offline(res, version_request, request, lock.as_ref())?
        };
        // Offline makes no request, so only a stored revocation can refuse it
        // (docs/guides/fetch-v1.md, "Build-level revocation").
        revocation::check_installed_stored(res, &mut resolved)?;
        return Ok(resolved);
    }
    if res.strict {
        // Strict: the cache is checked before anything is fetched into it.
        probe(res)?;
    }
    // A fetch, from here on: the layout is made now, never by a lookup.
    layout::ensure_layout(&res.root)?;

    if options.frozen {
        let lock = lock.ok_or_else(|| {
            Error::ArtifactPinned(format!(
                "--frozen was requested but {} does not exist",
                options
                    .lock_path
                    .as_ref()
                    .map(|p| p.display().to_string())
                    .unwrap_or_else(|| "<no lock path given>".to_string())
            ))
        })?;
        let entry = lock.entry(request, &res.platform).ok_or_else(|| {
            Error::ArtifactPinned(format!(
                "--frozen: the lock does not pin {request} for {}",
                res.platform
            ))
        })?;
        return ensure_frozen(res, request, &res.platform, entry);
    }

    if !options.update {
        if let Some(lock) = &lock {
            if let Some(entry) = lock.entry(request, &res.platform) {
                return ensure_frozen(res, request, &res.platform, entry);
            }
        }
    }

    // A build found installed may be gone when it is checked. It is then fetched
    // like one that was never installed, with every check of its own; a second
    // time is the error.
    let mut resolved = match ensure_online(res, version_request, request, options)? {
        Ok(resolved) => resolved,
        Err(_) => ensure_online(res, version_request, request, options)??,
    };

    // `update` re-resolves every locked request, so under generation 2 it
    // refuses a revoked build on every platform the lock pins
    // (docs/guides/fetch-v1.md, "Build-level revocation").
    if options.update && channel::active().revocation {
        if let Some(existing) = &lock {
            let warnings = check_locked_for_revocation(res, existing)?;
            resolved.warnings.extend(warnings);
        }
    }

    // `update` always rewrites the lock (it exists to refresh a stale
    // entry), even when `lock_write` was not separately requested — plan
    // §6: "update re-resolves every locked request... and rewrites the
    // lock; it never merges a stale entry with a fresh one."
    if options.lock_write || options.update {
        if let Some(path) = &options.lock_path {
            refuse_unsigned_lock(res, options, res.policy().trusts(&resolved.signed_by))?;
            let mut lock = lock.unwrap_or_default();
            if options.lock_write {
                // Plan §6: "Writing a lock for every platform the index
                // offers... downloads and verifies every platform's bundle
                // but fetches the layer only for the host's own platform."
                let (entries, warnings) =
                    lock_entries_for_all_platforms(res, version_request, &resolved)?;
                resolved.warnings.extend(warnings);
                for (platform, entry) in entries {
                    lock.set_entry(request, &platform, entry);
                }
            } else {
                lock.set_entry(
                    request,
                    &res.platform,
                    LockEntry {
                        version: resolved.version.clone(),
                        build: resolved.build.clone(),
                        manifest: resolved.digests.manifest.clone(),
                        layer: resolved.digests.layer.clone(),
                        bundle: resolved.digests.bundle.clone().unwrap_or_default(),
                        // The lock never records the index (§6: informational only).
                        index: None,
                    },
                );
            }
            lock::write(path, &lock)?;
        }
        // A build the call both uses and pins has one warning of a kind.
        each_once(&mut resolved.warnings);
    }

    Ok(resolved)
}

/// The build an online fetch resolved, with what is known of it before its
/// layer is requested.
struct Candidate {
    /// The signed predicate; or, when nothing verified, the config blob, which
    /// nothing vouches for.
    predicate: serde_json::Value,
    /// The key that verified it; empty when nothing did.
    signed_by: String,
    bundle_digest: Option<String>,
    bundle_manifest_digest: Option<String>,
    /// The listing its signature was looked for in, when one was, whether or not
    /// one verified.
    listing: Option<referrers::Listing>,
    /// What the call says of using it, when nothing verified.
    unsigned_warning: Option<String>,
}

impl Candidate {
    /// A build already installed under a key this call trusts. Content at a
    /// digest never changes, so its record answers for it, and its signature is
    /// not looked up again.
    fn of_record(record: &VerifiedRecord) -> Candidate {
        Candidate {
            predicate: record.predicate.clone(),
            signed_by: record.signed_by.clone(),
            bundle_digest: record.bundle_digest.clone(),
            bundle_manifest_digest: record.bundle_manifest_digest.clone(),
            listing: None,
            unsigned_warning: None,
        }
    }

    /// The warning of a build this call takes unsigned names a listing that was
    /// refused in the lookup of its signature.
    fn name_refused_listing(&self, resolved: &mut Resolved) {
        if let Some(warning) = &self.unsigned_warning {
            for w in &mut resolved.warnings {
                if w == constants::TEXT_WARNING_UNSIGNED {
                    w.clone_from(warning);
                }
            }
        }
    }

    /// A build this call has to judge: its signature is looked up, and its
    /// predicate checked against the request. With allow-unsigned, and only
    /// when every part of the lookup was answered and nothing verified, its
    /// config blob stands in for the predicate, checked the same way.
    fn look_up(
        res: &Resources,
        source: &Source<'_>,
        manifest_digest: &str,
        manifest: &oci::Manifest,
        version_request: &VersionRequest,
        request: &str,
        options: &Options,
    ) -> Result<Candidate> {
        let referrers::Lookup { signature, listing } =
            referrers::artifact_statement(source, manifest_digest, &res.trust, res.allow_unsigned)?;
        match signature {
            Ok(stmt) => {
                check_artifact_statement(&stmt, &manifest.layers[0].digest)?;
                validate_predicate(&stmt.predicate, &res.platform, Some(version_request))?;
                // The shared field check, right after the statement is
                // validated (a config blob already passed it in
                // `unsigned_config`), and before anything else: the registry
                // check, revocation, the monotonic rule and the layer.
                library_fields(&stmt.predicate, WHAT_SIGNED)?;
                Ok(Candidate {
                    predicate: stmt.predicate,
                    signed_by: stmt.signed_by,
                    bundle_digest: Some(stmt.bundle_layer_digest),
                    bundle_manifest_digest: Some(stmt.bundle_manifest_digest),
                    listing: Some(listing),
                    unsigned_warning: None,
                })
            }
            Err(unverified) if res.allow_unsigned => Ok(Candidate {
                predicate: unsigned_config(source, manifest, &res.platform, version_request)?,
                signed_by: String::new(),
                bundle_digest: None,
                bundle_manifest_digest: None,
                listing: Some(listing),
                unsigned_warning: Some(unverified.warning()),
            }),
            Err(unverified) => {
                let layer = &manifest.layers[0].digest;
                let platform = &res.platform;
                let sub = Subject::of_statement(None, manifest_digest, layer, platform, request);
                revocation::refuse_if_revoked(res, source, &sub, &listing)?;
                Err(unverified.refusal(&channel::unsigned_hint(options)))
            }
        }
    }
}

/// A lock never pins a build this call does not trust: with allow-unsigned, a
/// `lock_write` or `update` whose host build is one is refused, with the text
/// all four bindings share. Asked before the layer is requested, and again of
/// the build actually returned before the lock is written.
fn refuse_unsigned_lock(res: &Resources, options: &Options, trusted: bool) -> Result<()> {
    let writes_lock = (options.lock_write || options.update) && options.lock_path.is_some();
    if trusted || !writes_lock {
        return Ok(());
    }
    Err(Error::ArtifactUntrusted(format!(
        "--lock: no trusted signature covers the build for {}, and a lock never pins an unsigned build",
        res.platform
    )))
}

fn ensure_online(
    res: &Resources,
    version_request: &VersionRequest,
    request: &str,
    options: &Options,
) -> Result<std::result::Result<Resolved, Lost>> {
    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: super::http::Budget::default(),
    };
    let (fetched_index, alias_absent) = oci::fetch_by_request(&source, version_request)?;
    let index = oci::parse_index(&fetched_index.bytes, &format!("index for {request:?}"))?;
    let descriptor = oci::select_platform(&index, &res.platform)?;

    let fetched_manifest = oci::fetch_platform_manifest(&source, &descriptor.digest)?;
    let manifest = &fetched_manifest.manifest;
    let layer = &manifest.layers[0];

    // What is installed at this manifest already, and whether this call trusts
    // it. A trusted install is the candidate itself. Any other counts as not
    // installed until its signature has been looked for, as for a first
    // install: one that verifies replaces it, and only when none does may
    // allow-unsigned serve it.
    let policy = res.policy();
    let installed = installed_record(&layout::unpacked_dir(&res.root, &descriptor.digest)?)?;
    let candidate = match installed
        .as_ref()
        .filter(|record| policy.trusts(&record.signed_by))
    {
        Some(record) => Candidate::of_record(record),
        None => Candidate::look_up(
            res,
            &source,
            &descriptor.digest,
            manifest,
            version_request,
            request,
            options,
        )?,
    };
    let predicate = &candidate.predicate;
    // An empty `signed_by` means nothing verified: the predicate is the config
    // blob's, which nothing vouches for.
    let signed = !candidate.signed_by.is_empty();
    let already = installed
        .as_ref()
        .is_some_and(|record| policy.keeps(record, &descriptor.digest, signed));

    if signed {
        // An SDK ahead of the registry (public issue #578): the alias for its
        // own fingerprint answered 404 on every base, and the tag's build is
        // signed for another. Refused from the signed statement, before the
        // install of that build is reported and before the layer is requested,
        // so nothing is downloaded or installed.
        channel::ahead_of_registry(alias_absent, predicate, || {
            cached_own_build(
                &res.root,
                &res.system_dirs,
                version_request,
                &res.platform,
                policy,
            )
        })?;
    }

    // A revocation of the candidate refuses it before the monotonic rule and
    // before its layer is requested: a revoked build is never downloaded. One
    // stored in any directory this call searches is read first, with no
    // request; otherwise the trust listing just read names the candidates, at
    // no extra listing request. With the override, the build is installed, and
    // the revocation the listing named is stored beside it. A build that is
    // already installed is checked below instead, by the installed-build check,
    // which follows the memo and its own budget. An unsigned candidate is checked
    // the same way, by its digests alone.
    let mut warnings: Vec<String> = Vec::new();
    let mut pending: Option<Found> = None;
    if !already && channel::active().revocation {
        let sub = Subject::of_statement(
            signed.then_some(predicate),
            &descriptor.digest,
            &layer.digest,
            &res.platform,
            request,
        );
        let (stored, decided) = revocation::check_stored(res, &sub)?;
        warnings.extend(stored);
        if let Some(listing) = candidate.listing.as_ref().filter(|_| !decided) {
            let out = revocation::check_read_listing(&source, &res.trust, &sub, listing)?;
            warnings.extend(revocation::settle(res, &sub, &out, false)?);
            pending = out.verified;
        }
    }

    // Monotonicity (docs/guides/fetch-v1.md §9, `monotonic-warning`): a
    // HIGHER build within the request, already installed and at least as
    // trusted as the candidate, is kept in place of what the source now offers,
    // with a warning, whether or not the offered build is installed too.
    // Decided as soon as the candidate's own version/build are known and before
    // its layer is fetched — there is no point downloading bytes this call is
    // about to discard.
    if let Some((dir, record)) =
        newer_installed(res, version_request, &descriptor.digest, predicate, signed)?
    {
        refuse_unsigned_lock(res, options, policy.trusts(&record.signed_by))?;
        warnings.push(format!(
            "chtypes: a newer build is already installed locally ({} build {}, monotonic check) than the source just resolved ({} build {}) — keeping the existing install",
            record.version,
            printed::of_build(!record.signed_by.is_empty(), "build", &record.build),
            printed::of_build(
                signed,
                "clickhouse_version",
                predicate["clickhouse_version"].as_str().unwrap_or("?")
            ),
            printed::of_build(signed, "build", predicate["build"].as_str().unwrap_or("?"))
        ));
        let mut resolved = policy.admit(record_to_resolved(
            request,
            &res.platform,
            &dir,
            record,
            "cache",
            true,
        ))?;
        candidate.name_refused_listing(&mut resolved);
        resolved.warnings.extend(warnings);
        // A build used without a download is checked for a revocation
        // (docs/guides/fetch-v1.md, "Build-level revocation").
        return check_used_installed(res, resolved);
    }
    refuse_unsigned_lock(res, options, signed)?;

    // What answers, and whether this call put it there. Its record is read after
    // the install, because another installer of the same build may have written
    // it: it is never the one this call was about to write.
    let placed = if let Some(record) = installed.filter(|_| already) {
        layout::Placed {
            dir: layout::unpacked_dir(&res.root, &descriptor.digest)?,
            record,
            theirs: true,
        }
    } else {
        let what = if signed { WHAT_SIGNED } else { WHAT_CONFIG };
        let (library_sha256, library_bytes, library_name) = library_fields(predicate, what)?;
        let fetched_layer =
            oci::fetch_described(&source, layer, constants::MAX_UNPACKED_BYTES, "the layer")?;
        let decompressed = unpack::decompress_zstd(&fetched_layer.bytes)?;
        let record = VerifiedRecord {
            platform: res.platform.clone(),
            version: predicate["clickhouse_version"]
                .as_str()
                .unwrap_or("")
                .to_string(),
            build: predicate["build"].as_str().unwrap_or("").to_string(),
            channel: predicate["channel"].as_str().map(str::to_string),
            index_digest: Some(format!("sha256:{}", oci::sha256_hex(&fetched_index.bytes))),
            manifest_digest: descriptor.digest.clone(),
            layer_digest: layer.digest.clone(),
            bundle_digest: candidate.bundle_digest.clone(),
            bundle_manifest_digest: candidate.bundle_manifest_digest.clone(),
            signed_by: candidate.signed_by.clone(),
            library: library_name.clone(),
            library_sha256: library_sha256.clone(),
            library_bytes,
            predicate: predicate.clone(),
        };
        layout::install_until_usable(
            &res.root,
            &descriptor.digest,
            &|existing| policy.keeps(existing, &descriptor.digest, signed),
            &|placed| policy.answers(placed, &descriptor.digest),
            |tmp| {
                let files = unpack::unpack_tar(&decompressed, tmp, &layer.digest)?;
                verify_unpacked_library(
                    tmp,
                    &files,
                    &library_name,
                    &library_sha256,
                    library_bytes,
                    what,
                )?;
                layout::write_atomic(
                    &tmp.join(constants::CACHE_VERIFIED_RECORD),
                    &record.to_json_bytes()?,
                )
            },
        )?
    };

    // Keep the OCI layout's own view in step (oras interop): the platform
    // manifest as a blob and an `index.json` entry, merged by a
    // read-check-rename loop so a concurrent writer is never clobbered.
    layout::put_blob(&res.root, &descriptor.digest, &fetched_manifest.bytes)?;
    let platform = constants::PLATFORMS.iter().find(|p| p.key == res.platform);
    layout::record_in_index(
        &res.root,
        &descriptor.digest,
        fetched_manifest.bytes.len() as u64,
        constants::MEDIA_TYPE_MANIFEST,
        platform.map(|p| (p.os, p.architecture)),
        options.before_index_rename.as_deref(),
    )?;
    let mut resolved = policy.admit(record_to_resolved(
        request,
        &res.platform,
        &placed.dir,
        placed.record,
        &fetched_manifest.base,
        already,
    ))?;
    // The manifest and layer this call resolved, which the entry is named by.
    resolved.digests.manifest.clone_from(&descriptor.digest);
    resolved.digests.layer.clone_from(&layer.digest);
    candidate.name_refused_listing(&mut resolved);
    resolved.warnings.extend(warnings);
    revocation::store_pending(res, &resolved, pending.as_ref());
    if placed.theirs {
        return check_used_installed(res, resolved);
    }
    Ok(Ok(resolved))
}

/// The installed-build revocation check of a build an `ensure` answers with and
/// did not install itself; its warnings join `resolved`'s, each once.
fn check_used_installed(
    res: &Resources,
    mut resolved: Resolved,
) -> Result<std::result::Result<Resolved, Lost>> {
    Ok(
        revocation::check_installed_once(res, &resolved)?.map(|warnings| {
            resolved.warnings.extend(warnings);
            each_once(&mut resolved.warnings);
            resolved
        }),
    )
}

/// Drops a warning that repeats an earlier one: a build this call checked before
/// its install, and again because another installer's copy is the one in place,
/// may give the same one twice.
fn each_once(warnings: &mut Vec<String>) {
    let mut seen = std::collections::HashSet::new();
    warnings.retain(|w| seen.insert(w.clone()));
}

/// The lock entries of every platform, and the warnings of the revocation checks.
type LockEntries = (Vec<(String, LockEntry)>, Vec<String>);

/// `lock_write`'s "every platform the index offers" rule (plan §6): the
/// host's own platform reuses `host_resolved` (already fetched and
/// verified, no extra request); every other platform has its manifest
/// fetched by digest and its signature verified — but never its layer, so
/// `lock-write-all-platforms`'s "zero layer GETs for non-host platforms"
/// holds.
fn lock_entries_for_all_platforms(
    res: &Resources,
    version_request: &VersionRequest,
    host_resolved: &Resolved,
) -> Result<LockEntries> {
    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: super::http::Budget::default(),
    };
    let (fetched_index, _alias_absent) = oci::fetch_by_request(&source, version_request)?;
    let index = oci::parse_index(&fetched_index.bytes, "index")?;

    let mut out = Vec::new();
    let mut warnings = Vec::new();
    for d in &index.manifests {
        let Some(p) = &d.platform else { continue };
        let Some(platform) = constants::PLATFORMS
            .iter()
            .find(|pl| pl.os == p.os && pl.architecture == p.architecture)
        else {
            continue;
        };
        if platform.key == res.platform {
            out.push((
                platform.key.to_string(),
                LockEntry {
                    version: host_resolved.version.clone(),
                    build: host_resolved.build.clone(),
                    manifest: host_resolved.digests.manifest.clone(),
                    layer: host_resolved.digests.layer.clone(),
                    bundle: host_resolved.digests.bundle.clone().unwrap_or_default(),
                    index: None,
                },
            ));
            continue;
        }
        let manifest_fetched = oci::fetch_platform_manifest(&source, &d.digest)?;
        let manifest = &manifest_fetched.manifest;
        let layer = &manifest.layers[0];
        let referrers::Lookup { signature, listing } =
            referrers::artifact_statement(&source, &d.digest, &res.trust, res.allow_unsigned)?;
        let stmt = signature.map_err(|unverified| unverified.refusal(""))?;
        check_artifact_statement(&stmt, &layer.digest)?;
        // Under generation 2 a revoked build on any platform the lock would pin
        // refuses the call, whatever the override says (it is dropped for a
        // lock): the candidates come from the trust listing just read.
        warnings.extend(revocation_of_locked_platform(
            res,
            &source,
            &listing,
            &stmt.predicate,
            &d.digest,
            &layer.digest,
            platform.key,
            &host_resolved.request,
        )?);
        out.push((
            platform.key.to_string(),
            LockEntry {
                version: stmt.predicate["clickhouse_version"]
                    .as_str()
                    .unwrap_or("")
                    .to_string(),
                build: stmt.predicate["build"].as_str().unwrap_or("").to_string(),
                manifest: d.digest.clone(),
                layer: layer.digest.clone(),
                bundle: stmt.bundle_layer_digest.clone(),
                index: None,
            },
        ));
    }
    Ok((out, warnings))
}

/// The revocation check of one platform a lock or an update pins, from the
/// trust listing already read for it: a revoked build is refused
/// (`revocation_of_locked_platform` is a no-op under the v1 contract).
#[allow(clippy::too_many_arguments)]
fn revocation_of_locked_platform(
    res: &Resources,
    source: &Source<'_>,
    listing: &referrers::Listing,
    predicate: &serde_json::Value,
    manifest: &str,
    layer: &str,
    platform: &str,
    request: &str,
) -> Result<Vec<String>> {
    if !channel::active().revocation {
        return Ok(Vec::new());
    }
    let sub = Subject::of_statement(Some(predicate), manifest, layer, platform, request);
    let out = revocation::check_read_listing(source, &res.trust, &sub, listing)?;
    revocation::settle(res, &sub, &out, false)
}

/// `update`'s revocation check: every (request, platform) pair the lock pins is
/// re-resolved and refused when its build is revoked, as `update` re-resolves
/// every locked request (docs/guides/fetch-v1.md §6).
fn check_locked_for_revocation(res: &Resources, existing: &Lock) -> Result<Vec<String>> {
    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: super::http::Budget::default(),
    };
    let mut warnings = Vec::new();
    for (spelling, by_platform) in &existing.requests {
        let version_request = VersionRequest::parse(spelling)?;
        let (fetched_index, _alias_absent) = oci::fetch_by_request(&source, &version_request)?;
        let index = oci::parse_index(&fetched_index.bytes, &format!("index for {spelling:?}"))?;
        for platform_key in by_platform.keys() {
            let Some(platform) = constants::PLATFORMS.iter().find(|p| p.key == platform_key) else {
                continue;
            };
            let descriptor = oci::select_platform(&index, platform.key)?;
            let fetched_manifest = oci::fetch_platform_manifest(&source, &descriptor.digest)?;
            let manifest = &fetched_manifest.manifest;
            let layer = &manifest.layers[0];
            let referrers::Lookup { signature, listing } = referrers::artifact_statement(
                &source,
                &descriptor.digest,
                &res.trust,
                res.allow_unsigned,
            )?;
            let stmt = signature.map_err(|unverified| unverified.refusal(""))?;
            check_artifact_statement(&stmt, &layer.digest)?;
            warnings.extend(revocation_of_locked_platform(
                res,
                &source,
                &listing,
                &stmt.predicate,
                &descriptor.digest,
                &layer.digest,
                platform.key,
                spelling,
            )?);
        }
    }
    Ok(warnings)
}

/// Fetches exactly what a lock pins: `--frozen`, and an [`ensure`] whose lock
/// pins the request. The pinned bundle must verify under a key this call trusts,
/// with allow-unsigned or without. A build found installed that is gone once it is
/// checked is fetched like one that was never installed, by the same pin; a second
/// time is the error.
fn ensure_frozen(
    res: &Resources,
    request: &str,
    platform: &str,
    entry: &LockEntry,
) -> Result<Resolved> {
    match ensure_pinned(res, request, platform, entry)? {
        Ok(resolved) => Ok(resolved),
        Err(_) => Ok(ensure_pinned(res, request, platform, entry)??),
    }
}

/// `resolved`, a pinned build this call did not install itself, once it has been
/// checked for a revocation and while its record is there and trusted.
fn check_used_pinned(
    res: &Resources,
    mut resolved: Resolved,
) -> Result<std::result::Result<Resolved, Lost>> {
    revocation::check_frozen_installed(res, &mut resolved)?;
    each_once(&mut resolved.warnings);
    let there = layout::read_verified_again(&resolved.dir)?.is_some_and(|record| {
        record.manifest_digest == resolved.digests.manifest
            && res.pinned_policy().trusts(&record.signed_by)
    });
    Ok(if there {
        Ok(resolved)
    } else {
        Err(Lost::of(&resolved))
    })
}

fn ensure_pinned(
    res: &Resources,
    request: &str,
    platform: &str,
    entry: &LockEntry,
) -> Result<std::result::Result<Resolved, Lost>> {
    let policy = res.pinned_policy();
    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: super::http::Budget::default(),
    };
    // A build already installed under exactly the pinned manifest, layer and
    // bundle digests is used as it is: zero requests (docs/guides/fetch-v1.md
    // §6; public issues #414 and #487). One this call does not trust counts as
    // not installed, whatever the call allows: the pinned bundle is fetched and
    // verified as on a first install.
    if let Pinned::Found(resolved) = lookup_by_pin(res, request, entry)? {
        // Under generation 2, the one listing a warm `--frozen` fetch makes
        // (docs/guides/fetch-v1.md §6, "Build-level revocation").
        return check_used_pinned(res, *resolved);
    }

    let fetched_manifest = oci::fetch_platform_manifest(&source, &entry.manifest)?;
    let manifest = &fetched_manifest.manifest;
    let layer = &manifest.layers[0];
    if layer.digest != entry.layer {
        return Err(Error::ArtifactCorrupt(format!(
            "frozen manifest's layer {} does not match the lock's {}",
            shown_digest(&layer.digest),
            shown_digest(&entry.layer)
        )));
    }

    // `--frozen` performs NO discovery (docs/guides/fetch-v1.md §6): the
    // signature bundle is fetched by the digest the lock pins, never found
    // through the referrers API or the fallback tag.
    let version_request = VersionRequest::parse(request)?;
    let bundle = oci::fetch_blob_by_digest(
        &source,
        &entry.bundle,
        constants::BUNDLE_MAX_BYTES,
        Search::Signature,
    )?;
    let stmt = match dsse::verify_bundle(&bundle.bytes, &res.trust, constants::STATEMENT_TYPE) {
        Ok(stmt) => stmt,
        Err(Error::ArtifactUntrusted(_)) => {
            return Err(Error::ArtifactUntrusted(
                constants::TEXT_PINNED_BUNDLE_NOT_VERIFIED.to_string(),
            ));
        }
        Err(e) => return Err(e),
    };
    check_artifact_statement(&stmt, &layer.digest)?;
    validate_predicate(&stmt.predicate, platform, Some(&version_request))?;
    let predicate = stmt.predicate;
    // The shared field check, right after the statement is validated: before the
    // pin is compared, before revocation and before the layer is requested, in
    // every binding.
    let (library_sha256, library_bytes, library_name) = library_fields(&predicate, WHAT_SIGNED)?;
    // The lock pins a version and a build as well as digests: a predicate that
    // names others is refused, never installed under the pin's names.
    check_pin(&predicate, entry)?;

    // The bundle, then (generation 2) a revocation stored in any directory this
    // call searches, then the one revocation listing, and only then the layer,
    // so a revoked pin is never downloaded.
    let mut warnings: Vec<String> = Vec::new();
    let mut pending: Option<Found> = None;
    if channel::active().revocation {
        let sub = Subject::of_statement(
            Some(&predicate),
            &entry.manifest,
            &layer.digest,
            platform,
            request,
        );
        let (stored, decided) = revocation::check_stored(res, &sub)?;
        warnings.extend(stored);
        if !decided {
            let out = revocation::check_listing(&source, &res.trust, &sub)?;
            warnings.extend(revocation::settle(res, &sub, &out, false)?);
            pending = out.verified;
        }
    }

    let fetched_layer =
        oci::fetch_described(&source, layer, constants::MAX_UNPACKED_BYTES, "the layer")?;
    let decompressed = unpack::decompress_zstd(&fetched_layer.bytes)?;
    // The record takes its version, build and bundle from what was verified,
    // never from the pin: the pin's version and build were only compared above.
    let record = VerifiedRecord {
        platform: platform.to_string(),
        version: predicate["clickhouse_version"]
            .as_str()
            .unwrap_or("")
            .to_string(),
        build: predicate["build"].as_str().unwrap_or("").to_string(),
        channel: predicate["channel"].as_str().map(str::to_string),
        index_digest: entry.index.clone(),
        manifest_digest: entry.manifest.clone(),
        layer_digest: layer.digest.clone(),
        bundle_digest: Some(format!("sha256:{}", oci::sha256_hex(&bundle.bytes))),
        // `--frozen` fetches the bundle by its digest, never its referrer.
        bundle_manifest_digest: None,
        signed_by: stmt.signed_by,
        library: library_name.clone(),
        library_sha256: library_sha256.clone(),
        library_bytes,
        predicate,
    };
    let placed = layout::install_until_usable(
        &res.root,
        &entry.manifest,
        &|existing| policy.keeps(existing, &entry.manifest, true),
        &|placed| policy.answers(placed, &entry.manifest),
        |tmp| {
            let files = unpack::unpack_tar(&decompressed, tmp, &layer.digest)?;
            verify_unpacked_library(
                tmp,
                &files,
                &library_name,
                &library_sha256,
                library_bytes,
                WHAT_SIGNED,
            )?;
            layout::write_atomic(
                &tmp.join(constants::CACHE_VERIFIED_RECORD),
                &record.to_json_bytes()?,
            )
        },
    )?;

    // As for a fetch: the answer is the record on disk now.
    let resolved = policy.admit(Resolved {
        warnings,
        ..record_to_resolved(
            request,
            platform,
            &placed.dir,
            placed.record,
            &fetched_manifest.base,
            false,
        )
    })?;
    revocation::store_pending(res, &resolved, pending.as_ref());
    if placed.theirs {
        // A build used without a download, like one found installed above.
        return check_used_pinned(res, resolved);
    }
    Ok(Ok(resolved))
}

/// What the installed entries under a lock entry's manifest answer.
enum Pinned {
    /// An entry this call trusts, which agrees with the pin.
    Found(Box<Resolved>),
    /// No such entry, and one this call trusts that disagrees with the pin.
    Disagrees,
    /// Only entries this call does not trust.
    PassedOver(PassedOver),
    /// Nothing is installed under the pinned manifest.
    Missing,
}

/// The installed build a lock entry pins, with no network: an unpacked
/// directory named by the pinned manifest digest, in the cache or a system
/// directory, whose `verified.json` is for this platform and records exactly
/// the pinned manifest, layer and bundle digests. Trust comes first and the pin
/// second, over every directory searched: an entry this call does not trust
/// never hides a trusted one further on, never counts as disagreeing, and never
/// answers, with allow-unsigned or without.
fn lookup_by_pin(res: &Resources, request: &str, entry: &LockEntry) -> Result<Pinned> {
    let policy = res.pinned_policy();
    let mut disagrees = false;
    let mut passed = PassedOver::default();
    for (i, root) in layout::search_roots(&res.root, &res.system_dirs)
        .iter()
        .enumerate()
    {
        let dir = layout::unpacked_dir(root, &entry.manifest)?;
        let Some(record) = layout::read_own(&dir)? else {
            continue;
        };
        if !policy.trusts(&record.signed_by) {
            passed.note(&record.signed_by);
            continue;
        }
        if record.platform == res.platform
            && record.manifest_digest == entry.manifest
            && record.layer_digest == entry.layer
            && record.bundle_digest.as_deref() == Some(entry.bundle.as_str())
            && dir.join(&record.library).is_file()
        {
            let source = if i == 0 {
                "cache".to_string()
            } else {
                format!("system:{}", root.display())
            };
            let found = record_to_resolved(request, &res.platform, &dir, record, &source, true);
            return Ok(Pinned::Found(Box::new(found)));
        }
        disagrees = true;
    }
    Ok(if disagrees {
        Pinned::Disagrees
    } else if passed.any() {
        Pinned::PassedOver(passed)
    } else {
        Pinned::Missing
    })
}

/// `--frozen --offline`: verify the installed build against the lock with
/// zero network. No lock, no entry for the request, or an installed record
/// that does not match the pin is `CHTYPES_ARTIFACT_PINNED`; a pinned build
/// installed only as an entry this call does not trust is
/// `CHTYPES_ARTIFACT_UNTRUSTED`, and one that is not installed is
/// `CHTYPES_ARTIFACT_MISSING`.
fn resolve_frozen_offline(
    res: &Resources,
    request: &str,
    options: &Options,
    lock: Option<&Lock>,
) -> Result<Resolved> {
    let warnings = probe(res)?;
    let lock = lock.ok_or_else(|| {
        Error::ArtifactPinned(format!(
            "--frozen was requested but {} does not exist",
            options
                .lock_path
                .as_ref()
                .map(|p| p.display().to_string())
                .unwrap_or_else(|| "<no lock path given>".to_string())
        ))
    })?;
    let entry = lock.entry(request, &res.platform).ok_or_else(|| {
        Error::ArtifactPinned(format!(
            "--frozen: the lock does not pin {request} for {}",
            res.platform
        ))
    })?;
    match lookup_by_pin(res, request, entry)? {
        Pinned::Found(resolved) => Ok(after(warnings, *resolved)),
        Pinned::PassedOver(passed) => Err(passed.refusal(request, &res.platform)),
        Pinned::Disagrees => Err(Error::ArtifactPinned(format!(
            "--frozen --offline: the installed build for {request} ({}) does not match the lock's pin {}",
            res.platform,
            shown_digest(&entry.manifest)
        ))),
        Pinned::Missing => Err(Error::ArtifactMissing(with_notes(
            &format!(
                "--frozen --offline: the build the lock pins ({}) is not installed for {request} ({})",
                shown_digest(&entry.manifest),
                res.platform
            ),
            &notes_for(res),
        ))),
    }
}

/// `resolved` with `earlier`, the warnings of what ran before it, first.
fn after(mut earlier: Vec<String>, mut resolved: Resolved) -> Resolved {
    earlier.append(&mut resolved.warnings);
    resolved.warnings = earlier;
    resolved
}

fn resolve_offline(
    res: &Resources,
    version_request: &VersionRequest,
    request: &str,
    lock: Option<&Lock>,
) -> Result<Resolved> {
    let warnings = probe(res)?;
    if let Some(entry) = lock.and_then(|lock| lock.entry(request, &res.platform)) {
        return resolve_offline_pinned(res, request, entry);
    }
    let lookup = find_installed(
        &res.root,
        &res.system_dirs,
        version_request,
        &res.platform,
        res.policy(),
    )?;
    if let Some((dir, record, source)) = lookup.found {
        let found = record_to_resolved(request, &res.platform, &dir, record, &source, true);
        return Ok(after(warnings, res.policy().admit(found)?));
    }
    if lookup.passed.any() {
        return Err(lookup.passed.refusal(request, &res.platform));
    }
    Err(Error::ArtifactMissing(with_notes(
        &format!(
            "--offline: nothing installed satisfies {request} for {}",
            res.platform
        ),
        &notes_for(res),
    )))
}

/// An offline request a lock pins: the installed build under the pin
/// ([`lookup_by_pin`]), else the pinned manifest from the cache's own blobs.
/// The lock already says exactly which manifest, so a build that is not
/// unpacked yet needs no search of the layout's entries (`offline-frozen`).
/// The blobs answer only under a signature this call trusts, so an unsigned
/// build never answers a pin.
fn resolve_offline_pinned(res: &Resources, request: &str, entry: &LockEntry) -> Result<Resolved> {
    let from_blobs = || {
        install_from_local_blobs(
            &res.root,
            &res.root,
            &entry.manifest,
            &res.platform,
            &res.trust,
        )
    };
    let disagrees = || {
        Error::ArtifactPinned(format!(
            "--offline: the installed build for {request} ({}) does not match the lock's pin {}",
            res.platform,
            shown_digest(&entry.manifest)
        ))
    };
    let passed = match lookup_by_pin(res, request, entry)? {
        Pinned::Found(resolved) => return Ok(*resolved),
        Pinned::Disagrees => return Err(disagrees()),
        Pinned::PassedOver(passed) => passed,
        Pinned::Missing => PassedOver::default(),
    };
    // Nothing this call trusts is installed under the pin: the cache's blobs
    // may still hold the build with its signature.
    match from_blobs() {
        Err(e) if passed.any() && !e.is_cannot_verify() => {
            Err(passed.refusal(request, &res.platform))
        }
        Err(e) => Err(e),
        Ok(_) => match lookup_by_pin(res, request, entry)? {
            Pinned::Found(resolved) => Ok(*resolved),
            Pinned::PassedOver(passed) => Err(passed.refusal(request, &res.platform)),
            Pinned::Disagrees | Pinned::Missing => Err(disagrees()),
        },
    }
}

/// The cache and its system dirs, checked the way `res`'s mode asks: the
/// default mode's warnings, or strict mode's `CHTYPES_CACHE_UNUSABLE`.
pub(super) fn probe(res: &Resources) -> Result<Vec<String>> {
    probe_as(res, res.strict)
}

fn probe_as(res: &Resources, strict: bool) -> Result<Vec<String>> {
    let owned = layout::search_roots(&res.root, &res.system_dirs);
    let roots: Vec<&Path> = owned.iter().map(PathBuf::as_path).collect();
    faults::probe_roots(&roots, strict)
}

/// Refuses a download token or a base that no call can use, as every call that
/// reads its options does: for the one command that asks nothing else of them.
pub fn check_source(options: &Options) -> Result<()> {
    AuthConfig::configured(options.token.as_deref(), &configured_bases(options)).map(|_| ())
}

/// Every directory a lookup with `options` reads, in the order it reads them:
/// the cache root, then each system directory (docs/guides/fetch-v1.md §1, one
/// root order). It creates and reads nothing (public issue #530).
pub fn search_dirs(options: &Options) -> Result<Vec<PathBuf>> {
    let root = layout::cache_root(options.cache_dir.as_deref())?;
    Ok(layout::search_roots(&root, &options.system_dirs))
}

/// Check the cache `options` names, and its system dirs, by the mode
/// `options` asks for (public issue #486). `chtypes where --strict` is this
/// check.
pub fn probe_cache(mut options: Options) -> Result<Vec<String>> {
    let res = resources_judging_nothing(&mut options)?;
    probe(&res)
}

/// What a `CHTYPES_ARTIFACT_MISSING` answer from the cache `options` names
/// adds to its message, each a complete sentence: the 0.x hint when the cache
/// is a 0.x registry directory (docs/guides/fetch-v1.md, "Upgrading from 0.x";
/// public issue #486). The registry's own MISSING adds the same notes as the
/// offline fetch's.
pub fn missing_notes(options: &Options) -> Vec<String> {
    let Ok(root) = layout::cache_root(options.cache_dir.as_deref()) else {
        return Vec::new();
    };
    let owned = layout::search_roots(&root, &options.system_dirs);
    let roots: Vec<&Path> = owned.iter().map(PathBuf::as_path).collect();
    let mut notes = faults::probe_roots(&roots, false).unwrap_or_default();
    notes.extend(layout::zero_x_hint(&root));
    notes
}

pub(super) fn notes_for(res: &Resources) -> Vec<String> {
    let mut notes = probe_as(res, false).unwrap_or_default();
    notes.extend(layout::zero_x_hint(&res.root));
    notes
}

/// `message` with `notes`, each a complete sentence, appended.
pub fn with_notes(message: &str, notes: &[String]) -> String {
    if notes.is_empty() {
        message.to_string()
    } else {
        format!("{message}. {}", notes.join(" "))
    }
}

/// The build id of the cached record of this SDK's OWN fingerprint an open of
/// the request would use (`find_installed`'s filter and order: a trusted one
/// first, then the newest), empty when it names none, or `None` when the cache
/// holds no such record (public issue #581).
pub(super) fn cached_own_build(
    root: &Path,
    system_dirs: &[PathBuf],
    version_request: &VersionRequest,
    platform: &str,
    policy: EntryPolicy<'_>,
) -> Option<String> {
    let mut best: Option<VerifiedRecord> = None;
    let dirs = std::iter::once(root).chain(system_dirs.iter().map(PathBuf::as_path));
    for dir in dirs {
        for (_, record) in layout::list_own(dir).unwrap_or_default() {
            if record.platform != platform
                || !version_request.matches(&record.version)
                || !channel::visible(&record.predicate)
                || !policy.serves(&record.signed_by)
            {
                continue;
            }
            let rank = |r: &VerifiedRecord| {
                (
                    policy.trusts(&r.signed_by),
                    version_key(&r.version),
                    build_key(&r.build).to_string(),
                )
            };
            if best.as_ref().is_none_or(|b| rank(&record) > rank(b)) {
                best = Some(record);
            }
        }
    }
    best.map(|r| r.build)
}

/// `resolve_installed(request, platform, options)`: never touches the
/// network (plan §1.3) — what a loader calls on every open. `None` when
/// nothing installed answers, and `CHTYPES_ARTIFACT_UNTRUSTED` when only
/// entries this call does not trust would.
pub fn resolve_installed(
    request: &str,
    platform: &str,
    mut options: Options,
) -> Result<Option<Resolved>> {
    let version_request = VersionRequest::parse(request)?;
    options.platform = Some(platform.to_string());
    let res = resources(&mut options)?;
    let warnings = probe(&res)?;
    let lookup = find_installed(
        &res.root,
        &res.system_dirs,
        &version_request,
        &res.platform,
        res.policy(),
    )?;
    if let Some((dir, record, source)) = lookup.found {
        let found = record_to_resolved(request, &res.platform, &dir, record, &source, true);
        return Ok(Some(after(warnings, res.policy().admit(found)?)));
    }
    if lookup.passed.any() {
        return Err(lookup.passed.refusal(request, &res.platform));
    }
    Ok(None)
}

/// `list_installed(options)`: every verified install in the cache, then the
/// system directories.
pub fn list_installed(mut options: Options) -> Result<Vec<Resolved>> {
    let res = resources_judging_nothing(&mut options)?;
    let warnings = probe(&res)?;
    let mut out = Vec::new();
    for (dir, record) in layout::list_verified(&res.root)? {
        out.push(record_to_resolved(
            "",
            &record.platform.clone(),
            &dir,
            record,
            "cache",
            true,
        ));
    }
    for sysdir in &res.system_dirs {
        for (dir, record) in layout::list_verified(sysdir).unwrap_or_default() {
            let source = format!("system:{}", sysdir.display());
            out.push(record_to_resolved(
                "",
                &record.platform.clone(),
                &dir,
                record,
                &source,
                true,
            ));
        }
    }
    for r in &mut out {
        r.warnings.clone_from(&warnings);
    }
    Ok(out)
}

/// `verify_installed(options)`: re-hash every installed library against its
/// own recorded `library_sha256`, with no network: the cache, then the system
/// directories, the same roots [`list_installed`] reads (public issue #486).
pub fn verify_installed(mut options: Options) -> Result<Vec<VerifyResult>> {
    let res = resources(&mut options)?;
    probe(&res)?;
    let mut out = Vec::new();
    for (dir, record) in layout::list_verified(&res.root)? {
        out.push(verify_one_with_revocation(&res, &dir, &record)?);
    }
    for sysdir in &res.system_dirs {
        for (dir, record) in layout::list_verified(sysdir).unwrap_or_default() {
            out.push(verify_one_with_revocation(&res, &dir, &record)?);
        }
    }
    Ok(out)
}

/// [`verify_one_install`], and under generation 2 the build's stored
/// revocation ([`revocation::stored_revocation`]), when one verifies: the build
/// is then reported revoked (docs/guides/fetch-v1.md, "Build-level
/// revocation"). An error is a signature this build cannot check.
fn verify_one_with_revocation(
    res: &Resources,
    dir: &Path,
    record: &VerifiedRecord,
) -> Result<VerifyResult> {
    let mut result = verify_one_install(dir, record);
    if !channel::active().revocation {
        return Ok(result);
    }
    let resolved = record_to_resolved("", &record.platform, dir, record.clone(), "cache", true);
    let sub = Subject::of_resolved(res, &resolved);
    match revocation::stored_revocation(res, &sub) {
        Err(e) if e.is_cannot_verify() => return Err(e),
        Err(e) => {
            result.ok = false;
            result.detail = e.to_string();
        }
        Ok(stored) => {
            if let Some(found) = stored.found {
                let text = revocation::revoked_text(&sub, &found.rev);
                result.detail.clone_from(&text);
                result.revocation = Some(found.rev.with_message(text));
            }
        }
    }
    Ok(result)
}

/// The installed-build revocation check a registry makes after
/// [`resolve_installed`] answers and before it loads the build
/// (docs/guides/fetch-v1.md §9, `check_installed`): the stored revocation, then,
/// unless offline, the answer this process kept for the same question, or a check
/// with one attempt per base, no backoff and one 5 s deadline. Returns the
/// warnings the open prints, a status that could not be checked among them on
/// every call, or `CHTYPES_ARTIFACT_REVOKED`, or in strict mode the transport's
/// error. Under the v1 contract there is no revocation to check.
///
/// The entry's record is read again first. One that is gone, cannot be read or is
/// another build's is `CHTYPES_ARTIFACT_MISSING`, and a signer this call's own
/// trust list does not have is `CHTYPES_ARTIFACT_UNTRUSTED`, unless
/// allow-unsigned is on.
pub fn check_installed(resolved: &Resolved, mut options: Options) -> Result<Vec<String>> {
    let res = resources(&mut options)?;
    if !channel::active().revocation {
        let signed_by = match layout::read_verified(&resolved.dir)? {
            Some(record) => record.signed_by,
            None => resolved.signed_by.clone(),
        };
        res.policy()
            .check(&signed_by, &resolved.request, &resolved.platform)?;
    }
    let mut warnings = revocation::check_installed_once(&res, resolved)??;
    warnings.extend(res.client.take_warnings());
    Ok(warnings)
}

/// The two-part lines of every build installed for this call's platform, in
/// the cache and the system directories, whatever signed them, in numeric
/// order and with no request: what `chtypes fetch --all --offline` fetches.
/// Nothing installed is `CHTYPES_ARTIFACT_MISSING`, with the notes every such
/// answer from the cache carries, so a cache that cannot be read is never
/// reported as an empty one.
pub fn installed_lines(mut options: Options) -> Result<Vec<String>> {
    let res = resources_judging_nothing(&mut options)?;
    probe(&res)?;
    let mut lines = std::collections::BTreeSet::new();
    for root in layout::search_roots(&res.root, &res.system_dirs) {
        for (_, record) in layout::list_own(&root)? {
            if record.platform != res.platform {
                continue;
            }
            let mut parts = record.version.split('.').map(str::parse::<u64>);
            if let (Some(Ok(major)), Some(Ok(minor))) = (parts.next(), parts.next()) {
                lines.insert((major, minor));
            }
        }
    }
    if lines.is_empty() {
        return Err(Error::ArtifactMissing(with_notes(
            &format!("no build is installed for {}; offline", res.platform),
            &notes_for(&res),
        )));
    }
    Ok(lines
        .into_iter()
        .map(|(major, minor)| format!("{major}.{minor}"))
        .collect())
}

fn verify_one_install(dir: &Path, record: &VerifiedRecord) -> VerifyResult {
    let lib_path = dir.join(&record.library);
    match std::fs::read(&lib_path) {
        Ok(bytes) => match oci::verify_digest(&bytes, &format!("sha256:{}", record.library_sha256))
        {
            Ok(()) => VerifyResult {
                platform: record.platform.clone(),
                version: record.version.clone(),
                dir: dir.to_path_buf(),
                ok: true,
                detail: format!("{} matches the recorded sha256", lib_path.display()),
                revocation: None,
            },
            Err(e) => VerifyResult {
                platform: record.platform.clone(),
                version: record.version.clone(),
                dir: dir.to_path_buf(),
                ok: false,
                detail: e.to_string(),
                revocation: None,
            },
        },
        Err(e) => VerifyResult {
            platform: record.platform.clone(),
            version: record.version.clone(),
            dir: dir.to_path_buf(),
            ok: false,
            detail: format!("{}: {e}", lib_path.display()),
            revocation: None,
        },
    }
}

/// The generic signed-artifact fetch: for a digest fetched directly within
/// `repository_bases` (the fixtures shape), find and verify its own signature
/// referrer, then return the verified content bytes.
/// For `expected_predicate_type` = `PREDICATE_TYPE_GOLDENS`, `reference` is a
/// PLATFORM manifest digest and the result is its highest-`revision` verified
/// goldens referrer ([`super::goldens::fetch_goldens`]).
///
/// Under allow-unsigned (where the contract honors it), a fetch whose
/// manifest no signature referrer verifies goes on: it returns the content
/// with a `Null` statement, no bundle digests and
/// [`constants::TEXT_WARNING_UNSIGNED`].
/// Except for goldens, a signature that could not be read is not taken for one
/// that is not there, as for a build ([`referrers::artifact_statement`]).
/// A signature that verifies but does not match is refused as without it: a
/// fixture's at once, and a goldens document's when no other document verifies
/// and matches ([`super::goldens::fetch_goldens`]).
pub fn fetch_signed(
    repository_bases: &[String],
    reference: &str,
    expected_predicate_type: &str,
    options: &mut Options,
) -> Result<SignedArtifact> {
    // Under the dev channel the bases a caller names are an override too: it
    // fetches only from its own base (rule r6), whatever is passed.
    channel::warn_overrides(options);
    // The option, where the contract honors it; never under the dev channel.
    let allow_unsigned = channel::allow_unsigned(options.allow_unsigned);
    let dev_bases;
    let repository_bases = if channel::active().overridable {
        repository_bases
    } else {
        dev_bases = channel::bases(None);
        if repository_bases != dev_bases.as_slice() {
            channel::warn_ignored("the repository bases argument");
        }
        dev_bases.as_slice()
    };
    checked::asked_digest(reference)?;
    let (auth, bases) = AuthConfig::configured(options.token.as_deref(), repository_bases)?;
    let clock = options
        .clock
        .take()
        .unwrap_or_else(|| Box::new(super::http::RealClock));
    let client = Client::with_clock(clock);
    let trust = trust::for_call(options)?;
    let source = Source {
        bases: &bases,
        client: &client,
        auth: &auth,
        budget: super::http::Budget::default(),
    };

    let mut got = if expected_predicate_type == constants::PREDICATE_TYPE_GOLDENS {
        // Goldens are a referrer of a platform manifest (D7) and the registry
        // is append-only, so `reference` names the PLATFORM manifest and the
        // highest-revision verified goldens referrer is returned
        // (docs/guides/fetch-v1.md §9; goldens.rs).
        super::goldens::fetch_goldens(&source, reference, &trust, allow_unsigned)?
    } else {
        fetch_own_manifest(
            &source,
            reference,
            expected_predicate_type,
            &trust,
            allow_unsigned,
        )?
    };
    got.warnings.extend(client.take_warnings());
    Ok(got)
}

/// [`fetch_signed`] for every predicate type but goldens': `reference` names the
/// document's own manifest.
fn fetch_own_manifest(
    source: &Source<'_>,
    reference: &str,
    expected_predicate_type: &str,
    trust: &[TrustedKey],
    allow_unsigned: bool,
) -> Result<SignedArtifact> {
    let max = constants::MANIFEST_MAX_BYTES;
    let fetched = oci::fetch_by_digest(source, reference, max, Search::Content)?;
    let manifest = oci::parse_manifest(&fetched.bytes, &format!("the manifest of {reference}"))?;
    if manifest.media_type.as_deref() != Some(constants::MEDIA_TYPE_MANIFEST) {
        return Err(Error::SourceIncompatible(format!(
            "the manifest of {reference} has another mediaType than {}",
            constants::MEDIA_TYPE_MANIFEST
        )));
    }
    let manifest_digest = reference.to_string();
    let [layer] = manifest.layers.as_slice() else {
        return Err(Error::ArtifactCorrupt(format!(
            "{reference} has {} layers, want exactly 1",
            manifest.layers.len()
        )));
    };

    let found = referrers::artifact_statement(source, &manifest_digest, trust, allow_unsigned)?;
    let stmt = match found.signature {
        Ok(stmt) => stmt,
        // No signature referrer verifies: with allow-unsigned, the content is
        // taken as it is, and the call says so.
        Err(unverified) if allow_unsigned => {
            let blob =
                oci::fetch_described(source, layer, constants::MAX_UNPACKED_BYTES, "the layer")?;
            return Ok(SignedArtifact {
                bytes: blob.bytes,
                statement: serde_json::Value::Null,
                digests: Digests {
                    index: None,
                    manifest: manifest_digest,
                    layer: layer.digest.clone(),
                    bundle: None,
                    bundle_manifest: None,
                },
                warnings: vec![unverified.warning()],
            });
        }
        // No flag of the command line reaches this fetch, so there is no hint.
        Err(unverified) => return Err(unverified.refusal("")),
    };
    if stmt.predicate_type != expected_predicate_type {
        return Err(Error::ArtifactCorrupt(format!(
            "{reference}'s signature predicateType is {}, want {expected_predicate_type}",
            printed::signed_text("predicateType", &stmt.predicate_type)
        )));
    }
    if stmt.subject_sha256 != strip_sha256(&layer.digest)? {
        return Err(Error::ArtifactCorrupt(format!(
            "{reference}'s signed subject does not match its own layer {}",
            shown_digest(&layer.digest)
        )));
    }

    let blob = oci::fetch_described(source, layer, constants::MAX_UNPACKED_BYTES, "the layer")?;
    Ok(SignedArtifact {
        bytes: blob.bytes,
        statement: stmt.predicate,
        digests: Digests {
            index: None,
            manifest: manifest_digest,
            layer: layer.digest.clone(),
            bundle: Some(stmt.bundle_layer_digest),
            bundle_manifest: Some(stmt.bundle_manifest_digest),
        },
        warnings: Vec::new(),
    })
}

fn strip_sha256(digest: &str) -> Result<String> {
    digest
        .strip_prefix("sha256:")
        .map(str::to_string)
        .ok_or_else(|| Error::ArtifactCorrupt(format!("{} is not a digest", shown_digest(digest))))
}

/// The record of a complete install in `dir`: its own `verified.json` **and** the
/// library file it names, both present. A record surviving alone (the
/// library removed or corrupted out of band) must not short-circuit a
/// re-fetch, or `ensure()`'s "the library file exists on disk" guarantee
/// (plan §1.3) would not hold on the cache-hit path. Whether this call may use
/// it is the caller's to ask ([`EntryPolicy`]).
fn installed_record(dir: &Path) -> Result<Option<VerifiedRecord>> {
    Ok(layout::read_own(dir)?.filter(|record| dir.join(&record.library).is_file()))
}

/// The shared field check of the predicate `what` names (a signed predicate,
/// or under allow-unsigned the config blob), in the order and with the texts
/// all four bindings share, each failure `CHTYPES_ARTIFACT_CORRUPT`:
///
/// 1. `build`, `library` and `library_sha256` are non-empty strings
///    (`{what} missing string field <name>`; an empty string is missing);
/// 2. `library_bytes` is a non-negative JSON integer, never a bool or a float
///    (`{what} missing integer field library_bytes`);
/// 3. `library` names a file as the unpack names one ([`plain_library_path`]):
///    `{what} library is not a plain file path: <name>`, the name printed by
///    [`shown_text`].
///
/// It runs right after the statement is validated (or, unsigned, as the last
/// step of [`check_config_matches_request`]), before revocation, the
/// monotonic check, the pin and the layer: a predicate missing one of these
/// is malformed, and the hash and size checks they exist for would otherwise
/// have nothing to compare. Returns `(library_sha256, library_bytes,
/// library)`.
pub(super) fn library_fields(
    predicate: &serde_json::Value,
    what: &str,
) -> Result<(String, u64, String)> {
    let text = |name: &str| {
        predicate
            .get(name)
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .ok_or_else(|| Error::ArtifactCorrupt(format!("{what} missing string field {name}")))
    };
    text("build")?;
    let library_name = text("library")?;
    let library_sha256 = text("library_sha256")?;
    let library_bytes = predicate
        .get("library_bytes")
        .and_then(|v| v.as_u64())
        .ok_or_else(|| {
            Error::ArtifactCorrupt(format!("{what} missing integer field library_bytes"))
        })?;
    // The library must name a file exactly as the unpack names one: refused
    // here, before the layer is requested, rather than after it is unpacked.
    if plain_library_path(&library_name).is_none() {
        let refusal = format!("{what} library is not a plain file path");
        return Err(Error::ArtifactCorrupt(if what == WHAT_CONFIG {
            format!("{refusal}: {}", shown_text(&library_name))
        } else {
            refusal
        }));
    }
    Ok((library_sha256, library_bytes, library_name))
}

/// `name` as a path inside the unpack directory, when it is one exactly as the
/// unpack itself names a file: [`unpack::safe_relative_path`] accepts it (not
/// absolute, no `..`) and its normalized form is `name` itself, so a trailing
/// `/`, a `/.`, a `//` or a leading `./` (each of which normalization would
/// change) is refused. `None` otherwise.
fn plain_library_path(name: &str) -> Option<PathBuf> {
    unpack::safe_relative_path(Path::new(name))
        .ok()
        .filter(|rel| rel.to_str() == Some(name))
}

/// Re-hash the just-unpacked library against the `library_sha256` and
/// `library_bytes` of the predicate `what` names, inside the install's temp
/// directory (before the atomic rename that makes it visible as installed).
/// The two refusals are the same texts in all four bindings, the sha256
/// first.
///
/// The library is found only among `files`, the regular files the unpack
/// itself wrote ([`unpack::unpack_tar`]), by the same safe-relative-path rule
/// the unpack applies to each entry ([`plain_library_path`]): a name that is
/// absolute, has a `..` component, is not in its normalized form or names no
/// unpacked file is refused, and nothing outside `tmp` is ever read or
/// hashed. The name is printed by [`shown_text`].
fn verify_unpacked_library(
    tmp: &Path,
    files: &std::collections::HashSet<PathBuf>,
    library_name: &str,
    library_sha256: &str,
    library_bytes: u64,
    what: &str,
) -> Result<()> {
    let rel = plain_library_path(library_name)
        .filter(|rel| files.contains(rel))
        .ok_or_else(|| {
            let path = format!("the {what}'s library path");
            Error::ArtifactCorrupt(if what == WHAT_CONFIG {
                let name = shown_text(library_name);
                format!("tarball contains no file at {name} ({path})")
            } else {
                format!("tarball contains no file at {path}")
            })
        })?;
    let lib_bytes = std::fs::read(tmp.join(&rel))
        .map_err(|e| Error::ArtifactCorrupt(format!("reading the unpacked library: {e}")))?;
    let got = oci::sha256_hex(&lib_bytes);
    if got != library_sha256 {
        return Err(Error::ArtifactCorrupt(format!(
            "library sha256 {got} disagreed with the {what}'s {}",
            printed::of_build(what == WHAT_SIGNED, "library_sha256", library_sha256)
        )));
    }
    if lib_bytes.len() as u64 != library_bytes {
        return Err(Error::ArtifactCorrupt(format!(
            "library size {} disagreed with the {what}'s {library_bytes}",
            lib_bytes.len()
        )));
    }
    Ok(())
}

/// `predicate.abi` must be the JSON integer the contract speaks (`2` on the dev
/// channel, rule r6; never the v0 field `abi_revision`), and `os`/`arch` must
/// equal `platform`, and the version must lie within `version_request` (plan
/// §1.3's guarantees).
pub fn validate_predicate(
    predicate: &serde_json::Value,
    platform: &str,
    version_request: Option<&VersionRequest>,
) -> Result<()> {
    let plat = constants::PLATFORMS
        .iter()
        .find(|p| p.key == platform)
        .expect("validated by `resources`");
    let abi = channel::active().abi;
    match predicate.get("abi") {
        Some(serde_json::Value::Number(n)) if n.as_u64() == Some(u64::from(abi)) => {}
        _ => {
            return Err(Error::ArtifactCorrupt(format!(
                "predicate.abi is {}, want the integer {abi}",
                signed("abi", predicate.get("abi")),
            )));
        }
    }
    if predicate.get("os").and_then(|v| v.as_str()) != Some(plat.os) {
        return Err(Error::ArtifactCorrupt(format!(
            "predicate.os is {}, want {}",
            signed("os", predicate.get("os")),
            plat.os
        )));
    }
    if predicate.get("arch").and_then(|v| v.as_str()) != Some(plat.architecture) {
        return Err(Error::ArtifactCorrupt(format!(
            "predicate.arch is {}, want {}",
            signed("arch", predicate.get("arch")),
            plat.architecture
        )));
    }
    let version = predicate
        .get("clickhouse_version")
        .and_then(|v| v.as_str())
        .ok_or_else(|| Error::ArtifactCorrupt("predicate has no clickhouse_version".to_string()))?;
    // A literal (non-numeric) spelling names a tag, not a version range:
    // nothing to compare the resolved version against.
    if let Some(req) = version_request {
        if !req.is_literal() && !req.matches(version) {
            return Err(Error::ArtifactCorrupt(format!(
                "predicate.clickhouse_version is {}, which does not lie within the request",
                printed::signed_text("clickhouse_version", version)
            )));
        }
    }
    Ok(())
}

/// Under `allow_unsigned`, with no signature to read the library's name and
/// hashes from: the manifest's own config blob, which carries the same
/// fields value-for-value (layout-v2 §4.1) but was never verified — which is
/// exactly why the caller reports it as unsigned and never as signed. It
/// stands in for the predicate on every unsigned path (a fetch and resolve;
/// never a pin, which needs a signature), and is checked as one, before any
/// layer is requested:
///
/// - no config member, an empty digest or the OCI empty config is
///   [`NO_CONFIG_BLOB`]: nothing identifies the library, and nothing else
///   (the request, a default name, the pin) stands in for it;
/// - a descriptor that names more than the fetch layer reads is refused before
///   any request; one that names no size is read under the same cap;
/// - the blob is fetched by its digest like any other, so a registry that
///   does not serve it is the transport's error (retried, then
///   `CHTYPES_SOURCE_UNREACHABLE`; a 410 is `CHTYPES_SOURCE_RETIRED`), and
///   bytes that do not hash to the digest are corrupt;
/// - it must be JSON with no repeated key, and an object;
/// - it must match the request ([`check_config_matches_request`]).
///
/// Every refusal here is `CHTYPES_ARTIFACT_CORRUPT` with the text all four
/// bindings share.
pub(super) fn unsigned_config(
    source: &Source<'_>,
    manifest: &oci::Manifest,
    platform: &str,
    version_request: &VersionRequest,
) -> Result<serde_json::Value> {
    let config = manifest
        .config
        .as_ref()
        .filter(|c| !c.digest.is_empty() && c.media_type != constants::MEDIA_TYPE_EMPTY_CONFIG)
        .ok_or_else(|| Error::ArtifactCorrupt(NO_CONFIG_BLOB.to_string()))?;
    if config.size > constants::MANIFEST_MAX_BYTES {
        let digest = shown_digest(&config.digest);
        return Err(Error::ArtifactCorrupt(format!(
            "config blob {digest}'s descriptor names {} bytes, over the {}-byte cap",
            config.size,
            constants::MANIFEST_MAX_BYTES
        )));
    }
    let max = constants::MANIFEST_MAX_BYTES;
    let fetched = oci::fetch_blob_by_digest(source, &config.digest, max, Search::Content)?;
    let config = parse_config_blob(&fetched.bytes)?;
    check_config_matches_request(&config, platform, version_request)?;
    Ok(config.value)
}

/// A config blob: the document, and its members as they were received, which is
/// how a refusal prints them.
pub(super) struct ConfigBlob {
    value: serde_json::Value,
    members: Members,
}

/// The config blob's bytes as a JSON object with no repeated key.
fn parse_config_blob(bytes: &[u8]) -> Result<ConfigBlob> {
    let refused = |e: json::JsonError| {
        Error::ArtifactCorrupt(if e.class == json::Class::NotAnObject {
            "config blob is not a JSON object".to_string()
        } else {
            format!("config blob is not valid JSON: {e}")
        })
    };
    Ok(ConfigBlob {
        value: json::strict(bytes).map_err(refused)?,
        members: json::strict(bytes).map_err(refused)?,
    })
}

/// The predicate `what` names (under allow-unsigned, the config blob) against
/// the request, in the order and with the texts all four bindings share, each
/// failure `CHTYPES_ARTIFACT_CORRUPT`:
///
/// 1. `abi` is a JSON integer (not a bool, a float or a string: "abi is not
///    an integer", with no value), and the one the contract speaks;
/// 2. `os` and `arch` are the requested platform's;
/// 3. `clickhouse_version` is a string within the request (a literal tag
///    names no range, so any string answers it, as for a signed predicate);
/// 4. `build`, `library` and `library_sha256` are non-empty strings;
/// 5. `library_bytes` is a non-negative JSON integer (not a bool).
///
/// Steps 4 and 5 are [`library_fields`], which a signed predicate runs too,
/// and which then refuses a `library` that is not a plain file path.
/// Every value a refusal prints follows [`shown`].
pub(super) fn check_config_matches_request(
    config: &ConfigBlob,
    platform: &str,
    version_request: &VersionRequest,
) -> Result<()> {
    let (what, predicate) = (WHAT_CONFIG, &config.value);
    let plat = constants::PLATFORMS
        .iter()
        .find(|p| p.key == platform)
        .ok_or_else(|| Error::InvalidInput(format!("unknown platform {platform:?}")))?;
    let want_abi = channel::active().abi;
    // A JSON integer of any size, compared as one. Anything else (a bool, a
    // float, a string, null, absent) prints no value.
    let abi = config.members.get("abi").map_or("", |raw| raw.get());
    let digits = abi.strip_prefix('-').unwrap_or(abi);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err(Error::ArtifactCorrupt(format!(
            "{what} abi is not an integer"
        )));
    }
    if abi != want_abi.to_string() {
        return Err(Error::ArtifactCorrupt(format!(
            "{what} abi={}, want {want_abi}",
            shown_text(abi)
        )));
    }
    let os = predicate.get("os");
    let arch = predicate.get("arch");
    if os.and_then(|v| v.as_str()) != Some(plat.os)
        || arch.and_then(|v| v.as_str()) != Some(plat.architecture)
    {
        return Err(Error::ArtifactCorrupt(format!(
            "{what} platform {}-{} disagreed with requested {platform}",
            shown_member(&config.members, "os"),
            shown_member(&config.members, "arch")
        )));
    }
    let version = predicate.get("clickhouse_version");
    let within = version
        .and_then(|v| v.as_str())
        .is_some_and(|v| version_request.is_literal() || version_request.matches(v));
    if !within {
        return Err(Error::ArtifactCorrupt(format!(
            "{what} version {} does not lie within requested {}",
            shown_member(&config.members, "clickhouse_version"),
            version_request.tag()
        )));
    }
    library_fields(predicate, what).map(|_| ())
}

/// A `--frozen` install (or an ensure that follows the lock) against the
/// version and build the lock pins: the signed predicate must carry exactly the
/// pin's, or the call is `CHTYPES_ARTIFACT_PINNED`. The text is the same in all
/// four bindings, and every value in it, the lock's included, follows [`shown`].
fn check_pin(predicate: &serde_json::Value, entry: &LockEntry) -> Result<()> {
    let version = predicate.get("clickhouse_version");
    let build = predicate.get("build");
    if version.and_then(|v| v.as_str()) == Some(entry.version.as_str())
        && build.and_then(|v| v.as_str()) == Some(entry.build.as_str())
    {
        return Ok(());
    }
    Err(Error::ArtifactPinned(format!(
        "chtypes: --frozen: the {WHAT_SIGNED}'s version/build {}/{} disagreed with the lock's {}/{}",
        shown(version),
        shown(build),
        shown_text(&entry.version),
        shown_text(&entry.build)
    )))
}

/// What a signed artifact statement must satisfy before anything in it is
/// believed: its `predicateType` is the artifact one, and its subject is the
/// manifest's own layer (the signature covers THESE bytes, not some other
/// artifact's).
pub(super) fn check_artifact_statement(
    stmt: &dsse::VerifiedStatement,
    layer_digest: &str,
) -> Result<()> {
    if stmt.predicate_type != constants::PREDICATE_TYPE_ARTIFACT {
        return Err(Error::ArtifactCorrupt(format!(
            "signed statement predicateType is {}, want {}",
            printed::signed_text("predicateType", &stmt.predicate_type),
            constants::PREDICATE_TYPE_ARTIFACT
        )));
    }
    if stmt.subject_sha256 != strip_sha256(layer_digest)? {
        return Err(Error::ArtifactCorrupt(format!(
            "the signed subject does not match the manifest's layer {}",
            shown_digest(layer_digest)
        )));
    }
    Ok(())
}

/// The newest already-installed build (same platform, a different
/// manifest) that is strictly newer than the candidate — the same version
/// with a higher `build`, or a higher version still inside the request — and
/// at least as trusted, or `None`. The monotonic check: such an install is kept
/// rather than swapped for what the source now offers. Beside a trusted
/// candidate only trusted installs count. Beside an unsigned one, which only
/// allow-unsigned lets this far, every install counts, and the newest trusted
/// one goes before any untrusted one. Under the dev channel only an
/// install of its own fingerprint counts ([`channel::visible`]): a newer build
/// of another fingerprint, installed by another dev SDK, is never kept over
/// this one's own.
fn newer_installed(
    res: &Resources,
    version_request: &VersionRequest,
    candidate_manifest: &str,
    predicate: &serde_json::Value,
    candidate_trusted: bool,
) -> Result<Option<(PathBuf, VerifiedRecord)>> {
    if version_request.is_literal() {
        return Ok(None);
    }
    let policy = res.policy();
    let cand_version = predicate["clickhouse_version"].as_str().unwrap_or("");
    let cand_build = predicate["build"].as_str().unwrap_or("");
    let mut best: Option<(PathBuf, VerifiedRecord)> = None;
    for (dir, rec) in layout::list_own(&res.root)? {
        if rec.platform != res.platform
            || rec.manifest_digest == candidate_manifest
            || !version_request.matches(&rec.version)
            || !channel::visible(&rec.predicate)
            || !policy.as_trusted(&rec.signed_by, candidate_trusted)
        {
            continue;
        }
        let newer = if rec.version == cand_version {
            build_key(&rec.build) > build_key(cand_build)
        } else {
            version_key(&rec.version) > version_key(cand_version)
        };
        if !newer {
            continue;
        }
        let better = match &best {
            None => true,
            Some((_, b)) => {
                (
                    policy.trusts(&rec.signed_by),
                    version_key(&rec.version),
                    build_key(&rec.build),
                ) > (
                    policy.trusts(&b.signed_by),
                    version_key(&b.version),
                    build_key(&b.build),
                )
            }
        };
        if better {
            best = Some((dir, rec));
        }
    }
    Ok(best)
}

/// Builds compare as fixed-width strings (`"20261001.183455"`), per plan
/// §3.2's `offline-newest-build`.
fn build_key(build: &str) -> &str {
    build
}

/// A 4-component version's numeric sort key. ClickHouse version components
/// are not zero-padded, so `"26.10.1.5"` must sort after `"26.9.3.38"` even
/// though `'1' < '9'` as a byte — a plain string compare gets this backwards
/// the moment any component crosses a digit-width boundary (9 -> 10, 99 ->
/// 100), which is routine here. A version that fails to parse this way
/// sorts lowest, rather than panicking or being silently preferred.
fn version_key(version: &str) -> [u64; 4] {
    let mut out = [0u64; 4];
    let parts: Vec<&str> = version.split('.').collect();
    if parts.len() != 4 {
        return out;
    }
    for (i, p) in parts.iter().enumerate() {
        out[i] = p.parse().unwrap_or(0);
    }
    out
}

/// An installed build a lookup found: its directory, its record, and the
/// `Resolved.source` that names where it is.
type Installed = (PathBuf, VerifiedRecord, String);

/// What the installed builds answer to one request.
pub(super) struct Lookup {
    /// The build this call uses.
    pub(super) found: Option<Installed>,
    /// The builds it would have used had it trusted them, when `found` is none.
    pub(super) passed: PassedOver,
}

/// Scan the cache, then each system directory in order, for the trusted record
/// with the newest (version, then build) matching `version_request` for
/// `platform`. When no trusted build is unpacked, also try a **pre-seeded**
/// `index.json` entry (plan §1, docs/guides/fetch-v1.md §1: "a pre-seeded
/// layout has entries in `index.json` with no corresponding `unpacked/`
/// directory... the first request for one verifies it against its
/// signature exactly as a freshly downloaded layer would, then unpacks
/// it") — entirely offline, from local blobs only. Only when neither answers
/// is the newest untrusted record used, and only with allow-unsigned; without
/// it, what was passed over is returned for the caller's refusal.
pub(super) fn find_installed(
    root: &Path,
    system_dirs: &[PathBuf],
    version_request: &VersionRequest,
    platform: &str,
    policy: EntryPolicy<'_>,
) -> Result<Lookup> {
    let mut trusted: Option<Installed> = None;
    let mut untrusted: Option<Installed> = None;
    let mut passed = PassedOver::default();
    let mut consider = |dir: PathBuf, record: VerifiedRecord, source: String| {
        // Under the dev channel, only its own fingerprint's builds (channel::visible).
        if record.platform != platform
            || !version_request.matches(&record.version)
            || !channel::visible(&record.predicate)
        {
            return;
        }
        let best = if policy.trusts(&record.signed_by) {
            &mut trusted
        } else {
            passed.note(&record.signed_by);
            &mut untrusted
        };
        let better = match &*best {
            None => true,
            Some((_, b, _)) => {
                (version_key(&record.version), build_key(&record.build))
                    > (version_key(&b.version), build_key(&b.build))
            }
        };
        if better {
            *best = Some((dir, record, source));
        }
    };
    for (dir, record) in layout::list_own(root)? {
        consider(dir, record, "cache".to_string());
    }
    for sysdir in system_dirs {
        for (dir, record) in layout::list_own(sysdir).unwrap_or_default() {
            let source = format!("system:{}", sysdir.display());
            consider(dir, record, source);
        }
    }
    let answer = |found: Installed| {
        Ok(Lookup {
            found: Some(found),
            passed: PassedOver::default(),
        })
    };
    if let Some(found) = trusted {
        return answer(found);
    }

    // Nothing trusted already unpacked: look for a pre-seeded index.json entry,
    // in the cache first, then each system directory, and install it from
    // local blobs only (no network, regardless of caller).
    if let Some((dir, record)) = install_preseeded(root, root, version_request, platform, policy)? {
        return answer((dir, record, "cache".to_string()));
    }
    for sysdir in system_dirs {
        // Read blobs from the (read-only) system directory; write the
        // unpacked result into the writable cache root.
        if let Some((dir, record)) =
            install_preseeded(sysdir, root, version_request, platform, policy)?
        {
            return answer((dir, record, format!("system:{}", sysdir.display())));
        }
    }
    match untrusted {
        Some(found) if policy.allow_unsigned => answer(found),
        _ => Ok(Lookup {
            found: None,
            passed,
        }),
    }
}

/// Every `index.json` entry of `layout_root` that is for `platform`, verified
/// and unpacked from local blobs into `cache_root`, keeping those whose
/// SIGNED version lies within `version_request`; the newest wins. An
/// entry's own annotations are never believed: the version a request is
/// matched against is the one inside its verified predicate (a pre-seeded
/// layout written by `oras copy` annotates with the tag it was copied
/// from, e.g. `26.1`, not the build's version). An entry that fails to
/// verify, or whose blobs are absent, is skipped, not fatal; a signature this
/// build cannot check ends the lookup.
fn install_preseeded(
    layout_root: &Path,
    cache_root: &Path,
    version_request: &VersionRequest,
    platform: &str,
    policy: EntryPolicy<'_>,
) -> Result<Option<(PathBuf, VerifiedRecord)>> {
    // An index.json that is missing, unreadable or not an index has nothing
    // pre-seeded to offer, as in every binding: what could not be read is the
    // cache-fault probe's to warn about, or in strict mode to refuse (public
    // issue #486).
    let index_path = layout_root.join("index.json");
    let Ok(bytes) = std::fs::read(&index_path) else {
        return Ok(None);
    };
    let Ok(index) = json::strict::<oci::Index>(&bytes) else {
        return Ok(None);
    };
    let plat = constants::PLATFORMS
        .iter()
        .find(|p| p.key == platform)
        .ok_or_else(|| Error::InvalidInput(format!("unknown platform {platform:?}")))?;
    // Pass 1: the entries still pre-seeded, each with its manifest read; no
    // layer is read here. An entry fully installed in either root under a key
    // this call trusts is not pre-seeded (docs/guides/fetch-v1.md §6): the
    // record lookup before this scan has already read it, so it costs no blob
    // read here. One installed any other way still is: its signature may lie
    // among the blobs.
    let installed = |dir: &Path| {
        installed_record(dir)
            .is_ok_and(|record| record.is_some_and(|r| policy.trusts(&r.signed_by)))
    };
    let mut candidates: Vec<&str> = Vec::new();
    let mut candidate_layers = std::collections::HashSet::new();
    let mut manifests_read = std::collections::HashMap::new();
    for d in &index.manifests {
        let Some(p) = &d.platform else { continue };
        if p.os != plat.os || p.architecture != plat.architecture {
            continue;
        }
        let Ok(dir) = layout::unpacked_dir(cache_root, &d.digest) else {
            continue;
        };
        if installed(&dir) {
            continue;
        }
        if layout_root != cache_root {
            if let Ok(dir) = layout::unpacked_dir(layout_root, &d.digest) {
                if installed(&dir) {
                    continue;
                }
            }
        }
        candidates.push(&d.digest);
        if let Ok(Some(bytes)) = layout::read_blob(layout_root, &d.digest) {
            if let Ok(m) = json::strict::<oci::Manifest>(&bytes) {
                if let [layer] = m.layers.as_slice() {
                    candidate_layers.insert(layer.digest.clone());
                }
            }
            manifests_read.insert(d.digest.clone(), bytes);
        }
    }
    if candidates.is_empty() {
        return Ok(None);
    }
    // The layout's signature referrers, read once for every candidate, never
    // by reading a candidate's layer (public issue #690). A layout whose
    // blobs cannot be listed has none, as every candidate's own scan found.
    let refs = referrers::local_referrers(layout_root, &candidate_layers, &manifests_read)
        .unwrap_or_default();
    let mut best: Option<(PathBuf, VerifiedRecord)> = None;
    for digest in candidates {
        let placed = match install_from_local_blobs_for(
            layout_root,
            cache_root,
            digest,
            platform,
            policy.trust,
            Some(version_request),
            Some(&refs),
        ) {
            Ok(placed) => placed,
            Err(e) if e.is_cannot_verify() => return Err(e),
            Err(_) => continue,
        };
        let record = placed.record;
        // An entry installed before (by another SDK) is returned above without
        // being re-verified, so the dev channel's filter is applied here too,
        // and so is the trust list.
        if !channel::visible(&record.predicate) || !policy.trusts(&record.signed_by) {
            continue;
        }
        let better = match &best {
            None => true,
            Some((_, b)) => {
                (version_key(&record.version), build_key(&record.build))
                    > (version_key(&b.version), build_key(&b.build))
            }
        };
        if better {
            best = Some((placed.dir, record));
        }
    }
    Ok(best)
}

/// Verify and unpack one manifest **entirely from local blobs** — no
/// network — reading `manifest_digest`, its layer and its signature
/// referrer from `layout_root/blobs/sha256/<hex>`, and writing the result
/// under `cache_root/unpacked/sha256/<hex>` (which may be the same
/// directory as `layout_root`, or different when `layout_root` is a
/// read-only system directory). This is the "pre-seeded `index.json` entry"
/// path (plan §1) and also what the conformance runner itself uses to
/// honor a fixture's `installed.json` test-setup convention
/// (docs/guides/fetch-v1.md §10, "Cache fixtures and `installed.json`").
pub fn install_from_local_blobs(
    layout_root: &Path,
    cache_root: &Path,
    manifest_digest: &str,
    platform: &str,
    trust: &[TrustedKey],
) -> Result<Resolved> {
    let placed = install_from_local_blobs_for(
        layout_root,
        cache_root,
        manifest_digest,
        platform,
        trust,
        None,
        None,
    )?;
    Ok(record_to_resolved(
        "",
        platform,
        &placed.dir,
        placed.record,
        "cache",
        true,
    ))
}

/// [`install_from_local_blobs`], additionally refusing (before anything is
/// unpacked) a signed predicate whose version does not lie within `request`.
/// `refs` is the layout's signature referrers when the caller has already
/// scanned for them ([`referrers::local_referrers`]). Returns what is in place.
/// Nothing here checks it for a revocation: every caller answers with it as an
/// installed build.
fn install_from_local_blobs_for(
    layout_root: &Path,
    cache_root: &Path,
    manifest_digest: &str,
    platform: &str,
    trust: &[TrustedKey],
    request: Option<&VersionRequest>,
    refs: Option<&referrers::LocalReferrers>,
) -> Result<layout::Placed> {
    // What lies in the blobs is installed only with a signature that verifies
    // under `trust`, so an entry installed any other way is replaced.
    let policy = EntryPolicy {
        trust,
        allow_unsigned: false,
    };
    let dir = layout::unpacked_dir(cache_root, manifest_digest)?;
    let installed = installed_record(&dir)?.filter(|record| policy.trusts(&record.signed_by));
    let placed = if let Some(record) = installed {
        layout::Placed {
            dir,
            record,
            theirs: true,
        }
    } else {
        let manifest_bytes = layout::read_blob(layout_root, manifest_digest)?.ok_or_else(|| {
            Error::ArtifactMissing(format!("no local blob for manifest {manifest_digest}"))
        })?;
        oci::verify_digest(&manifest_bytes, manifest_digest)?;
        let manifest =
            oci::parse_manifest(&manifest_bytes, &format!("manifest {manifest_digest}"))?;
        oci::check_platform_manifest(&manifest, &format!("manifest {manifest_digest}"))?;
        let layer = &manifest.layers[0];
        let scanned;
        let refs = match refs {
            Some(r) => r,
            None => {
                let skip = std::collections::HashSet::from([layer.digest.clone()]);
                scanned = referrers::local_referrers(
                    layout_root,
                    &skip,
                    &std::collections::HashMap::new(),
                )?;
                &scanned
            }
        };
        let stmt = referrers::verify_local_referrer(
            layout_root,
            refs.get(manifest_digest).map(Vec::as_slice).unwrap_or(&[]),
            manifest_digest,
            trust,
        )?;
        check_artifact_statement(&stmt, &layer.digest)?;
        validate_predicate(&stmt.predicate, platform, request)?;
        // A lookup (one with a request) never installs another fingerprint's
        // pre-seeded build (channel::visible).
        if request.is_some() && !channel::visible(&stmt.predicate) {
            return Err(Error::ArtifactMissing(format!(
                "pre-seeded manifest {manifest_digest} is a build of another ABI fingerprint"
            )));
        }
        let (library_sha256, library_bytes, library_name) =
            library_fields(&stmt.predicate, WHAT_SIGNED)?;
        let layer_bytes = layout::read_blob(layout_root, &layer.digest)?.ok_or_else(|| {
            Error::ArtifactMissing(format!("no local blob for layer {}", layer.digest))
        })?;
        oci::verify_digest(&layer_bytes, &layer.digest)?;
        let decompressed = unpack::decompress_zstd(&layer_bytes)?;
        let record = VerifiedRecord {
            platform: platform.to_string(),
            version: stmt.predicate["clickhouse_version"]
                .as_str()
                .unwrap_or("")
                .to_string(),
            build: stmt.predicate["build"].as_str().unwrap_or("").to_string(),
            channel: stmt.predicate["channel"].as_str().map(str::to_string),
            index_digest: None,
            manifest_digest: manifest_digest.to_string(),
            layer_digest: layer.digest.clone(),
            bundle_digest: Some(stmt.bundle_layer_digest.clone()),
            bundle_manifest_digest: Some(stmt.bundle_manifest_digest.clone()),
            signed_by: stmt.signed_by.clone(),
            library: library_name.clone(),
            library_sha256: library_sha256.clone(),
            library_bytes,
            predicate: stmt.predicate.clone(),
        };
        layout::install_until_usable(
            cache_root,
            manifest_digest,
            &|existing| policy.keeps(existing, manifest_digest, true),
            &|placed| policy.answers(placed, manifest_digest),
            |tmp| {
                let files = unpack::unpack_tar(&decompressed, tmp, &layer.digest)?;
                verify_unpacked_library(
                    tmp,
                    &files,
                    &library_name,
                    &library_sha256,
                    library_bytes,
                    WHAT_SIGNED,
                )?;
                layout::write_atomic(
                    &tmp.join(constants::CACHE_VERIFIED_RECORD),
                    &record.to_json_bytes()?,
                )
            },
        )?
    };
    // The request is checked against the SIGNED version on EVERY path, the
    // already-unpacked one included: a build that is merely present in the
    // cache must never answer a request it does not satisfy.
    if let Some(request) = request {
        let record = &placed.record;
        if record.platform != platform || !request.matches(&record.version) {
            return Err(Error::ArtifactMissing(format!(
                "installed {} ({}) does not satisfy the request",
                record.version, record.platform
            )));
        }
    }
    Ok(placed)
}

fn record_to_resolved(
    request: &str,
    platform: &str,
    dir: &Path,
    record: VerifiedRecord,
    source: &str,
    already_installed: bool,
) -> Resolved {
    Resolved {
        abi_generation: channel::active().abi,
        platform: platform.to_string(),
        request: request.to_string(),
        version: record.version,
        channel: record.channel,
        build: record.build,
        library_path: dir.join(&record.library),
        dir: dir.to_path_buf(),
        digests: Digests {
            index: record.index_digest,
            manifest: record.manifest_digest,
            layer: record.layer_digest,
            bundle: record.bundle_digest,
            bundle_manifest: record.bundle_manifest_digest,
        },
        predicate: record.predicate,
        signed_by: record.signed_by,
        source: source.to_string(),
        already_installed,
        warnings: Vec::new(),
    }
}

layer_unit_tests! {
    // The cache-root tests (public issue #486), under tests/unit/ outside the
    // published crate.
    #[cfg(test)]
    #[path = "../../tests/unit/ensure_cache_roots.rs"]
    mod cache_roots_tests;

    // The cache-fault tests (public issue #486), under tests/unit/ outside the
    // published crate.
    #[cfg(test)]
    #[path = "../../tests/unit/ensure_cache_strict.rs"]
    mod cache_strict_tests;

    // The offline lookup's blob-read tests (public issue #690), under tests/unit/
    // outside the published crate.
    #[cfg(test)]
    #[path = "../../tests/unit/ensure_preseed_scan.rs"]
    mod preseed_scan_tests;

    // The allow-unsigned tests: each call's whole warning list against the
    // literal text. Under tests/unit/ outside the published crate.
    #[cfg(test)]
    #[path = "../../tests/unit/ensure_allow_unsigned.rs"]
    mod allow_unsigned_tests;
}

// Which installed entries a call may use, and the registry, builds and keys
// those tests make (the registry's own test uses them too). Under tests/unit/
// outside the published crate.
#[cfg(test)]
#[path = "../../tests/unit/entry_trust_support.rs"]
pub(crate) mod entry_trust_support;
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/ensure_entry_trust.rs"]
    mod entry_trust_tests;
    #[cfg(test)]
    #[path = "../../tests/unit/ensure_revocation_kept.rs"]
    mod revocation_kept_tests;
    #[cfg(test)]
    #[path = "../../tests/unit/ensure_trust_list.rs"]
    mod trust_list_tests;

    #[cfg(test)]
    #[path = "../../tests/unit/ensure_own_record.rs"]
    mod own_record_tests;

    #[cfg(test)]
    #[path = "../../tests/unit/ensure_checked_names.rs"]
    mod checked_names_tests;
}
