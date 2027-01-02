//! The cache: a standard OCI image layout plus `unpacked/sha256/<hex>/`
//! beside `blobs/` (plan §1.1.5 "Cache", §3.4 §1 "The cache").
//!
//! **The source of truth for `--offline` and `resolve_installed` is the
//! immutable `unpacked/sha256/*/verified.json` record**, never `index.json`:
//! losing an `index.json` write race costs only `oras` pre-seed interop,
//! never correctness (plan §3.4, "The resolution rule").

use std::path::{Path, PathBuf};

use super::channel;
use super::checked::{is_digest, is_hex64};
use super::constants;
use super::error::{Error, REASON_CONTENDED, Result, unwritable};

/// One verified, unpacked install — the durable record this module reads
/// back for `resolve_installed`/`list_installed`/`--offline`, and what
/// `ensure.rs` builds [`crate::ocifetch::Resolved`] from.
///
/// Its on-disk form is the one canonical record every binding reads and
/// writes (`spec/fetch-v1/schema/verified.schema.json`,
/// `docs/guides/fetch-v1.md` §1): see [`VerifiedRecord::to_json_bytes`] and
/// [`VerifiedRecord::from_json_bytes`]. `channel`, the optional digests and
/// an empty `signed_by` are `null` on disk.
#[derive(Clone, Debug, PartialEq)]
pub struct VerifiedRecord {
    pub platform: String,
    pub version: String,
    pub build: String,
    pub channel: Option<String>,
    pub index_digest: Option<String>,
    pub manifest_digest: String,
    pub layer_digest: String,
    pub bundle_digest: Option<String>,
    pub bundle_manifest_digest: Option<String>,
    /// Empty means nothing verified (allow-unsigned); written as `null`.
    pub signed_by: String,
    /// The library's file name, relative to the unpacked directory.
    pub library: String,
    pub library_sha256: String,
    pub library_bytes: u64,
    pub predicate: serde_json::Value,
}

impl VerifiedRecord {
    /// The canonical `verified.json`: every member present, `null` where the
    /// schema allows it, and `schema` the contract's (2 under the dev channel,
    /// rule r5, so no released 1.x reader ever reads it).
    pub fn to_json_bytes(&self) -> Result<Vec<u8>> {
        let doc = serde_json::json!({
            "schema": channel::active().record_schema,
            "platform": self.platform,
            "version": self.version,
            "channel": self.channel,
            "build": self.build,
            "library": self.library,
            "library_sha256": self.library_sha256,
            "library_bytes": self.library_bytes,
            "digests": {
                "index": self.index_digest,
                "manifest": self.manifest_digest,
                "layer": self.layer_digest,
                "bundle": self.bundle_digest,
                "bundle_manifest": self.bundle_manifest_digest,
            },
            "signed_by": if self.signed_by.is_empty() { None } else { Some(&self.signed_by) },
            "predicate": self.predicate,
        });
        Ok(serde_json::to_vec(&doc)?)
    }

