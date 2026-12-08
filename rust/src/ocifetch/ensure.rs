//! The seam (plan §1.3): `ensure`, `resolve_installed`, `list_installed`,
//! `verify_installed`, `fetch_signed`, and the `Resolved` type they return.
//! This is the only module other crates reach through — `mod.rs` is the
//! whole public surface, everything else here is `pub(crate)`.

use std::path::{Path, PathBuf};

use super::channel;
use super::constants;
use super::dsse::{self, TrustedKey};
use super::entrypolicy::{EntryPolicy, PassedOver, Standing};
use super::error::{Error, Result};
use super::faults;
use super::http::{AuthConfig, Client, Clock};
use super::layout::{self, VerifiedRecord};
use super::lock::{self, Lock, LockEntry};
use super::oci::{self, Source, VersionRequest};
use super::referrers;
use super::revocation::{self, Found, Revocation, Subject};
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
/// the dev channel this build speaks (channel.rs; spec/abi-v2/docs.md, rule
/// r6), the base, trust and unsigned fields and their variables are ignored
/// with one warning each, and the four pinning fields are refused.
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
    /// Proceed, with a warning, when no bundle verifies. Ignored by the dev
    /// channel. The v1 contract also reads `CHTYPES_ALLOW_UNSIGNED=1`; no other
    /// channel reads it.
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
    /// than one warning.
    pub require_revocation_check: bool,
    /// The trust list: raw 32-byte ed25519 public keys as hex. Non-empty
    /// REPLACES the default (else `$CHTYPES_TRUSTED_KEYS`, else the contract's
    /// key); it never appends to it. Ignored by the dev channel, which trusts
    /// only the staging key.
    pub trusted_keys: Option<Vec<String>>,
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
    /// Whether the call allows unsigned artifacts, where the contract honors
    /// it ([`channel::allow_unsigned`]).
    pub(super) allow_unsigned: bool,
    /// Offline (the option, or `CHTYPES_OFFLINE=1`): no request is made.
    pub(super) offline: bool,
    /// The override, dropped with `lock_write` or `update`: it never lets a
    /// lock or an update pin a revoked build.
    pub(super) allow_revoked: bool,
    pub(super) require_revocation_check: bool,
}

