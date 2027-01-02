//! `chtypes prune` (docs/guides/fetch-v1.md §1, "Pruning"; public issue
//! #494): remove the installed builds of a line that newer installed builds of
//! the same line and platform supersede, keeping the newest N, and never one a
//! live process holds ([`super::hold`]). It reads and writes the cache only,
//! never a system directory, and never another fingerprint's records (§3: the
//! dev channel's own-fingerprint rule).

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet};
use std::io::ErrorKind;
use std::path::{Path, PathBuf};

use super::channel;
use super::checked;
use super::constants;
use super::ensure::{Options, resources};
use super::error::{Error, Result, unwritable};
use super::faults;
use super::hold::{Claim, claim};
use super::layout::{self, VerifiedRecord};

/// Whether `s` is a two-part line spelling, such as `26.8`:
/// `^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$`.
pub fn is_line(s: &str) -> bool {
    let part = |p: &str| {
        !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit()) && (p == "0" || !p.starts_with('0'))
    };
    match s.split_once('.') {
        Some((major, minor)) => part(major) && part(minor),
        None => false,
    }
}

/// The two-part line of a four-part version: `26.8` for `26.8.15.10`, or the
/// empty string for anything shorter.
pub fn line_of(version: &str) -> String {
    let mut parts = version.split('.');
    match (parts.next(), parts.next()) {
        (Some(major), Some(minor)) => format!("{major}.{minor}"),
        _ => String::new(),
    }
}

/// One installed build a prune found superseded: removed (or, in a dry run,
/// to be removed), or kept because it is in use.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Superseded {
    pub platform: String,
    pub version: String,
    pub build: String,
    /// The entry's own name: `sha256:<hex>` of `unpacked/sha256/<hex>`.
    pub manifest: String,
    pub dir: PathBuf,
    /// The build was kept: a live process holds it (or its record cannot be
    /// locked at all, so nothing can tell).
    pub in_use: bool,
}

/// One installed entry: its directory and its record.
type Entry = (PathBuf, VerifiedRecord);

/// One entry moved aside, to be deleted with its blobs.
struct Removal {
    record: VerifiedRecord,
    manifest: String,
    aside: PathBuf,
}

