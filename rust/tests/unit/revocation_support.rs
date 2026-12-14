//! The test-only hooks of `src/ocifetch/revocation.rs`, compiled into that
//! module under `cfg(test)` with `#[path]` and re-exported there: the memo
//! reset a conformance runner calls before every case, the lock that
//! serializes the unit tests reading the memo against it, and the per-thread
//! deadline a unit test shortens. The source sits under `tests/`, outside the
//! published crate: a build of the crate as published has none of them.

use std::sync::Mutex;
use std::time::Duration;

/// Forgets every kept outcome, as a new process would. A conformance runner
/// calls it before every case, because the cases reuse manifests across cache
/// directories, which one process never sees in use.
pub fn reset_revocation_memo_for_tests() {
    // Waits for a unit test that is holding the memo (`MEMO_TEST_LOCK`).
    let _serial = MEMO_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    super::memo().clear();
}

/// Serializes the unit tests that read the memo against
/// [`reset_revocation_memo_for_tests`]: the conformance suite resets it before
/// every case, and libtest runs its tests in parallel.
pub(super) static MEMO_TEST_LOCK: Mutex<()> = Mutex::new(());

thread_local! {
    /// The installed-build check's deadline on this thread, when a unit test
    /// shortened it.
    pub(super) static DEADLINE_FOR_TESTS: std::cell::Cell<Option<Duration>> =
        const { std::cell::Cell::new(None) };
}

/// The deadline a unit test on this thread set, if any: the installed-build
/// check uses it instead of its own.
pub(super) fn shortened_deadline() -> Option<Duration> {
    DEADLINE_FOR_TESTS.with(std::cell::Cell::get)
}
