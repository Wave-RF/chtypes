"""The last paragraph of `chtypes --help`: what the channel this process speaks
means for its user. The four bindings print it word for word;
`scripts/check-cli-parity.sh` holds each command line to the notice of its own
version, in `scripts/cli-parity/help-notice-dev.txt` and `help-notice-release.txt`.
"""

from __future__ import annotations

from typing import Final

from chtypes._ocifetch import _channel

__all__ = ["help_notice"]

_CACHE: Final = (
    "The cache is {cache} under --cache or CHTYPES_CACHE, "
    "else ${XDG_CACHE_HOME:-~/.cache}/chtypes/{cache}.\n"
)

_DEV: Final = (
    "Channel {name}, which a development version speaks: "
    "UNSTABLE, staging only, not for production.\n"
    "It fetches only from {base} and trusts only that registry's key.\n"
    "An option or a variable that names another registry or another key, "
    "or that allows an unsigned\n"
    "artifact, is ignored with a warning; --lock, --frozen and --update are refused "
    "(spec/abi-v2/docs.md, rule r6).\n"
) + _CACHE

_RELEASE: Final = (
    "Channel {name}, which a released version speaks.\n"
    "It fetches from {base}, or from the bases that CHTYPES_ARTIFACTS_URL names.\n"
) + _CACHE


def help_notice() -> str:
    """That paragraph, from the active channel's own values. A channel that refuses
    every pin is the dev channel's kind (rule r6)."""
    channel = _channel.active()
    text = _RELEASE if channel.pinnable else _DEV
    for place, value in (
        ("{name}", channel.name),
        ("{base}", channel.bases[0]),
        ("{cache}", channel.root_leaf),
    ):
        text = text.replace(place, value)
    return text
