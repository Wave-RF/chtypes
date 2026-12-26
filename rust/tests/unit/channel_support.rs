//! The test-only selectors of the fetch contract `src/ocifetch/channel.rs`
//! speaks, compiled into that module under `cfg(test)` with `#[path]` and
//! re-exported there, so a unit test, or a `rust/tests/` suite that recompiles
//! the fetch layer with `#[path]`, reaches each one as `channel::<name>`. The
//! source sits under `tests/`, outside the published crate: a build of the
//! crate as published has no selector, and speaks its version's own channel.
//!
//! Each selector is per THREAD: libtest runs each test on its own thread, so
//! one test's contract never leaks into another's, and every call a test makes
//! on its own thread sees it.

use std::collections::BTreeSet;

use super::{Channel, DEV_CHANNEL, PROD_V2_CHANNEL, active, constants};

/// The v1 contract the fetch-v1 conformance cases specify, from the generated
/// constants. Only [`use_fetch_v1_for_tests`] selects it.
const FETCH_V1_CHANNEL: Channel = Channel {
    name: "v1",
    abi: constants::ABI_GENERATION,
    record_schema: constants::SCHEMA_VERSION as u64,
    root_leaf: "v1",
    subroot: None,
    system_dirs: constants::SYSTEM_CACHE_DIRS,
    bases: constants::DEFAULT_BASES,
    signature_algorithm: constants::TRUST_SIGNATURE_ALGORITHM,
    keys: &[constants::TrustEntry {
        keyid: constants::RELEASE_KEYS[0].keyid,
        algorithm: constants::TRUST_SIGNATURE_ALGORITHM,
        public_key_hex: constants::RELEASE_KEYS[0].ed25519_hex,
    }],
    v1_contract: true,
    overridable: true,
    pinnable: true,
    own_fingerprint: None,
    revocation: false,
};

thread_local! {
    static TEST_CHANNEL: std::cell::Cell<Option<Channel>> = const { std::cell::Cell::new(None) };
    static TEST_WARNINGS: std::cell::RefCell<Option<(BTreeSet<String>, String)>> =
        const { std::cell::RefCell::new(None) };
}

/// The contract a test selected on this thread, if any: [`active`] speaks it
/// instead of this version's own.
pub(super) fn selected() -> Option<Channel> {
    TEST_CHANNEL.with(std::cell::Cell::get)
}

/// Restores the contract a test seam replaced, when dropped.
#[must_use = "the contract is restored when this guard drops"]
pub struct ChannelGuard(Option<Channel>);

impl Drop for ChannelGuard {
    fn drop(&mut self) {
        TEST_CHANNEL.with(|c| c.set(self.0));
    }
}

fn use_channel(c: Channel) -> ChannelGuard {
    ChannelGuard(TEST_CHANNEL.with(|cell| cell.replace(Some(c))))
}

/// Make this TEST thread speak the v1 fetch contract (docs/guides/fetch-v1.md):
/// overrides, locks, schema-1 records, abi-1 predicates and the v1 cache root.
/// The fetch-v1 conformance cases and the v1-protocol unit tests run under it;
/// every case names its own fixture registry and the test key.
pub fn use_fetch_v1_for_tests() -> ChannelGuard {
    use_channel(FETCH_V1_CHANNEL)
}

/// Make this TEST thread speak the production generation-2 channel: the v1
/// contract with abi 2, schema-2 records and the `v2` subroot.
pub fn use_prod_v2_for_tests() -> ChannelGuard {
    use_channel(PROD_V2_CHANNEL)
}

/// Make this TEST thread's dev channel honor the base, trust and unsigned
/// overrides, so a test can reach a fixture registry signed with the test key;
/// everything else stays the dev channel's (abi 2, schema-2 records, the v2-dev
/// cache, no pinning).
pub fn allow_overrides_for_tests() -> ChannelGuard {
    use_channel(Channel {
        overridable: true,
        ..DEV_CHANNEL
    })
}

