//! The unit tests of `src/ocifetch/unpack.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::unpack::tests`). They live outside the published crate.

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
        0x28, 0xb5, 0x2f, 0xfd, 0x04, 0x58, 0x11, 0x00, 0x00, 0x68, 0x69, 0xfa, 0x38, 0x26, 0xea,
    ];
    let out = decompress_zstd(frame).unwrap();
    assert_eq!(out, b"hi");
}