    /// Accept exactly the canonical record of the contract's schema (1 for
    /// v1; 2 under the dev channel, rule r5, so neither reads the other's).
    /// Anything else (not JSON, another schema, a missing member, a member of
    /// the wrong type, a broken rule) is an `Err`, which every caller treats as
    /// an ABSENT record, never as a failure by itself.
    pub fn from_json_bytes(bytes: &[u8]) -> std::result::Result<Self, String> {
        let doc: serde_json::Value = serde_json::from_slice(bytes).map_err(|e| e.to_string())?;
        let obj = doc.as_object().ok_or("not an object")?;
        for key in [
            "schema",
            "platform",
            "version",
            "channel",
            "build",
            "library",
            "library_sha256",
            "library_bytes",
            "digests",
            "signed_by",
            "predicate",
        ] {
            if !obj.contains_key(key) {
                return Err(format!("missing member {key:?}"));
            }
        }
        let digests = obj["digests"]
            .as_object()
            .ok_or("digests is not an object")?;
        for key in ["index", "manifest", "layer", "bundle", "bundle_manifest"] {
            if !digests.contains_key(key) {
                return Err(format!("missing digests member {key:?}"));
            }
        }
        let schema = channel::active().record_schema;
        if obj["schema"].as_u64() != Some(schema) {
            return Err(format!("schema is not {schema}"));
        }
        let text = |name: &str| -> std::result::Result<String, String> {
            obj[name]
                .as_str()
                .map(str::to_string)
                .ok_or(format!("{name} is not a string"))
        };
        let nullable =
            |v: &serde_json::Value, name: &str| -> std::result::Result<Option<String>, String> {
                match v {
                    serde_json::Value::Null => Ok(None),
                    serde_json::Value::String(s) => Ok(Some(s.clone())),
                    _ => Err(format!("{name} is neither a string nor null")),
                }
            };
        let digest = |name: &str, optional: bool| -> std::result::Result<Option<String>, String> {
            let v = nullable(&digests[name], name)?;
            match &v {
                None if optional => Ok(None),
                Some(d) if is_digest(d) => Ok(v),
                _ => Err(format!("digests.{name} is not sha256:<hex>")),
            }
        };
        let platform = text("platform")?;
        if !constants::PLATFORMS.iter().any(|p| p.key == platform) {
            return Err(format!("platform {platform:?} is not one of v1's"));
        }
        let version = text("version")?;
        let parts: Vec<&str> = version.split('.').collect();
        if parts.len() != 4
            || parts
                .iter()
                .any(|p| p.is_empty() || !p.bytes().all(|b| b.is_ascii_digit()))
        {
            return Err("version is not four-part".to_string());
        }
        let build = text("build")?;
        if build.is_empty() {
            return Err("empty build".to_string());
        }
        let library = text("library")?;
        if library.is_empty()
            || library == "."
            || library == ".."
            || library.contains('/')
            || library.contains('\\')
        {
            return Err("library is not a plain relative file name".to_string());
        }
        let library_sha256 = text("library_sha256")?;
        if !is_hex64(&library_sha256) {
            return Err("library_sha256 is not 64 lowercase hex".to_string());
        }
        let library_bytes = obj["library_bytes"]
            .as_u64()
            .ok_or("library_bytes is not a non-negative integer")?;
        if !obj["predicate"].is_object() {
            return Err("predicate is not an object".to_string());
        }
        Ok(Self {
            platform,
            version,
            build,
            channel: nullable(&obj["channel"], "channel")?,
            index_digest: digest("index", true)?,
            manifest_digest: digest("manifest", false)?.unwrap_or_default(),
            layer_digest: digest("layer", false)?.unwrap_or_default(),
            bundle_digest: digest("bundle", true)?,
            bundle_manifest_digest: digest("bundle_manifest", true)?,
            signed_by: nullable(&obj["signed_by"], "signed_by")?.unwrap_or_default(),
            library,
            library_sha256,
            library_bytes,
            predicate: obj["predicate"].clone(),
        })
    }
}

/// Resolve the layout root. An explicit cache (`cache_env_override`, else
/// `CHTYPES_CACHE`) is used through the contract's subroot: under the dev
/// channel `<cache>/v2-dev`, never `<cache>` itself, which a 1.x binding uses
/// as its whole layout (rule r5, a MUST). Otherwise
/// `${XDG_CACHE_HOME:-$HOME/.cache}/chtypes/<leaf>`, `v2-dev` under the dev
/// channel.
pub fn cache_root(cache_env_override: Option<&str>) -> Result<PathBuf> {
    let contract = channel::active();
    let explicit = cache_env_override
        .filter(|d| !d.is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            std::env::var_os(constants::ENV_CACHE_NAME)
                .filter(|dir| !dir.is_empty())
                .map(PathBuf::from)
        });
    if let Some(dir) = explicit {
        let dir = absolute_lexical(&dir)?;
        return Ok(match contract.subroot {
            Some(subroot) => dir.join(subroot),
            None => dir,
        });
    }
    let base = std::env::var_os("XDG_CACHE_HOME")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".cache")))
        .ok_or_else(|| {
            Error::SourceIncompatible(
                "neither CHTYPES_CACHE, XDG_CACHE_HOME nor HOME is set".to_string(),
            )
        })?;
    absolute_lexical(&base.join("chtypes").join(contract.root_leaf))
}

/// A relative cache directory is the process cwd's at this call, resolved here
/// once so every path derived from it is absolute (docs/guides/fetch-v1.md §9,
/// public issue #541). Lexical, like Go's `filepath.Abs` and Node's
/// `path.resolve`: `.` and `..` are folded and no symlink is followed.
fn absolute_lexical(p: &Path) -> Result<PathBuf> {
    use std::path::Component;
    let joined = if p.is_absolute() {
        p.to_path_buf()
    } else {
        std::env::current_dir()
            .map_err(|e| Error::SourceIncompatible(format!("resolving the cache directory: {e}")))?
            .join(p)
    };
    let mut out = PathBuf::new();
    for c in joined.components() {
        match c {
            Component::ParentDir => {
                out.pop();
            }
            Component::CurDir => {}
            other => out.push(other.as_os_str()),
        }
    }
    Ok(out)
}

/// The one root order every lookup reads (docs/guides/fetch-v1.md §1): the
/// cache root, then each read-only system directory in order. The public
/// `chtypes::search_dirs` and the CLI's `where --all` report exactly this
/// (public issue #530).
pub fn search_roots(root: &Path, system_dirs: &[PathBuf]) -> Vec<PathBuf> {
    std::iter::once(root.to_path_buf())
        .chain(system_dirs.iter().cloned())
        .collect()
}