/// Remove, from the cache, every installed build that at least `keep` newer
/// installed builds of its own line and platform supersede, oldest first, and
/// report each. A build supersedes an older one only if it is at least as
/// trusted under this call's trust list, so a build this call does not trust
/// never supersedes one it does. Builds are ordered by (version, build), and
/// the report by platform (the constants' order), then oldest first. A
/// superseded build a live process holds is reported `in_use` and kept. For each
/// build it moves the unpacked entry with its record aside, then drops its
/// `index.json` entries and its blobs (the manifest, its config and layer, and
/// every referrer manifest of it the layout holds, with that referrer's
/// layers), never a blob a remaining build names. `line` limits it to one line;
/// `dry_run` decides and reports exactly what would go, and removes nothing.
///
/// A `keep` below 1 or a `line` that is not a two-part line is the caller's
/// misuse (`InvalidInput`); the CLI refuses both first.
pub fn prune(
    mut options: Options,
    line: Option<&str>,
    keep: usize,
    dry_run: bool,
) -> Result<Vec<Superseded>> {
    if keep < 1 {
        return Err(Error::InvalidInput(format!(
            "--keep is at least 1 (the newest build of a line is never superseded), not {keep}"
        )));
    }
    if let Some(line) = line.filter(|l| !is_line(l)) {
        return Err(Error::InvalidInput(format!(
            "--line takes a two-part line such as 26.8, not {line:?}"
        )));
    }
    // Every platform's builds are pruned, so the host's own is never needed;
    // the shared setup still wants one known key.
    if options.platform.is_none() {
        options.platform = constants::PLATFORMS.first().map(|p| p.key.to_string());
    }
    let res = resources(&mut options)?;
    // Only the cache is pruned: a system directory is read-only. An unreadable
    // cache holds nothing this call can prune; the default mode's warning
    // names it (`missing_notes`), and strict mode refuses it here.
    faults::probe_roots(&[res.root.as_path()], res.strict)?;
    let entries = layout::list_verified(&res.root).unwrap_or_default();

    let mut groups: BTreeMap<(String, String), Vec<Entry>> = BTreeMap::new();
    for (dir, record) in entries {
        if !channel::visible(&record.predicate) {
            continue; // another fingerprint's build: its own SDK keeps or prunes it
        }
        let entry_line = line_of(&record.version);
        if line.is_some_and(|l| l != entry_line) {
            continue;
        }
        groups
            .entry((record.platform.clone(), entry_line))
            .or_default()
            .push((dir, record));
    }
    let policy = res.policy();
    let mut superseded: Vec<Entry> = Vec::new();
    for (_, mut members) in groups {
        // Newest first, counting the newer builds of either kind: every newer
        // one supersedes an untrusted build, and only the trusted ones a
        // trusted build.
        members.sort_by(|a, b| entry_age(b, a));
        let (mut newer, mut newer_trusted) = (0usize, 0usize);
        for entry in members {
            let trusted = policy.trusts(&entry.1.signed_by);
            let superseding = if trusted { newer_trusted } else { newer };
            newer += 1;
            newer_trusted += usize::from(trusted);
            if superseding >= keep {
                superseded.push(entry);
            }
        }
    }
    superseded.sort_by(|a, b| {
        platform_rank(&a.1.platform)
            .cmp(&platform_rank(&b.1.platform))
            .then_with(|| entry_age(a, b))
    });

    let unpacked_root = res.root.join(constants::CACHE_UNPACKED_DIR);
    let mut out = Vec::new();
    let mut removed: Vec<Removal> = Vec::new();
    for (dir, record) in superseded {
        let manifest = entry_manifest(&dir);
        let mut reported = Superseded {
            platform: record.platform.clone(),
            version: record.version.clone(),
            build: record.build.clone(),
            manifest: manifest.clone(),
            dir: dir.clone(),
            in_use: false,
        };
        let owned = match claim(&dir) {
            // Another prune removed it, or an install replaced it.
            Claim::Gone => continue,
            Claim::InUse => {
                reported.in_use = true;
                out.push(reported);
                continue;
            }
            Claim::Owned(owned) => owned,
        };
        if dry_run {
            drop(owned);
            out.push(reported);
            continue;
        }
        // Moved aside while the exclusive lock is held: once it drops, no
        // lookup lists the entry, and a hold taken on it finds it gone.
        let aside = layout::create_unique_dir(&unpacked_root, ".prune-")?;
        let moved_to = aside.join("entry");
        let moved = std::fs::rename(&dir, &moved_to);
        if moved.is_err() {
            let _ = std::fs::remove_dir(&aside);
        }
        drop(owned);
        moved.map_err(unwritable(&moved_to))?;
        removed.push(Removal {
            record,
            manifest,
            aside,
        });
        out.push(reported);
    }
    if removed.is_empty() {
        return Ok(out);
    }

    let doomed: BTreeSet<String> = removed.iter().map(|r| r.manifest.clone()).collect();
    let mut blobs = blobs_of(&res.root, &doomed);
    for r in &removed {
        let named = [
            Some(&r.record.layer_digest),
            r.record.bundle_digest.as_ref(),
            r.record.bundle_manifest_digest.as_ref(),
        ];
        for digest in named.into_iter().flatten() {
            if checked::is_digest(digest) {
                blobs.insert(digest.clone());
            }
        }
    }
    // Never a blob a remaining build names, whatever its fingerprint.
    for (dir, record) in layout::list_verified(&res.root).unwrap_or_default() {
        for digest in own_blobs(&res.root, &entry_manifest(&dir)) {
            blobs.remove(&digest);
        }
        let named = [
            Some(&record.manifest_digest),
            Some(&record.layer_digest),
            record.bundle_digest.as_ref(),
            record.bundle_manifest_digest.as_ref(),
        ];
        for digest in named.into_iter().flatten() {
            blobs.remove(digest);
        }
    }
    remove_index_entries(&res.root, &blobs)?;
    for digest in &blobs {
        let path = layout::blob_path(&res.root, digest)?;
        match std::fs::remove_file(&path) {
            Ok(()) => {}
            Err(e) if e.kind() == ErrorKind::NotFound => {}
            Err(e) => return Err(unwritable(&path)(e)),
        }
    }
    for r in &removed {
        std::fs::remove_dir_all(&r.aside).map_err(unwritable(&r.aside))?;
    }
    Ok(out)
}

/// An installed entry's own manifest digest: its directory's name.
fn entry_manifest(dir: &Path) -> String {
    let name = dir
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    format!("sha256:{name}")
}

/// Installed builds by age: (version, build), then the manifest digest, so the
/// order is total. `Less` is older.
fn entry_age(a: &Entry, b: &Entry) -> Ordering {
    version_cmp(&a.1.version, &b.1.version)
        .then_with(|| a.1.build.cmp(&b.1.build))
        .then_with(|| entry_manifest(&a.0).cmp(&entry_manifest(&b.0)))
}

/// Versions compare component by component: numerically where both
/// components are numbers, else as strings; a version that is a prefix of the
/// other is the older.
fn version_cmp(a: &str, b: &str) -> Ordering {
    let (mut xs, mut ys) = (a.split('.'), b.split('.'));
    loop {
        match (xs.next(), ys.next()) {
            (Some(x), Some(y)) if x == y => {}
            (Some(x), Some(y)) => {
                return match (x.parse::<u64>(), y.parse::<u64>()) {
                    (Ok(m), Ok(n)) if all_digits(x) && all_digits(y) => m.cmp(&n),
                    _ => x.cmp(y),
                };
            }
            (None, Some(_)) => return Ordering::Less,
            (Some(_), None) => return Ordering::Greater,
            (None, None) => return Ordering::Equal,
        }
    }
}

