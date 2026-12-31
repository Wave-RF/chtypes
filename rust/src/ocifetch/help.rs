//! The last paragraph of `chtypes --help`: what the channel this process speaks
//! means for its user. The four bindings print it word for word;
//! `scripts/check-cli-parity.sh` holds each command line to the notice of its own
//! version, in `scripts/cli-parity/help-notice-dev.txt` and
//! `help-notice-release.txt`.

use super::channel;

const DEV: &str = "\
Channel {name}, which a development version speaks: UNSTABLE, staging only, not for production.
It fetches only from {base} and trusts only that registry's key.
An option or a variable that names another registry or another key, or that allows an unsigned
artifact, is ignored with a warning; --lock, --frozen and --update are refused (spec/abi-v2/docs.md, rule r6).
The cache is {cache} under --cache or CHTYPES_CACHE, else ${XDG_CACHE_HOME:-~/.cache}/chtypes/{cache}.
";

const RELEASE: &str = "\
Channel {name}, which a released version speaks.
It fetches from {base}, or from the bases that CHTYPES_ARTIFACTS_URL names.
The cache is {cache} under --cache or CHTYPES_CACHE, else ${XDG_CACHE_HOME:-~/.cache}/chtypes/{cache}.
";

/// That paragraph, from the active channel's own values. A channel that refuses
/// every pin is the dev channel's kind (rule r6).
pub fn help_notice() -> String {
    let c = channel::active();
    let text = if c.pinnable { RELEASE } else { DEV };
    text.replace("{name}", c.name)
        .replace("{base}", c.bases[0])
        .replace("{cache}", c.root_leaf)
}
