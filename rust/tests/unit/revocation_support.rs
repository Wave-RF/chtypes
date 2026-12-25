//! The test-only hooks of `src/ocifetch/revocation.rs`, compiled into that
//! module under `cfg(test)` with `#[path]` and re-exported there: the memo
//! reset a conformance runner calls before every case, the lock that
//! serializes the unit tests reading the memo against it, and the per-thread
//! deadline, and the time for which it is remembered, that a test shortens. The source sits under `tests/`, outside the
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
pub static MEMO_TEST_LOCK: Mutex<()> = Mutex::new(());

thread_local! {
    /// The installed-build check's deadline on this thread, when a unit test
    /// shortened it.
    pub(super) static DEADLINE_FOR_TESTS: std::cell::Cell<Option<Duration>> =
        const { std::cell::Cell::new(None) };
}

/// Gives the installed-build check on this thread `deadline` until the value
/// returned is dropped: a conformance case whose servers never answer sets its
/// own (`request.revocation_check_s`).
#[allow(dead_code)]
pub fn use_check_deadline_for_tests(deadline: Duration) -> CheckDeadline {
    CheckDeadline(DEADLINE_FOR_TESTS.with(|d| d.replace(Some(deadline))))
}

/// Puts back the deadline it replaced.
pub struct CheckDeadline(Option<Duration>);

impl Drop for CheckDeadline {
    fn drop(&mut self) {
        DEADLINE_FOR_TESTS.with(|d| d.set(self.0));
    }
}

/// The deadline the installed-build check on this thread would use now.
#[allow(dead_code)]
pub fn check_deadline_for_tests() -> Duration {
    super::check_deadline()
}

/// The deadline a unit test on this thread set, if any: the installed-build
/// check uses it instead of its own.
pub(super) fn shortened_deadline() -> Option<Duration> {
    DEADLINE_FOR_TESTS.with(std::cell::Cell::get)
}

thread_local! {
    /// How long a check on this thread that ran into its deadline is remembered,
    /// when a test shortened it.
    static RETRY_FOR_TESTS: std::cell::Cell<Option<Duration>> =
        const { std::cell::Cell::new(None) };
}

/// Has a check on this thread that ran into its deadline remembered for `retry`,
/// until the value returned is dropped (`request.revocation_retry_s`).
#[allow(dead_code)]
pub fn use_check_retry_for_tests(retry: Duration) -> CheckRetry {
    CheckRetry(RETRY_FOR_TESTS.with(|r| r.replace(Some(retry))))
}

/// Puts back the time it replaced.
pub struct CheckRetry(Option<Duration>);

impl Drop for CheckRetry {
    fn drop(&mut self) {
        RETRY_FOR_TESTS.with(|r| r.set(self.0));
    }
}

/// The time a test on this thread set, if any, in place of
/// `constants::REVOCATION_RETRY_S`.
#[allow(dead_code)]
pub fn shortened_retry() -> Option<Duration> {
    RETRY_FOR_TESTS.with(std::cell::Cell::get)
}

/// Whether this process remembers that a check over the servers of `res`, with its
/// token or with none, ran into its deadline, a short time ago or longer. A test
/// that has to see a check being made starts from servers where it does not.
#[allow(dead_code)]
pub(in super::super) fn remembers_a_deadline_for_tests(res: &super::Resources) -> bool {
    let servers = super::ServersKey::new(res);
    super::memo().late.contains_key(&servers)
}

/// Forgets every remembered deadline when it is dropped. A test whose checks run
/// into one makes it after its servers, so that it goes before them: the system may
/// give their addresses to another test's servers as soon as they are gone.
#[allow(dead_code)]
pub struct ForgetDeadlines;

impl Drop for ForgetDeadlines {
    fn drop(&mut self) {
        super::memo().late.clear();
    }
}