impl Resources {
    /// The call's trust policy over installed entries ([`super::entrypolicy`]).
    pub(super) fn entry_policy(&self) -> EntryPolicy<'_> {
        EntryPolicy {
            trust: &self.trust,
            allow_unsigned: self.allow_unsigned,
        }
    }

    /// [`Resources::entry_policy`] for a frozen or locked install. A lock
    /// pins a signed bundle, so the unsigned allowance never applies to one:
    /// a pinned bundle that does not verify under the call's trust list is
    /// refused, and so is an installed entry of the pin whose recorded signer
    /// the call does not trust.
    pub(super) fn pinned_entry_policy(&self) -> EntryPolicy<'_> {
        EntryPolicy {
            trust: &self.trust,
            allow_unsigned: false,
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
/// docs/guides/fetch-v1.md §6, public issue #486).
pub(super) fn resources(options: &mut Options) -> Result<Resources> {
    // The dev channel refuses every pinning request before anything else, the
    // network above all (rule r6), and names each ignored override once.
    if let Some(refusal) = channel::refuse_pinning(options) {
        return Err(Error::InvalidInput(refusal));
    }
    channel::warn_overrides(options);
    let root = layout::cache_root(options.cache_dir.as_deref())?;
    let platform = options
        .platform
        .clone()
        .unwrap_or_else(default_host_platform);
    if !constants::PLATFORMS.iter().any(|p| p.key == platform) {
        return Err(Error::InvalidInput(format!(
            "platform {platform:?} is not one of {:?}",
            constants::PLATFORMS
                .iter()
                .map(|p| p.key)
                .collect::<Vec<_>>()
        )));
    }
    let bases = configured_bases(options);
    let token = options
        .token
        .clone()
        .or_else(|| std::env::var(constants::ENV_TOKEN_NAME).ok());
    let clock = options
        .clock
        .take()
        .unwrap_or_else(|| Box::new(super::http::RealClock));
    let client = Client::with_clock(clock);
    let auth = AuthConfig {
        static_token: token,
    };
    let trust = dsse::trusted_keys(options.trusted_keys.as_deref())?;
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
    // The option, or `CHTYPES_ALLOW_UNSIGNED=1` where the contract reads it;
    // never under the dev channel.
    options.allow_unsigned = res.allow_unsigned;

    let lock = match &options.lock_path {
        Some(p) => lock::read(p)?,
        None => None,
    };

    if res.offline {
        let mut resolved = if options.frozen {
            resolve_frozen_offline(&res, request, &options, lock.as_ref())?
        } else {
            resolve_offline(&res, &version_request, request, &options, lock.as_ref())?
        };
        // Offline makes no request, so only a stored revocation can refuse it
        // (docs/guides/fetch-v1.md, "Build-level revocation").
        revocation::check_installed_stored(&res, &mut resolved)?;
        return Ok(resolved);
    }
    if res.strict {
        // Strict: the cache is checked before anything is fetched into it.
        probe(&res)?;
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
        return ensure_frozen(&res, request, &res.platform, entry);
    }

    if !options.update {
        if let Some(lock) = &lock {
            if let Some(entry) = lock.entry(request, &res.platform) {
                return ensure_frozen(&res, request, &res.platform, entry);
            }
        }
    }

    let mut resolved = ensure_online(&res, &version_request, request, &options)?;

    // `update` re-resolves every locked request, so under generation 2 it
    // refuses a revoked build on every platform the lock pins
    // (docs/guides/fetch-v1.md, "Build-level revocation").
    if options.update && channel::active().revocation {
        if let Some(existing) = &lock {
            let warnings = check_locked_for_revocation(&res, existing)?;
            resolved.warnings.extend(warnings);
        }
    }

    // `update` always rewrites the lock (it exists to refresh a stale
    // entry), even when `lock_write` was not separately requested — plan
    // §6: "update re-resolves every locked request... and rewrites the
    // lock; it never merges a stale entry with a fresh one."
    if options.lock_write || options.update {
        if let Some(path) = &options.lock_path {
            let mut lock = lock.unwrap_or_default();
            if options.lock_write {
                // Plan §6: "Writing a lock for every platform the index
                // offers... downloads and verifies every platform's bundle
                // but fetches the layer only for the host's own platform."
                let (entries, warnings) =
                    lock_entries_for_all_platforms(&res, &version_request, &resolved)?;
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
    }

    Ok(resolved)
}

fn ensure_online(
    res: &Resources,
    version_request: &VersionRequest,
    request: &str,
    options: &Options,
) -> Result<Resolved> {
    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: super::http::Budget::default(),
    };
    let (fetched_index, alias_absent) = oci::fetch_by_request(&source, version_request)?;
    let index = oci::parse_index(&fetched_index.bytes, &format!("index for {request:?}"))?;
    let descriptor = oci::select_platform(&index, &res.platform)?;

    let fetched_manifest =
        oci::fetch_by_digest(&source, &descriptor.digest, constants::MANIFEST_MAX_BYTES)?;
    let manifest: oci::Manifest = serde_json::from_slice(&fetched_manifest.bytes)?;
    oci::check_platform_manifest(&manifest, &format!("manifest {}", descriptor.digest))?;
    let layer = &manifest.layers[0];

    // The entry already installed for this manifest, when it is complete.
    let policy = res.entry_policy();
    let final_dir = layout::unpacked_dir(&res.root, &descriptor.digest)?;
    let existing = if is_fully_installed(&final_dir)? {
        layout::read_verified(&final_dir)?
    } else {
        None
    };

    let trust_result =
        referrers::trusted_statement_with_listing(&source, &descriptor.digest, &res.trust);
    let (predicate, signed_by, bundle_layer_digest, bundle_manifest_digest, mut warnings, listing) =
        match trust_result {
            Ok((stmt, listing)) => {
                check_artifact_statement(&stmt, &layer.digest)?;
                (
                    stmt.predicate,
                    stmt.signed_by.clone(),
                    Some(stmt.bundle_layer_digest),
                    Some(stmt.bundle_manifest_digest),
                    Vec::new(),
                    Some(listing),
                )
            }
            Err(Error::ArtifactUntrusted(_)) if options.allow_unsigned => (
                // An entry already installed is served as it is, and its own
                // predicate stands in for the config blob, which is then not
                // requested.
                match &existing {
                    Some(record) => record.predicate.clone(),
                    None => unsigned_config(&source, &manifest)?,
                },
                String::new(),
                None,
                None,
                vec![constants::WARNING_UNSIGNED.to_string()],
                None,
            ),
            Err(Error::ArtifactUntrusted(message)) => {
                return Err(Error::ArtifactUntrusted(format!(
                    "{message}{}",
                    channel::untrusted_hint()
                )));
            }
            Err(e) => return Err(e),
        };
    // An empty `signed_by` means nothing verified: `predicate` is then the
    // manifest's own (untrusted) config blob, or an installed entry's, so none
    // of the signed-only checks below apply to it.
    let signed = !signed_by.is_empty();

    if signed {
        validate_predicate(&predicate, &res.platform, Some(version_request))?;
        // An SDK ahead of the registry (public issue #578): the alias for its
        // own fingerprint answered 404 on every base, and the tag's build is
        // signed for another. Refused from the signed statement, before the
        // installed check below and before the layer is requested, so an
        // install of that build is never reported and nothing is downloaded
        // or installed.
        channel::ahead_of_registry(alias_absent, &predicate, || {
            cached_own_build(
                &res.root,
                &res.system_dirs,
                version_request,
                &res.platform,
                policy,
            )
        })?;
    }

    // Installed counts only for an entry this call keeps (`entrypolicy`).
    // Under a verified signature that is an entry whose recorded signer the
    // call's own trust list holds: any other entry counts as not installed,
    // and the build is installed again below, from a layer checked against
    // the signed subject, so a signer is recorded only for content checked in
    // this call. With no verified signature (the call allows unsigned
    // artifacts) the entry is served as it is, with the unsigned warning.
    let keep = |record: &VerifiedRecord| {
        !signed || policy.standing(&record.signed_by) == Standing::Trusted
    };
    let already = existing.as_ref().is_some_and(keep);

    // A revocation of the candidate, from the trust listing just read (no extra
    // listing request), refuses it before the monotonic rule and before its
    // layer is requested: a revoked build is never downloaded. With the
    // override, it is installed, and its revocation stored beside it. A build
    // that is already installed is checked below instead, by the installed-build
    // check, which follows the memo and its own budget.
    let mut pending: Option<Found> = None;
    if signed && !already && channel::active().revocation {
        if let Some(listing) = listing {
            let sub = Subject::of_statement(
                &predicate,
                &descriptor.digest,
                &layer.digest,
                &res.platform,
                request,
            );
            let out =
                revocation::check_candidates(&source, &listing.revocations, &sub, &res.trust)?;
            warnings.extend(revocation::settle(res, &sub, &out, false)?);
            pending = out.verified;
        }
    }

    // Monotonicity (docs/guides/fetch-v1.md §9, `monotonic-warning`): a
    // HIGHER build within the request, already installed, is kept in place
    // of what the source now offers, with a warning, whether or not the
    // offered build is installed too. Decided as soon as the candidate's own
    // signed version/build are known and before its layer is fetched — there
    // is no point downloading bytes this call is about to discard.
    if signed {
        if let Some((dir, record)) =
            newer_installed(res, version_request, &descriptor.digest, &predicate)?
        {
            warnings.push(format!(
                "chtypes: a newer build is already installed locally ({} build {}, monotonic check) than the source just resolved ({} build {}) — keeping the existing install",
                record.version,
                record.build,
                predicate["clickhouse_version"].as_str().unwrap_or("?"),
                predicate["build"].as_str().unwrap_or("?")
            ));
            let mut resolved =
                record_to_resolved(request, &res.platform, &dir, record, "cache", true);
            resolved.warnings = warnings;
            let mut resolved = policy.admitted(resolved)?;
            // A build used without a download is checked for a revocation, at
            // most once per process (docs/guides/fetch-v1.md, "Build-level
            // revocation").
            check_used_installed(res, &mut resolved)?;
            return Ok(resolved);
        }
    }

    let (library_sha256, library_bytes, library_name) = library_fields(&predicate)?;

    let dir = if already {
        final_dir
    } else {
        let fetched_layer =
            oci::fetch_blob_by_digest(&source, &layer.digest, constants::MAX_UNPACKED_BYTES)?;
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
            bundle_digest: bundle_layer_digest.clone(),
            bundle_manifest_digest: bundle_manifest_digest.clone(),
            signed_by: signed_by.clone(),
            library: library_name.clone(),
            library_sha256: library_sha256.clone(),
            library_bytes,
            predicate: predicate.clone(),
        };
        layout::install_unpacked_keeping(&res.root, &descriptor.digest, &keep, |tmp| {
            unpack::unpack_tar(&decompressed, tmp)?;
            verify_unpacked_library(tmp, &library_name, &library_sha256, library_bytes)?;
            layout::write_atomic(
                &tmp.join(constants::CACHE_VERIFIED_RECORD),
                &record.to_json_bytes()?,
            )
        })?
    };

    if let Some(record) = layout::read_verified(&dir)? {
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
        let resolved = Resolved {
            abi_generation: channel::active().abi,
            platform: res.platform.clone(),
            request: request.to_string(),
            version: record.version,
            channel: record.channel,
            build: record.build,
            library_path: dir.join(&record.library),
            dir,
            digests: Digests {
                index: record.index_digest,
                manifest: descriptor.digest.clone(),
                layer: layer.digest.clone(),
                bundle: record.bundle_digest,
                bundle_manifest: record.bundle_manifest_digest,
            },
            predicate: record.predicate,
            signed_by: record.signed_by,
            source: fetched_manifest.base,
            already_installed: already,
            warnings,
        };
        let mut resolved = policy.admitted(resolved)?;
        if already {
            check_used_installed(res, &mut resolved)?;
        } else {
            revocation::store_pending(res, &resolved, pending.as_ref());
        }
        return Ok(resolved);
    }
    Err(Error::ArtifactCorrupt(
        "install succeeded but no verified.json was written".to_string(),
    ))
}

/// The installed-build revocation check of a build an `ensure` answers with no
/// download; its warnings join `resolved`'s.
fn check_used_installed(res: &Resources, resolved: &mut Resolved) -> Result<()> {
    let warnings = revocation::check_installed_once(res, resolved)?;
    resolved.warnings.extend(warnings);
    Ok(())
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
        let manifest_fetched =
            oci::fetch_by_digest(&source, &d.digest, constants::MANIFEST_MAX_BYTES)?;
        let manifest: oci::Manifest = serde_json::from_slice(&manifest_fetched.bytes)?;
        oci::check_platform_manifest(&manifest, &format!("manifest {}", d.digest))?;
        let layer = &manifest.layers[0];
        let (stmt, listing) =
            referrers::trusted_statement_with_listing(&source, &d.digest, &res.trust)?;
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
    let sub = Subject::of_statement(predicate, manifest, layer, platform, request);
    let out = revocation::check_candidates(source, &listing.revocations, &sub, &res.trust)?;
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
            let fetched_manifest =
                oci::fetch_by_digest(&source, &descriptor.digest, constants::MANIFEST_MAX_BYTES)?;
            let manifest: oci::Manifest = serde_json::from_slice(&fetched_manifest.bytes)?;
            oci::check_platform_manifest(&manifest, &format!("manifest {}", descriptor.digest))?;
            let layer = &manifest.layers[0];
            let (stmt, listing) =
                referrers::trusted_statement_with_listing(&source, &descriptor.digest, &res.trust)?;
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

fn ensure_frozen(
    res: &Resources,
    request: &str,
    platform: &str,
    entry: &LockEntry,
) -> Result<Resolved> {
    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: super::http::Budget::default(),
    };
    // A build already installed under exactly the pinned manifest, layer and
    // bundle digests is used as it is: zero requests (docs/guides/fetch-v1.md
    // §6; public issues #414 and #487).
    if let Some(mut resolved) = installed_by_pin(res, request, entry)? {
        // Under generation 2, the one listing a warm `--frozen` fetch makes
        // (docs/guides/fetch-v1.md §6, "Build-level revocation").
        revocation::check_frozen_installed(res, &mut resolved)?;
        return Ok(resolved);
    }

    let fetched_manifest =
        oci::fetch_by_digest(&source, &entry.manifest, constants::MANIFEST_MAX_BYTES)?;
    let manifest: oci::Manifest = serde_json::from_slice(&fetched_manifest.bytes)?;
    oci::check_platform_manifest(&manifest, &format!("manifest {}", entry.manifest))?;
    let layer = &manifest.layers[0];
    if layer.digest != entry.layer {
        return Err(Error::ArtifactCorrupt(format!(
            "frozen manifest's layer {} does not match the lock's {}",
            layer.digest, entry.layer
        )));
    }

    // `--frozen` performs NO discovery (docs/guides/fetch-v1.md §6): the
    // signature bundle is fetched by the digest the lock pins, never found
    // through the referrers API or the fallback tag.
    let bundle = oci::fetch_blob_by_digest(&source, &entry.bundle, constants::BUNDLE_MAX_BYTES)?;
    // A lock pins a signed bundle: one that does not verify under the call's
    // trust list is refused, whether or not the call allows unsigned
    // artifacts.
    let stmt = dsse::verify_bundle(&bundle.bytes, &res.trust, constants::STATEMENT_TYPE)?;
    check_artifact_statement(&stmt, &layer.digest)?;
    validate_predicate(
        &stmt.predicate,
        platform,
        Some(&VersionRequest::parse(request)?),
    )?;
    let mut warnings: Vec<String> = Vec::new();
    let (predicate, signed_by, bundle_manifest_digest): (_, _, Option<String>) =
        (stmt.predicate, stmt.signed_by.clone(), None);

    // The bundle, then (generation 2) the one revocation listing, and only then
    // the layer, so a revoked pin is never downloaded.
    let mut pending: Option<Found> = None;
    if !signed_by.is_empty() && channel::active().revocation {
        let sub = Subject::of_statement(
            &predicate,
            &entry.manifest,
            &layer.digest,
            platform,
            request,
        );
        let out = revocation::check_listing(&source, &res.trust, &sub)?;
        warnings.extend(revocation::settle(res, &sub, &out, false)?);
        pending = out.verified;
    }

    let fetched_layer =
        oci::fetch_blob_by_digest(&source, &layer.digest, constants::MAX_UNPACKED_BYTES)?;
    let decompressed = unpack::decompress_zstd(&fetched_layer.bytes)?;
    let (library_sha256, library_bytes, library_name) = library_fields(&predicate)?;
    let record = VerifiedRecord {
        platform: platform.to_string(),
        version: entry.version.clone(),
        build: entry.build.clone(),
        channel: predicate["channel"].as_str().map(str::to_string),
        index_digest: entry.index.clone(),
        manifest_digest: entry.manifest.clone(),
        layer_digest: entry.layer.clone(),
        bundle_digest: Some(entry.bundle.clone()),
        bundle_manifest_digest: bundle_manifest_digest.clone(),
        signed_by: signed_by.clone(),
        library: library_name.clone(),
        library_sha256: library_sha256.clone(),
        library_bytes,
        predicate: predicate.clone(),
    };
    // An entry in place is kept only when this call's policy serves it as it
    // is (`entrypolicy`): under a verified statement, one whose recorded signer
    // the call trusts. Any other is replaced by what was just checked against
    // the signed subject.
    let policy = res.pinned_entry_policy();
    let keep = |kept: &VerifiedRecord| policy.standing(&kept.signed_by) == Standing::Trusted;
    let dir = layout::install_unpacked_keeping(&res.root, &entry.manifest, &keep, |tmp| {
        unpack::unpack_tar(&decompressed, tmp)?;
        verify_unpacked_library(tmp, &library_name, &library_sha256, library_bytes)?;
        layout::write_atomic(
            &tmp.join(constants::CACHE_VERIFIED_RECORD),
            &record.to_json_bytes()?,
        )
    })?;
    // The record in place is the result's: this call's own, or the one kept.
    let in_place = layout::read_verified(&dir)?.unwrap_or(record);

    let resolved = policy.admitted(Resolved {
        abi_generation: channel::active().abi,
        platform: platform.to_string(),
        request: request.to_string(),
        version: entry.version.clone(),
        channel: in_place.channel,
        build: entry.build.clone(),
        library_path: dir.join(&in_place.library),
        dir,
        digests: Digests {
            index: entry.index.clone(),
            manifest: entry.manifest.clone(),
            layer: entry.layer.clone(),
            bundle: Some(entry.bundle.clone()),
            bundle_manifest: bundle_manifest_digest,
        },
        predicate: in_place.predicate,
        signed_by: in_place.signed_by,
        source: fetched_manifest.base,
        already_installed: false,
        warnings,
    })?;
    revocation::store_pending(res, &resolved, pending.as_ref());
    Ok(resolved)
}

/// The installed build a lock entry pins, with no network: an unpacked
/// directory named by the pinned manifest digest, in the cache or a system
/// directory, whose `verified.json` is for this platform and records exactly
/// the pinned manifest, layer and bundle digests. `None` when none matches.
fn installed_by_pin(res: &Resources, request: &str, entry: &LockEntry) -> Result<Option<Resolved>> {
    Ok(lookup_by_pin(res, request, entry)?.0)
}

/// [`installed_by_pin`], also saying whether a record exists under the
/// pinned manifest but disagrees with the pin, and which entries that match
/// the pin the call's trust policy refused (`entrypolicy`).
fn lookup_by_pin(
    res: &Resources,
    request: &str,
    entry: &LockEntry,
) -> Result<(Option<Resolved>, bool, PassedOver)> {
    let policy = res.pinned_entry_policy();
    let mut over = PassedOver::default();
    let mut mismatch = false;
    for (i, root) in layout::search_roots(&res.root, &res.system_dirs)
        .iter()
        .enumerate()
    {
        let dir = layout::unpacked_dir(root, &entry.manifest)?;
        let Some(record) = layout::read_verified(&dir)? else {
            continue;
        };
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
            let signed_by = record.signed_by.clone();
            let resolved = record_to_resolved(request, &res.platform, &dir, record, &source, true);
            match policy.admit(resolved) {
                Some(resolved) => return Ok((Some(resolved), false, over)),
                None => {
                    over.note(&signed_by);
                    continue;
                }
            }
        }
        mismatch = true;
    }
    Ok((None, mismatch, over))
}