/// Create the OCI image-layout skeleton (`oci-layout`, an empty `index.json`,
/// `blobs/sha256/`) if it does not already exist. Idempotent.
pub fn ensure_layout(root: &Path) -> Result<()> {
    for dir in [
        root.join("blobs").join("sha256"),
        root.join(constants::CACHE_UNPACKED_DIR),
    ] {
        std::fs::create_dir_all(&dir).map_err(unwritable(&dir))?;
    }
    let oci_layout = root.join("oci-layout");
    if !oci_layout.exists() {
        write_atomic(&oci_layout, br#"{"imageLayoutVersion":"1.0.0"}"#)?;
    }
    let index = root.join("index.json");
    if !index.exists() {
        write_atomic(&index, br#"{"schemaVersion":2,"manifests":[]}"#)?;
    }
    Ok(())
}

/// The hex digits of `digest`, which name a blob and an entry. A text that is no
/// digest names no path.
fn hex_of(digest: &str) -> Result<&str> {
    digest
        .strip_prefix("sha256:")
        .filter(|_| is_digest(digest))
        .ok_or_else(|| Error::InvalidInput(format!("{digest:?} is not a digest")))
}

pub fn blob_path(root: &Path, digest: &str) -> Result<PathBuf> {
    Ok(root.join("blobs").join("sha256").join(hex_of(digest)?))
}

/// Store `bytes` under its digest if not already present. Blobs are
/// content-addressed and immutable, so a pre-existing blob is left alone
/// rather than rewritten.
pub fn put_blob(root: &Path, digest: &str, bytes: &[u8]) -> Result<PathBuf> {
    let path = blob_path(root, digest)?;
    if !path.exists() {
        write_atomic(&path, bytes)?;
    }
    Ok(path)
}

pub fn read_blob(root: &Path, digest: &str) -> Result<Option<Vec<u8>>> {
    let path = blob_path(root, digest)?;
    match std::fs::read(&path) {
        Ok(b) => {
            #[cfg(test)]
            blob_reads::note(root, digest);
            Ok(Some(b))
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}

/// The test seam that counts an offline lookup's blob reads (public issue
/// #690): while a test on this thread is counting under a root, every blob
/// [`read_blob`] reads there is noted, by digest.
#[cfg(test)]
pub(crate) mod blob_reads {
    use std::cell::RefCell;
    use std::collections::HashMap;
    use std::path::{Path, PathBuf};

    thread_local! {
        static COUNTING: RefCell<Option<(PathBuf, HashMap<String, usize>)>> = const { RefCell::new(None) };
    }

    pub(crate) fn note(root: &Path, digest: &str) {
        COUNTING.with(|c| {
            if let Some((r, reads)) = c.borrow_mut().as_mut() {
                if r == root {
                    *reads.entry(digest.to_string()).or_default() += 1;
                }
            }
        });
    }

    /// Every blob under `root` read on this thread while `f` runs, by digest.
    pub(crate) fn count<T>(root: &Path, f: impl FnOnce() -> T) -> (T, HashMap<String, usize>) {
        COUNTING.with(|c| *c.borrow_mut() = Some((root.to_path_buf(), HashMap::new())));
        let out = f();
        let reads = COUNTING.with(|c| c.borrow_mut().take().map(|(_, r)| r).unwrap_or_default());
        (out, reads)
    }
}

pub fn unpacked_dir(root: &Path, manifest_digest: &str) -> Result<PathBuf> {
    Ok(root
        .join(constants::CACHE_UNPACKED_DIR)
        .join(hex_of(manifest_digest)?))
}

/// Read back an existing `unpacked/sha256/<hex>/verified.json`. A record
/// that is missing, unreadable, unparsable, of another schema or breaks a
/// rule is ABSENT (`Ok(None)`), never an error and never trusted, as in every
/// binding: what could not be read is the cache-fault probe's to warn about,
/// or in strict mode to refuse (public issue #486).
pub fn read_verified(dir: &Path) -> Result<Option<VerifiedRecord>> {
    let path = dir.join(constants::CACHE_VERIFIED_RECORD);
    match std::fs::read(&path) {
        Ok(bytes) => Ok(VerifiedRecord::from_json_bytes(&bytes).ok()),
        Err(_) => Ok(None),
    }
}

/// The record of the entry at `dir`, when it is that entry's own: it names the
/// manifest the directory is named by. A record of another manifest says nothing
/// of this build, so the entry counts as not installed, and an install replaces
/// it ([`EntryPolicy::keeps`](super::entrypolicy::EntryPolicy::keeps)).
pub fn read_own(dir: &Path) -> Result<Option<VerifiedRecord>> {
    Ok(read_verified(dir)?.filter(|record| {
        let hex = record.manifest_digest.strip_prefix("sha256:");
        hex.is_some() && hex == dir.file_name().and_then(|name| name.to_str())
    }))
}

/// Install one unpacked artifact atomically: `build` populates a fresh temp
/// directory (unpack the tar, write `verified.json`), which [`install_dir`]
/// then moves into place. If the final directory already carries an acceptable
/// record that `keep` accepts (another process won the race, or this exact
/// build was already installed), the temp directory is discarded and the
/// existing one is left untouched. If it holds no acceptable record (a
/// foreign, torn or older-format one), or one `keep` refuses, the caller has
/// just verified this content itself, so the old directory is moved aside and
/// replaced. The temp directory is consumed either way.
///
/// `keep` is the caller's trust decision
/// ([`super::entrypolicy::EntryPolicy::keeps`]): a verified install never
/// yields to an entry the call does not trust. The caller answers from what
/// [`Placed`] says is in place, never from the record it was about to write.
///
/// The temp directory is a new one, `.tmp-<pid>-<random>`, made with
/// `create_dir`, never `create_dir_all`: two installers never share one, even
/// if their names repeat (public issue #482).
pub fn install_unpacked(
    root: &Path,
    manifest_digest: &str,
    keep: &dyn Fn(&VerifiedRecord) -> bool,
    build: impl FnOnce(&Path) -> Result<()>,
) -> Result<Placed> {
    let final_dir = unpacked_dir(root, manifest_digest)?;
    if kept(&final_dir, keep)? {
        return Ok(Placed {
            record: read_back(&final_dir)?,
            dir: final_dir,
            theirs: true,
        });
    }
    let parent = final_dir
        .parent()
        .ok_or_else(|| Error::InvalidInput("unpacked dir has no parent".to_string()))?;
    std::fs::create_dir_all(parent).map_err(unwritable(parent))?;
    let tmp = create_unique_dir(parent, ".tmp-")?;
    let result = build(&tmp).and_then(|()| {
        let ours = read_verified(&tmp)?;
        Ok((ours, install_dir(&tmp, &final_dir, keep)?))
    });
    // Gone already after a successful rename; removed here otherwise.
    let _ = std::fs::remove_dir_all(&tmp);
    let (ours, kept) = result?;
    before_read_back(&final_dir);
    let record = read_back(&final_dir)?;
    // Another record means that the entry was replaced after this install.
    let theirs = kept || ours.as_ref() != Some(&record);
    Ok(Placed {
        dir: final_dir,
        record,
        theirs,
    })
}

/// How many times a call puts its build in place. Each time but the first
/// follows another process taking the entry's place, so a handful is plenty.
const INSTALL_ROUNDS: usize = 8;

/// [`install_unpacked`], until the entry read back is one `serves` accepts.
///
/// Installers cannot swap two directories at once, so one of them can move away
/// an entry that landed just after it looked, and a build this call does not
/// trust can take the place before that entry is back
/// (docs/guides/fetch-v1.md §1). `build` unpacks the layer this call holds, so
/// the build goes in again with no second download. An entry removed meanwhile
/// is the same case.
pub fn install_until_usable(
    root: &Path,
    manifest_digest: &str,
    keep: &dyn Fn(&VerifiedRecord) -> bool,
    serves: &dyn Fn(&VerifiedRecord) -> bool,
    mut build: impl FnMut(&Path) -> Result<()>,
) -> Result<Placed> {
    let entry = unpacked_dir(root, manifest_digest)?;
    let mut last = Error::cache_unusable(&entry, REASON_CONTENDED, None);
    for _ in 0..INSTALL_ROUNDS {
        last = match install_unpacked(root, manifest_digest, keep, &mut build) {
            Ok(placed) if serves(&placed.record) => return Ok(placed),
            Ok(_) => Error::cache_unusable(&entry, REASON_CONTENDED, None),
            Err(Error::ArtifactCorrupt(m)) if m == GONE => Error::ArtifactCorrupt(m),
            Err(e) => return Err(e),
        };
    }
    Err(last)
}

/// What an install left in place.
#[derive(Debug)]
pub struct Placed {
    /// The installed entry.
    pub dir: PathBuf,
    /// Its record, read after the install.
    pub record: VerifiedRecord,
    /// Whether another installer put it there: the install found and kept it,
    /// or it has since replaced this one's. It is then a build used without a
    /// download, whatever was downloaded on the way.
    pub theirs: bool,
}

/// How long an install waits to read back the entry it left in place, and how
/// often it looks: another installer replacing that entry moves it aside first,
/// so for a moment there is none.
const READ_BACK_WAIT: std::time::Duration = std::time::Duration::from_secs(2);
const READ_BACK_STEP: std::time::Duration = std::time::Duration::from_millis(10);

/// What [`read_back`] says of an entry that is gone.
const GONE: &str = "install succeeded but no verified.json was written";

/// The record of the entry at `dir`, which an install has just left there.
fn read_back(dir: &Path) -> Result<VerifiedRecord> {
    read_verified_within(dir, READ_BACK_WAIT)?
        .ok_or_else(|| Error::ArtifactCorrupt(GONE.to_string()))
}

fn read_verified_within(dir: &Path, wait: std::time::Duration) -> Result<Option<VerifiedRecord>> {
    let start = std::time::Instant::now();
    loop {
        let record = read_verified(dir)?;
        if record.is_some() || start.elapsed() >= wait {
            return Ok(record);
        }
        std::thread::sleep(READ_BACK_STEP);
    }
}

/// How long a call that found an entry waits for its record to be there again.
const READ_AGAIN_WAIT: std::time::Duration = std::time::Duration::from_millis(500);

/// [`read_verified`] of an entry this call found installed a moment ago. An
/// installer that replaces it moves it aside first, so an entry that is not there
/// is looked for a little longer before it is gone.
pub fn read_verified_again(dir: &Path) -> Result<Option<VerifiedRecord>> {
    let record = read_verified(dir)?;
    if record.is_some() || dir.join(constants::CACHE_VERIFIED_RECORD).exists() {
        return Ok(record);
    }
    read_verified_within(dir, READ_AGAIN_WAIT)
}

/// Whether the entry at `dir` stays: it holds an acceptable record, and `keep`
/// accepts it. An install asks this at each of the three places it meets an
/// existing entry, so the three always agree.
fn kept(dir: &Path, keep: &dyn Fn(&VerifiedRecord) -> bool) -> Result<bool> {
    Ok(read_verified(dir)?.is_some_and(|record| keep(&record)))
}

/// `install_dir`'s bounded retries: each follows another process changing
/// the destination under it, so a handful is plenty.
const INSTALL_ATTEMPTS: usize = 8;

/// Move `src`, a complete directory carrying its `verified.json`, to `dest`
/// by rename, and never remove an entry another process may be using (public
/// issue #482). Several processes of any binding may install the same build
/// into one cache at once, and each must end up with a usable `dest`; Go,
/// Python and TypeScript follow the same rule:
///
/// - The rename comes first. It fails while `dest` exists (POSIX refuses to
///   rename a directory onto a non-empty one), so the first installer wins
///   and every later one finds `dest` in place.
/// - A `dest` that holds an acceptable record `keep` accepts is kept: the same
///   content is already installed, at least as trusted.
/// - Only a `dest` without one (foreign, torn or older format, or a record
///   `keep` refuses) is moved aside, into a fresh `.stale-*` directory beside
///   it (created with `create_dir`, so never one another process holds), and
///   replaced. If what was moved turns out to carry a record `keep` accepts
///   (another installer's rename landed in between), it is put back.
/// - A stored revocation in the entry being replaced moves into `src` before
///   the rename that puts `src` in place, so replacing an entry never drops
///   one ([`carry_revocation`]).
///
/// Returns true when another process's install is the one in place.
fn install_dir(src: &Path, dest: &Path, keep: &dyn Fn(&VerifiedRecord) -> bool) -> Result<bool> {
    use std::io::ErrorKind;
    let parent = dest
        .parent()
        .ok_or_else(|| Error::InvalidInput("unpacked dir has no parent".to_string()))?;
    let mut last: Option<std::io::Error> = None;
    let mut unmovable: Option<std::io::Error> = None;
    for _ in 0..INSTALL_ATTEMPTS {
        match std::fs::rename(src, dest) {
            Ok(()) => return Ok(false),
            Err(e) => last = Some(e),
        }
        if kept(dest, keep)? {
            // One carried from an entry this call moved aside goes with the
            // install that is in place instead of `src`.
            carry_revocation(src, dest)?;
            return Ok(true);
        }
        if std::fs::symlink_metadata(dest).is_err() {
            continue; // what stood there went away: try the rename again
        }
        let stale = create_unique_dir(parent, ".stale-")?;
        let aside = stale.join("old");
        before_move_aside(dest);
        if let Err(e) = std::fs::rename(dest, &aside) {
            let _ = std::fs::remove_dir_all(&stale);
            // Not found: another process moved it.
            unmovable = Some(e).filter(|e| e.kind() != ErrorKind::NotFound);
            continue; // look again
        }
        unmovable = None;
        if kept(&aside, keep)? {
            before_put_back(dest);
            if std::fs::rename(&aside, dest).is_ok() {
                let _ = std::fs::remove_dir_all(&stale);
                carry_revocation(src, dest)?;
                return Ok(true);
            }
        }
        if let Err(e) = carry_revocation(&aside, src) {
            // Replacing the entry now would drop its revocation: put it back.
            let _ = std::fs::rename(&aside, dest);
            let _ = std::fs::remove_dir_all(&stale);
            return Err(e);
        }
        let _ = std::fs::remove_dir_all(&stale);
    }
    if let Some(e) = unmovable {
        return Err(unwritable(dest)(e));
    }
    Err(match last {
        // An entry stood there at each rename.
        Some(e)
            if matches!(
                e.kind(),
                ErrorKind::DirectoryNotEmpty | ErrorKind::AlreadyExists
            ) =>
        {
            Error::cache_unusable(dest, REASON_CONTENDED, None)
        }
        Some(e) => unwritable(dest)(e),
        None => Error::InvalidInput(format!("could not install {}", dest.display())),
    })
}

/// Move the stored revocation of the entry at `from` (its bytes untouched)
/// into the directory `to`, unless `from` has none or `to` already has one.
fn carry_revocation(from: &Path, to: &Path) -> Result<()> {
    use std::io::ErrorKind;
    let source = from.join(constants::CACHE_REVOCATION_RECORD);
    let target = to.join(constants::CACHE_REVOCATION_RECORD);
    if std::fs::symlink_metadata(&target).is_ok() {
        return Ok(());
    }
    match std::fs::rename(&source, &target) {
        Ok(()) => Ok(()),
        // Nothing stored there, or `from` is not a directory at all.
        Err(e) if matches!(e.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => Ok(()),
        Err(e) => Err(unwritable(&target)(e)),
    }
}

/// Test seams: each runs at one point of an install, with the entry's path, to
/// play another installer's rename landing there.
#[cfg(test)]
pub(crate) type InstallHook = std::cell::RefCell<Option<Box<dyn FnMut(&Path)>>>;

#[cfg(test)]
thread_local! {
    /// Just before the install moves the entry it found aside.
    pub(crate) static BEFORE_MOVE_ASIDE: InstallHook = const { std::cell::RefCell::new(None) };
    /// Just before the install puts back an entry it moved aside.
    pub(crate) static BEFORE_PUT_BACK: InstallHook = const { std::cell::RefCell::new(None) };
    /// Just before the install reads back the entry it left in place.
    pub(crate) static BEFORE_READ_BACK: InstallHook = const { std::cell::RefCell::new(None) };
}

#[cfg(test)]
fn run_hook(hook: &'static std::thread::LocalKey<InstallHook>, dest: &Path) {
    hook.with(|hook| {
        if let Some(hook) = hook.borrow_mut().as_mut() {
            hook(dest);
        }
    });
}

#[cfg(test)]
fn before_move_aside(dest: &Path) {
    run_hook(&BEFORE_MOVE_ASIDE, dest);
}

#[cfg(not(test))]
fn before_move_aside(_dest: &Path) {}

#[cfg(test)]
fn before_put_back(dest: &Path) {
    run_hook(&BEFORE_PUT_BACK, dest);
}

#[cfg(not(test))]
fn before_put_back(_dest: &Path) {}

#[cfg(test)]
fn before_read_back(dest: &Path) {
    run_hook(&BEFORE_READ_BACK, dest);
}

#[cfg(not(test))]
fn before_read_back(_dest: &Path) {}

/// An entry under `unpacked/sha256/`: its manifest digest's 64 lowercase hex.
/// An installer's temporary directory beside the entries (`.tmp-*`,
/// `.stale-*`, another binding's `unpack-*` or `.staging-*`) may already carry
/// a record, and is renamed away a moment later, so it is never listed.
fn is_entry_name(name: &std::ffi::OsStr) -> bool {
    name.to_str().is_some_and(|n| {
        n.len() == 64
            && n.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

/// List every verified record under `root`'s `unpacked/` tree (used by
/// `list_installed`/`resolve_installed`/the monotonicity check). A read-only
/// system directory is scanned the same way, by the caller passing its root.
///
/// A root or an entry that cannot be read is ABSENT here, as in every binding
/// (public issue #486): the cache-fault probe warns about it, or in strict
/// mode refuses it, before any listing is trusted.
pub fn list_verified(root: &Path) -> Result<Vec<(PathBuf, VerifiedRecord)>> {
    list_with(root, read_verified)
}

/// [`list_verified`] without the entries whose record is another manifest's
/// ([`read_own`]): what a lookup may answer with.
pub fn list_own(root: &Path) -> Result<Vec<(PathBuf, VerifiedRecord)>> {
    list_with(root, read_own)
}

fn list_with(
    root: &Path,
    read: fn(&Path) -> Result<Option<VerifiedRecord>>,
) -> Result<Vec<(PathBuf, VerifiedRecord)>> {
    let dir = root.join(constants::CACHE_UNPACKED_DIR);
    let mut out = Vec::new();
    let Ok(entries) = std::fs::read_dir(&dir) else {
        return Ok(out);
    };
    let mut names: Vec<std::ffi::OsString> = entries
        .filter_map(|e| e.ok())
        .filter(|e| e.file_type().is_ok_and(|t| t.is_dir()) && is_entry_name(&e.file_name()))
        .map(|e| e.file_name())
        .collect();
    names.sort();
    for name in names {
        let entry = dir.join(name);
        if let Some(record) = read(&entry)? {
            out.push((entry, record));
        }
    }
    Ok(out)
}

/// A 0.x registry directory's per-line entry: two numeric parts, `26.8`.
fn is_zero_x_minor(name: &str) -> bool {
    let mut parts = name.split('.');
    let numeric =
        |p: Option<&str>| p.is_some_and(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit()));
    numeric(parts.next()) && numeric(parts.next()) && parts.next().is_none()
}

/// The `<minor>/manifest.json` a 0.x registry directory holds, when `root` has
/// that shape: no `oci-layout`, no `unpacked/`, and at least one
/// `<minor>/manifest.json` (the first by name). A missing `oci-layout` alone is
/// not the shape (a Python-written 1.x cache has none), and a directory that
/// has `unpacked/` is a 1.x cache whoever wrote it. `None` for anything else,
/// including a directory that is missing or cannot be read.
pub fn zero_x_shape(root: &Path) -> Option<String> {
    for name in ["oci-layout", "unpacked"] {
        match std::fs::symlink_metadata(root.join(name)) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            _ => return None,
        }
    }
    let mut names: Vec<String> = std::fs::read_dir(root)
        .ok()?
        .filter_map(|e| e.ok()?.file_name().into_string().ok())
        .filter(|n| is_zero_x_minor(n))
        .collect();
    names.sort();
    names.into_iter().find_map(|name| {
        let dir = std::fs::symlink_metadata(root.join(&name)).ok()?;
        let manifest = std::fs::symlink_metadata(root.join(&name).join("manifest.json")).ok()?;
        (dir.is_dir() && manifest.is_file()).then(|| format!("{name}/manifest.json"))
    })
}

/// The sentence a `CHTYPES_ARTIFACT_MISSING` answer from a cache with the 0.x
/// shape carries (docs/guides/fetch-v1.md, "Upgrading from 0.x"), or `None`.
pub fn zero_x_hint(root: &Path) -> Option<String> {
    let shape = zero_x_shape(root)?;
    Some(format!(
        "{} holds a 0.x registry ({shape}); chtypes 1.x uses an OCI layout at \
         ${{XDG_CACHE_HOME:-~/.cache}}/chtypes/v1 — point CHTYPES_CACHE at an empty or 1.x directory.",
        root.display()
    ))
}

/// Add a manifest descriptor to `index.json` by a read-check-rename loop:
/// read the live file, merge the entry, and — immediately before the atomic
/// rename — re-read it once more; if a concurrent writer changed it in the
/// window, throw the merge away and redo it on top of their file, so two
/// independent writers both land in the final file rather than one
/// clobbering the other (`index-race-reapply`). `before_rename` runs in
/// exactly that window (once per attempt); the conformance runner uses it to
/// play the competing writer.
pub fn record_in_index(
    root: &Path,
    digest: &str,
    size: u64,
    media_type: &str,
    platform: Option<(&str, &str)>,
    before_rename: Option<&dyn Fn()>,
) -> Result<()> {
    let path = root.join("index.json");
    for _ in 0..16 {
        let raw_before = std::fs::read(&path).ok();
        let mut value = match &raw_before {
            Some(bytes) => serde_json::from_slice(bytes)
                .unwrap_or_else(|_| serde_json::json!({"schemaVersion": 2, "manifests": []})),
            None => serde_json::json!({"schemaVersion": 2, "manifests": []}),
        };
        if has_digest(&value, digest) {
            return Ok(());
        }
        add_entry(&mut value, digest, size, media_type, platform);
        if let Some(hook) = before_rename {
            hook();
        }
        let raw_now = std::fs::read(&path).ok();
        if raw_now != raw_before {
            // A competing writer renamed a new index.json into place after
            // our read: re-merge onto theirs.
            continue;
        }
        return write_atomic(&path, serde_json::to_vec(&value)?.as_slice());
    }
    Err(Error::SourceUnreachable(format!(
        "{} kept changing under this writer; gave up after 16 attempts",
        path.display()
    )))
}

fn has_digest(index: &serde_json::Value, digest: &str) -> bool {
    index["manifests"]
        .as_array()
        .is_some_and(|m| m.iter().any(|d| d["digest"] == digest))
}

fn add_entry(
    index: &mut serde_json::Value,
    digest: &str,
    size: u64,
    media_type: &str,
    platform: Option<(&str, &str)>,
) {
    if !index["manifests"].is_array() {
        index["manifests"] = serde_json::json!([]);
    }
    let mut entry = serde_json::json!({"mediaType": media_type, "digest": digest, "size": size});
    if let Some((os, architecture)) = platform {
        entry["platform"] = serde_json::json!({"os": os, "architecture": architecture});
    }
    index["manifests"].as_array_mut().unwrap().push(entry);
}

/// Write `bytes` to `path` by writing a sibling temp file and renaming it
/// into place, so a reader never observes a partial write. A failure is the
/// cache's: `CHTYPES_CACHE_UNUSABLE` with reason `unwritable`, naming the path
/// that failed (public issue #486).
pub fn write_atomic(path: &Path, bytes: &[u8]) -> Result<()> {
    let parent = path.parent().ok_or_else(|| {
        Error::InvalidInput(format!("{} has no parent directory", path.display()))
    })?;
    std::fs::create_dir_all(parent).map_err(unwritable(parent))?;
    let tmp = write_temp_sibling(path, bytes).map_err(|(tmp, e)| unwritable(&tmp)(e))?;
    std::fs::rename(&tmp, path).map_err(|e| {
        let _ = std::fs::remove_file(&tmp);
        unwritable(path)(e)
    })
}

/// [`write_atomic`] for a file outside the cache (the lock), whose I/O
/// failure is the caller's to class.
pub fn write_atomic_io(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let tmp = write_temp_sibling(path, bytes).map_err(|(_, e)| e)?;
    std::fs::rename(&tmp, path).inspect_err(|_| {
        let _ = std::fs::remove_file(&tmp);
    })
}

/// How many fresh names [`create_unique_dir`] and [`write_temp_sibling`] try
/// before giving up. A repeat needs another process with the same process id
/// to draw the same 64 random bits, so a second try is already a remote
/// chance; this only bounds a loop that should never run twice.
const TEMP_ATTEMPTS: usize = 16;

/// A new, empty directory `<prefix><pid>-<random>` in `parent`, created with
/// `create_dir`: a name that already exists is never reused, another is drawn
/// (public issue #482). A failure is the cache's, naming the path. A prune
/// moves an entry aside into one (`.prune-*`).
pub fn create_unique_dir(parent: &Path, prefix: &str) -> Result<PathBuf> {
    let mut last = None;
    for _ in 0..TEMP_ATTEMPTS {
        let dir = parent.join(format!("{prefix}{}", unique_suffix()));
        match std::fs::create_dir(&dir) {
            Ok(()) => return Ok(dir),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => last = Some((dir, e)),
            Err(e) => return Err(unwritable(&dir)(e)),
        }
    }
    let (dir, e) = last.expect("TEMP_ATTEMPTS is not zero");
    Err(unwritable(&dir)(e))
}

/// Write `bytes` to a new sibling of `path`, `.tmp-<name>-<pid>-<random>`,
/// opened with `create_new`: a temporary file another writer holds is never
/// opened, truncated or renamed away by this one (public issue #482). The
/// mode is `fs::write`'s, 0666 less the umask. Returns the temporary path, or
/// the path that failed with its error.
fn write_temp_sibling(
    path: &Path,
    bytes: &[u8],
) -> std::result::Result<PathBuf, (PathBuf, std::io::Error)> {
    use std::io::Write as _;
    let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("x");
    let mut last = None;
    for _ in 0..TEMP_ATTEMPTS {
        let tmp = path.with_file_name(format!(".tmp-{name}-{}", unique_suffix()));
        match std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp)
        {
            Ok(mut file) => {
                let written = file.write_all(bytes);
                drop(file);
                return match written {
                    Ok(()) => Ok(tmp),
                    Err(e) => {
                        let _ = std::fs::remove_file(&tmp);
                        Err((tmp, e))
                    }
                };
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => last = Some((tmp, e)),
            Err(e) => return Err((tmp, e)),
        }
    }
    Err(last.expect("TEMP_ATTEMPTS is not zero"))
}

/// The variable part of every temporary and aside name: this process's id
/// and 64 random bits (public issue #482). It used to be a clock reading and
/// the thread id, and the main thread is `ThreadId(1)` in every process, so
/// two processes that read the clock in the same step chose the same names,
/// shared a temporary directory, and one renamed the other's half-written
/// files into place. Every name made from it is also created exclusively, so
/// even a repeat is refused, never shared.
fn unique_suffix() -> String {
    use std::hash::{BuildHasher, Hasher};
    use std::sync::atomic::{AtomicU64, Ordering};
    if let Some(forced) = forced_suffix() {
        return forced;
    }
    static DRAWN: AtomicU64 = AtomicU64::new(0);
    // RandomState's SipHash keys come from the operating system's random
    // source, drawn afresh in every process, and differ for every
    // RandomState made; the counter only keeps two draws' inputs apart.
    let mut hasher = std::collections::hash_map::RandomState::new().build_hasher();
    hasher.write_u64(DRAWN.fetch_add(1, Ordering::Relaxed));
    format!("{}-{:016x}", std::process::id(), hasher.finish())
}

#[cfg(test)]
thread_local! {
    /// Test seam: suffixes [`unique_suffix`] hands out first, in order, so a
    /// test can make a name repeat exactly as two processes' names once did.
    static FORCED_SUFFIXES: std::cell::RefCell<std::collections::VecDeque<String>> =
        const { std::cell::RefCell::new(std::collections::VecDeque::new()) };
}

#[cfg(test)]
fn forced_suffix() -> Option<String> {
    FORCED_SUFFIXES.with(|q| q.borrow_mut().pop_front())
}

#[cfg(not(test))]
fn forced_suffix() -> Option<String> {
    None
}

// This module's unit tests, under tests/unit/ outside the published crate.
layer_unit_tests! {
    #[cfg(test)]
    #[path = "../../tests/unit/layout_tests.rs"]
    mod tests;
}
