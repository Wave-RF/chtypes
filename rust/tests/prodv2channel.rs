//! The production generation-2 channel (`PROD_V2_CHANNEL`, which only a test
//! selects until the lock makes it the default; docs/guides/fetch-v1.md,
//! "Generation 2 after the lock"), built and tested but not the default. The fetch conformance cases run under it in
//! tests/ocifetch_conformance.rs; these are the pins those cases do not reach.
//! Nothing here sets an environment variable or reaches the network.
//!
//! The fetch layer is not public API (see `src/ocifetch/mod.rs`), so this suite
//! compiles it under its own crate root, as tests/devchannel.rs does.

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

use ocifetch::channel;
use ocifetch::ensure::{self, Options};
use ocifetch::trust;

#[test]
fn the_production_v2_channel_carries_the_v2_values() {
    let _prod = channel::use_prod_v2_for_tests();
    let a = channel::active();
    assert_eq!((a.name, a.abi, a.record_schema), ("v2", 2, 2));
    assert_eq!((a.root_leaf, a.subroot), ("v2", Some("v2")));
    assert!(a.overridable && a.pinnable);
    assert!(a.own_fingerprint.is_none());
    assert_eq!(
        a.system_dirs,
        &["/usr/local/share/chtypes/v2", "/opt/chtypes/v2"]
    );
    assert_eq!(
        ensure::configured_bases(&Options::default()),
        vec!["https://registry.wavehouse.dev/chtypes/v2".to_string()]
    );
}

/// The production-v2 channel trusts no key by default: neither the staging key
/// nor the v1 contract's.
#[test]
fn the_production_v2_channel_trusts_no_key_by_default() {
    let _prod = channel::use_prod_v2_for_tests();
    assert!(channel::active().keys.is_empty());
    let trust = trust::trusted_keys(None).expect("the default trust");
    assert!(trust.is_empty());
}

/// A build with no test seam speaks the dev channel: the production-v2 channel
/// is reachable only through `use_prod_v2_for_tests`.
#[test]
fn the_production_v2_channel_is_not_the_default() {
    assert_eq!(channel::active().name, "v2-dev");
    {
        let _prod = channel::use_prod_v2_for_tests();
        assert_eq!(channel::active().name, "v2");
    }
    assert_eq!(channel::active().name, "v2-dev");
}