/// `--frozen --offline`: verify the installed build against the lock with
/// zero network. No lock, no entry for the request, or an installed record
/// that does not match the pin is `CHTYPES_ARTIFACT_PINNED`; a pinned build
/// that is not installed is `CHTYPES_ARTIFACT_MISSING`.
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
        (Some(mut resolved), _, _) => {
            // The cache probe's warnings, then the entry's own.
            let own = std::mem::replace(&mut resolved.warnings, warnings);
            resolved.warnings.extend(own);
            Ok(resolved)
        }
        // The pinned build is installed, and this call's policy refuses it.
        (None, _, over) if over.any() => Err(over.error(request, &res.platform)),
        (None, true, _) => Err(Error::ArtifactPinned(format!(
            "--frozen --offline: the installed build for {request} ({}) does not match the lock's pin {}",
            res.platform, entry.manifest
        ))),
        (None, false, _) => Err(Error::ArtifactMissing(with_notes(
            &format!(
                "--frozen --offline: the build the lock pins ({}) is not installed for {request} ({})",
                entry.manifest, res.platform
            ),
            &notes_for(res),
        ))),
    }
}

fn resolve_offline(
    res: &Resources,
    version_request: &VersionRequest,
    request: &str,
    _options: &Options,
    lock: Option<&Lock>,
) -> Result<Resolved> {
    let warnings = probe(res)?;
    let policy = res.entry_policy();
    if let Some(lock) = lock {
        if let Some(entry) = lock.entry(request, &res.platform) {
            let dir = layout::unpacked_dir(&res.root, &entry.manifest)?;
            if let Some(record) = layout::read_verified(&dir)? {
                // The build the lock names is the only one that answers, so an
                // entry the call's policy refuses fails the call. A lock pins
                // a signed bundle, so the unsigned allowance does not apply.
                let pinned = res.pinned_entry_policy();
                let over = PassedOver::of(&record.signed_by);
                let resolved =
                    record_to_resolved(request, &res.platform, &dir, record, "cache", true);
                return pinned
                    .admit(resolved)
                    .ok_or_else(|| over.error(request, &res.platform));
            }
            // Not yet unpacked: the lock still names an exact digest, so
            // install it from local blobs only (`offline-frozen`) — no
            // need for find_index_candidate's annotation search, the lock
            // already says exactly which manifest.
            let resolved = install_from_local_blobs(
                &res.root,
                &res.root,
                &entry.manifest,
                &res.platform,
                &res.trust,
            )?;
            return policy.admitted(Resolved {
                request: request.to_string(),
                ..resolved
            });
        }
    }
    let mut over = PassedOver::default();
    match find_installed(
        &res.root,
        &res.system_dirs,
        version_request,
        &res.platform,
        policy,
        &mut over,
    )? {
        Some((dir, record, source)) => policy.admitted(Resolved {
            warnings,
            ..record_to_resolved(request, &res.platform, &dir, record, &source, true)
        }),
        // Installed entries satisfy the request, and the call's policy
        // refused every one of them.
        None if over.any() => Err(over.error(request, &res.platform)),
        None => Err(Error::ArtifactMissing(with_notes(
            &format!(
                "--offline: nothing installed satisfies {request} for {}",
                res.platform
            ),
            &notes_for(res),
        ))),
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
    let res = resources(&mut options)?;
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

/// The build id of the newest cached record of this SDK's OWN fingerprint that
/// answers the request (`find_installed`'s filter), empty when it names none,
/// or `None` when the cache holds no such record (public issue #581). Only an
/// entry `policy` serves counts.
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
        for (_, record) in layout::list_verified(dir).unwrap_or_default() {
            if record.platform != platform
                || !version_request.matches(&record.version)
                || !channel::visible(&record.predicate)
                || !policy.serves(&record.signed_by)
            {
                continue;
            }
            let better = best.as_ref().is_none_or(|b| {
                (version_key(&record.version), build_key(&record.build))
                    > (version_key(&b.version), build_key(&b.build))
            });
            if better {
                best = Some(record);
            }
        }
    }
    best.map(|r| r.build)
}

/// `resolve_installed(request, platform, options)`: never touches the
/// network (plan §1.3) — what a loader calls on every open.
pub fn resolve_installed(
    request: &str,
    platform: &str,
    mut options: Options,
) -> Result<Option<Resolved>> {
    let version_request = VersionRequest::parse(request)?;
    options.platform = Some(platform.to_string());
    let res = resources(&mut options)?;
    let warnings = probe(&res)?;
    let policy = res.entry_policy();
    let mut over = PassedOver::default();
    match find_installed(
        &res.root,
        &res.system_dirs,
        &version_request,
        &res.platform,
        policy,
        &mut over,
    )? {
        Some((dir, record, source)) => policy
            .admitted(Resolved {
                warnings,
                ..record_to_resolved(request, &res.platform, &dir, record, &source, true)
            })
            .map(Some),
        // Installed entries satisfy the request, and the call's policy
        // refused every one of them (`entrypolicy`).
        None if over.any() => Err(over.error(request, &res.platform)),
        None => Ok(None),
    }
}

/// `list_installed(options)`: every verified install in the cache, then the
/// system directories.
pub fn list_installed(mut options: Options) -> Result<Vec<Resolved>> {
    let res = resources(&mut options)?;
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
        out.push(verify_one_with_revocation(&res, &dir, &record));
    }
    for sysdir in &res.system_dirs {
        for (dir, record) in layout::list_verified(sysdir).unwrap_or_default() {
            out.push(verify_one_with_revocation(&res, &dir, &record));
        }
    }
    Ok(out)
}

/// [`verify_one_install`], and under generation 2 the entry's stored
/// revocation, when it verifies: the build is then reported revoked
/// (docs/guides/fetch-v1.md, "Build-level revocation").
fn verify_one_with_revocation(
    res: &Resources,
    dir: &Path,
    record: &VerifiedRecord,
) -> VerifyResult {
    let mut result = verify_one_install(dir, record);
    if !channel::active().revocation {
        return result;
    }
    let Ok(body) = std::fs::read(dir.join(constants::CACHE_REVOCATION_RECORD)) else {
        return result;
    };
    let resolved = record_to_resolved("", &record.platform, dir, record.clone(), "cache", true);
    let sub = Subject::of_resolved(res, &resolved);
    if let Ok(rev) = revocation::verify_revocation(&body, &res.trust, &sub) {
        let text = revocation::revoked_text(&sub, &rev);
        result.detail.clone_from(&text);
        result.revocation = Some(rev.with_message(text));
    }
    result
}

/// The installed-build revocation check a registry makes after
/// [`resolve_installed`] answers and before it loads the build
/// (docs/guides/fetch-v1.md §9, `check_installed`): the stored record, then,
/// unless offline, at most one check per build per process, with one attempt
/// per base, no backoff and one 5 s deadline. Returns the warnings the open
/// prints, or `CHTYPES_ARTIFACT_REVOKED`, or in strict mode the transport's
/// error. Under the v1 contract it makes no revocation check.
///
/// Before that, on every contract, it applies the call's trust policy to the
/// entry's record (`entrypolicy`): an entry the call refuses is
/// `CHTYPES_ARTIFACT_UNTRUSTED`, and one served only because the call allows
/// unsigned artifacts adds the unsigned warning. An entry whose record cannot
/// be read is left to the load that follows.
pub fn check_installed(resolved: &Resolved, mut options: Options) -> Result<Vec<String>> {
    let res = resources(&mut options)?;
    let mut warnings = Vec::new();
    if let Some(record) = layout::read_verified(&resolved.dir)? {
        match res.entry_policy().standing(&record.signed_by) {
            Standing::Trusted => {}
            Standing::Unverified => warnings.push(constants::WARNING_UNSIGNED.to_string()),
            Standing::Refused => {
                return Err(PassedOver::of(&record.signed_by).refusal(&resolved.dir));
            }
        }
    }
    warnings.extend(revocation::check_installed_once(&res, resolved)?);
    Ok(warnings)
}

