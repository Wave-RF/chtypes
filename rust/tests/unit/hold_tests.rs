//! The unit tests of `src/ocifetch/hold.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::hold::tests`). They live outside the published crate.

use super::*;

fn scratch(name: &str) -> PathBuf {
    use std::time::{SystemTime, UNIX_EPOCH};
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let dir = std::env::temp_dir().join(format!(
        "ocifetch-hold-{name}-{}-{nanos:x}-{:?}",
        std::process::id(),
        std::thread::current().id()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// A hold of an entry that is gone is `Vanished`; one whose record was
/// replaced takes a new hold on the new record; and a claim of an entry
/// this process holds is `InUse`.
#[test]
fn a_hold_sees_an_entry_gone_or_replaced_and_a_claim_sees_the_hold() {
    let base = scratch("replaced");
    assert_eq!(hold(&base.join("absent")), HoldState::Vanished);
    let dir = base.join("entry");
    std::fs::create_dir_all(&dir).unwrap();
    let record = dir.join(constants::CACHE_VERIFIED_RECORD);
    std::fs::write(&record, b"{}").unwrap();
    assert_eq!(hold(&dir), HoldState::Held);
    assert_eq!(hold(&dir), HoldState::Held, "a second hold is the first");
    // Removed and installed again: the old hold protects nothing, and a
    // new one is taken on the new record.
    std::fs::remove_file(&record).unwrap();
    std::fs::write(&record, b"{}").unwrap();
    assert_eq!(hold(&dir), HoldState::Held);
    assert!(
        matches!(claim(&dir), Claim::InUse),
        "a claim of an entry this process holds must be in use"
    );
    let _ = std::fs::remove_dir_all(&base);
}

/// An entry nobody holds is owned by one claim at a time, and its release
/// lets the next claim own it.
#[test]
fn a_claim_owns_an_entry_nobody_holds_until_it_is_released() {
    let base = scratch("claim");
    let dir = base.join("entry");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join(constants::CACHE_VERIFIED_RECORD), b"{}").unwrap();
    let Claim::Owned(owned) = claim(&dir) else {
        panic!("an entry nobody holds is owned");
    };
    assert!(matches!(claim(&dir), Claim::InUse), "one owner at a time");
    drop(owned);
    assert!(
        matches!(claim(&dir), Claim::Owned(_)),
        "released, it is owned again"
    );
    assert!(matches!(claim(&base.join("absent")), Claim::Gone));
    let _ = std::fs::remove_dir_all(&base);
}
