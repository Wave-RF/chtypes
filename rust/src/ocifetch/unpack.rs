//! Bytes: verify-then-decode, the zstd window cap, and the tar safety rules
//! (plan §1.1.4 "Bytes", §4 "Lane Rust / zstd"). The caller (`ensure.rs`)
//! verifies the layer's digest and size **before** anything here runs —
//! this module never sees unverified bytes.

use std::collections::HashSet;
use std::io::Read as _;
use std::path::{Component, Path, PathBuf};

use super::constants;
use super::error::{Error, Result, unwritable};
use super::printed::{length_and_hash, shown_digest};

/// Decompress a (possibly multi-frame) zstd stream, enforcing
/// `constants::ZSTD_WINDOW_LOG_MAX` on every frame and
/// `constants::MAX_UNPACKED_BYTES` on the total output.
///
/// `ruzstd::decoding::StreamingDecoder` only ever decodes a single frame
/// (its own documented limitation), so this loops, re-creating the decoder
/// for each frame, reading from the same cursor so each frame picks up
/// exactly where the last one's bytes ended.
pub fn decompress_zstd(compressed: &[u8]) -> Result<Vec<u8>> {
    let total = compressed.len() as u64;
    let mut cursor = std::io::Cursor::new(compressed);
    let mut out = Vec::new();
    while cursor.position() < total {
        let frame_start = cursor.position();
        let mut decoder = ruzstd::decoding::FrameDecoder::new();
        decoder.set_max_window_size(1u64 << constants::ZSTD_WINDOW_LOG_MAX);
        let mut streaming =
            ruzstd::decoding::StreamingDecoder::new_with_decoder(&mut cursor, decoder).map_err(
                |_| {
                    Error::ArtifactCorrupt(format!(
                        "the zstd frame header at byte {frame_start} could not be read"
                    ))
                },
            )?;
        streaming
            .read_to_end(&mut out)
            .map_err(|_| Error::ArtifactCorrupt("the zstd stream could not be decoded".into()))?;
        if out.len() as u64 > constants::MAX_UNPACKED_BYTES {
            return Err(Error::ArtifactCorrupt(format!(
                "decompressed output exceeds the {}-byte cap",
                constants::MAX_UNPACKED_BYTES
            )));
        }
    }
    Ok(out)
}

/// Unpack a tar byte stream into `dest` (already an empty temp directory the
/// caller will rename into place), and return the relative paths of the
/// regular files it wrote: the only places the caller may look for the
/// library. Refuses anything but regular files and directories, an absolute
/// path, a `..` component, or a path repeated by a second entry — each
/// refusal is `ArtifactCorrupt`, matching `tar-symlink`/`tar-hardlink`/
/// `tar-device`/`tar-abs-path`/`tar-dotdot`/`tar-duplicate-entry` in the
/// conformance suite. An entry's name reaches no message: it is named by its
/// length and hash, and a failure to write one names the layer, whose digest is
/// `layer`, or `dest` ([`not_unpacked`]).
pub fn unpack_tar(data: &[u8], dest: &Path, layer: &str) -> Result<HashSet<PathBuf>> {
    let mut archive = tar::Archive::new(data);
    let mut seen = HashSet::new();
    let mut files = HashSet::new();
    let unreadable = |_| Error::ArtifactCorrupt("the tar stream could not be read".to_string());
    let entries = archive.entries().map_err(unreadable)?;
    for entry in entries {
        let mut entry = entry.map_err(unreadable)?;
        let raw_path = entry.path().map_err(unreadable)?.into_owned();
        let rel = safe_relative_path(&raw_path)?;
        if !seen.insert(rel.clone()) {
            return Err(Error::ArtifactCorrupt(format!(
                "tar entry {} appears more than once",
                shown_path(&rel)
            )));
        }
        let header = entry.header().clone();
        if header.entry_type().is_dir() {
            let dir = dest.join(&rel);
            std::fs::create_dir_all(&dir).map_err(|e| not_unpacked(e, dest, layer))?;
            continue;
        }
        if header.entry_type().is_file() {
            let out_path = dest.join(&rel);
            if let Some(parent) = out_path.parent() {
                std::fs::create_dir_all(parent).map_err(|e| not_unpacked(e, dest, layer))?;
            }
            std::fs::File::create(&out_path)
                .and_then(|mut out| std::io::copy(&mut entry, &mut out))
                .map_err(|e| not_unpacked(e, dest, layer))?;
            files.insert(rel);
            continue;
        }
        return Err(Error::ArtifactCorrupt(format!(
            "tar entry {} has type {}; only regular files and directories are allowed",
            shown_path(&rel),
            header.entry_type().as_byte()
        )));
    }
    Ok(files)
}