fn all_digits(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}

/// A platform key's place in the constants' platform list.
fn platform_rank(key: &str) -> usize {
    constants::PLATFORMS
        .iter()
        .position(|p| p.key == key)
        .unwrap_or(constants::PLATFORMS.len())
}

/// The blobs a manifest names itself: the manifest, its config and its layers
/// (only the manifest when its blob is absent or not a JSON document).
fn own_blobs(root: &Path, manifest: &str) -> Vec<String> {
    let mut out = vec![manifest.to_string()];
    let Ok(Some(bytes)) = layout::read_blob(root, manifest) else {
        return out;
    };
    let Ok(doc) = serde_json::from_slice::<serde_json::Value>(&bytes) else {
        return out;
    };
    if let Some(config) = doc["config"]["digest"]
        .as_str()
        .filter(|d| checked::is_digest(d))
    {
        out.push(config.to_string());
    }
    out.extend(layer_digests(&doc));
    out
}

/// A manifest document's valid layer digests.
fn layer_digests(doc: &serde_json::Value) -> Vec<String> {
    doc["layers"]
        .as_array()
        .map(|layers| {
            layers
                .iter()
                .filter_map(|l| l["digest"].as_str())
                .filter(|d| checked::is_digest(d))
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

/// The blobs a prune removes with `manifests`: each manifest's own
/// ([`own_blobs`]), and every referrer manifest the layout holds whose subject
/// is one of them (a signature, a goldens document), with that referrer's
/// layers. A referrer's config, the empty `{}` every referrer shares, is never
/// among them.
fn blobs_of(root: &Path, manifests: &BTreeSet<String>) -> BTreeSet<String> {
    let mut out = BTreeSet::new();
    for manifest in manifests {
        out.extend(own_blobs(root, manifest));
    }
    let dir = root.join("blobs").join("sha256");
    let Ok(names) = std::fs::read_dir(&dir) else {
        return out;
    };
    for entry in names.flatten() {
        let Ok(name) = entry.file_name().into_string() else {
            continue;
        };
        if !checked::is_hex64(&name) {
            continue;
        }
        let Ok(meta) = entry.metadata() else {
            continue;
        };
        if meta.is_dir() || meta.len() > constants::MANIFEST_MAX_BYTES {
            continue;
        }
        let Ok(bytes) = std::fs::read(entry.path()) else {
            continue;
        };
        let Ok(doc) = serde_json::from_slice::<serde_json::Value>(&bytes) else {
            continue;
        };
        let Some(subject) = doc["subject"]["digest"].as_str() else {
            continue;
        };
        if !manifests.contains(subject) {
            continue;
        }
        out.insert(format!("sha256:{name}"));
        out.extend(layer_digests(&doc));
    }
    out
}

/// Drop every `index.json` entry whose digest is in `dropped`, by the same
/// read-check-rename loop [`layout::record_in_index`] uses, so an entry another
/// process adds meanwhile survives. An absent or unparsable `index.json` is
/// left as it is, and so is one that lists none of them.
fn remove_index_entries(root: &Path, dropped: &BTreeSet<String>) -> Result<()> {
    let path = root.join("index.json");
    for _ in 0..16 {
        let before = match std::fs::read(&path) {
            Ok(bytes) => bytes,
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(()),
            Err(e) => return Err(unwritable(&path)(e)),
        };
        let Ok(mut value) = serde_json::from_slice::<serde_json::Value>(&before) else {
            return Ok(());
        };
        let Some(manifests) = value["manifests"].as_array() else {
            return Ok(());
        };
        let kept: Vec<serde_json::Value> = manifests
            .iter()
            .filter(|d| {
                !d["digest"]
                    .as_str()
                    .is_some_and(|digest| dropped.contains(digest))
            })
            .cloned()
            .collect();
        if kept.len() == manifests.len() {
            return Ok(());
        }
        value["manifests"] = serde_json::Value::Array(kept);
        let now = std::fs::read(&path).ok();
        if now.as_deref() != Some(before.as_slice()) {
            // Another process wrote it meanwhile: drop from theirs.
            continue;
        }
        return layout::write_atomic(&path, serde_json::to_vec(&value)?.as_slice());
    }
    Err(Error::SourceUnreachable(format!(
        "{} kept changing under this writer; gave up after 16 attempts",
        path.display()
    )))
}

// The prune's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/prune_tests.rs"]
    mod tests;
}
