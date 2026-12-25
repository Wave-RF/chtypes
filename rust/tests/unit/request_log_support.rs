//! The request log the fetch-v1 conformance runner reads
//! (`tests/ocifetch_conformance.rs`, docs/guides/fetch-v1.md §10): one line,
//! `METHOD <absolute URL>`, for every request the fetch layer sends (each
//! retry, each redirect hop, each token exchange) and one `GET <file URL>` for
//! every object it reads through a `file://` base. Compiled into
//! `src/ocifetch/http.rs` under `cfg(test)` with `#[path]`; `http.rs` and
//! `oci.rs` call [`record`] from their own `cfg(test)` lines. The source sits
//! under `tests/`, outside the published crate: a build of the crate as
//! published has no log and records nothing.
//!
//! The log is one per process, not per thread, so a request made on any
//! thread is in it. It is open only while a [`RequestLog`] is alive, and only
//! one may be alive at a time: the runner opens one per (case, transport) pair
//! and runs its pairs one after another, on one thread, in a process of its
//! own.

use std::sync::{Arc, Mutex, MutexGuard};

/// The open log's lines, or `None` while no log is open.
static LOG: Mutex<Option<Vec<String>>> = Mutex::new(None);

fn log() -> MutexGuard<'static, Option<Vec<String>>> {
    LOG.lock().unwrap_or_else(|e| e.into_inner())
}

/// What a test does before each request, on the thread that makes it.
type Act = Arc<dyn Fn() + Send + Sync>;

static BEFORE_REQUESTS: Mutex<Option<Act>> = Mutex::new(None);

/// Runs `act` before every request of this process, on the thread that makes it,
/// until the value returned is dropped. A panic of `act` is that thread's.
#[allow(dead_code)]
#[must_use = "act is forgotten when this value drops"]
pub fn before_requests(act: impl Fn() + Send + Sync + 'static) -> BeforeRequests {
    *BEFORE_REQUESTS.lock().unwrap_or_else(|e| e.into_inner()) = Some(Arc::new(act));
    BeforeRequests(())
}

/// Forgets what [`before_requests`] was given.
pub struct BeforeRequests(());

impl Drop for BeforeRequests {
    fn drop(&mut self) {
        *BEFORE_REQUESTS.lock().unwrap_or_else(|e| e.into_inner()) = None;
    }
}

/// Records one request in the open log; with no log open, nothing.
pub fn record(method: &str, url: &str) {
    let act = BEFORE_REQUESTS
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    if let Some(act) = act {
        act();
    }
    if let Some(lines) = log().as_mut() {
        lines.push(format!("{method} {url}"));
    }
}

/// The open request log. Every request recorded while it is alive is in it;
/// dropping it closes the log.
#[must_use = "the log is closed when this value drops"]
pub struct RequestLog(());

impl RequestLog {
    /// Opens the log, empty. Panics if one is already open: two open logs
    /// would each hold the other's requests.
    pub fn open() -> RequestLog {
        let mut held = log();
        assert!(
            held.is_none(),
            "a request log is already open: the pairs that read it must run one at a time"
        );
        *held = Some(Vec::new());
        RequestLog(())
    }

    /// Every line recorded since [`RequestLog::open`], in order.
    pub fn lines(&self) -> Vec<String> {
        log().clone().unwrap_or_default()
    }
}

impl Drop for RequestLog {
    fn drop(&mut self) {
        *log() = None;
    }
}