/// Why an entry was not written into `dest`, a directory that was empty when the
/// unpack began. What the archive itself makes impossible, a file where another
/// entry needs a directory or the reverse, or an entry that cannot be read, is
/// the layer's fault. Anything else the filesystem refuses is the cache's, which
/// is named by `dest` alone.
fn not_unpacked(e: std::io::Error, dest: &Path, layer: &str) -> Error {
    use std::io::ErrorKind as K;
    // The archive is read from memory, so an error with a number is the write's.
    let written = e.raw_os_error().is_some();
    let shape = matches!(
        e.kind(),
        K::AlreadyExists | K::NotADirectory | K::IsADirectory | K::DirectoryNotEmpty
    );
    if written && !shape {
        return unwritable(dest)(e);
    }
    Error::ArtifactCorrupt(format!(
        "layer {} could not be unpacked",
        shown_digest(layer)
    ))
}

/// A tar entry's name as a refusal gives it.
fn shown_path(p: &Path) -> String {
    length_and_hash(&p.to_string_lossy())
}

/// Refuse an absolute path or one with a `..` component; return the path
/// with any leading `./`/`/` and trailing slash stripped, as the key used
/// for both the filesystem join and duplicate-entry detection. The same rule
/// finds the library among the unpacked files (`ensure.rs`).
pub(super) fn safe_relative_path(p: &Path) -> Result<PathBuf> {
    if p.is_absolute() {
        return Err(Error::ArtifactCorrupt(format!(
            "tar entry {} is an absolute path",
            shown_path(p)
        )));
    }
    let mut out = PathBuf::new();
    for comp in p.components() {
        match comp {
            Component::Normal(part) => out.push(part),
            Component::CurDir => {}
            Component::ParentDir => {
                return Err(Error::ArtifactCorrupt(format!(
                    "tar entry {} contains a '..' component",
                    shown_path(p)
                )));
            }
            Component::RootDir | Component::Prefix(_) => {
                return Err(Error::ArtifactCorrupt(format!(
                    "tar entry {} is an absolute path",
                    shown_path(p)
                )));
            }
        }
    }
    if out.as_os_str().is_empty() {
        return Err(Error::ArtifactCorrupt(
            "tar entry has an empty path".to_string(),
        ));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn safe_relative_path_accepts_plain_names() {
        assert_eq!(
            safe_relative_path(Path::new("libchtypes.so")).unwrap(),
            PathBuf::from("libchtypes.so")
        );
        assert_eq!(
            safe_relative_path(Path::new("./manifest.json")).unwrap(),
            PathBuf::from("manifest.json")
        );
    }

    #[test]
    fn safe_relative_path_refuses_dotdot_and_absolute() {
        assert!(safe_relative_path(Path::new("../etc/passwd")).is_err());
        assert!(safe_relative_path(Path::new("/etc/passwd")).is_err());
        assert!(safe_relative_path(Path::new("a/../../b")).is_err());
    }

    #[test]
    fn decompress_zstd_round_trips_single_frame() {
        // A real zstd frame for b"hi" (`printf hi | zstd -q -c | xxd`), so
        // this test does not depend on any encoder being linked into this
        // crate.
        let frame: &[u8] = &[
            0x28, 0xb5, 0x2f, 0xfd, 0x04, 0x58, 0x11, 0x00, 0x00, 0x68, 0x69, 0xfa, 0x38, 0x26,
            0xea,
        ];
        let out = decompress_zstd(frame).unwrap();
        assert_eq!(out, b"hi");
    }
}
