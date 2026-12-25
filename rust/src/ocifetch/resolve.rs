//! `chtypes resolve` (docs/guides/fetch-v1.md §3, "What a request resolves
//! to"; public issue #493): what a line, a patch or an exact version resolves
//! to on every platform the registry offers, each verified exactly as a fetch
//! verifies it (§4), and never a layer downloaded. Under offline it is the
//! cache's answer instead, the lookup an open makes.

use super::channel;
use super::constants;
use super::ensure::{
    Options, Resources, WHAT_SIGNED, cached_own_build, check_artifact_statement, find_installed,
    library_fields, notes_for, probe, resources, unsigned_config, validate_predicate, with_notes,
};
use super::entrypolicy::PassedOver;
use super::error::{Error, Result};
use super::oci::{self, Source, VersionRequest};
use super::referrers;

/// What a request resolves to on one platform.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Resolution {
    /// The platform key (`linux-arm64`, …).
    pub platform: String,
    /// The signed `clickhouse_version`.
    pub version: String,
    /// The signed build id.
    pub build: String,
    /// The platform manifest's digest, `sha256:<hex>`.
    pub manifest: String,
}

/// What `spelling` resolves to, one [`Resolution`] per platform, in the
/// constants' platform order, with allow-unsigned's warnings.
///
/// Online it resolves the index (through the dev channel's alias first, §3, as
/// [`super::ensure::ensure`] does), and for each platform the index offers it
/// fetches the manifest by digest and verifies its signed statement against
/// the request (§4); no layer is requested and nothing is written. A platform
/// the index does not offer is left out, and an index that offers none is
/// `CHTYPES_ARTIFACT_UNPUBLISHED`. Offline (the option or
/// `CHTYPES_OFFLINE=1`) it answers from the cache: each platform's installed
/// lookup. A platform whose only installed builds this call does not trust is
/// left out like one with none, or with allow-unsigned answered with its
/// warning. When no platform is answered it is `CHTYPES_ARTIFACT_UNTRUSTED`
/// naming the first such platform, else `CHTYPES_ARTIFACT_MISSING`.
pub fn resolve(spelling: &str, mut options: Options) -> Result<(Vec<Resolution>, Vec<String>)> {
    // The spelling is refused first, as a fetch refuses it.
    let version_request = VersionRequest::parse(spelling)?;
    // Every platform is answered, so the host's own is never needed; the
    // shared setup still wants one known key.
    if options.platform.is_none() {
        options.platform = constants::PLATFORMS.first().map(|p| p.key.to_string());
    }
    let res = resources(&mut options)?;
    let (out, mut warnings) = resolve_each(spelling, &version_request, &options, &res)?;
    warnings.extend(res.client.take_warnings());
    Ok((out, warnings))
}

fn resolve_each(
    spelling: &str,
    version_request: &VersionRequest,
    options: &Options,
    res: &Resources,
) -> Result<(Vec<Resolution>, Vec<String>)> {
    if channel::offline_mode(options.offline) {
        probe(res)?;
        let policy = res.policy();
        let mut out = Vec::new();
        let mut warnings = Vec::new();
        let mut first_passed: Option<(PassedOver, &str)> = None;
        for platform in constants::PLATFORMS {
            let lookup = find_installed(
                &res.root,
                &res.system_dirs,
                version_request,
                platform.key,
                policy,
            )?;
            let Some((_, record, _)) = lookup.found else {
                if lookup.passed.any() {
                    first_passed.get_or_insert((lookup.passed, platform.key));
                }
                continue;
            };
            if !policy.trusts(&record.signed_by) {
                warnings.push(constants::TEXT_WARNING_UNSIGNED.to_string());
            }
            out.push(Resolution {
                platform: platform.key.to_string(),
                version: record.version,
                build: record.build,
                manifest: record.manifest_digest,
            });
        }
        if let (true, Some((passed, platform))) = (out.is_empty(), first_passed) {
            return Err(passed.refusal(spelling, platform));
        }
        if out.is_empty() {
            return Err(Error::ArtifactMissing(with_notes(
                &format!(
                    "no installed artifact for {spelling} on any platform, and --offline forbids a network fetch"
                ),
                &notes_for(res),
            )));
        }
        return Ok((out, warnings));
    }

    let source = Source {
        bases: &res.bases,
        client: &res.client,
        auth: &res.auth,
        budget: super::http::Budget::default(),
    };
    let (fetched_index, alias_absent) = oci::fetch_by_request(&source, version_request)?;
    let index = oci::parse_index(&fetched_index.bytes, &format!("index for {spelling:?}"))?;
    let mut out = Vec::new();
    let mut warnings = Vec::new();
    for platform in constants::PLATFORMS {
        let descriptor = match oci::select_platform(&index, platform.key) {
            Ok(descriptor) => descriptor,
            // The index does not offer this platform.
            Err(Error::ArtifactUnpublished(_)) => continue,
            Err(e) => return Err(e),
        };
        let fetched_manifest = oci::fetch_platform_manifest(&source, &descriptor.digest)?;
        let manifest_digest = descriptor.digest.clone();
        let manifest = &fetched_manifest.manifest;
        let layer = &manifest.layers[0];
        // The signature lookup a fetch makes.
        let found = referrers::artifact_statement(
            &source,
            &manifest_digest,
            &res.trust,
            res.allow_unsigned,
        )?;
        let predicate = match found.signature {
            Ok(stmt) => {
                check_artifact_statement(&stmt, &layer.digest)?;
                validate_predicate(&stmt.predicate, platform.key, Some(version_request))?;
                // The shared field check, as a fetch runs it on the signed
                // predicate, right after the statement is validated.
                library_fields(&stmt.predicate, WHAT_SIGNED)?;
                // An SDK ahead of the registry (public issue #578), from the
                // signed statement, exactly as a fetch refuses it.
                channel::ahead_of_registry(alias_absent, &stmt.predicate, || {
                    cached_own_build(
                        &res.root,
                        &res.system_dirs,
                        version_request,
                        platform.key,
                        res.policy(),
                    )
                })?;
                stmt.predicate
            }
            // Allow-unsigned: no statement verified, so the version and
            // build are the config blob's, as an unsigned install records
            // them, and the blob is checked against the request exactly as
            // a fetch checks it.
            Err(unverified) if res.allow_unsigned => {
                warnings.push(unverified.warning());
                unsigned_config(&source, manifest, platform.key, version_request)?
            }
            Err(unverified) => {
                return Err(unverified.refusal(&channel::unsigned_hint(options)));
            }
        };
        out.push(Resolution {
            platform: platform.key.to_string(),
            version: predicate["clickhouse_version"]
                .as_str()
                .unwrap_or("")
                .to_string(),
            build: predicate["build"].as_str().unwrap_or("").to_string(),
            manifest: manifest_digest,
        });
    }
    if out.is_empty() {
        return Err(Error::ArtifactUnpublished(format!(
            "the index for {spelling} offers no platform this SDK knows"
        )));
    }
    Ok((out, warnings))
}
