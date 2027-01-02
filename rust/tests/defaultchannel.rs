//! The fetch contract of a build of this version, with no test seam selected.
//! The version decides which one is right, so the same test holds in a
//! development version (x.y.z-dev.N) and in a released one (x.y.z), fails in a
//! released version that still speaks the dev channel, and fails on any other
//! version. Go's `go/internal/ocifetch/defaultchannel_test.go` is the same test.
//!
//! The fetch layer is not public API (see `src/ocifetch/mod.rs`), so this suite
//! compiles it under its own crate root, as tests/devchannel.rs does.

// The fetch layer's unit tests run in the library's own test program
// (src/lib.rs); here this macro leaves them out.
macro_rules! layer_unit_tests {
    ($($tests:tt)*) => {};
}

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

use ocifetch::{channel, constants, trust};

#[test]
fn the_default_channel_is_the_one_of_this_version() {
    let version = env!("CARGO_PKG_VERSION");
    let number = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    let (release, dev_number) = match version.split_once("-dev.") {
        Some((release, n)) => (release, Some(n)),
        None => (version, None),
    };
    assert!(
        release.split('.').count() == 3
            && release.split('.').all(number)
            && dev_number.is_none_or(number),
        "{version} is neither a released nor a development version"
    );
    let dev = dev_number.is_some();
    let (name, base, own, other) = if dev {
        (
            "v2-dev",
            "https://registry-staging.wavehouse.dev/chtypes/v2-dev",
            constants::DEV_V2_KEYS,
            constants::PROD_V2_KEYS,
        )
    } else {
        (
            "v2",
            "https://registry.wavehouse.dev/chtypes/v2",
            constants::PROD_V2_KEYS,
            constants::DEV_V2_KEYS,
        )
    };
    assert!(
        !own.is_empty(),
        "version {version} fetches from {name}, which has no key"
    );
    let a = channel::active();
    assert_eq!(
        (
            a.name,
            a.overridable,
            a.pinnable,
            a.own_fingerprint.is_some()
        ),
        (name, !dev, !dev, dev),
        "version {version}"
    );
    // The contract's own list: a call's list also reads CHTYPES_ARTIFACTS_URL.
    assert_eq!(a.bases, [base], "version {version}: default bases");
    let trusted: Vec<String> = trust::trusted_keys(None)
        .expect("the default trust")
        .iter()
        .map(|k| k.key.iter().map(|b| format!("{b:02x}")).collect())
        .collect();
    let want: Vec<&str> = own.iter().map(|k| k.public_key_hex).collect();
    assert_eq!(trusted, want, "version {version}: exactly its own keys");
    for k in other {
        assert!(
            trusted.iter().all(|t| t != k.public_key_hex),
            "version {version} trusts {}, a key of the other channel",
            k.keyid
        );
    }
}