/// Forgets every kept revocation outcome, as a new process would: a
/// conformance runner calls it before every case.
#[cfg(test)]
#[allow(unused_imports)]
pub use super::revocation::reset_revocation_memo_for_tests;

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

/// The generic signed-artifact fetch (plan §1.3): for a tag or digest fetched
/// directly within `repository_bases` (the fixtures shape), find and verify
/// its own signature referrer, then return the verified content bytes.
/// For `expected_predicate_type` = `PREDICATE_TYPE_GOLDENS`, `reference` is a
/// PLATFORM manifest digest and the result is its highest-`revision` verified
/// goldens referrer ([`super::goldens::fetch_goldens`]).
pub fn fetch_signed(
    repository_bases: &[String],
    reference: &str,
    expected_predicate_type: &str,
    options: &mut Options,
) -> Result<(Vec<u8>, serde_json::Value, Digests)> {
    // Under the dev channel the bases a caller names are an override too: it
    // fetches only from its own base (rule r6), whatever is passed.
    channel::warn_overrides(options);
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
    let clock = options
        .clock
        .take()
        .unwrap_or_else(|| Box::new(super::http::RealClock));
    let client = Client::with_clock(clock);
    let token = options
        .token
        .clone()
        .or_else(|| std::env::var(constants::ENV_TOKEN_NAME).ok());
    let auth = AuthConfig {
        static_token: token,
    };
    let trust = dsse::trusted_keys(options.trusted_keys.as_deref())?;
    let source = Source {
        bases: repository_bases,
        client: &client,
        auth: &auth,
        budget: super::http::Budget::default(),
    };

    if expected_predicate_type == constants::PREDICATE_TYPE_GOLDENS {
        // Goldens are a referrer of a platform manifest (D7) and the registry
        // is append-only, so `reference` names the PLATFORM manifest and the
        // highest-revision verified goldens referrer is returned
        // (docs/guides/fetch-v1.md §9; goldens.rs).
        return super::goldens::fetch_goldens(&source, reference, &trust);
    }

    let fetched = if reference.starts_with("sha256:") {
        oci::fetch_by_digest(&source, reference, constants::MANIFEST_MAX_BYTES)?
    } else {
        oci::fetch_by_tag(&source, reference)?
    };
    let manifest: oci::Manifest = serde_json::from_slice(&fetched.bytes)?;
    if manifest.media_type.as_deref() != Some(constants::MEDIA_TYPE_MANIFEST) {
        return Err(Error::SourceIncompatible(format!(
            "{reference} has unrecognized mediaType {:?}",
            manifest.media_type
        )));
    }
    let manifest_digest = if reference.starts_with("sha256:") {
        reference.to_string()
    } else {
        format!("sha256:{}", oci::sha256_hex(&fetched.bytes))
    };
    let [layer] = manifest.layers.as_slice() else {
        return Err(Error::ArtifactCorrupt(format!(
            "{reference} has {} layers, want exactly 1",
            manifest.layers.len()
        )));
    };

    let stmt = referrers::find_trusted_statement(&source, &manifest_digest, &trust)?;
    if stmt.predicate_type != expected_predicate_type {
        return Err(Error::ArtifactCorrupt(format!(
            "{reference}'s signature predicateType is {:?}, want {:?}",
            stmt.predicate_type, expected_predicate_type
        )));
    }
    if stmt.subject_sha256 != strip_sha256(&layer.digest)? {
        return Err(Error::ArtifactCorrupt(format!(
            "{reference}'s signed subject does not match its own layer {}",
            layer.digest
        )));
    }

    let blob = oci::fetch_blob_by_digest(&source, &layer.digest, constants::MAX_UNPACKED_BYTES)?;
    Ok((
        blob.bytes,
        stmt.predicate,
        Digests {
            index: None,
            manifest: manifest_digest,
            layer: layer.digest.clone(),
            bundle: Some(stmt.bundle_layer_digest),
            bundle_manifest: Some(stmt.bundle_manifest_digest),
        },
    ))
}

fn strip_sha256(digest: &str) -> Result<String> {
    digest
        .strip_prefix("sha256:")
        .map(str::to_string)
        .ok_or_else(|| Error::ArtifactCorrupt(format!("digest {digest:?} is not sha256:<hex>")))
}

/// Whether `dir` holds a complete install: `verified.json` **and** the
/// library file it names, both present. A record surviving alone (the
/// library removed or corrupted out of band) must not short-circuit a
/// re-fetch, or `ensure()`'s "the library file exists on disk" guarantee
/// (plan §1.3) would not hold on the cache-hit path.
fn is_fully_installed(dir: &Path) -> Result<bool> {
    let Some(record) = layout::read_verified(dir)? else {
        return Ok(false);
    };
    Ok(dir.join(&record.library).is_file())
}

/// Pull `library`/`library_sha256`/`library_bytes` out of a verified,
/// non-null predicate. Each is required: a signed predicate missing one is
/// malformed, and silently skipping the hash/size check it exists for would
/// accept unverified library bytes — this fails loudly instead.
fn library_fields(predicate: &serde_json::Value) -> Result<(String, u64, String)> {
    let library_sha256 = predicate
        .get("library_sha256")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            Error::ArtifactCorrupt("signed predicate has no library_sha256".to_string())
        })?
        .to_string();
    let library_bytes = predicate
        .get("library_bytes")
        .and_then(|v| v.as_u64())
        .ok_or_else(|| {
            Error::ArtifactCorrupt("signed predicate has no library_bytes".to_string())
        })?;
    let library_name = predicate
        .get("library")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| Error::ArtifactCorrupt("signed predicate has no library".to_string()))?
        .to_string();
    Ok((library_sha256, library_bytes, library_name))
}

/// Re-hash the just-unpacked library against the signed predicate's
/// `library_sha256`/`library_bytes`, inside the install's temp directory
/// (before the atomic rename that makes it visible as installed).
fn verify_unpacked_library(
    tmp: &Path,
    library_name: &str,
    library_sha256: &str,
    library_bytes: u64,
) -> Result<()> {
    let lib_path = tmp.join(library_name);
    let lib_bytes = std::fs::read(&lib_path)
        .map_err(|e| Error::ArtifactCorrupt(format!("library {}: {e}", lib_path.display())))?;
    oci::verify_digest(&lib_bytes, &format!("sha256:{library_sha256}"))?;
    if lib_bytes.len() as u64 != library_bytes {
        return Err(Error::ArtifactCorrupt(format!(
            "library is {} bytes, the signed predicate says {library_bytes}",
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
                "predicate.abi is {:?}, want the integer {abi}",
                predicate.get("abi"),
            )));
        }
    }
    if predicate.get("os").and_then(|v| v.as_str()) != Some(plat.os) {
        return Err(Error::ArtifactCorrupt(format!(
            "predicate.os is {:?}, want {:?}",
            predicate.get("os"),
            plat.os
        )));
    }
    if predicate.get("arch").and_then(|v| v.as_str()) != Some(plat.architecture) {
        return Err(Error::ArtifactCorrupt(format!(
            "predicate.arch is {:?}, want {:?}",
            predicate.get("arch"),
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
                "predicate.clickhouse_version {version:?} does not lie within the request"
            )));
        }
    }
    Ok(())
}

/// Under `allow_unsigned`, with no signature to read the library's name and
/// hashes from: the manifest's own config blob, which carries the same
/// fields value-for-value (layout-v2 §4.1) but was never verified — which is
/// exactly why the caller reports it as unsigned and never as signed.
pub(super) fn unsigned_config(
    source: &Source<'_>,
    manifest: &oci::Manifest,
) -> Result<serde_json::Value> {
    let config = manifest
        .config
        .as_ref()
        .ok_or_else(|| Error::ArtifactCorrupt("manifest has no config descriptor".to_string()))?;
    let fetched = oci::fetch_blob_by_digest(source, &config.digest, constants::MANIFEST_MAX_BYTES)?;
    let value: serde_json::Value = serde_json::from_slice(&fetched.bytes)
        .map_err(|e| Error::ArtifactCorrupt(format!("config blob is not valid JSON: {e}")))?;
    if !value.is_object() {
        return Err(Error::ArtifactCorrupt(
            "config blob is not a JSON object".to_string(),
        ));
    }
    Ok(value)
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
            "signed statement predicateType is {:?}, want {:?}",
            stmt.predicate_type,
            constants::PREDICATE_TYPE_ARTIFACT
        )));
    }
    if stmt.subject_sha256 != strip_sha256(layer_digest)? {
        return Err(Error::ArtifactCorrupt(format!(
            "signed subject {} does not match the manifest's layer {layer_digest}",
            stmt.subject_sha256
        )));
    }
    Ok(())
}

