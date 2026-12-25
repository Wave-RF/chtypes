"""The fetch contract this build speaks.

A 2.0.0-dev SDK speaks the ABI v2 dev channel (spec/abi-v2/docs.md, rules r5
and r6), which is the v1 fetch contract (docs/guides/fetch-v1.md) narrowed in
five ways:

- it fetches ONLY from `DEV_CHANNEL_BASE` and trusts ONLY the staging key
  (`DEV_KEY_HEX`, id `DEV_KEY_ID`); the release key is not in its trust list;
- it has no override: `CHTYPES_ARTIFACTS_URL`, `CHTYPES_TRUSTED_KEYS` and
  `CHTYPES_ALLOW_UNSIGNED`, and the options that set a base, a trust list or an
  unsigned fetch, are ignored, each with one loud warning per process;
- it refuses a lock, frozen and update, and their options, before any network
  call: a dev build is replaceable and a superseded one expires, so nothing may
  pin one;
- its cache is one no released 1.x reader ever reads: `verified.json` records
  are schema 2, the default root is `${XDG_CACHE_HOME:-~/.cache}/chtypes/v2-dev`,
  and an explicit cache (`CHTYPES_CACHE`, `--cache`, the `cache_dir` option) is
  used through its subroot `<cache>/v2-dev`, never as a whole layout;
- a signed predicate must say abi 2.

Each channel verifies one signature algorithm, `Channel.signature_algorithm`, and
its default keys are of that one.

It also resolves one tag the v1 contract never asks for: a version request
fetches `<tag>--fp-<its own fingerprint>` first, the newest dev build of the ABI
this binding speaks, and falls back to `<tag>` only when no base has that alias
(docs/guides/fetch-v1.md §3, "The dev channel's alias step"), so a dev build of a
newer fingerprint never strands this one. Its cache lookups (`resolve_installed`,
and `ensure`'s offline answer and its monotonic rule) see only the records whose
signed `abi_fingerprint` is its own: a build of another fingerprint in a shared
cache is never returned and never kept over this one's own, and it is never
removed or rewritten either. It is automatic, with no override; the trust checks
are unchanged, and a listing never shows an alias. The fingerprint
is the generated `CHS_ABI_FINGERPRINT` of the ABI layer (`chtypes._abi2._decls`),
never a hand-written copy.

The v1 contract's rules stay in this package, unchanged, because the
fetch-v1 conformance cases (tests/fixtures/fetch-v1) are their specification and
the dev channel and the production channel share every other rule with them.
This module holds no selector and no state: `active()` returns the dev channel,
and nothing a user installs can make it return another contract. The test suite
selects the other contracts from its own files, outside the package.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from chtypes._abi2._decls import CHS_ABI_FINGERPRINT
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._dsse import TrustedKey
from chtypes._ocifetch._errors import ArtifactUnpublishedError
from chtypes._ocifetch._printed import signed_value
from chtypes._ocifetch._urls import split_bases

__all__ = [
    "ALIAS_SEPARATOR",
    "DEV_ABI_GENERATION",
    "DEV_CACHE_DIR",
    "DEV_CHANNEL_BASE",
    "DEV_KEY_HEX",
    "DEV_KEY_ID",
    "DEV_RECORD_SCHEMA",
    "PINNING_REFUSED",
    "Channel",
    "PinningRefusedError",
    "abi",
    "active",
    "ahead_of_registry",
    "alias_tag",
    "channel_name",
    "enforce",
    "ignored_settings_warned",
    "pinning_requested",
    "trusted_keys",
    "visible",
]

# The dev channel's registry and key (spec/abi-v2/docs.md, rule r6).
DEV_CHANNEL_BASE: Final = "https://registry-staging.wavehouse.dev/chtypes/v2-dev"
# The staging key's id: sha256-first16hex (constants: KEYID_ALGORITHM) over DEV_KEY_HEX.
DEV_KEY_ID: Final = C.DEV_V2_KEYS[0]["keyid"]
# The staging key, the only key a 2.0.0-dev SDK trusts: the raw public key as
# lowercase hex.
DEV_KEY_HEX: Final = C.DEV_V2_KEYS[0]["public_key_hex"]
# The dev channel's cache directory name: the default root's last element and
# an explicit cache's subroot (rule r5).
# The environment twin of the offline option (public issue #528): CHTYPES_OFFLINE=1
# reads the cache only and makes no request. It names no source, so rule r6 holds.
# Not a generated constant: the generated set is the v1 fetch contract's.
ENV_OFFLINE_NAME: Final = "CHTYPES_OFFLINE"
DEV_CACHE_DIR: Final = "v2-dev"
# The verified.json schema the dev channel writes, and the only one it reads (rule r5).
DEV_RECORD_SCHEMA: Final = 2
# The abi a dev predicate must carry.
DEV_ABI_GENERATION: Final = 2

# Joins a tag and a fingerprint into the dev channel's alias tag:
# <tag>--fp-<64 lowercase hex> (docs/guides/fetch-v1.md §3).
ALIAS_SEPARATOR: Final = "--fp-"

# What every lock, frozen or update request gets from a 2.0.0-dev SDK, before
# any network call (rule r6).
PINNING_REFUSED: Final = (
    "--lock, --frozen and --update are refused by a 2.0.0-dev SDK: a dev build is replaceable, "
    "and a superseded one expires after 14 days, so nothing may pin one "
    "(spec/abi-v2/docs.md, rule r6)"
)


@dataclass(frozen=True)
class Channel:
    """One fetch contract."""

    name: str
    abi: int  # a predicate's abi; a lock's abi; Resolved.abi_generation
    record_schema: int  # the verified.json schema written, and the only one read
    root_leaf: str  # the default root is ${XDG_CACHE_HOME:-~/.cache}/chtypes/<root_leaf>
    subroot: str  # an explicit cache is used as <cache>/<subroot>; "" uses it whole
    system_dirs: tuple[str, ...]  # the read-only system cache dirs searched after the cache
    bases: tuple[str, ...]  # the default bases
    # The default trust: {"keyid", "algorithm", "public_key_hex"}, or the v1
    # contract's {"keyid", "ed25519_hex"}.
    keys: tuple[dict[str, str], ...]
    overridable: bool  # the base, trust and unsigned overrides are honored
    pinnable: bool  # lock, frozen and update are honored
    # The fingerprint, 64 lowercase hex, this contract's SDK speaks: a version
    # request resolves its alias tag before the tag itself, and the cache
    # lookups see only records signed with it. "" does neither (the v1 contract
    # and every production channel).
    own_fingerprint: str = ""
    # Build-level revocation (_revocation.py; docs/guides/fetch-v1.md, "Build-level
    # revocation"): generation 2, the dev channel and the production one. The v1
    # contract has none of it.
    revocation: bool = False
    # The one algorithm whose signatures this contract accepts, and its keys have.
    signature_algorithm: str = C.TRUST_SIGNATURE_ALGORITHM
    # The v1 contract alone: CHTYPES_TRUSTED_KEYS replaces the default trust, and a
    # call that replaces it says nothing of it.
    reads_trust_variable: bool = False


# What a 2.0.0-dev SDK speaks: the contract `active()` returns.
DEV_CHANNEL: Final = Channel(
    name="v2-dev",
    abi=DEV_ABI_GENERATION,
    record_schema=DEV_RECORD_SCHEMA,
    root_leaf=DEV_CACHE_DIR,
    subroot=DEV_CACHE_DIR,
    system_dirs=(f"/usr/local/share/chtypes/{DEV_CACHE_DIR}", f"/opt/chtypes/{DEV_CACHE_DIR}"),
    bases=(DEV_CHANNEL_BASE,),
    keys=C.DEV_V2_KEYS,
    overridable=False,
    pinnable=False,
    own_fingerprint=CHS_ABI_FINGERPRINT.removeprefix("sha256:"),
    revocation=True,
    signature_algorithm=C.DEV_V2_SIGNATURE_ALGORITHM,
)

# The production generation-2 channel a 2.0.0 SDK speaks after the lock: the v1
# contract with v2 values, from the generated constants (docs/guides/fetch-v1.md,
# "Generation 2 after the lock"). It trusts the production keys, honors every
# overriding option and every pin, and has no alias step. NOT the default: nothing in this
# package selects it until the lock change makes it active()'s fallback.
PROD_V2_CHANNEL: Final = Channel(
    name=C.PROD_V2_NAME,
    abi=C.PROD_V2_ABI_GENERATION,
    record_schema=C.PROD_V2_RECORD_SCHEMA,
    root_leaf=C.PROD_V2_CACHE_DIR,
    subroot=C.PROD_V2_CACHE_DIR,
    system_dirs=C.PROD_V2_SYSTEM_DIRS,
    bases=C.PROD_V2_BASES,
    keys=C.PROD_V2_KEYS,
    overridable=True,
    pinnable=True,
    revocation=True,
    signature_algorithm=C.PROD_V2_SIGNATURE_ALGORITHM,
)


def active() -> Channel:
    """The contract this process fetches under: the dev channel, the only one a
    2.0.0-dev SDK speaks. Every reader in this package looks it up as
    `_channel.active` each time it reads, never binding the function itself."""
    return DEV_CHANNEL


def channel_name() -> str:
    """The fetch contract this process speaks: "v2-dev"."""
    return active().name


def abi() -> int:
    """The abi a predicate must carry under the active contract, and the
    generation a `Resolved` names."""
    return active().abi


def alias_tag(tag: str, channel: Channel | None = None) -> str | None:
    """The alias a version request for `tag` resolves first under a contract
    with an own fingerprint, or None when it resolves `tag` alone: under the
    v1 contract and every production channel, and for a request that is not a
    version spelling (an arbitrary tag has no alias)."""
    channel = channel or active()
    if not channel.own_fingerprint or not re.fullmatch(C.SPELLING_REGEX, tag):
        return None
    return f"{tag}{ALIAS_SEPARATOR}{channel.own_fingerprint}"


def visible(predicate: object, channel: Channel | None = None) -> bool:
    """Whether a cache record (or a pre-seeded entry) whose SIGNED predicate is
    `predicate` may answer a request under the active contract: under one with
    an own fingerprint (the dev channel), only when the predicate's
    `abi_fingerprint` is that fingerprint; under every other, always. A record
    it cannot see is never returned and never kept by the monotonic rule, and
    nothing removes or rewrites it: another SDK of another fingerprint owns it."""
    channel = channel or active()
    if not channel.own_fingerprint:
        return True
    fingerprint = predicate.get("abi_fingerprint") if isinstance(predicate, dict) else None
    return fingerprint == f"sha256:{channel.own_fingerprint}"


def ahead_of_registry(
    alias_absent: bool,
    predicate: object,
    channel: Channel | None = None,
    *,
    cached_own_build: Callable[[], str | None] | None = None,
) -> None:
    """The dev channel's answer for an SDK whose fingerprint no published build
    carries yet (docs/guides/fetch-v1.md §3; public issue #578): when every base
    answered its own alias 404 (`alias_absent`) and the build the tag names is
    signed for another fingerprint (`predicate`, the SIGNED predicate, the field
    `visible` keys on), raise `ArtifactUnpublishedError`, the code a request no
    build answers gets, naming both fingerprints. Nothing is installed and an
    install of that build is never reported, because the lookup this SDK opens
    through would refuse it. Returns in every other case: the alias answered,
    the tag's build is this SDK's own, or the contract has no own fingerprint.

    The expired alias with a usable cache (public issue #581): `cached_own_build`
    looks up, through the filter open uses, the cache's verified record of this
    SDK's OWN fingerprint for the request, and returns its build id ("" for a
    record that names none) or None for no record. When there is one the
    message grows by `_cached_own_suffix`; the code does not change."""
    channel = channel or active()
    if not alias_absent or visible(predicate, channel):
        return
    message = _ahead_message(channel.own_fingerprint, predicate)
    if cached_own_build is not None:
        build = cached_own_build()
        if build is not None:
            message += _cached_own_suffix(build)
    raise ArtifactUnpublishedError(f"chtypes: {message}")


def _cached_own_suffix(build: str) -> str:
    """The clause appended when the cache holds an own-fingerprint build: "; a
    cached build for this fingerprint (build <id>) is still usable by open;
    upgrade the SDK to get newer builds", the parenthesis dropped when the
    record names no build."""
    suffix = "; a cached build for this fingerprint"
    if build:
        suffix += f" (build {build})"
    return suffix + " is still usable by open; upgrade the SDK to get newer builds"


def _ahead_message(own: str, predicate: object) -> str:
    """`ahead_of_registry`'s message: "no published build for this SDK's
    fingerprint <own>; newest published on this channel is <fp> (build <id>)",
    each fingerprint 64 lowercase hex without its `sha256:` prefix, the
    parenthesis dropped when the predicate names no build, and "unnamed" for a
    predicate that names no fingerprint. A value of another form is not shown."""
    fields = predicate if isinstance(predicate, dict) else {}
    theirs = fields.get("abi_fingerprint")
    theirs = (
        signed_value("abi_fingerprint", theirs).removeprefix("sha256:")
        if isinstance(theirs, str) and theirs
        else ""
    )
    message = (
        f"no published build for this SDK's fingerprint {own}; "
        f"newest published on this channel is {theirs or 'unnamed'}"
    )
    build = fields.get("build")
    if isinstance(build, str) and build:
        message += f" (build {signed_value('build', build)})"
    return message


def trusted_keys(channel: Channel | None = None) -> tuple[TrustedKey, ...]:
    """The contract's default trust list: the staging key alone on the dev
    channel, the release key(s) under the v1 contract, the production key(s), if
    any yet, on the production one."""
    channel = channel or active()
    return tuple(
        TrustedKey(
            keyid=k["keyid"],
            public_key=bytes.fromhex(k["public_key_hex"] if "algorithm" in k else k["ed25519_hex"]),
            algorithm=k.get("algorithm", C.SIGNATURE_ALGORITHM_ED25519),
        )
        for k in channel.keys
    )


# ----------------------------------------------------------- ignored settings


def say(text: str) -> None:
    """One line on standard error."""
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


_warn_lock = threading.Lock()
_warned: set[str] = set()


def _warn_once(setting: str, text: str) -> None:
    """Print `text`, the line about `setting`, once per process per setting."""
    with _warn_lock:
        if setting in _warned:
            return
        _warned.add(setting)
    say(text)


def _warn_ignored(setting: str) -> None:
    """Say, once per process per setting, that a dev SDK ignores it (rule r6:
    "a dev SDK says so, once and loudly")."""
    _warn_once(
        setting,
        f"chtypes: WARNING: {setting} is set and IGNORED: this is a 2.0.0-dev SDK, which fetches "
        f"only from {DEV_CHANNEL_BASE} and trusts only the staging key {DEV_KEY_ID} "
        "(spec/abi-v2/docs.md, rule r6)",
    )


def _warn_not_read(name: str) -> None:
    """Say, once per process per variable, that a channel that honors the
    overrides does not read the environment variable `name`."""
    _warn_once(name, C.TEXT_WARNING_VARIABLE_NOT_READ.format(name=name))


def ignored_settings_warned() -> list[str]:
    """The settings warned about so far, sorted; for tests."""
    with _warn_lock:
        return sorted(_warned)


# ---------------------------------------------------------------- the checks


class _PinningOptions(Protocol):
    frozen: bool
    lock_write: bool
    update: bool
    lock_path: str | os.PathLike[str] | None


class _OverrideOptions(_PinningOptions, Protocol):
    bases: Sequence[str]
    trusted_keys: Sequence[TrustedKey] | None
    allow_unsigned: bool


def pinning_requested(options: _PinningOptions) -> list[str]:
    """The pinning options a call set, if any."""
    requested = []
    if options.frozen:
        requested.append("frozen")
    if options.lock_write:
        requested.append("lock")
    if options.update:
        requested.append("update")
    if options.lock_path is not None:
        requested.append("a lock path")
    return requested


class PinningRefusedError(ValueError):
    """A 2.0.0-dev SDK's refusal of a lock, frozen or update request (rule r6),
    raised before any network call. The caller's misuse, never an artifact
    failure: the command line's usage exit status, the public API's
    `UsageError`."""

    def __init__(self, requested: Sequence[str]) -> None:
        self.requested = tuple(requested)
        super().__init__(f"chtypes: {PINNING_REFUSED} (requested: {', '.join(self.requested)})")


def enforce(options: _OverrideOptions) -> None:
    """What the active contract does with `options` before anything else, the
    network above all: the dev channel refuses every pinning request, and names
    each override it ignores, once, loudly (rule r6). A channel that honors the
    overrides (the v1 contract, the production channel) does neither, but no
    channel reads CHTYPES_ALLOW_UNSIGNED, and only the v1 contract reads
    CHTYPES_TRUSTED_KEYS: any non-empty value, a space included, is named, once.
    Every entry point of the fetch layer calls this first."""
    channel = active()
    if not channel.pinnable:
        requested = pinning_requested(options)
        if requested:
            raise PinningRefusedError(requested)
    if channel.overridable:
        if not channel.reads_trust_variable and os.environ.get(C.ENV_TRUSTED_KEYS_NAME, "") != "":
            _warn_not_read(C.ENV_TRUSTED_KEYS_NAME)
        if os.environ.get(C.ENV_ALLOW_UNSIGNED_NAME, "") != "":
            _warn_not_read(C.ENV_ALLOW_UNSIGNED_NAME)
        return
    if options.bases:
        _warn_ignored("the bases option")
    if split_bases(os.environ.get(C.ENV_BASES_NAME, "")):
        _warn_ignored(C.ENV_BASES_NAME)
    if options.trusted_keys is not None:
        _warn_ignored("the trusted_keys option")
    if os.environ.get(C.ENV_TRUSTED_KEYS_NAME, "").strip():
        _warn_ignored(C.ENV_TRUSTED_KEYS_NAME)
    if options.allow_unsigned:
        _warn_ignored("the allow_unsigned option")
    if os.environ.get(C.ENV_ALLOW_UNSIGNED_NAME, ""):
        _warn_ignored(C.ENV_ALLOW_UNSIGNED_NAME)
