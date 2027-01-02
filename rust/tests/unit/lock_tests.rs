//! The unit tests of `src/ocifetch/lock.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::lock::tests`). They live outside the published crate.

use super::*;

#[test]
fn round_trip() {
    let mut lock = Lock::new();
    lock.set_entry(
        "26.8",
        "linux-arm64",
        LockEntry {
            version: "26.8.15.10".into(),
            build: "20261001.183455".into(),
            manifest: "sha256:aa".into(),
            layer: "sha256:bb".into(),
            bundle: "sha256:cc".into(),
            index: None,
        },
    );
    let json = serde_json::to_string(&lock).unwrap();
    let back: Lock = serde_json::from_str(&json).unwrap();
    assert_eq!(
        back.entry("26.8", "linux-arm64").unwrap().version,
        "26.8.15.10"
    );
}

#[test]
fn refuses_schema_2() {
    let dir = std::env::temp_dir().join(format!(
        "ocifetch-lock-test-{:?}",
        std::thread::current().id()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("chtypes.lock");
    std::fs::write(
        &path,
        br#"{"schema":2,"abi":1,"platforms":[],"requests":{}}"#,
    )
    .unwrap();
    let err = read(&path).unwrap_err();
    assert!(matches!(err, Error::ArtifactPinned(_)));
    let _ = std::fs::remove_dir_all(&dir);
}