/// The newest already-installed build (same platform, a different
/// manifest) that is strictly newer than the candidate — the same version
/// with a higher `build`, or a higher version still inside the request —
/// or `None`. The monotonic check: such an install is kept rather than
/// swapped for what the source now offers. Under the dev channel only an
/// install of its own fingerprint counts ([`channel::visible`]): a newer build
/// of another fingerprint, installed by another dev SDK, is never kept over
/// this one's own. Only an entry the call's trust policy serves counts
/// (`entrypolicy`).
fn newer_installed(
    res: &Resources,
    version_request: &VersionRequest,
    candidate_manifest: &str,
    predicate: &serde_json::Value,
) -> Result<Option<(PathBuf, VerifiedRecord)>> {
    if version_request.is_literal() {
        return Ok(None);
    }
    let cand_version = predicate["clickhouse_version"].as_str().unwrap_or("");
    let cand_build = predicate["build"].as_str().unwrap_or("");
    let policy = res.entry_policy();
    let mut best: Option<(PathBuf, VerifiedRecord)> = None;
    for (dir, rec) in layout::list_verified(&res.root)? {
        if rec.platform != res.platform
            || rec.manifest_digest == candidate_manifest
            || !version_request.matches(&rec.version)
            || !channel::visible(&rec.predicate)
            || !policy.serves(&rec.signed_by)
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
                (version_key(&rec.version), build_key(&rec.build))
                    > (version_key(&b.version), build_key(&b.build))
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

/// Scan the cache, then each system directory in order, for the record with
/// the newest (version, then build) matching `version_request` for
/// `platform`. When nothing is already verified, also try a **pre-seeded**
/// `index.json` entry (plan §1, docs/guides/fetch-v1.md §1: "a pre-seeded
/// layout has entries in `index.json` with no corresponding `unpacked/`
/// directory... the first request for one verifies it against its
/// signature exactly as a freshly downloaded layer would, then unpacks
/// it") — entirely offline, from local blobs only.
///
/// An entry that satisfies the request and that `policy` refuses is skipped,
/// in every root, and noted in `over` (`entrypolicy`).
pub(super) fn find_installed(
    root: &Path,
    system_dirs: &[PathBuf],
    version_request: &VersionRequest,
    platform: &str,
    policy: EntryPolicy<'_>,
    over: &mut PassedOver,
) -> Result<Option<(PathBuf, VerifiedRecord, String)>> {
    let trust = policy.trust;
    let mut best: Option<(PathBuf, VerifiedRecord, String)> = None;
    let mut consider = |dir: PathBuf, record: VerifiedRecord, source: String| {
        // Under the dev channel, only its own fingerprint's builds (channel::visible).
        if record.platform != platform
            || !version_request.matches(&record.version)
            || !channel::visible(&record.predicate)
        {
            return;
        }
        if !policy.serves(&record.signed_by) {
            over.note(&record.signed_by);
            return;
        }
        let better = match &best {
            None => true,
            Some((_, b, _)) => {
                (version_key(&record.version), build_key(&record.build))
                    > (version_key(&b.version), build_key(&b.build))
            }
        };
        if better {
            best = Some((dir, record, source));
        }
    };
    for (dir, record) in layout::list_verified(root)? {
        consider(dir, record, "cache".to_string());
    }
    for sysdir in system_dirs {
        for (dir, record) in layout::list_verified(sysdir).unwrap_or_default() {
            let source = format!("system:{}", sysdir.display());
            consider(dir, record, source);
        }
    }
    if best.is_some() {
        return Ok(best);
    }

    // Nothing already unpacked: look for a pre-seeded index.json entry, in
    // the cache first, then each system directory, and install it from
    // local blobs only (no network, regardless of caller).
    if let Some((dir, record)) = install_preseeded(root, root, version_request, platform, trust)? {
        if policy.serves(&record.signed_by) {
            return Ok(Some((dir, record, "cache".to_string())));
        }
        over.note(&record.signed_by);
    }
    for sysdir in system_dirs {
        // Read blobs from the (read-only) system directory; write the
        // unpacked result into the writable cache root.
        if let Some((dir, record)) =
            install_preseeded(sysdir, root, version_request, platform, trust)?
        {
            if policy.serves(&record.signed_by) {
                return Ok(Some((dir, record, format!("system:{}", sysdir.display()))));
            }
            over.note(&record.signed_by);
        }
    }
    Ok(None)
}

/// Every `index.json` entry of `layout_root` that is for `platform`, verified
/// and unpacked from local blobs into `cache_root`, keeping those whose
/// SIGNED version lies within `version_request`; the newest wins. An
/// entry's own annotations are never believed: the version a request is
/// matched against is the one inside its verified predicate (a pre-seeded
/// layout written by `oras copy` annotates with the tag it was copied
/// from, e.g. `26.1`, not the build's version). An entry that fails to
/// verify, or whose blobs are absent, is skipped, not fatal.
fn install_preseeded(
    layout_root: &Path,
    cache_root: &Path,
    version_request: &VersionRequest,
    platform: &str,
    trust: &[TrustedKey],
) -> Result<Option<(PathBuf, VerifiedRecord)>> {
    // An index.json that is missing, unreadable or not an index has nothing
    // pre-seeded to offer, as in every binding: what could not be read is the
    // cache-fault probe's to warn about, or in strict mode to refuse (public
    // issue #486).
    let index_path = layout_root.join("index.json");
    let Ok(bytes) = std::fs::read(&index_path) else {
        return Ok(None);
    };
    let Ok(index) = serde_json::from_slice::<oci::Index>(&bytes) else {
        return Ok(None);
    };
    let plat = constants::PLATFORMS
        .iter()
        .find(|p| p.key == platform)
        .ok_or_else(|| Error::InvalidInput(format!("unknown platform {platform:?}")))?;
    // Pass 1: the entries still pre-seeded, each with its manifest read; no
    // layer is read here. An entry fully installed in either root is not
    // pre-seeded (docs/guides/fetch-v1.md §6): the record lookup before this
    // scan has already read it, so it costs no blob read here.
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
        if is_fully_installed(&dir).unwrap_or(false) {
            continue;
        }
        if layout_root != cache_root {
            if let Ok(dir) = layout::unpacked_dir(layout_root, &d.digest) {
                if is_fully_installed(&dir).unwrap_or(false) {
                    continue;
                }
            }
        }
        candidates.push(&d.digest);
        if let Ok(Some(bytes)) = layout::read_blob(layout_root, &d.digest) {
            if let Ok(m) = serde_json::from_slice::<oci::Manifest>(&bytes) {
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
        let Ok(resolved) = install_from_local_blobs_for(
            layout_root,
            cache_root,
            digest,
            platform,
            trust,
            Some(version_request),
            Some(&refs),
        ) else {
            continue;
        };
        let Some(record) = layout::read_verified(&resolved.dir)? else {
            continue;
        };
        // An entry installed before (by another SDK) is returned above without
        // being re-verified, so the dev channel's filter is applied here too.
        if !channel::visible(&record.predicate) {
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
            best = Some((resolved.dir, record));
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
    install_from_local_blobs_for(
        layout_root,
        cache_root,
        manifest_digest,
        platform,
        trust,
        None,
        None,
    )
}

/// [`install_from_local_blobs`], additionally refusing (before anything is
/// unpacked) a signed predicate whose version does not lie within `request`.
/// `refs` is the layout's signature referrers when the caller has already
/// scanned for them ([`referrers::local_referrers`]).
fn install_from_local_blobs_for(
    layout_root: &Path,
    cache_root: &Path,
    manifest_digest: &str,
    platform: &str,
    trust: &[TrustedKey],
    request: Option<&VersionRequest>,
    refs: Option<&referrers::LocalReferrers>,
) -> Result<Resolved> {
    let already = is_fully_installed(&layout::unpacked_dir(cache_root, manifest_digest)?)?;
    let dir = if already {
        layout::unpacked_dir(cache_root, manifest_digest)?
    } else {
        let manifest_bytes = layout::read_blob(layout_root, manifest_digest)?.ok_or_else(|| {
            Error::ArtifactMissing(format!("no local blob for manifest {manifest_digest}"))
        })?;
        oci::verify_digest(&manifest_bytes, manifest_digest)?;
        let manifest: oci::Manifest = serde_json::from_slice(&manifest_bytes)?;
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
        let (library_sha256, library_bytes, library_name) = library_fields(&stmt.predicate)?;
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
        layout::install_unpacked(cache_root, manifest_digest, |tmp| {
            unpack::unpack_tar(&decompressed, tmp)?;
            verify_unpacked_library(tmp, &library_name, &library_sha256, library_bytes)?;
            layout::write_atomic(
                &tmp.join(constants::CACHE_VERIFIED_RECORD),
                &record.to_json_bytes()?,
            )
        })?
    };
    let record = layout::read_verified(&dir)?.ok_or_else(|| {
        Error::ArtifactCorrupt(format!(
            "{}: missing verified.json after a local-blob install",
            dir.display()
        ))
    })?;
    // The request is checked against the SIGNED version on EVERY path, the
    // already-unpacked one included: a build that is merely present in the
    // cache must never answer a request it does not satisfy.
    if let Some(request) = request {
        if record.platform != platform || !request.matches(&record.version) {
            return Err(Error::ArtifactMissing(format!(
                "installed {} ({}) does not satisfy the request",
                record.version, record.platform
            )));
        }
    }
    Ok(record_to_resolved(
        "", platform, &dir, record, "cache", already,
    ))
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

/// Public issue #486, the behavior fixes: one root order, read-only lookups
/// that create nothing, the 0.x hint, and modes that follow the umask. Every
/// fault is made by a real write, never by a stubbed reader.
#[cfg(test)]
mod cache_roots_tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn scratch(name: &str) -> PathBuf {
        use std::time::{SystemTime, UNIX_EPOCH};
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        std::env::temp_dir().join(format!(
            "ocifetch-486-{name}-{}-{nanos:x}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ))
    }

    /// One record installed by hand under `root`, as any binding leaves it;
    /// returns the entry directory.
    fn write_record(root: &Path, version: &str, build: &str) -> PathBuf {
        let library = format!("library {version} {build}");
        let manifest = oci::sha256_hex(format!("{}{version}{build}", root.display()).as_bytes());
        let record = VerifiedRecord {
            platform: "linux-arm64".to_string(),
            version: version.to_string(),
            build: build.to_string(),
            channel: None,
            index_digest: None,
            manifest_digest: format!("sha256:{manifest}"),
            layer_digest: format!("sha256:{}", "c".repeat(64)),
            bundle_digest: None,
            bundle_manifest_digest: None,
            // A signer the channel's own trust list holds, as a verified
            // install records.
            signed_by: dsse::trusted_keys(None).unwrap()[0].keyid.clone(),
            library: "lib.so".to_string(),
            library_sha256: oci::sha256_hex(library.as_bytes()),
            library_bytes: library.len() as u64,
            predicate: serde_json::json!({"clickhouse_version": version, "build": build}),
        };
        let entry = root.join(constants::CACHE_UNPACKED_DIR).join(&manifest);
        layout::write_atomic(&entry.join("lib.so"), library.as_bytes()).unwrap();
        layout::write_atomic(
            &entry.join(constants::CACHE_VERIFIED_RECORD),
            &record.to_json_bytes().unwrap(),
        )
        .unwrap();
        entry
    }

    fn options(cache: &Path, system_dirs: Vec<PathBuf>) -> Options {
        Options {
            platform: Some("linux-arm64".to_string()),
            cache_dir: Some(cache.to_string_lossy().into_owned()),
            system_dirs,
            ..Options::default()
        }
    }

    /// The cache and the system dirs are one search: the newest (version,
    /// build) wins, a tie goes to the earlier root, and `list_installed` and
    /// `verify_installed` read the same roots.
    #[test]
    fn resolve_list_and_verify_read_every_root_newest_first() {
        // The v1 cache rules these cases specify: a fixture cache used whole.
        let _v1 = channel::use_fetch_v1_for_tests();
        for (cache_vb, sys_vb, system_wins) in [
            (
                ("26.8.1.1", "20260801.000001"),
                ("26.8.2.1", "20260802.000001"),
                true,
            ),
            (
                ("26.8.1.1", "20260801.000001"),
                ("26.8.1.1", "20260801.000002"),
                true,
            ),
            (
                ("26.8.2.1", "20260802.000001"),
                ("26.8.1.1", "20260801.000001"),
                false,
            ),
            (
                ("26.8.1.1", "20260801.000001"),
                ("26.8.1.1", "20260801.000001"),
                false,
            ),
        ] {
            let base = scratch("roots");
            let (cache, sys) = (base.join("cache"), base.join("system"));
            let cache_entry = write_record(&cache, cache_vb.0, cache_vb.1);
            let sys_entry = write_record(&sys, sys_vb.0, sys_vb.1);
            let got = resolve_installed("26.8", "linux-arm64", options(&cache, vec![sys.clone()]))
                .unwrap()
                .expect("a record answers 26.8");
            let (want_dir, want_source) = if system_wins {
                (sys_entry.clone(), format!("system:{}", sys.display()))
            } else {
                (cache_entry.clone(), "cache".to_string())
            };
            assert_eq!((&got.dir, &got.source), (&want_dir, &want_source));
            let mut offline = options(&cache, vec![sys.clone()]);
            offline.offline = true;
            assert_eq!(ensure("26.8", offline).unwrap().dir, want_dir);
            let listed: Vec<PathBuf> = list_installed(options(&cache, vec![sys.clone()]))
                .unwrap()
                .into_iter()
                .map(|r| r.dir)
                .collect();
            assert_eq!(listed, vec![cache_entry.clone(), sys_entry.clone()]);
            let verified: Vec<(PathBuf, bool)> =
                verify_installed(options(&cache, vec![sys.clone()]))
                    .unwrap()
                    .into_iter()
                    .map(|r| (r.dir, r.ok))
                    .collect();
            assert_eq!(verified, vec![(cache_entry, true), (sys_entry, true)]);
            let _ = std::fs::remove_dir_all(&base);
        }
    }

    /// `search_dirs` is the order a lookup reads (public issue #530): records
    /// seeded, last to first, in the directories it names are answered by the
    /// earliest of them (a tie goes to the earlier root).
    #[test]
    fn search_dirs_is_the_order_a_lookup_reads() {
        // The v1 cache rules these cases specify: a fixture cache used whole.
        let _v1 = channel::use_fetch_v1_for_tests();
        let base = scratch("search-dirs");
        let (cache, a, b) = (base.join("cache"), base.join("a"), base.join("b"));
        let opts = || options(&cache, vec![a.clone(), b.clone()]);
        let dirs = search_dirs(&opts()).unwrap();
        assert_eq!(dirs, vec![cache.clone(), a.clone(), b.clone()]);
        for dir in dirs.iter().skip(1).rev() {
            let entry = write_record(dir, "26.8.1.1", "20260801.000001");
            let got = resolve_installed("26.8", "linux-arm64", opts())
                .unwrap()
                .expect("a record answers 26.8");
            assert_eq!(
                (&got.dir, &got.source),
                (&entry, &format!("system:{}", dir.display()))
            );
        }
        let _ = std::fs::remove_dir_all(&base);
    }

    /// A relative cache directory is resolved against the cwd once, so the
    /// answer's `dir` and `library_path` are absolute (public issue #541).
    #[test]
    fn relative_cache_dir_resolves_to_absolute() {
        // The v1 cache rules these cases specify: a fixture cache used whole.
        let _v1 = channel::use_fetch_v1_for_tests();
        let base = scratch("relative");
        write_record(&base.join("cache"), "26.8.1.1", "20260801.000001");
        // Reach the seeded cache by a path relative to the cwd (`..` up to the
        // root, then down), so the test needs no process-wide chdir.
        let depth = std::env::current_dir().unwrap().components().count() - 1;
        let mut relative = PathBuf::new();
        for _ in 0..depth {
            relative.push("..");
        }
        relative.push(base.strip_prefix("/").unwrap().join("cache"));
        assert!(relative.is_relative());
        let got = resolve_installed("26.8", "linux-arm64", options(&relative, Vec::new()))
            .unwrap()
            .expect("a record answers 26.8");
        assert!(got.dir.is_absolute(), "{:?}", got.dir);
        assert!(got.library_path.is_absolute(), "{:?}", got.library_path);
        assert!(!got.dir.components().any(|c| c.as_os_str() == ".."));
        let _ = std::fs::remove_dir_all(&base);
    }

    /// Every path under `root` with its size, or `None` when `root` is absent.
    fn tree_of(root: &Path) -> Option<Vec<(PathBuf, u64)>> {
        fn walk(dir: &Path, out: &mut Vec<(PathBuf, u64)>) {
            let mut entries: Vec<_> = std::fs::read_dir(dir)
                .unwrap()
                .map(|e| e.unwrap().path())
                .collect();
            entries.sort();
            for p in entries {
                let md = std::fs::symlink_metadata(&p).unwrap();
                out.push((p.clone(), md.len()));
                if md.is_dir() {
                    walk(&p, out);
                }
            }
        }
        std::fs::symlink_metadata(root).ok()?;
        let mut out = Vec::new();
        walk(root, &mut out);
        Some(out)
    }

    /// What a 0.x install left behind: `<minor>/manifest.json`, no `oci-layout`.
    fn zero_x_registry(root: &Path) {
        for (rel, body) in [
            ("26.1/manifest.json", "{}"),
            ("26.1/libchtypes.so", "0.x library"),
            ("patches/26.1.3.4/manifest.json", "{}"),
        ] {
            layout::write_atomic(&root.join(rel), body.as_bytes()).unwrap();
        }
    }

    /// `resolve_installed`, `list_installed`, `verify_installed` and an
    /// offline `ensure` create nothing, whether the cache is missing or holds
    /// a 0.x registry.
    #[test]
    fn read_only_lookups_create_nothing() {
        // The v1 cache rules these cases specify: a fixture cache used whole.
        let _v1 = channel::use_fetch_v1_for_tests();
        let base = scratch("readonly");
        let zero_x = base.join("zero-x");
        zero_x_registry(&zero_x);
        let no_system = base.join("no-such-system-dir");
        for cache in [base.join("no-such-cache"), zero_x] {
            let before = tree_of(&cache);
            let opts = || options(&cache, vec![no_system.clone()]);
            assert!(
                resolve_installed("26.1", "linux-arm64", opts())
                    .unwrap()
                    .is_none()
            );
            assert!(list_installed(opts()).unwrap().is_empty());
            assert!(verify_installed(opts()).unwrap().is_empty());
            let mut offline = opts();
            offline.offline = true;
            assert!(matches!(
                ensure("26.1", offline),
                Err(Error::ArtifactMissing(_))
            ));
            assert_eq!(tree_of(&cache), before, "{} changed", cache.display());
            assert!(tree_of(&no_system).is_none());
        }
        let _ = std::fs::remove_dir_all(&base);
    }

    /// A MISSING answer from a 0.x registry names it and the v1 root; a 1.x
    /// cache without an `oci-layout` and an empty one carry no hint.
    #[test]
    fn missing_carries_the_zero_x_hint() {
        // The v1 cache rules these cases specify: a fixture cache used whole.
        let _v1 = channel::use_fetch_v1_for_tests();
        let base = scratch("hint");
        let zero_x = base.join("zero-x");
        zero_x_registry(&zero_x);
        let hint = format!(
            "{} holds a 0.x registry (26.1/manifest.json); chtypes 1.x uses an OCI layout at \
             ${{XDG_CACHE_HOME:-~/.cache}}/chtypes/v1",
            zero_x.display()
        );
        let mut offline = options(&zero_x, Vec::new());
        offline.offline = true;
        match ensure("26.1", offline) {
            Err(Error::ArtifactMissing(m)) => assert!(m.contains(&hint), "{m}"),
            other => panic!("want ArtifactMissing, got {other:?}"),
        }
        let notes = missing_notes(&options(&zero_x, Vec::new()));
        assert!(notes.len() == 1 && notes[0].starts_with(&hint), "{notes:?}");
        let one_x = base.join("one-x");
        write_record(&one_x, "26.8.1.1", "20260801.000001");
        let empty = base.join("empty");
        std::fs::create_dir_all(&empty).unwrap();
        for cache in [one_x, empty, base.join("absent")] {
            assert!(missing_notes(&options(&cache, Vec::new())).is_empty());
        }
        let _ = std::fs::remove_dir_all(&base);
    }

    /// Every directory and file an install creates has the mode a plain
    /// `create_dir` and `fs::write` get in the same place: 0777 and 0666 less
    /// the process umask, whatever it is (std cannot set the umask, so the
    /// controls stand in for it). The controls must not be the temp APIs'
    /// private 0700/0600, or the comparison could not tell the two apart.
    #[test]
    fn install_modes_follow_the_umask() {
        // The v1 cache rules these cases specify: a fixture cache used whole.
        let _v1 = channel::use_fetch_v1_for_tests();
        let base = scratch("modes");
        std::fs::create_dir_all(&base).unwrap();
        let control_dir = base.join("control-dir");
        std::fs::create_dir(&control_dir).unwrap();
        std::fs::write(base.join("control-file"), b"x").unwrap();
        let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o777;
        let (want_dir, want_file) = (mode(&control_dir), mode(&base.join("control-file")));
        assert!(
            want_dir != 0o700 && want_file != 0o600,
            "the umask is 077, so this test cannot discriminate; run it at umask 022"
        );
        let root = base.join("cache");
        layout::ensure_layout(&root).unwrap();
        let digest = format!("sha256:{}", "a".repeat(64));
        layout::put_blob(&root, &digest, b"{}").unwrap();
        layout::record_in_index(
            &root,
            &digest,
            2,
            constants::MEDIA_TYPE_MANIFEST,
            None,
            None,
        )
        .unwrap();
        let entry = layout::install_unpacked(&root, &digest, |tmp| {
            unpack::unpack_tar(&tar_of("lib.so", b"library"), tmp)?;
            layout::write_atomic(&tmp.join(constants::CACHE_VERIFIED_RECORD), b"{}")
        })
        .unwrap();
        let mut seen = 0;
        for (p, _) in tree_of(&root).unwrap() {
            let md = std::fs::symlink_metadata(&p).unwrap();
            let want = if md.is_dir() { want_dir } else { want_file };
            assert_eq!(mode(&p), want, "{}", p.display());
            seen += 1;
        }
        assert!(seen >= 8 && entry.join("lib.so").exists(), "saw {seen}");
        let _ = std::fs::remove_dir_all(&base);
    }

    /// A one-file tar, as the layer carries the library.
    fn tar_of(name: &str, body: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        {
            let mut builder = tar::Builder::new(&mut out);
            let mut header = tar::Header::new_gnu();
            header.set_size(body.len() as u64);
            header.set_mode(0o600);
            header.set_entry_type(tar::EntryType::Regular);
            builder.append_data(&mut header, name, body).unwrap();
            builder.finish().unwrap();
        }
        out
    }
}

/// Public issue #486: every cache fault, in the default mode (absent, plus a
/// warning naming the path) and in strict mode (`CHTYPES_CACHE_UNUSABLE`
/// naming the path and the reason, and no fall-through to a system dir), and
/// the class of a failed write. Every fault is made by a real chmod or write,
/// and each chmod is proved to have taken effect before the case runs.
#[cfg(test)]
mod cache_strict_tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn scratch(name: &str) -> PathBuf {
        use std::time::{SystemTime, UNIX_EPOCH};
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        std::env::temp_dir().join(format!(
            "ocifetch-486s-{name}-{}-{nanos:x}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ))
    }

    fn write_record(root: &Path, version: &str, build: &str) -> PathBuf {
        let library = format!("library {version} {build}");
        let manifest = oci::sha256_hex(format!("{}{version}{build}", root.display()).as_bytes());
        let record = VerifiedRecord {
            platform: "linux-arm64".to_string(),
            version: version.to_string(),
            build: build.to_string(),
            channel: None,
            index_digest: None,
            manifest_digest: format!("sha256:{manifest}"),
            layer_digest: format!("sha256:{}", "c".repeat(64)),
            bundle_digest: None,
            bundle_manifest_digest: None,
            // A signer the channel's own trust list holds, as a verified
            // install records.
            signed_by: dsse::trusted_keys(None).unwrap()[0].keyid.clone(),
            library: "lib.so".to_string(),
            library_sha256: oci::sha256_hex(library.as_bytes()),
            library_bytes: library.len() as u64,
            predicate: serde_json::json!({"clickhouse_version": version, "build": build}),
        };
        let entry = root.join(constants::CACHE_UNPACKED_DIR).join(&manifest);
        layout::write_atomic(&entry.join("lib.so"), library.as_bytes()).unwrap();
        layout::write_atomic(
            &entry.join(constants::CACHE_VERIFIED_RECORD),
            &record.to_json_bytes().unwrap(),
        )
        .unwrap();
        entry
    }

    fn set_mode(p: &Path, mode: u32) {
        std::fs::set_permissions(p, std::fs::Permissions::from_mode(mode)).unwrap();
    }

    /// The positive control: the chmod took effect for this process. `false`
    /// when it did not (root ignores modes), and the case is skipped loudly.
    fn denied(p: &Path) -> bool {
        let refused = if std::fs::symlink_metadata(p).is_ok_and(|m| m.is_dir()) {
            std::fs::read_dir(p).is_err()
        } else {
            std::fs::read(p).is_err()
        };
        if !refused {
            eprintln!(
                "SKIPPED (loudly): {} is readable after chmod 000; running as root?",
                p.display()
            );
        }
        refused
    }

    fn options(cache: &Path, system_dirs: Vec<PathBuf>, strict: bool) -> Options {
        Options {
            platform: Some("linux-arm64".to_string()),
            cache_dir: Some(cache.to_string_lossy().into_owned()),
            system_dirs,
            strict_cache: Some(strict),
            ..Options::default()
        }
    }

    /// Applies one fault to a cache holding one good record at `entry`;
    /// returns the path the error and the warning must name, or `None` when
    /// the positive control failed.
    fn apply(name: &str, cache: &Path, entry: &Path) -> Option<PathBuf> {
        let chmod_000 = |p: &Path| {
            set_mode(p, 0);
            denied(p).then(|| p.to_path_buf())
        };
        match name {
            "root-000" => chmod_000(cache),
            "unpacked-000" => chmod_000(&cache.join(constants::CACHE_UNPACKED_DIR)),
            "entry-000" => chmod_000(entry),
            "record-000" => chmod_000(&entry.join(constants::CACHE_VERIFIED_RECORD)),
            "record-garbage-noblobs" => {
                let p = entry.join(constants::CACHE_VERIFIED_RECORD);
                std::fs::write(&p, b"not json {").unwrap();
                assert!(!cache.join("blobs").exists(), "positive control: no blobs");
                Some(p)
            }
            "root-is-a-file" => {
                std::fs::remove_dir_all(cache).unwrap();
                std::fs::write(cache, b"not a cache").unwrap();
                Some(cache.to_path_buf())
            }
            "layout-0x" => {
                std::fs::remove_dir_all(cache).unwrap();
                layout::write_atomic(&cache.join("26.1").join("manifest.json"), b"{}").unwrap();
                Some(cache.to_path_buf())
            }
            other => panic!("unknown fault {other}"),
        }
    }

    /// Undoes every chmod under `base` so it can be removed.
    fn restore(base: &Path) {
        fn walk(p: &Path) {
            let is_dir = std::fs::symlink_metadata(p).is_ok_and(|m| m.is_dir());
            set_mode(p, if is_dir { 0o755 } else { 0o644 });
            if is_dir {
                if let Ok(entries) = std::fs::read_dir(p) {
                    for e in entries.flatten() {
                        walk(&e.path());
                    }
                }
            }
        }
        walk(base);
        let _ = std::fs::remove_dir_all(base);
    }

    #[test]
    fn every_cache_fault_in_both_modes() {
        // The v1 cache rules these cases specify: a fixture cache used whole.
        let _v1 = channel::use_fetch_v1_for_tests();
        for (name, reason, warns) in [
            ("root-000", "unreadable_root", true),
            ("unpacked-000", "unreadable_root", true),
            ("entry-000", "unreadable_entry", true),
            ("record-000", "unreadable_entry", true),
            ("record-garbage-noblobs", "unacceptable_record", false),
            ("root-is-a-file", "not_a_directory", true),
            ("layout-0x", "layout_0x", false),
        ] {
            for with_system in [false, true] {
                let base = scratch(name);
                let (cache, system) = (base.join("cache"), base.join("system"));
                let entry = write_record(&cache, "26.8.1.1", "20260801.000001");
                let sys_entry = write_record(&system, "26.8.1.1", "20260801.000001");
                let Some(path) = apply(name, &cache, &entry) else {
                    restore(&base);
                    continue;
                };
                let warning = format!("{} could not be read (", path.display());
                let systems = if with_system {
                    vec![system.clone()]
                } else {
                    Vec::new()
                };

                // Default mode: absent, with a warning for K1/K2.
                let got = resolve_installed(
                    "26.8",
                    "linux-arm64",
                    options(&cache, systems.clone(), false),
                )
                .unwrap_or_else(|e| panic!("{name}: default resolve_installed = {e}"));
                if with_system {
                    let got = got.unwrap_or_else(|| panic!("{name}: nothing from the system dir"));
                    assert_eq!(got.dir, sys_entry, "{name}");
                    assert_eq!(
                        got.warnings.join("\n").contains(&warning),
                        warns,
                        "{name}: {:?}",
                        got.warnings
                    );
                } else {
                    assert!(got.is_none(), "{name}: answered from a faulted cache");
                }
                let notes = missing_notes(&options(&cache, systems.clone(), false)).join("\n");
                assert_eq!(notes.contains(&warning), warns, "{name}: {notes}");
                list_installed(options(&cache, systems.clone(), false)).unwrap();
                verify_installed(options(&cache, systems.clone(), false)).unwrap();

                // Strict mode: CHTYPES_CACHE_UNUSABLE, with or without a system dir.
                let mut offline = options(&cache, systems.clone(), true);
                offline.offline = true;
                let results: Vec<(&str, Error)> = vec![
                    (
                        "resolve_installed",
                        resolve_installed(
                            "26.8",
                            "linux-arm64",
                            options(&cache, systems.clone(), true),
                        )
                        .unwrap_err(),
                    ),
                    (
                        "list_installed",
                        list_installed(options(&cache, systems.clone(), true)).unwrap_err(),
                    ),
                    (
                        "verify_installed",
                        verify_installed(options(&cache, systems.clone(), true))
                            .err()
                            .expect("an error"),
                    ),
                    ("ensure(offline)", ensure("26.8", offline).unwrap_err()),
                    (
                        "probe_cache",
                        probe_cache(options(&cache, systems.clone(), true)).unwrap_err(),
                    ),
                ];
                for (call, err) in results {
                    let Error::CacheUnusable(f) = &err else {
                        panic!(
                            "{name}, system {with_system}: {call} = {err}, want CHTYPES_CACHE_UNUSABLE"
                        )
                    };
                    assert_eq!(
                        (f.reason.as_str(), &f.path),
                        (reason, &path),
                        "{name}: {call}"
                    );
                    assert_eq!(f.os_error.is_some(), warns, "{name}: {call}");
                    assert!(
                        f.message.contains(&format!(
                            "{} is unusable as a cache: {reason}",
                            path.display()
                        )),
                        "{name}: {call}: {}",
                        f.message
                    );
                    assert_eq!(err.exit_code(), Some(9));
                }
                restore(&base);
            }
        }
    }

    #[test]
    fn a_failed_write_is_cache_unusable() {
        // The v1 cache rules these cases specify: a fixture cache used whole.
        let _v1 = channel::use_fetch_v1_for_tests();
        let base = scratch("unwritable");
        let cache = base.join("cache");
        std::fs::create_dir_all(&cache).unwrap();
        set_mode(&cache, 0o555);
        if std::fs::create_dir(cache.join("probe")).is_ok() {
            eprintln!("SKIPPED (loudly): a 0555 directory took a mkdir; running as root?");
            restore(&base);
            return;
        }
        let err = layout::ensure_layout(&cache).unwrap_err();
        let Error::CacheUnusable(f) = &err else {
            panic!("ensure_layout into a read-only cache = {err}")
        };
        assert_eq!(
            (f.reason.as_str(), f.os_error.as_deref()),
            ("unwritable", Some("EACCES"))
        );
        assert!(f.path.starts_with(&cache), "{}", f.path.display());
        restore(&base);
    }
}

/// Public issue #690: an offline lookup reads a bounded number of blobs,
/// whatever the number of builds the cache holds. The verdicts come from the
/// blob reads the lookup itself made (`layout::blob_reads`), never from a
/// timing.
#[cfg(test)]
mod preseed_scan_tests {
    use super::*;
    use std::collections::HashMap;

    // The offline-hit layout's one build: 26.1.1.1 on linux-arm64.
    const BUILD_MANIFEST: &str =
        "sha256:b461315c30649fec6d9cc988330ed3081ffd6a2a45aa21acda6ff212413f8637";
    const BUILD_LAYER: &str =
        "sha256:df72d6f06f8ed738ecdd8e080dbd71244b66024daee20c85f53d3f822a49463b";
    const BUNDLE_REF: &str =
        "sha256:887b88511be68e82d653c734f57fc0e2c9c2e64bda4f23f25fe0ae1648f6244b";

    fn fixtures() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/fetch-v1")
    }

    fn scratch(name: &str) -> PathBuf {
        use std::time::{SystemTime, UNIX_EPOCH};
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        std::env::temp_dir().join(format!(
            "ocifetch-690-{name}-{}-{nanos:x}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ))
    }

    fn copy_dir(src: &Path, dst: &Path) {
        std::fs::create_dir_all(dst).unwrap();
        for e in std::fs::read_dir(src).unwrap() {
            let e = e.unwrap();
            let to = dst.join(e.file_name());
            if e.file_type().unwrap().is_dir() {
                copy_dir(&e.path(), &to);
            } else {
                std::fs::copy(e.path(), to).unwrap();
            }
        }
    }

    fn trust(key: &str) -> Vec<TrustedKey> {
        let hex = std::fs::read_to_string(fixtures().join(key).join("public.hex")).unwrap();
        dsse::trusted_keys(Some(&[hex.trim().to_string()])).unwrap()
    }

    /// The offline-hit layout plus n-1 more pre-seeded entries of the same
    /// signed build: each its own manifest (the original plus one
    /// annotation), its own signature referrer manifest naming it, and its
    /// own copy of the bundle (the original bytes plus trailing whitespace,
    /// which the signature does not cover). The layer stays the one signed
    /// layer. Returns the layout and every entry's manifest digest.
    fn seed_clones(name: &str, n: usize) -> (PathBuf, Vec<String>) {
        let cache = scratch(name).join("cache");
        copy_dir(&fixtures().join("layouts/offline-hit"), &cache);
        let put = |b: &[u8]| -> (String, usize) {
            let digest = format!("sha256:{}", oci::sha256_hex(b));
            layout::put_blob(&cache, &digest, b).unwrap();
            (digest, b.len())
        };
        let read = |d: &str| std::fs::read(layout::blob_path(&cache, d).unwrap()).unwrap();
        let mut index: serde_json::Value =
            serde_json::from_slice(&std::fs::read(cache.join("index.json")).unwrap()).unwrap();
        let first = index["manifests"][0].clone();
        let mut digests = vec![first["digest"].as_str().unwrap().to_string()];
        let mut manifest: serde_json::Value =
            serde_json::from_slice(&read(BUILD_MANIFEST)).unwrap();
        let mut referrer: serde_json::Value = serde_json::from_slice(&read(BUNDLE_REF)).unwrap();
        let bundle = read(referrer["layers"][0]["digest"].as_str().unwrap());
        for i in 1..n {
            manifest["annotations"] = serde_json::json!({"test.clone": i.to_string()});
            let (md, msize) = put(&serde_json::to_vec(&manifest).unwrap());
            let mut b = bundle.clone();
            b.extend(std::iter::repeat_n(b' ', i));
            let (bd, bsize) = put(&b);
            referrer["layers"][0]["digest"] = bd.into();
            referrer["layers"][0]["size"] = bsize.into();
            referrer["subject"] = serde_json::json!({
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": md, "size": msize,
            });
            put(&serde_json::to_vec(&referrer).unwrap());
            let mut e = first.clone();
            e.as_object_mut().unwrap().remove("annotations");
            e["digest"] = md.clone().into();
            e["size"] = msize.into();
            index["manifests"].as_array_mut().unwrap().push(e);
            digests.push(md);
        }
        std::fs::write(
            cache.join("index.json"),
            serde_json::to_vec(&index).unwrap(),
        )
        .unwrap();
        (cache, digests)
    }

    /// What `find_installed` answered, and the blob reads it made, by digest.
    type Lookup = (
        Option<(PathBuf, VerifiedRecord, String)>,
        HashMap<String, usize>,
    );

    fn lookup(cache: &Path, request: &str, key: &str) -> Lookup {
        let req = VersionRequest::parse(request).unwrap();
        let trust = trust(key);
        layout::blob_reads::count(cache, || {
            let policy = EntryPolicy {
                trust: &trust,
                allow_unsigned: false,
            };
            let mut over = PassedOver::default();
            find_installed(cache, &[], &req, "linux-arm64", policy, &mut over).unwrap()
        })
    }

    /// An offline miss over N pre-seeded entries the lookup does not install
    /// (a build outside the request, or a signature that verifies under no
    /// trusted key) reads no layer, no blob more than twice, and at most 5
    /// blobs per entry plus 2, at N=2 and N=20 alike. The old scan read every
    /// blob of the layout once per entry.
    #[test]
    fn a_miss_reads_no_layer_whatever_the_cache_holds() {
        let _v1 = channel::use_fetch_v1_for_tests();
        for (case, request, key) in [
            ("another line", "26.3", "test-key"),
            ("untrusted", "26.1", "other-key"),
        ] {
            for n in [2, 20] {
                let (cache, _) = seed_clones("miss", n);
                let (found, reads) = lookup(&cache, request, key);
                assert!(found.is_none(), "{case}, N={n}: want a miss");
                let total: usize = reads.values().sum();
                let most = reads.values().copied().max().unwrap_or(0);
                let layer = reads.get(BUILD_LAYER).copied().unwrap_or(0);
                println!(
                    "{case}, N={n}: {total} blob reads, {} distinct, most {most}, layer {layer}",
                    reads.len()
                );
                assert_eq!(layer, 0, "{case}, N={n}: the miss read the layer");
                assert!(most <= 2, "{case}, N={n}: one blob was read {most} times");
                assert!(total <= 5 * n + 2, "{case}, N={n}: {total} blob reads");
                let _ = std::fs::remove_dir_all(cache.parent().unwrap());
            }
        }
    }

    /// The consumer's case: every entry is installed, so none is pre-seeded
    /// (docs/guides/fetch-v1.md §6), and a miss reads no blob at all.
    #[test]
    fn a_miss_over_installed_builds_reads_no_blob() {
        let _v1 = channel::use_fetch_v1_for_tests();
        for n in [2, 20] {
            let (cache, digests) = seed_clones("installed", n);
            let trust = trust("test-key");
            for d in &digests {
                install_from_local_blobs(&cache, &cache, d, "linux-arm64", &trust).unwrap();
            }
            let (found, reads) = lookup(&cache, "26.3", "test-key");
            assert!(found.is_none(), "N={n}: want a miss");
            let total: usize = reads.values().sum();
            println!("N={n} installed: {total} blob reads");
            assert_eq!(total, 0, "N={n}: the miss read {reads:?}");
            let _ = std::fs::remove_dir_all(cache.parent().unwrap());
        }
    }

    /// The candidates installed are verified as strictly as before. A lookup
    /// installs every pre-seeded entry its request covers and answers with
    /// the newest (`install_preseeded`), so each of the 20 has its layer read
    /// once, for its own install; with the layer's bytes altered, nothing is
    /// installed.
    #[test]
    fn a_hit_still_verifies_the_layer() {
        let _v1 = channel::use_fetch_v1_for_tests();
        let (cache, digests) = seed_clones("hit", 20);
        let (found, reads) = lookup(&cache, "26.1", "test-key");
        let (_, record, _) = found.expect("the pre-seeded build answers 26.1");
        assert_eq!(record.version, "26.1.1.1");
        assert!(digests.contains(&record.manifest_digest));
        let layer = reads.get(BUILD_LAYER).copied().unwrap_or(0);
        assert_eq!(
            layer, 20,
            "the hit read the layer {layer} times; want once per install"
        );
        let _ = std::fs::remove_dir_all(cache.parent().unwrap());

        let (cache, digests) = seed_clones("hit-altered", 20);
        let layer = layout::blob_path(&cache, BUILD_LAYER).unwrap();
        let mut b = std::fs::read(&layer).unwrap();
        *b.last_mut().unwrap() ^= 0xff;
        std::fs::write(&layer, b).unwrap();
        let (found, _) = lookup(&cache, "26.1", "test-key");
        assert!(found.is_none(), "an altered layer must not be installed");
        assert!(!layout::unpacked_dir(&cache, &digests[0]).unwrap().exists());
        let _ = std::fs::remove_dir_all(cache.parent().unwrap());
    }
}