/// Make this TEST thread's active contract speak `fingerprint` (64 lowercase
/// hex) as the dev channel speaks its own: a version request resolves that
/// fingerprint's alias tag first, and the cache lookups see only records
/// signed with it. The fetch-v1 conformance cases that carry
/// `request.own_fingerprint` run under it, against fixtures that name a
/// fixture fingerprint. Everything else stays the active contract's. Panics on
/// a fingerprint that is not 64 lowercase hex.
pub fn use_own_fingerprint_for_tests(fingerprint: &str) -> ChannelGuard {
    assert!(
        fingerprint.len() == 64
            && fingerprint
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        "use_own_fingerprint_for_tests: {fingerprint:?} is not 64 lowercase hex"
    );
    // A test-only seam: the leaked copy lives as long as the process, as the
    // `&'static str` every other channel field is.
    let fingerprint: &'static str = Box::leak(fingerprint.to_string().into_boxed_str());
    use_channel(Channel {
        own_fingerprint: Some(fingerprint),
        ..active()
    })
}

/// Make this TEST thread's active contract verify signatures of `algorithm`, as
/// a channel of that algorithm does. Everything else stays the active
/// contract's. Panics on an algorithm no channel can have.
pub fn use_signature_algorithm_for_tests(algorithm: &str) -> ChannelGuard {
    let known = constants::SIGNATURE_ALGORITHMS
        .iter()
        .find(|known| known.name == algorithm);
    let Some(known) = known else {
        panic!("use_signature_algorithm_for_tests: no channel verifies {algorithm:?}");
    };
    use_channel(Channel {
        signature_algorithm: known.name,
        ..active()
    })
}

/// Make this TEST thread speak the dev channel exactly as a non-test build does
/// (undoing either seam above, for a test of the dev channel itself).
pub fn use_dev_channel_for_tests() -> ChannelGuard {
    use_channel(DEV_CHANNEL)
}

/// Collect this TEST thread's ignored-setting warnings instead of printing
/// them, starting from none warned: [`warned_for_tests`] and
/// [`warning_text_for_tests`] read them back.
pub fn capture_warnings_for_tests() {
    TEST_WARNINGS.with(|w| *w.borrow_mut() = Some((BTreeSet::new(), String::new())));
}

/// Forget every setting this PROCESS has warned about, and collect nothing on
/// this thread: the next warnings are printed, each once, as a new process would
/// print them. For a process that runs one test (the conformance runner).
pub fn forget_warnings_for_tests() {
    TEST_WARNINGS.with(|w| *w.borrow_mut() = None);
    super::WARNED
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clear();
}

/// The settings warned about on this TEST thread since
/// [`capture_warnings_for_tests`], sorted.
pub fn warned_for_tests() -> Vec<String> {
    TEST_WARNINGS.with(|w| {
        w.borrow()
            .as_ref()
            .map(|(set, _)| set.iter().cloned().collect())
            .unwrap_or_default()
    })
}

/// Every warning text printed on this TEST thread since
/// [`capture_warnings_for_tests`].
pub fn warning_text_for_tests() -> String {
    TEST_WARNINGS.with(|w| {
        w.borrow()
            .as_ref()
            .map(|(_, text)| text.clone())
            .unwrap_or_default()
    })
}

/// Under [`capture_warnings_for_tests`], record the warning on this TEST
/// thread instead of printing it, and say so.
pub(super) fn capture(setting: &str, warning: &str) -> bool {
    TEST_WARNINGS.with(|w| match w.borrow_mut().as_mut() {
        Some((set, text)) => {
            if set.insert(setting.to_string()) {
                text.push_str(warning);
                text.push('\n');
            }
            true
        }
        None => false,
    })
}

/// Under [`capture_warnings_for_tests`], keep a line that is printed each time,
/// and say so.
pub(super) fn capture_notice(line: &str) -> bool {
    TEST_WARNINGS.with(|w| match w.borrow_mut().as_mut() {
        Some((_, text)) => {
            text.push_str(line);
            text.push('\n');
            true
        }
        None => false,
    })
}
