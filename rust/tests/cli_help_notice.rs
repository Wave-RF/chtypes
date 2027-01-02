//! What `chtypes --help` says of the channel is what the crate's own version is:
//! a development version says UNSTABLE and "staging only", and a released one
//! never does, so a released version whose command line still says it fails. Go's
//! `go/cmd/chtypes/helpnotice_test.go` is the same test. The notice itself is
//! `scripts/cli-parity/help-notice-dev.txt` and `help-notice-release.txt`:
//! `scripts/check-cli-parity.sh` holds the one of the crate's own version, and
//! the second test holds both. Nothing here reaches the network.
//!
//! The first test runs the built program, which no test seam reaches. The fetch
//! layer is not public API (see `src/ocifetch/mod.rs`), so the second compiles it
//! under this suite's own crate root, as tests/devchannel.rs does.

// The fetch layer's unit tests run in the library's own test program
// (src/lib.rs); here this macro leaves them out.
macro_rules! layer_unit_tests {
    ($($tests:tt)*) => {};
}

#[path = "../src/ocifetch/mod.rs"]
mod ocifetch;

use std::path::Path;
use std::process::Command;

use ocifetch::{channel, help};

/// Holds `text` to the notice of a development version (`dev`) or of a released
/// one.
fn check_help_notice(what: &str, text: &str, dev: bool) {
    let (channel, other) = if dev {
        ("\nChannel v2-dev, ", "\nChannel v2, ")
    } else {
        ("\nChannel v2, ", "\nChannel v2-dev, ")
    };
    assert_eq!(text.matches(channel).count(), 1, "{what}: {text}");
    assert!(!text.contains(other), "{what}: {text}");
    for words in ["unstable", "staging only", "not for production"] {
        assert_eq!(
            text.to_lowercase().contains(words),
            dev,
            "{what}, {words:?}: {text}"
        );
    }
}

#[test]
fn help_says_what_the_version_is() {
    let version = env!("CARGO_PKG_VERSION");
    let (numbers, pre) = match version.split_once('-') {
        Some((numbers, pre)) => (numbers, Some(pre)),
        None => (version, None),
    };
    assert!(
        numbers.split('.').count() == 3 && pre.is_none_or(|p| p.starts_with("dev.")),
        "{version} is neither a released nor a development version"
    );
    for args in [&["--help"][..], &["fetch", "-h"]] {
        let out = Command::new(env!("CARGO_BIN_EXE_chtypes"))
            .args(args)
            .output()
            .expect("run the chtypes binary");
        assert!(out.status.success(), "{args:?}: {out:?}");
        let text = String::from_utf8(out.stdout).expect("a text");
        check_help_notice(
            &format!("version {version}, {args:?}"),
            &text,
            pre.is_some(),
        );
    }
}

/// The shared notice `name`, from `scripts/cli-parity/`.
fn shared_notice(name: &str) -> String {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../scripts/cli-parity")
        .join(name);
    std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{}: {e}", path.display()))
}

#[test]
fn help_follows_the_channel() {
    {
        let _dev = channel::use_dev_channel_for_tests();
        check_help_notice("dev", &format!("\n{}", help::help_notice()), true);
        assert_eq!(help::help_notice(), shared_notice("help-notice-dev.txt"));
    }
    let _prod = channel::use_prod_v2_for_tests();
    check_help_notice("production", &format!("\n{}", help::help_notice()), false);
    assert_eq!(
        help::help_notice(),
        shared_notice("help-notice-release.txt")
    );
}
