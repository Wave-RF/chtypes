"""The seam (docs/guides/fetch-v1.md "The seam", PLAN §1.3): `ensure`,
`resolve_installed`, `list_installed`, `verify_installed`, `fetch_signed`.

Nothing outside `chtypes._ocifetch` calls anything but these five names (plus
the `Request`/`Options`/`Resolved` shapes below). Everything else in this
package is free to change until the v1 switch.

This module never dlopens, never interprets `abi_fingerprint`, never checks
glibc and never reads `chs_*` symbols — those are the FFI lane's job, built
against this seam once the ABI v1 design is approved.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform as _platform_module
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TypeVar

from chtypes._advisory import Revocation
from chtypes._ocifetch import _channel, _checked, _strict_json
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _revocation as _rev
from chtypes._ocifetch._checked import Address
from chtypes._ocifetch._dsse import (
    SkippedReferrers,
    TrustedKey,
    UnreadableBundle,
    VerifiedBundle,
    check_bundle_bytes,
    env_trusted_keys,
    skipped_detail,
)
from chtypes._ocifetch._entrypolicy import EntryPolicy, PassedOver
from chtypes._ocifetch._errors import (
    ArtifactCorruptError,
    ArtifactMissingError,
    ArtifactPinnedError,
    ArtifactRevokedError,
    ArtifactUnpublishedError,
    ArtifactUntrustedError,
    CacheUnusableError,
    FetchError,
    SourceForbiddenError,
    SourceIncompatibleError,
    SourceRetiredError,
    SourceUnauthorizedError,
    SourceUnreachableError,
    SpellingError,
    UnreadableDocumentError,
)
from chtypes._ocifetch._faults import REASON_CONTENDED, cache_error, probe_roots, unwritable
from chtypes._ocifetch._goldens import GoldensCandidate, select_goldens, statement_revision
from chtypes._ocifetch._http import (
    CallEndedError,
    CallState,
    Clock,
    FetchPolicy,
    ForbiddenHttpError,
    NotFoundHttpError,
    OversizeHttpError,
    RetiredHttpError,
    RetryPolicy,
    RevokedHttpError,
    SourceRefusedError,
    TransportError,
    UnauthorizedHttpError,
    UnreachableHttpError,
)
from chtypes._ocifetch._layout import (
    VerifiedRecord,
    list_entry_records,
    list_verified_records,
    read_entry_record,
    resolve_cache_root,
    search_roots,
    unpacked_dir_for,
    update_index_json,
    write_verified_install,
    zero_x_hint,
)
from chtypes._ocifetch._lock import Lock, LockPin, load_lock, new_lock, save_lock
from chtypes._ocifetch._oci import (
    Descriptor,
    WrongBytesError,
    copy_blob_verified,
    descriptor_of,
    fetch_blob_bytes,
    fetch_blob_to_path,
    fetch_manifest_by_digest,
    fetch_manifest_by_tag,
    fetch_referrer_manifest,
    manifest_layer_descriptor,
    manifest_single_layer,
    parse_digest,
    resolve_platform_manifest,
    spelling_components,
    verify_body_matches_digest,
    verify_json_descriptor,
    version_within_request,
)
from chtypes._ocifetch._printed import (
    options_repr,
    printable_digest,
    printable_value,
    signed_value,
)
from chtypes._ocifetch._referrers import ReferrerListing, discover_referrers, read_listing
from chtypes._ocifetch._trust import keys_of_call
from chtypes._ocifetch._unpack import unpack_tar_zst
from chtypes._ocifetch._urls import check_bases, check_token, printable_url, split_bases

__all__ = [
    "Options",
    "Request",
    "Resolved",
    "VerifyResult",
    "check_installed",
    "ensure",
    "fetch_signed",
    "list_installed",
    "missing_notes",
    "resolve_installed",
    "verify_installed",
    "with_notes",
]


_T = TypeVar("_T")


@dataclass(frozen=True)
class Request:
    """A floating or exact version spelling: `26.8`, `26.8.15` or
    `26.8.15.10` (constants: `spelling.regex`), or another tag. Anything else is a
    `SpellingError`."""

    spelling: str

    def __post_init__(self) -> None:
        _checked.asked_tag(self.spelling)


@dataclass
class Options:
    """Everything `ensure`/`resolve_installed`/etc. need beyond the request.

    `platform` is the TARGET platform key (`"linux-arm64"` etc.);
    `ensure` defaults to the running host's when unset, which is the normal
    end-user case. `resolve_installed` takes platform as its own explicit
    argument instead, since cache introspection (and `--lock`, which checks
    every DECLARED platform, almost always not the host's own) is not
    limited to "the machine this call happens to run on".

    The active fetch contract (`_channel.py`) reads the rest: on the dev channel
    `bases`, `trusted_keys` and `allow_unsigned` (and their environment
    variables) are ignored, each named once, and `frozen`, `lock_path`,
    `lock_write` and `update` are refused before any request (rule r6);
    `cache_dir` is used through its `v2-dev` subroot (rule r5).
    """

    platform: str | None = None
    bases: tuple[str, ...] = field(default=(), repr=False)
    cache_dir: str | os.PathLike[str] | None = None
    # Read-only directories searched after the cache. None keeps the default
    # list (constants: cache.system_dirs); an empty tuple searches none.
    system_dirs: tuple[str | os.PathLike[str], ...] | None = None
    token: str | None = field(default=None, repr=False)
    # What a refusal of the token calls it: where it came from.
    token_setting: str = "the token option"
    trusted_keys: tuple[TrustedKey, ...] | None = field(default=None, repr=False)
    allow_unsigned: bool = False
    # Offline mode is on when this is set OR CHTYPES_OFFLINE=1; neither turns
    # the other off (public issue #528).
    offline: bool = False
    frozen: bool = False
    lock_path: str | os.PathLike[str] | None = None
    lock_write: bool = False
    update: bool = False
    # What a message calls the place `trusted_keys` came from.
    trust_source: str = C.TEXT_TRUST_LIST_OPTION
    # The keys this operation trusts, once they are settled (`with_trust`). Every
    # copy of these options made for a part of the operation carries them.
    settled_keys: tuple[TrustedKey, ...] | None = field(default=None, compare=False, repr=False)
    # Strict mode (public issue #486): every fault of the cache and of an
    # existing system dir is a `CacheUnusableError`, never "not installed",
    # and never a fall-through to a system dir. None reads
    # CHTYPES_CACHE_STRICT ("1" is on), else off.
    strict_cache: bool | None = None
    # Build-level revocation (generation 2; docs/guides/fetch-v1.md, "Build-level
    # revocation"). `allow_revoked` is per call, never an environment variable,
    # and is ignored with `lock_write` or `update`; `require_revocation_check`
    # makes a status that cannot be read the transport's error, not a warning.
    allow_revoked: bool = False
    require_revocation_check: bool = False
    clock: Clock = field(default_factory=Clock)
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    # Test-only: installed before the cache's index.json atomic rename, to
    # let the conformance runner inject a competing writer deterministically
    # (PLAN §3.2 "index-race-reapply"). Never set outside tests.
    before_index_rename: Callable[[], None] | None = None
    # What the requests of one call share. Every entry point starts its own
    # (`begin_call`).
    call: CallState = field(default_factory=CallState, compare=False, repr=False)

    __repr__ = options_repr

    # The base, trust and unsigned settings, as the active fetch contract reads
    # them (_channel.py): under the dev channel the options and their
    # environment variables are ignored (rule r6; `_channel.enforce` names each
    # one, once), and the contract's own base and key are the only ones.
    def resolved_bases(self) -> tuple[str, ...]:
        channel = _channel.active()
        if not channel.overridable:
            return channel.bases
        if self.bases:
            return self.bases
        return split_bases(os.environ.get(C.ENV_BASES_NAME, "")) or channel.bases

    def addresses(self) -> tuple[Address, ...]:
        """The addresses of this call, each checked: a malformed one anywhere in the
        list is `SourceIncompatibleError`."""
        return check_bases(
            self.resolved_bases(), token_setting=self.token_setting if self.token else None
        )

    def begin_operation(self) -> Options:
        """These options for one operation of a user, such as an open or a command,
        which can be several calls of the fetch layer: what the active contract does
        with them (`_channel.enforce`), then the keys all of it trusts."""
        _channel.enforce(self)
        return self.with_trust()

    def begin_call(self, *, judges: bool = True) -> Options:
        """These options for one call of the fetch layer: what the active contract
        does with them (`_channel.enforce`), then the keys it trusts, unless the
        operation it is a part of has settled them, then the refusal of a download
        token that cannot be sent and of a base that may not be used
        (docs/guides/fetch-v1.md §2, "Redirects and credentials"), before any request
        and whether or not the call makes one. Every entry point calls this first.
        `judges=False` is for a call that judges no signature and no record's signer,
        and so needs no key."""
        _channel.enforce(self)
        options = self.with_trust() if judges else self
        options.check_sources()
        return replace(options, call=CallState())

    def with_trust(self) -> Options:
        """These options with the keys of the operation settled, once
        (`_trust.keys_of_call`): refused, or checked and named, before any request."""
        if self.settled_keys is not None:
            return self
        channel = _channel.active()
        asked = self.trusted_keys if channel.overridable else None
        if asked is None and channel.reads_trust_variable:
            asked = env_trusted_keys()
        keys = keys_of_call(asked, self.trust_source, allow_unsigned=self.resolved_allow_unsigned())
        return replace(self, settled_keys=keys)

    def check_sources(self) -> None:
        check_token(self.token, self.token_setting)
        self.addresses()

    def fetch_policy(self) -> FetchPolicy:
        return FetchPolicy(token=self.token, clock=self.clock, call=self.call)

    def resolved_trusted_keys(self) -> tuple[TrustedKey, ...]:
        """The keys this call trusts. Nothing reads them without the checks of
        `with_trust`: options that have not had them have them here."""
        keys = self.with_trust().settled_keys
        assert keys is not None
        return keys

    def resolved_allow_unsigned(self) -> bool:
        return _channel.active().overridable and self.allow_unsigned

    def unsigned_hint(self) -> str:
        """What the refusal of a build none of whose signatures verifies says about
        using it anyway: the shared hint, where this call could have allowed it.
        Nothing on a channel that ignores the option, or for a call that writes or
        updates a lock, which never pins an unsigned build."""
        if not _channel.active().overridable or self.lock_write or self.update:
            return ""
        return f" ({C.TEXT_HINT_ALLOW_UNSIGNED})"

    def entry_policy(self) -> EntryPolicy:
        """What this call may do with an installed entry, from its own trust list
        and its own allow-unsigned setting."""
        return EntryPolicy.of(self.resolved_trusted_keys(), self.resolved_allow_unsigned())

    def for_a_pin(self) -> Options:
        """These options for a call a lock's pin answers, which takes nothing
        unsigned: the allowance is off for all of it, the lookup, the bundle and the
        entry the install step finds in place."""
        return replace(self, allow_unsigned=False)

    def resolved_platform(self) -> str:
        """The platform this call is for: the one asked for, which has to be one this
        SDK knows (`SpellingError`), or the host's."""
        if self.platform is None:
            return detect_host_platform()
        _checked.asked_platform(self.platform)
        return self.platform

    def resolved_offline(self) -> bool:
        return self.offline or os.environ.get(_channel.ENV_OFFLINE_NAME) == "1"

    def resolved_strict(self) -> bool:
        if self.strict_cache is not None:
            return self.strict_cache
        return os.environ.get(C.ENV_CACHE_STRICT_NAME) == "1"

    def resolved_allow_revoked(self) -> bool:
        # The override is per call and forensic: it never lets a lock or an
        # update pin a revoked build.
        return self.allow_revoked and not self.lock_write and not self.update

    def revocation_context(self) -> _rev.Context:
        """What the revocation checks read of this call's options."""
        return _rev.Context(
            enabled=_channel.active().revocation,
            bases=self.addresses(),
            policy=self.fetch_policy(),
            retry=self.retry,
            trusted_keys=self.resolved_trusted_keys(),
            allow_revoked=self.resolved_allow_revoked(),
            require_check=self.require_revocation_check,
            offline=self.resolved_offline(),
            roots=search_roots(self.cache_dir, self.system_dirs),
        )


@dataclass(frozen=True)
class Resolved:
    """What a successful fetch or cache hit returns (the seam's one output shape).

    `already_installed` is true when the call downloaded no layer, because the build
    was already on the machine: installed, or pre-seeded and unpacked by this call.
    It is false when the call downloaded the layer, even if the install step then
    kept an entry another process had put there and this is that entry; `source` is
    the registry the layer came from."""

    abi_generation: int
    platform: str
    request: str
    version: str
    channel: str | None
    build: str
    library_path: Path
    dir: Path
    digests: dict[str, str | None]
    predicate: dict
    signed_by: str
    source: str
    already_installed: bool
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifyResult:
    dir: Path
    platform: str
    version: str
    build: str
    ok: bool
    detail: str
    # Set, and `detail` is its message, when the entry holds a stored revocation
    # that verifies (docs/guides/fetch-v1.md, "Build-level revocation"):
    # `chtypes verify` reports the build as revoked and exits 11.
    revocation: Revocation | None = None


_HOST_PLATFORM_MAP = {
    ("linux", "x86_64"): "linux-amd64",
    ("linux", "amd64"): "linux-amd64",
    ("linux", "aarch64"): "linux-arm64",
    ("linux", "arm64"): "linux-arm64",
    ("darwin", "arm64"): "darwin-arm64",
}


def detect_host_platform() -> str:
    system = _platform_module.system().lower()
    machine = _platform_module.machine().lower()
    key = _HOST_PLATFORM_MAP.get((system, machine))
    if key is None:
        raise ValueError(
            f"chtypes: no v1 artifact is built for this host ({system}-{machine}). "
            f"Known platforms: {', '.join(p['key'] for p in C.PLATFORMS)}."
        )
    return key


def _platform_spec(platform_key: str) -> dict:
    spec = next((p for p in C.PLATFORMS if p["key"] == platform_key), None)
    if spec is None:
        raise SpellingError(f"chtypes: unknown platform {platform_key!r}")
    return spec


def _source_for_dir(dir_path: Path, roots: Sequence[Path]) -> str:
    cache_root_path = roots[0]
    try:
        dir_path.relative_to(cache_root_path)
        return "cache"
    except ValueError:
        pass
    for sys_dir in roots[1:]:
        try:
            dir_path.relative_to(sys_dir)
            return f"system:{sys_dir}"
        except ValueError:
            continue
    return "cache"


def _record_to_resolved(
    dest_dir: Path,
    record: VerifiedRecord,
    *,
    request_spelling: str,
    already_installed: bool,
    source: str,
    warnings: Sequence[str] = (),
) -> Resolved:
    return Resolved(
        abi_generation=_channel.abi(),
        platform=record.platform,
        request=request_spelling,
        version=record.version,
        channel=record.channel,
        build=record.build,
        library_path=dest_dir / record.library,
        dir=dest_dir,
        digests={
            "index": record.index,
            "manifest": record.manifest,
            "layer": record.layer,
            "bundle": record.bundle,
            "bundle_manifest": record.bundle_manifest,
        },
        predicate=record.predicate,
        signed_by=record.signed_by or "",
        source=source,
        already_installed=already_installed,
        warnings=tuple(warnings),
    )


def _serve_entry(
    policy: EntryPolicy,
    dest_dir: Path,
    record: VerifiedRecord,
    *,
    request_spelling: str,
    already_installed: bool,
    source: str,
    warnings: Sequence[str] = (),
    refused: str = "",
) -> Resolved:
    """What a call answers with an installed entry: every `Resolved` a caller may
    load comes from here, judged by the call's own policy
    (docs/guides/fetch-v1.md §9). A trusted entry is reported as its record has
    it. An untrusted one, under a call that allows unsigned builds, reports no
    signer and no bundle, whatever its record names, with the unsigned warning
    ahead of `warnings`, which ends with `refused` (`ReferrerListing.refused`). For
    any other call it is refused.

    `list_installed` and `verify_installed` report a record as it is
    (`_record_to_resolved`): they serve nothing."""
    if not policy.serves(record.signed_by):
        passed = PassedOver()
        passed.add(record.signed_by)
        raise passed.error(request_spelling, record.platform)
    resolved = _record_to_resolved(
        dest_dir,
        record,
        request_spelling=request_spelling,
        already_installed=already_installed,
        source=source,
        warnings=warnings,
    )
    if policy.trusts(record.signed_by):
        return resolved
    return replace(
        resolved,
        signed_by="",
        digests={**resolved.digests, "bundle": None, "bundle_manifest": None},
        warnings=(C.TEXT_WARNING_UNSIGNED + refused, *warnings),
    )


def warns_unsigned(warnings: Sequence[str]) -> bool:
    return any(w.startswith(C.TEXT_WARNING_UNSIGNED) for w in warnings)


def _best_entry(
    entries: Sequence[tuple[Path, VerifiedRecord]], policy: EntryPolicy
) -> tuple[tuple[Path, VerifiedRecord] | None, PassedOver]:
    """The entry a call answers with, of those that match its request: the newest
    trusted one; with none, and only for a call that allows unsigned builds, the
    newest untrusted one. None when there is neither, and then what was passed
    over."""
    passed = PassedOver()
    usable = [e for e in entries if policy.trusts(e[1].signed_by)]
    if not usable:
        usable = [e for e in entries if policy.serves(e[1].signed_by)]
    if not usable:
        for _dir, record in entries:
            passed.add(record.signed_by)
        return None, passed
    newest = max(usable, key=lambda e: (spelling_components(e[1].version), e[1].build))
    return newest, passed


def _is_json_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class _Config(dict):
    """An unsigned build's config blob, the stand-in for its predicate. `texts` has
    each member's value as the server sent it."""

    texts: dict[str, str]


_JSON_INTEGER = re.compile(r"-?(?:0|[1-9][0-9]*)")


def _shown(predicate: dict, name: str) -> str:
    """The value of the member `name` as a refusal prints it: a config blob's as it
    was received (docs/guides/fetch-v1.md §4), a signed one when it has its field's
    form (§8)."""
    value = predicate.get(name)
    if not isinstance(predicate, _Config):
        return signed_value(name, value)
    if value is None or isinstance(value, str):
        return printable_value(value)
    return printable_value(predicate.texts[name])


def _check_predicate_matches_request(
    predicate: dict, platform_key: str, spelling: str, *, what: str = "signed predicate"
) -> None:
    """The shared field and request check; every failure is CORRUPT. `what`
    names the document in the message: `signed predicate`, or `config blob`
    when an unsigned build is identified by its manifest's config."""
    spec = _platform_spec(platform_key)
    want_abi = _channel.abi()  # 2 on the dev channel (rule r6)
    abi = predicate.get("abi")
    # An integer is one by how it is written, whatever its size.
    text = predicate.texts.get("abi", "") if isinstance(predicate, _Config) else None
    if not (_is_json_integer(abi) if text is None else _JSON_INTEGER.fullmatch(text)):
        raise ArtifactCorruptError(f"{what} abi is not an integer")
    if abi != want_abi:
        raise ArtifactCorruptError(f"{what} abi={_shown(predicate, 'abi')}, want {want_abi}")
    if predicate.get("os") != spec["os"] or predicate.get("arch") != spec["architecture"]:
        raise ArtifactCorruptError(
            f"{what} platform {_shown(predicate, 'os')}-{_shown(predicate, 'arch')} "
            f"disagreed with requested {platform_key}"
        )
    version = predicate.get("clickhouse_version")
    try:
        within = isinstance(version, str) and version_within_request(version, spelling)
    except ValueError:  # a version that is not numeric lies within nothing
        within = False
    if not within:
        raise ArtifactCorruptError(
            f"{what} version {_shown(predicate, 'clickhouse_version')} does not lie within "
            f"requested {spelling}"
        )
    for name in ("build", "library", "library_sha256"):
        value = predicate.get(name)
        if not isinstance(value, str) or value == "":
            raise ArtifactCorruptError(f"{what} missing string field {name}")
    library_bytes = predicate.get("library_bytes")
    if not _is_json_integer(library_bytes) or library_bytes < 0:
        raise ArtifactCorruptError(f"{what} missing integer field library_bytes")


def _check_pin_matches(predicate: dict, pin: LockPin) -> None:
    """`--frozen`: the artifact's version and build must be the lock's."""
    version = predicate.get("clickhouse_version")
    build = predicate.get("build")
    if version != pin.version or build != pin.build:
        raise ArtifactPinnedError(
            "chtypes: --frozen: the signed predicate's version/build "
            f"{printable_value(version)}/{printable_value(build)} disagreed with the lock's "
            f"{printable_value(pin.version)}/{printable_value(pin.build)}"
        )


def _has_lone_surrogate(value: object) -> bool:
    if isinstance(value, str):
        return any("\ud800" <= ch <= "\udfff" for ch in value)
    if isinstance(value, dict):
        return any(_has_lone_surrogate(k) or _has_lone_surrogate(v) for k, v in value.items())
    return isinstance(value, list) and any(_has_lone_surrogate(v) for v in value)


def _read_config_blob(
    bases, manifest_doc: dict, *, policy: FetchPolicy, retry: RetryPolicy
) -> dict:
    """The config blob of an unsigned build, the stand-in for its signed
    predicate. Missing (no config member, an empty digest or the empty-config
    media type), unparseable, a repeated key and not an object are CORRUPT;
    a config the registry does not serve goes through the normal retries and
    errors, with no fallback. An escape that is half a surrogate pair is no text, so
    a blob that holds one is not JSON either. One whose descriptor names more than
    `limits.manifest_bytes` is CORRUPT before any request, and the read itself
    stops at that cap whatever the descriptor says."""
    config = manifest_doc.get("config")
    digest = config.get("digest") if isinstance(config, dict) else None
    if (
        not isinstance(config, dict)
        or config.get("mediaType") == C.MEDIA_TYPE_EMPTY_CONFIG
        or not isinstance(digest, str)
        or not digest
    ):
        raise ArtifactCorruptError(
            "no trusted signature and no config blob to identify the library"
        )
    size = config.get("size")
    if _is_json_integer(size) and size > C.MANIFEST_MAX_BYTES:
        raise ArtifactCorruptError(
            f"config blob {printable_digest(digest)}'s descriptor names {size} bytes, over the "
            f"{C.MANIFEST_MAX_BYTES}-byte cap"
        )
    body = fetch_blob_bytes(
        bases, digest, policy=policy, retry=retry, max_bytes=C.MANIFEST_MAX_BYTES
    )
    try:
        doc = _strict_json.loads(body)
        problem = "a lone surrogate escape" if _has_lone_surrogate(doc) else ""
    except _strict_json.NotJsonError as e:
        problem = str(e)
    if problem:
        raise ArtifactCorruptError(f"config blob is not valid JSON: {problem}")
    if not isinstance(doc, dict):
        raise ArtifactCorruptError("config blob is not a JSON object")
    config_doc = _Config(doc)
    config_doc.texts = _strict_json.member_texts(body)
    return config_doc


def _version_key(version: object) -> tuple[int, ...] | None:
    """A four-part version as integers, or None for anything else."""
    if not isinstance(version, str):
        return None
    try:
        return spelling_components(version)
    except ValueError:
        return None


def _newer_installed(
    roots: Sequence[Path],
    platform_key: str,
    predicate: dict,
    request_spelling: str,
    policy: EntryPolicy,
    signed_by: str | None,
) -> tuple[Path, VerifiedRecord, str] | None:
    """PLAN "monotonic-warning": "an installed HIGHER build; the registry
    offers a LOWER one; ok plus a warning." The existing (newer) install is
    KEPT, not replaced by the one the registry just offered, so this returns
    the winning (dir, record) alongside the warning text rather than a
    warning alone; the caller resolves to it instead of installing what it
    just verified. It is the newest such install.

    Scoped to the REQUEST (docs/guides/fetch-v1.md §9; public issue #481),
    the rule Go, TypeScript and Rust follow too: only an install whose
    version lies within the request counts, and it counts when its (version,
    build) is newer. So a line request (`26.3`) keeps a newer build of that
    line and never sees another line's install, and an exact request
    (`26.3.4.1`) keeps only a newer BUILD of that exact version. A request
    that is not a version spelling (an arbitrary tag) names no range, so
    nothing is kept for it.

    An install is kept only when it is also at least as trusted under this call
    as the build offered, whose signer is `signed_by` (None for an unsigned one):
    only a trusted install is kept over a signed build. Over an unsigned one any
    install may be, the newest trusted one first and the newest untrusted one only
    when there is none.

    Under the dev channel only an install of its own fingerprint counts
    (`_channel.visible`): a newer build of another fingerprint, installed by
    another dev SDK, is never kept over this one's own.
    """
    if not re.fullmatch(C.SPELLING_REGEX, request_spelling):
        return None
    new_version = predicate.get("clickhouse_version")
    new_build = predicate.get("build")
    new_key = _version_key(new_version)
    if new_key is None or not isinstance(new_build, str):
        return None
    best: tuple[Path, VerifiedRecord] | None = None
    best_key: tuple[bool, tuple[int, ...], str] | None = None
    for dir_, record in list_entry_records(roots):
        if record.platform != platform_key:
            continue
        if not policy.at_least_as_trusted(record.signed_by, signed_by):
            continue
        if not _channel.visible(record.predicate):
            continue  # another fingerprint's build (_channel.visible): never kept over this one's
        if not version_within_request(record.version, request_spelling):
            continue
        version_key = _version_key(record.version)
        if version_key is None:
            continue
        # build is a fixed-width UTC string: lexicographic == chronological.
        if (version_key, record.build) <= (new_key, new_build):
            continue
        key = (policy.trusts(record.signed_by), version_key, record.build)
        if best_key is None or key > best_key:
            best, best_key = (dir_, record), key
    if best is None:
        return None
    dir_, record = best
    warning = (
        f"monotonic warning: an already-installed build ({record.version}/"
        f"{_shown(record.predicate, 'build')}) within {request_spelling} is newer than the "
        f"one just resolved ({_shown(predicate, 'clickhouse_version')}/"
        f"{_shown(predicate, 'build')})"
    )
    return dir_, record, warning


def _tmp_dir_under(root: Path, subdir: str) -> str:
    """A temp directory on the SAME filesystem as `root` / `subdir`, so
    the final install is a same-filesystem `os.replace` (never a copy)."""
    parent = root / subdir
    parent.mkdir(parents=True, exist_ok=True)
    return tempfile.mkdtemp(dir=str(parent), prefix=".tmp-")


def _unread_source(exc: Exception) -> Exception | None:
    """`exc`, when the document whose lookup raised it was never read: no base
    answered, or one served bytes that are not that document (a body over the cap
    is never checked against its digest, so it counts as such). None for a lookup
    a base answered: a 404, or a document that is not one this fetcher reads."""
    if isinstance(exc, (WrongBytesError, OversizeHttpError)):
        return exc
    if not isinstance(exc, TransportError):
        return None
    return None if exc.not_found else exc


def _unread_signature(digest: str, manifest_digest: str) -> str:
    """The warning for a signature whose own manifest is its listing's and is not
    one JSON object that repeats no key."""
    return (
        f"chtypes: signature {digest} for manifest {manifest_digest} could not be read "
        f"and is ignored"
    )


def _find_verified_signature(
    bases: Sequence[Address],
    manifest_digest: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    trusted_keys: tuple[TrustedKey, ...],
    scratch_root: Path,
    skipped: SkippedReferrers | None = None,
):
    """`_find_verified_signature_listing` without the listing."""
    return _find_verified_signature_listing(
        bases,
        manifest_digest,
        policy=policy,
        retry=retry,
        trusted_keys=trusted_keys,
        scratch_root=scratch_root,
        skipped=skipped,
    )[0]


def _find_verified_signature_listing(
    bases: Sequence[Address],
    manifest_digest: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    trusted_keys: tuple[TrustedKey, ...],
    scratch_root: Path,
    skipped: SkippedReferrers | None = None,
) -> tuple[tuple | None, ReferrerListing]:
    """Try every referrer bundle of `manifest_digest` until one verifies.

    Returns what was found (or None) and the listing it read, whose revocation
    candidates an install, a lock and a cold `--frozen` fetch check at no extra
    listing request (`_revocation.py`).

    A referrer that does not verify is skipped and the next one is tried
    (docs/guides/fetch-v1.md §4): one whose manifest or layer no base serves, is
    served as other bytes, or is not one layer of the bundle media type; one
    whose layer is not a bundle this fetcher reads (`_dsse.check_bundle`); and one
    whose signatures do not verify under a trusted key. Returns `None`, never
    raises, when no referrer verifies; the caller then decides whether that
    is UNTRUSTED or an allow-unsigned fallback. `skipped`, when given, counts
    the referrers skipped before any signature check, for that UNTRUSTED
    message (`_dsse.skipped_detail`), and holds the first lookup that read
    nothing (`_unread_source`), which an allow-unsigned caller raises: it does
    not know that no signature verifies.

    Two things are raised at once and end the search: a 410 (§2), and the
    `ArtifactCorruptError` of a bundle whose signature verified under a
    trusted key over a payload that is not a statement
    (`statement-duplicate-key` expects `CHTYPES_ARTIFACT_CORRUPT`, not
    `CHTYPES_ARTIFACT_UNTRUSTED`).
    """
    if skipped is None:
        skipped = SkippedReferrers()
    listing = read_listing(bases, manifest_digest, policy=policy, retry=retry)
    skipped.unread = listing.unread
    policy = replace(policy, past_refusal=True)
    for ref in listing.signatures:
        try:
            referrer_doc, _raw = fetch_referrer_manifest(
                bases, ref.digest, policy=policy, retry=retry
            )
            blob_desc = manifest_single_layer(referrer_doc, expected_media_type=C.MEDIA_TYPE_BUNDLE)
        except CallEndedError:
            raise
        except UnreadableDocumentError:
            skipped.unreadable += 1
            policy.call.warn(_unread_signature(ref.digest, manifest_digest))
            continue
        except (TransportError, FetchError) as exc:
            skipped.unreadable += 1
            skipped.unread = skipped.unread or _unread_source(exc)
            continue
        tmp_dir = tempfile.mkdtemp(dir=str(scratch_root))
        try:
            bundle_path = os.path.join(tmp_dir, "bundle.json")
            fetch_blob_to_path(
                bases,
                blob_desc,
                bundle_path,
                policy=policy,
                retry=retry,
                max_bytes=C.BUNDLE_MAX_BYTES,
                described=False,
            )
            with open(bundle_path, "rb") as f:
                bundle_bytes = f.read()
        except CallEndedError:
            raise
        except (TransportError, FetchError) as exc:
            skipped.unreadable += 1
            skipped.unread = skipped.unread or _unread_source(exc)
            continue
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        checked = check_bundle_bytes(bundle_bytes, trusted_keys)
        if isinstance(checked, VerifiedBundle):
            return (checked, blob_desc.digest, ref.digest), listing
        if isinstance(checked, UnreadableBundle):
            skipped.unreadable += 1
    return None, listing


def _scratch_root(cache_root_path: Path) -> Path:
    p = cache_root_path / "tmp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _unpack_and_install(
    *,
    cache_root_path: Path,
    scratch_root: Path,
    bases: Sequence[Address],
    layer_desc: Descriptor,
    manifest_digest: str,
    layer_digest: str,
    bundle_digest: str | None,
    bundle_manifest_digest: str | None,
    index_digest: str | None,
    platform_key: str,
    predicate: dict,
    signed_by: str | None,
    entry_policy: EntryPolicy,
    policy: FetchPolicy,
    retry: RetryPolicy,
) -> tuple[Path, VerifiedRecord, bool]:
    """Download, check and install one build; the entry and the record in place
    after it, and whether they are another installer's. That one is a build used
    without a download, so the caller checks it for a revocation
    (`_check_kept_install`)."""
    kept = False

    def keep(existing: VerifiedRecord) -> bool:
        nonlocal kept
        kept = entry_policy.at_least_as_trusted(existing.signed_by, signed_by)
        return kept

    tmp_dir = tempfile.mkdtemp(dir=str(scratch_root))
    try:
        layer_path = os.path.join(tmp_dir, "layer")
        fetch_blob_to_path(
            bases,
            layer_desc,
            layer_path,
            policy=policy,
            retry=retry,
            max_bytes=C.MAX_UNPACKED_BYTES,
        )
        record = VerifiedRecord(
            manifest=manifest_digest,
            layer=layer_digest,
            bundle=bundle_digest,
            bundle_manifest=bundle_manifest_digest,
            index=index_digest,
            platform=platform_key,
            version=predicate["clickhouse_version"],
            build=predicate["build"],
            channel=predicate.get("channel"),
            predicate=predicate,
            signed_by=signed_by,
            library=predicate["library"],
            library_sha256=predicate["library_sha256"],
            library_bytes=predicate["library_bytes"],
        )

        def install() -> Path:
            nonlocal kept
            kept = False
            unpack_dest = os.path.join(tmp_dir, "unpacked")
            unpack_tar_zst(
                layer_path,
                unpack_dest,
                library_name=predicate["library"],
                library_sha256=predicate["library_sha256"],
                library_bytes=predicate["library_bytes"],
                layer=layer_digest,
                what="signed predicate" if signed_by is not None else "config blob",
            )
            return write_verified_install(
                cache_root_path,
                manifest_digest,
                record,
                unpacked_tmp_dir=unpack_dest,
                keep=keep,
            )

        dest_dir, in_place = _install_until_usable(
            unpacked_dir_for(cache_root_path, parse_digest(manifest_digest)),
            install,
            entry_policy.serves,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    # Another record there means the entry was replaced after this install.
    return dest_dir, in_place, kept or in_place != record


# How many times a call puts its build in place before it gives up. Each time
# but the first follows another process taking the entry's place, so a handful
# is plenty.
_INSTALL_ROUNDS = 8


def _install_until_usable(
    entry: Path, install: Callable[[], Path], serves: Callable[[str | None], bool]
) -> tuple[Path, VerifiedRecord]:
    """Run `install`, which unpacks the layer this call holds and puts the build
    at `entry`, until the entry read back is one this call may use, and return it.

    Installers cannot swap two directories at once, so one of them can move away
    an entry that landed just after it looked, and a build this call does not
    trust can take the place before that entry is back
    (docs/guides/fetch-v1.md §1). The layer is still here, so the build goes in
    again with no second download. An entry removed meanwhile is the same case."""
    for left in reversed(range(_INSTALL_ROUNDS)):
        dest = install()
        try:
            record = _installed_record(dest)
        except ArtifactMissingError:
            if not left:
                raise
            continue
        if serves(record.signed_by):
            return dest, record
    raise cache_error(entry, REASON_CONTENDED)


# How long an install waits for the entry it left in place to be readable: a
# process that trusts another signer may be replacing it at that moment.
_READ_BACK_S = 2.0


def _installed_record(dest_dir: Path) -> VerifiedRecord:
    """The record of the entry an install step left in place, read back from disk:
    the result is built from it, never from the record the install wrote."""
    deadline = time.monotonic() + _READ_BACK_S
    while True:
        record = read_entry_record(dest_dir)
        if record is not None:
            return record
        if time.monotonic() >= deadline:
            raise ArtifactMissingError(f"chtypes: the build installed at {dest_dir} was removed")
        time.sleep(0.01)


def _refuse_unsigned_lock(
    options: Options, policy: EntryPolicy, signed_by: str | None, platform_key: str
) -> None:
    """A lock pins only a build this call trusts (docs/guides/fetch-v1.md §6):
    raised before the layer is requested, so nothing is downloaded and no lock is
    written."""
    if (options.lock_write or options.update) and not policy.trusts(signed_by):
        raise ArtifactUntrustedError(
            f"chtypes: --lock: no trusted signature covers the build for {platform_key}, "
            "and a lock never pins an unsigned build"
        )


def _write_lock_pin(
    options: Options,
    lock: Lock | None,
    spelling: str,
    platform_key: str,
    resolved: Resolved,
    *,
    extra_pins: dict[str, LockPin] | None = None,
) -> None:
    if options.lock_path is None:
        raise ValueError("chtypes: lock_write requires options.lock_path")
    base = lock if lock is not None else new_lock()
    pin = LockPin(
        version=resolved.version,
        build=resolved.build,
        manifest=resolved.digests["manifest"],
        layer=resolved.digests["layer"],
        bundle=resolved.digests["bundle"] or "",
        # docs/guides/fetch-v1.md §6: "the index digest is informational
        # only" — never used for `--frozen` resolution, so the lock never
        # records it at all (the fixtures' expected lock_after documents
        # omit the field entirely, not just an unread one).
        index=None,
    )
    # `lock-write-all-platforms`'s expected fixture orders its "platforms"
    # array the same way docs/guides/fetch-v1.md's own reference table
    # does (`C.PLATFORMS`'s declared order), not "the host's platform
    # first, then whichever order the index happened to list the rest" —
    # applying every pin from one call in that canonical order (rather
    # than host-first) is what makes a from-scratch all-platforms write
    # match it; an incremental single-platform write is unaffected, since
    # `Lock.with_pin` only appends a platform the lock doesn't already
    # carry.
    all_pins = {platform_key: pin, **(extra_pins or {})}
    updated = base
    for p in C.PLATFORMS:
        key = p["key"]
        if key in all_pins:
            updated = updated.with_pin(spelling, key, all_pins[key])
    save_lock(options.lock_path, updated)


def _resolve_other_platform_pins(
    *,
    index_doc: dict,
    host_platform_key: str,
    request_spelling: str,
    index_digest: str | None,
    bases: Sequence[Address],
    policy: FetchPolicy,
    retry: RetryPolicy,
    trusted_keys: tuple[TrustedKey, ...],
    scratch_root: Path,
    allow_unsigned: bool,
    rev_ctx: _rev.Context,
    warnings: list[str],
    only: Collection[str] | None = None,
) -> dict[str, LockPin]:
    """docs/guides/fetch-v1.md §6: "Writing a lock for every platform the
    index offers... downloads and verifies every platform's bundle but
    fetches the layer only for the host's own platform." For every OTHER
    platform in the index: fetch its manifest BY DIGEST (small JSON; never
    its layer blob), verify its own signature, and build a `LockPin` from
    digests alone."""
    pins: dict[str, LockPin] = {}
    for m in index_doc.get("manifests") or []:
        other = descriptor_of(m)
        plat = other.platform or {}
        key = next(
            (
                p["key"]
                for p in C.PLATFORMS
                if p["os"] == plat.get("os") and p["architecture"] == plat.get("architecture")
            ),
            None,
        )
        if key is None or key == host_platform_key or (only is not None and key not in only):
            continue
        manifest_digest = other.digest
        other_manifest_doc, _raw = fetch_manifest_by_digest(
            bases, manifest_digest, policy=policy, retry=retry
        )
        layer_desc = manifest_layer_descriptor(other_manifest_doc)
        skipped = SkippedReferrers()
        found, listing = _find_verified_signature_listing(
            bases,
            manifest_digest,
            policy=policy,
            retry=retry,
            trusted_keys=trusted_keys,
            scratch_root=scratch_root,
            skipped=skipped,
        )
        if found is None:
            if allow_unsigned and skipped.unread is not None:
                raise skipped.unread
            raise ArtifactUntrustedError(
                f"chtypes: --lock: no trusted signature for {request_spelling} ({key})"
                f"{skipped_detail(skipped.unreadable)}{listing.refused}"
            )
        verified, bundle_digest, _referrer_digest = found
        statement = verified.statement
        if statement.predicate_type != C.PREDICATE_TYPE_ARTIFACT:
            raise ArtifactCorruptError(
                f"--lock: {key}'s signed predicateType was "
                f"{signed_value('predicateType', statement.predicate_type)}, want "
                f"{C.PREDICATE_TYPE_ARTIFACT!r}"
            )
        layer_hex = parse_digest(layer_desc.digest)
        if layer_hex not in statement.subject_sha256:
            raise ArtifactCorruptError(f"--lock: {key}'s signed subject did not match its layer")
        _check_predicate_matches_request(statement.predicate, key, request_spelling)
        if rev_ctx.enabled:
            # The revocation candidates come from the trust listing just read; a
            # revoked build on any platform the lock would pin refuses the call,
            # whatever the override says (it is dropped for a lock).
            sub = _rev.subject_of_statement(
                statement.predicate, manifest_digest, layer_desc.digest, key, request_spelling
            )
            out = _rev.outcome_of_listing(rev_ctx, listing, sub, policy=policy, retry=retry)
            _rev.settle(rev_ctx, sub, out, warnings, store=False)
        pins[key] = LockPin(
            version=statement.predicate["clickhouse_version"],
            build=statement.predicate["build"],
            manifest=manifest_digest,
            layer=layer_desc.digest,
            bundle=bundle_digest,
            # never recorded — see _write_lock_pin.
            index=None,
        )
    return pins


def _maybe_write_lock(
    options: Options,
    lock: Lock | None,
    request: Request,
    platform_key: str,
    resolved: Resolved,
    *,
    index_doc: dict,
    index_digest: str | None,
    bases: Sequence[Address],
    policy: FetchPolicy,
    retry: RetryPolicy,
    scratch_root: Path,
) -> list[str]:
    """Writes the lock when `--lock` was asked for, OR when `update` just
    re-resolved an entry that must be rewritten in place (docs/guides/
    fetch-v1.md §6: "`update` re-resolves every locked request against the
    current index and rewrites the lock") — `update` alone, with no
    `lock_write`, still means a lock on disk gets a fresh entry. Only a
    `lock_write` ("`fetch --lock`") additionally writes every OTHER
    platform's pin; a plain `update` only touches the one (request,
    platform) it was asked about.
    """
    if not (options.lock_write or options.update):
        return []
    _refuse_unsigned_lock(options, options.entry_policy(), resolved.signed_by, platform_key)
    extra_pins = None
    warnings: list[str] = []
    if (
        options.update
        and not options.lock_write
        and lock is not None
        and _channel.active().revocation
    ):
        # `update` re-resolves the request's locked platforms too, and a revoked
        # build on any of them refuses the call (docs/guides/fetch-v1.md,
        # "Build-level revocation"); only the check, the lock itself is rewritten
        # for the one platform, as before.
        locked = set(lock.requests.get(request.spelling, {}))
        if locked - {platform_key}:
            _resolve_other_platform_pins(
                index_doc=index_doc,
                host_platform_key=platform_key,
                request_spelling=request.spelling,
                index_digest=index_digest,
                bases=bases,
                policy=policy,
                retry=retry,
                trusted_keys=options.resolved_trusted_keys(),
                scratch_root=scratch_root,
                allow_unsigned=options.resolved_allow_unsigned(),
                rev_ctx=options.revocation_context(),
                warnings=warnings,
                only=locked,
            )
    if options.lock_write:
        extra_pins = _resolve_other_platform_pins(
            index_doc=index_doc,
            host_platform_key=platform_key,
            request_spelling=request.spelling,
            index_digest=index_digest,
            bases=bases,
            policy=policy,
            retry=retry,
            trusted_keys=options.resolved_trusted_keys(),
            scratch_root=scratch_root,
            allow_unsigned=options.resolved_allow_unsigned(),
            rev_ctx=options.revocation_context(),
            warnings=warnings,
        )
    _write_lock_pin(options, lock, request.spelling, platform_key, resolved, extra_pins=extra_pins)
    return warnings


class _RecordGoneError(ArtifactMissingError):
    """The build a call had looked up is not installed any more."""


def _as_its_record_says_now(resolved: Resolved, policy: EntryPolicy) -> Resolved:
    """`resolved`, an installed build a call is about to use, by the record its entry
    holds now: another process may have replaced the entry since it was looked up. A
    record that is missing, unreadable or of another manifest is no installed build
    any more, `CHTYPES_ARTIFACT_MISSING`; one whose signer this call may not use is
    `CHTYPES_ARTIFACT_UNTRUSTED` (docs/guides/fetch-v1.md §9, `check_installed`)."""
    record = read_entry_record(resolved.dir)
    if record is None or record.manifest != resolved.digests["manifest"]:
        raise _RecordGoneError(
            f"chtypes: the build installed for {resolved.request} ({resolved.platform}) at "
            f"{resolved.dir} is not there any more: its record is gone, cannot be read or "
            f"names another build"
        )
    now = _serve_entry(
        policy,
        resolved.dir,
        record,
        request_spelling=resolved.request,
        already_installed=resolved.already_installed,
        source=resolved.source,
        warnings=[w for w in resolved.warnings if not warns_unsigned([w])],
    )
    if policy.trusts(record.signed_by) or not warns_unsigned(resolved.warnings):
        return now
    return replace(now, warnings=resolved.warnings)


def _check_used_installed(ctx: _rev.Context, policy: EntryPolicy, resolved: Resolved) -> Resolved:
    """The installed-build revocation check of a build an ensure answers with no
    download, or of an entry another process put in place of the one it downloaded.
    Its warnings join the result's, each once, and one build's status is said to be
    unread once."""
    if not ctx.enabled:
        return resolved
    resolved = _as_its_record_says_now(resolved, policy)
    found: list[str] = []
    _rev.check_installed_once(ctx, resolved, found)
    return _with_new_warnings(resolved, found)


def _with_new_warnings(resolved: Resolved, found: Sequence[str]) -> Resolved:
    """`resolved` with the warnings of `found` that say something new."""
    manifest = resolved.digests["manifest"]
    if _rev.already_unread(resolved.warnings, manifest):
        found = [w for w in found if not _rev.already_unread([w], manifest)]
    new = [w for w in found if w not in resolved.warnings]
    return replace(resolved, warnings=(*resolved.warnings, *new)) if new else resolved


def _refuse_a_revoked_build(
    ctx: _rev.Context,
    listing: ReferrerListing,
    sub: _rev.Subject,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
) -> None:
    """Before a build none of whose signatures verified is refused as untrusted, or for
    a signature that could not be read: a verified revocation of it, stored or in the
    listing already read, is the answer, `CHTYPES_ARTIFACT_REVOKED`. Without one the
    call's own answer stands and says nothing of a revocation. A 410 and a signed
    statement that repeats a key are the call's error, as everywhere."""
    if not ctx.enabled or ctx.allow_revoked:
        return
    _rev.check_stored(ctx, sub, [])
    out = _rev.check_candidates(ctx, listing.revocations, sub, policy=policy, retry=retry)
    if out.verified is not None:
        _rev.settle(ctx, sub, out, [], store=True)


def _ensure_floating(
    request: Request, platform_key: str, options: Options, lock: Lock | None
) -> Resolved:
    bases = options.addresses()
    policy = options.fetch_policy()
    retry = options.retry
    roots = search_roots(options.cache_dir, options.system_dirs)
    cache_root_path = roots[0]
    scratch_root = _scratch_root(cache_root_path)
    rev_ctx = options.revocation_context()
    entry_policy = options.entry_policy()

    def _finish(resolved: Resolved) -> Resolved:
        # The lock, when one is asked for, is written for what the registry
        # resolved the request to, whether or not this call downloaded it; a
        # platform it pins that a revocation refuses refuses the call.
        extra = _maybe_write_lock(
            options,
            lock,
            request,
            platform_key,
            resolved,
            index_doc=index_doc,
            index_digest=index_digest,
            bases=bases,
            policy=policy,
            retry=retry,
            scratch_root=scratch_root,
        )
        return replace(resolved, warnings=(*resolved.warnings, *extra)) if extra else resolved

    def _answer_installed(entry_dir: Path, record: VerifiedRecord, refused: str = "") -> Resolved:
        # What the registry offers is installed. A NEWER build within the
        # request, installed beside it, is still the answer
        # ("monotonic-warning", docs/guides/fetch-v1.md §9).
        newer = _newer_installed(
            roots,
            platform_key,
            {"clickhouse_version": record.version, "build": record.build},
            request.spelling,
            entry_policy,
            record.signed_by,
        )
        warnings: tuple[str, ...] = ()
        if newer is not None:
            entry_dir, record, warning = newer
            warnings = (warning,)
        resolved = _serve_entry(
            entry_policy,
            entry_dir,
            record,
            request_spelling=request.spelling,
            already_installed=True,
            source="cache",
            warnings=warnings,
            refused=refused,
        )
        # A build used without a download is checked for a revocation
        # (docs/guides/fetch-v1.md, "Build-level revocation").
        return _finish(_check_used_installed(rev_ctx, entry_policy, resolved))

    index_doc, index_bytes, index_digest, alias_absent = fetch_manifest_by_tag(
        bases,
        request.spelling,
        policy=policy,
        retry=retry,
        alias=_channel.alias_tag(request.spelling),
    )
    platform_desc = resolve_platform_manifest(index_doc, platform_key)
    manifest_hex = parse_digest(platform_desc.digest)

    existing_dir = unpacked_dir_for(cache_root_path, manifest_hex)
    existing_record = read_entry_record(existing_dir)
    if existing_record is not None and existing_record.platform != platform_key:
        existing_record = None
    if existing_record is not None and entry_policy.trusts(existing_record.signed_by):
        # An install of another fingerprint's build, reached through the tag
        # because the registry has none at this SDK's own, is never reported
        # installed (public issue #578): refused before the cache is touched.
        _channel.ahead_of_registry(
            alias_absent,
            existing_record.predicate,
            cached_own_build=lambda: _cached_own_build(
                roots, platform_key, request.spelling, entry_policy
            ),
        )
        return _answer_installed(existing_dir, existing_record)

    # An untrusted entry counts as not installed here, whatever this call allows:
    # the build's signature is looked for as on a first install, and the entry
    # stays as it is until the install step replaces it.
    manifest_doc, _manifest_bytes = fetch_manifest_by_digest(
        bases, platform_desc.digest, policy=policy, retry=retry
    )
    layer_desc = manifest_layer_descriptor(manifest_doc)

    trusted_keys = options.resolved_trusted_keys()
    skipped = SkippedReferrers()
    found, listing = _find_verified_signature_listing(
        bases,
        platform_desc.digest,
        policy=policy,
        retry=retry,
        trusted_keys=trusted_keys,
        scratch_root=scratch_root,
        skipped=skipped,
    )

    warnings: list[str] = []
    if found is None:
        allowed = options.resolved_allow_unsigned()
        if not allowed or skipped.unread is not None:
            sub = _rev.subject_of_statement(
                None, platform_desc.digest, layer_desc.digest, platform_key, request.spelling
            )
            if existing_record is not None:
                sub = replace(sub, dir=existing_dir, writable=True)
            _refuse_a_revoked_build(rev_ctx, listing, sub, policy=policy, retry=retry)
        if not allowed:
            raise ArtifactUntrustedError(
                f"chtypes: no trusted signature for {request.spelling} ({platform_key})"
                f"{options.unsigned_hint()}{skipped_detail(skipped.unreadable)}{listing.refused}"
            )
        if skipped.unread is not None:
            raise skipped.unread
        if existing_record is not None:
            return _answer_installed(existing_dir, existing_record, listing.refused)
        predicate = _read_config_blob(bases, manifest_doc, policy=policy, retry=retry)
        signed_by = None
        bundle_digest = None
        bundle_manifest_digest = None
    else:
        verified, bundle_digest, bundle_manifest_digest = found
        statement = verified.statement
        if statement.predicate_type != C.PREDICATE_TYPE_ARTIFACT:
            raise ArtifactCorruptError(
                f"signed predicateType was "
                f"{signed_value('predicateType', statement.predicate_type)}, want "
                f"{C.PREDICATE_TYPE_ARTIFACT!r}"
            )
        layer_hex = parse_digest(layer_desc.digest)
        if layer_hex not in statement.subject_sha256:
            raise ArtifactCorruptError("signed subject digest did not match the manifest's layer")
        predicate = statement.predicate
        signed_by = verified.signed_by

    _check_predicate_matches_request(
        predicate,
        platform_key,
        request.spelling,
        what="signed predicate" if found is not None else "config blob",
    )
    if found is not None:
        # An SDK ahead of the registry (public issue #578): the alias for its
        # own fingerprint answered 404 on every base, and the tag's build is
        # signed for another. Refused from the signed statement, before the
        # layer is requested, so nothing is downloaded or installed.
        _channel.ahead_of_registry(
            alias_absent,
            predicate,
            cached_own_build=lambda: _cached_own_build(
                roots, platform_key, request.spelling, entry_policy
            ),
        )
    # A revocation of the candidate, from the trust listing just read (no extra
    # listing request), refuses it before the monotonic rule and before its layer
    # is requested: a revoked build is never downloaded. With the override, it is
    # installed, and its revocation stored beside it. A revocation already stored
    # for this build, in any searched root, decides first, as for an installed one.
    # A build taken unsigned is checked the same way, by its digests alone.
    pending: _rev.Found | None = None
    if rev_ctx.enabled:
        sub = _rev.subject_of_statement(
            predicate if found is not None else None,
            platform_desc.digest,
            layer_desc.digest,
            platform_key,
            request.spelling,
        )
        if not _rev.check_stored(rev_ctx, sub, warnings):
            out = _rev.outcome_of_listing(rev_ctx, listing, sub, policy=policy, retry=retry)
            _rev.settle(rev_ctx, sub, out, warnings, store=False)
            pending = out.verified

    newer = _newer_installed(
        roots, platform_key, predicate, request.spelling, entry_policy, signed_by
    )
    if newer is not None:
        newer_dir, newer_record, warning = newer
        resolved = _serve_entry(
            entry_policy,
            newer_dir,
            newer_record,
            request_spelling=request.spelling,
            already_installed=True,
            source="cache",
            warnings=(*warnings, warning),
            refused=listing.refused,
        )
        return _finish(_check_used_installed(rev_ctx, entry_policy, resolved))

    _refuse_unsigned_lock(options, entry_policy, signed_by, platform_key)
    dest_dir, record, kept = _unpack_and_install(
        cache_root_path=cache_root_path,
        scratch_root=scratch_root,
        bases=bases,
        layer_desc=layer_desc,
        manifest_digest=platform_desc.digest,
        layer_digest=layer_desc.digest,
        bundle_digest=bundle_digest,
        bundle_manifest_digest=bundle_manifest_digest,
        index_digest=index_digest,
        platform_key=platform_key,
        predicate=predicate,
        signed_by=signed_by,
        entry_policy=entry_policy,
        policy=policy,
        retry=retry,
    )

    def _add_entry(doc: dict) -> dict:
        entries = list(doc.get("manifests") or [])
        # One entry per manifest digest: a re-install, or a concurrent one that
        # landed first, never writes a second (public issue #487).
        if not any(
            isinstance(e, dict) and e.get("digest") == platform_desc.digest for e in entries
        ):
            entries.append({"digest": platform_desc.digest})
        return {**doc, "manifests": entries}

    try:
        update_index_json(cache_root_path, _add_entry, before_rename=options.before_index_rename)
    except OSError:
        pass  # index.json is an oras-interop convenience; correctness never depends on it.

    resolved = _serve_entry(
        entry_policy,
        dest_dir,
        record,
        request_spelling=request.spelling,
        already_installed=False,
        source=printable_url(bases[0]) if bases else "cache",
        warnings=warnings,
        refused=listing.refused,
    )
    _rev.store_pending(rev_ctx, resolved, pending)
    if kept:
        resolved = _check_used_installed(rev_ctx, entry_policy, resolved)
    return _finish(resolved)


def _installed_by_pin(
    request: Request, platform_key: str, options: Options, pin: LockPin
) -> Resolved | None:
    return _lookup_by_pin(request, platform_key, options, pin)[0]


def _lookup_by_pin(
    request: Request, platform_key: str, options: Options, pin: LockPin
) -> tuple[Resolved | None, bool, PassedOver]:
    """The installed build a lock pin names, with no network: an unpacked
    directory named by the pinned manifest digest, in the cache or a system
    directory, whose `verified.json` is for this platform and records exactly
    the pinned manifest, layer and bundle digests (public issues #414, #487).
    `None` when no installed build matches; the flag is true when a record
    exists under the pinned manifest but disagrees with the pin. Trust is asked
    before the pin: an entry this call does not trust neither matches nor
    disagrees, in any root, whatever the call allows, and is in what was passed
    over."""
    roots = search_roots(options.cache_dir, options.system_dirs)
    policy = options.entry_policy()
    manifest_hex = parse_digest(pin.manifest)
    mismatch = False
    passed = PassedOver()
    for root in roots:
        udir = unpacked_dir_for(root, manifest_hex)
        record = read_entry_record(udir)
        if record is None:
            continue
        if not policy.trusts(record.signed_by):
            passed.add(record.signed_by)
            continue
        if (
            record.platform == platform_key
            and record.manifest == pin.manifest
            and record.layer == pin.layer
            and record.bundle == pin.bundle
        ):
            return (
                _serve_entry(
                    policy,
                    udir,
                    record,
                    request_spelling=request.spelling,
                    already_installed=True,
                    source=_source_for_dir(udir, roots),
                ),
                False,
                passed,
            )
        mismatch = True
    return None, mismatch, passed


def _resolve_frozen_offline(
    request: Request, platform_key: str, options: Options, lock: Lock | None
) -> Resolved:
    """`--frozen --offline`: verify the installed build against the lock with
    zero network. No lock entry for the request, or an installed record that
    does not match the pin, is `CHTYPES_ARTIFACT_PINNED`; one this call does not
    trust, with no other under the pinned manifest, is
    `CHTYPES_ARTIFACT_UNTRUSTED`, whatever the call allows; a pinned build that is
    not installed is `CHTYPES_ARTIFACT_MISSING`."""
    options = options.for_a_pin()
    if lock is None:
        raise ArtifactPinnedError("chtypes: --frozen requires a lock file; none was given")
    pin = lock.pin_for(request.spelling, platform_key)
    if pin is None:
        raise ArtifactPinnedError(
            f"chtypes: --frozen: no pin for {request.spelling!r} ({platform_key}) in the lock"
        )
    roots = search_roots(options.cache_dir, options.system_dirs)
    warnings = probe_roots(roots, options.resolved_strict())
    installed, mismatch, passed = _lookup_by_pin(request, platform_key, options, pin)
    if installed is None:
        if mismatch:
            raise ArtifactPinnedError(
                f"chtypes: --frozen --offline: the installed build for {request.spelling} "
                f"({platform_key}) does not match the lock's pin {pin.manifest}"
            )
        if passed:
            raise passed.error(request.spelling, platform_key)
        raise ArtifactMissingError(
            with_notes(
                f"chtypes: --frozen --offline: the build the lock pins ({pin.manifest}) "
                f"is not installed for {request.spelling} ({platform_key})",
                missing_notes(options),
            )
        )
    stored_warnings: list[str] = []
    _rev.check_installed_stored(options.revocation_context(), installed, stored_warnings)
    return replace(installed, warnings=(*warnings, *installed.warnings, *stored_warnings))


def _ensure_frozen(
    request: Request, platform_key: str, options: Options, lock: Lock | None
) -> Resolved:
    """`--frozen`, and a plain fetch that follows a lock's pin: the pinned manifest,
    bundle and layer by digest. A pin is never taken unsigned, whatever the call
    allows."""
    options = options.for_a_pin()
    if lock is None:
        raise ArtifactPinnedError("chtypes: --frozen requires a lock file; none was given")
    pin = lock.pin_for(request.spelling, platform_key)
    if pin is None:
        raise ArtifactPinnedError(
            f"chtypes: --frozen: no pin for {request.spelling!r} ({platform_key}) in the lock"
        )
    bases = options.addresses()
    policy = options.fetch_policy()
    retry = options.retry
    roots = search_roots(options.cache_dir, options.system_dirs)
    cache_root_path = roots[0]
    scratch_root = _scratch_root(cache_root_path)

    rev_ctx = options.revocation_context()
    installed = _installed_by_pin(request, platform_key, options, pin)
    if installed is not None:
        # Under generation 2, the one listing a warm --frozen fetch makes
        # (docs/guides/fetch-v1.md §6, "Build-level revocation").
        if rev_ctx.enabled:
            installed = _as_its_record_says_now(installed, options.entry_policy())
        frozen_warnings: list[str] = []
        _rev.check_frozen_installed(rev_ctx, installed, frozen_warnings)
        return (
            replace(installed, warnings=(*installed.warnings, *frozen_warnings))
            if frozen_warnings
            else installed
        )

    manifest_doc, _raw = fetch_manifest_by_digest(bases, pin.manifest, policy=policy, retry=retry)
    layer_desc = manifest_layer_descriptor(manifest_doc)
    if layer_desc.digest != pin.layer:
        raise ArtifactPinnedError(
            f"chtypes: --frozen: the manifest's layer {layer_desc.digest} disagreed with "
            f"the lock's {pin.layer}"
        )

    bundle_bytes = fetch_blob_bytes(
        bases,
        pin.bundle,
        policy=replace(policy, past_refusal=True),
        retry=retry,
        max_bytes=C.BUNDLE_MAX_BYTES,
    )
    trusted_keys = options.resolved_trusted_keys()
    # The one bundle the lock pins: unreadable or not verifying, it is UNTRUSTED.
    verified = check_bundle_bytes(bundle_bytes, trusted_keys)
    if not isinstance(verified, VerifiedBundle):
        raise ArtifactUntrustedError(f"chtypes: {C.TEXT_PINNED_BUNDLE_NOT_VERIFIED}")
    if verified.statement.predicate_type != C.PREDICATE_TYPE_ARTIFACT:
        raise ArtifactCorruptError(
            f"chtypes: --frozen: the pinned bundle's predicateType is "
            f"{signed_value('predicateType', verified.statement.predicate_type)}, want "
            f"{C.PREDICATE_TYPE_ARTIFACT!r}"
        )
    predicate = verified.statement.predicate
    _check_predicate_matches_request(predicate, platform_key, request.spelling)
    _check_pin_matches(predicate, pin)
    layer_hex = parse_digest(layer_desc.digest)
    if layer_hex not in verified.statement.subject_sha256:
        raise ArtifactCorruptError(
            "chtypes: --frozen: signed subject digest did not match the pinned layer"
        )

    # The bundle, then (generation 2) a stored revocation or the one revocation
    # listing, and only then the layer, so a revoked pin is never downloaded.
    warnings: list[str] = []
    pending: _rev.Found | None = None
    if rev_ctx.enabled:
        sub = _rev.subject_of_statement(
            predicate, pin.manifest, pin.layer, platform_key, request.spelling
        )
        if not _rev.check_stored(rev_ctx, sub, warnings):
            out = _rev.check_listing(rev_ctx, sub, policy=policy, retry=retry)
            _rev.settle(rev_ctx, sub, out, warnings, store=False)
            pending = out.verified

    entry_policy = options.entry_policy()
    dest_dir, record, kept = _unpack_and_install(
        cache_root_path=cache_root_path,
        scratch_root=scratch_root,
        bases=bases,
        layer_desc=layer_desc,
        manifest_digest=pin.manifest,
        layer_digest=pin.layer,
        bundle_digest=pin.bundle,
        bundle_manifest_digest=None,
        index_digest=pin.index,
        platform_key=platform_key,
        predicate=predicate,
        signed_by=verified.signed_by,
        entry_policy=entry_policy,
        policy=policy,
        retry=retry,
    )
    resolved = _serve_entry(
        entry_policy,
        dest_dir,
        record,
        request_spelling=request.spelling,
        already_installed=False,
        source=printable_url(bases[0]) if bases else "cache",
        warnings=warnings,
    )
    _rev.store_pending(rev_ctx, resolved, pending)
    if kept:
        # Another process put this entry in place of the build just downloaded.
        if rev_ctx.enabled:
            resolved = _as_its_record_says_now(resolved, entry_policy)
        kept_warnings: list[str] = []
        _rev.check_frozen_installed(rev_ctx, resolved, kept_warnings)
        resolved = _with_new_warnings(resolved, kept_warnings)
    return resolved


def _translate_transport_error(e: TransportError) -> FetchError:
    """`_http.py`'s internal transport exceptions are untyped-by-meaning on
    purpose (its own docstring: the same HTTP outcome means different things
    depending on context) — but by the time one reaches a caller of the
    seam, the context has already been applied (`fetch_from_bases`'s own
    tag/digest 404 handling never lets a bare digest-404 escape as
    `NotFoundHttpError`), so a straight type-to-code mapping is safe here:
    a bare `NotFoundHttpError` can only come from a TAG lookup (every
    digest-mode caller already turns a persistent digest-404 into
    `UnreachableHttpError`), so it is always `CHTYPES_ARTIFACT_UNPUBLISHED`,
    never `SOURCE_UNREACHABLE`."""
    if isinstance(e, NotFoundHttpError):
        return ArtifactUnpublishedError(f"chtypes: {e}")
    if isinstance(e, SourceRefusedError):
        return SourceIncompatibleError(f"chtypes: {e}")
    if isinstance(e, UnauthorizedHttpError):
        return SourceUnauthorizedError(f"chtypes: {e}")
    if isinstance(e, ForbiddenHttpError):
        return SourceForbiddenError(f"chtypes: {e}")
    if isinstance(e, OversizeHttpError):
        return ArtifactCorruptError(f"chtypes: {e}")
    if isinstance(e, RevokedHttpError):
        return ArtifactRevokedError(f"chtypes: {e}", revocation=e.revocation)
    if isinstance(e, RetiredHttpError):
        return SourceRetiredError(f"chtypes: {e}")
    if isinstance(e, UnreachableHttpError):
        return SourceUnreachableError(f"chtypes: {e}", retryable=getattr(e, "retryable", True))
    return SourceUnreachableError(f"chtypes: {e}")


def typed_failures(run: Callable[[], _T]) -> _T:
    """`run()`, a transport failure of it as the `FetchError` it means. That is
    raised with no cause and no context: a transport's own error can hold the
    request."""
    try:
        return run()
    except TransportError as e:
        failure = _translate_transport_error(e)
    raise failure


def ensure(request: Request, options: Options) -> Resolved:
    """Make sure a verified, unpacked library for `request` is on disk,
    fetching it if needed (docs/guides/fetch-v1.md "The seam").

    Lock precedence (`decided-here`; constants/PLAN §0's lock row states the
    two ends — "`--frozen` makes no lookups; `update` re-resolves" — but not
    the default in between, which the real conformance fixtures, not yet
    available in this worktree, will pin down): when a lock file exists AND
    pins this exact (request, platform) AND `options.update` is not set,
    a plain `ensure()` follows the pin by digest (the same path `--frozen`
    uses), rather than re-resolving the floating tag. `--frozen` differs
    from this default only in refusing outright when no pin exists, instead
    of falling back to a floating resolve. `update=True` always ignores
    any existing pin and resolves the floating tag fresh.
    """
    # What was asked for, then the active contract and the addresses, then the lock, and
    # only then the cache and the network (docs/guides/fetch-v1.md §3): the dev channel
    # refuses every pinning request and names each override it ignores (rule r6).
    platform_key = options.resolved_platform()
    options = options.begin_call()
    lock: Lock | None = None
    if options.lock_path is not None and os.path.exists(options.lock_path):
        lock = load_lock(options.lock_path)

    roots = search_roots(options.cache_dir, options.system_dirs)
    try:
        return _with_call_warnings(
            typed_failures(lambda: _ensure_installed(request, platform_key, options, lock, roots)),
            options,
        )
    except OSError as e:
        # A write the fetch layer needed that failed, under the cache: one
        # class in every mode, never a raw OSError (public issue #486).
        typed = unwritable(e, roots)
        if typed is None:
            raise
        raise typed from e


def _with_call_warnings(resolved: Resolved, options: Options) -> Resolved:
    """`resolved`, with what the call's requests warned of (`CallState`)."""
    new = [w for w in options.call.warnings if w not in resolved.warnings]
    return replace(resolved, warnings=(*resolved.warnings, *new)) if new else resolved


def _ensure_installed(
    request: Request, platform_key: str, options: Options, lock: Lock | None, roots: Sequence[Path]
) -> Resolved:
    """`_ensure`, once more from the start when the installed build it was about to use
    has lost its record meanwhile: the build is fetched and checked as if it had never
    been there. Lost a second time, it is `CHTYPES_ARTIFACT_MISSING`."""
    with contextlib.suppress(_RecordGoneError):
        return _ensure(request, platform_key, options, lock, roots)
    return _ensure(request, platform_key, options, lock, roots)


def _ensure(
    request: Request, platform_key: str, options: Options, lock: Lock | None, roots: Sequence[Path]
) -> Resolved:
    if options.resolved_offline() and options.frozen:
        return _resolve_frozen_offline(request, platform_key, options, lock)

    if options.resolved_offline():
        resolved = resolve_installed(request, platform_key, options)
        if resolved is None:
            raise ArtifactMissingError(
                with_notes(
                    f"chtypes: no installed artifact for {request.spelling} "
                    f"({platform_key}); offline",
                    missing_notes(options),
                )
            )
        # Offline makes no request, so only a stored revocation can refuse it
        # (docs/guides/fetch-v1.md, "Build-level revocation").
        stored_warnings: list[str] = []
        _rev.check_installed_stored(options.revocation_context(), resolved, stored_warnings)
        if stored_warnings:
            resolved = replace(resolved, warnings=(*resolved.warnings, *stored_warnings))
        return resolved

    if options.resolved_strict():
        # Strict: the cache is checked before anything is fetched into it.
        probe_roots(roots, strict=True)

    if options.frozen:
        return _ensure_frozen(request, platform_key, options, lock)

    if lock is not None and not options.update and lock.pin_for(request.spelling, platform_key):
        return _ensure_frozen(request, platform_key, options, lock)

    return _ensure_floating(request, platform_key, options, lock)


def _local_document(data: bytes) -> dict:
    """A JSON object of a pre-seeded layout; `ValueError` for anything else, a
    repeated key included."""
    doc = _strict_json.loads(data)
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    return doc


def _local_bundle_referrers(
    blobs_dir: Path, skip: Collection[str], known: dict[str, bytes] | None = None
) -> dict[str, list[tuple[str, dict]]]:
    """Each subject manifest digest's signature referrer manifests among
    `blobs_dir`'s blobs, as (blob name, parsed manifest), in listing order.
    A referrer need not be listed in `index.json`, so every blob that could
    be one is read, once per lookup rather than once per entry. A blob named
    in `skip` (the caller's candidate layers) and a blob larger than
    `limits.manifest_bytes`, which cannot be a manifest, are never read, so
    no layer is read here, and a blob in `known` (bytes the caller already
    read, by name) is not read again (public issue #690)."""
    out: dict[str, list[tuple[str, dict]]] = {}
    try:
        blob_paths = list(blobs_dir.iterdir())
    except OSError:
        return out
    for blob_path in blob_paths:
        if blob_path.name in skip or not _checked.is_digest(f"sha256:{blob_path.name}"):
            continue
        try:
            body = known.get(blob_path.name) if known is not None else None
            if body is None:
                if blob_path.stat().st_size > C.MANIFEST_MAX_BYTES:
                    continue
                body = blob_path.read_bytes()
            doc = _local_document(body)
        except (ValueError, OSError):
            continue
        if doc.get("mediaType") != C.MEDIA_TYPE_MANIFEST:
            continue
        subject = doc.get("subject") or {}
        subject_digest = subject.get("digest") if isinstance(subject, dict) else None
        if not isinstance(subject_digest, str):
            continue
        # A signature referrer only: a revocation of the manifest carries the same
        # bundle media type, and is not the signature of the artifact.
        if doc.get("artifactType") != C.MEDIA_TYPE_BUNDLE:
            continue
        out.setdefault(subject_digest, []).append((blob_path.name, doc))
    return out


def _verify_and_install_from_local_blobs(
    *,
    source_root: Path,
    manifest_digest: str,
    cache_write_root: Path,
    trusted_keys: tuple[TrustedKey, ...],
    entry_policy: EntryPolicy,
    visible_only: bool = False,
    referrers: dict[str, list[tuple[str, dict]]] | None = None,
    manifest_size: int | None = None,
) -> VerifiedRecord | None:
    """docs/guides/fetch-v1.md §1/§6: "A pre-seeded layout has entries in
    `index.json` with no corresponding `unpacked/` directory yet; the first
    request for one verifies it against its signature exactly as a freshly
    downloaded layer would, then unpacks it" — and for `--offline`
    specifically, "a pre-seeded `index.json` entry with no corresponding
    `unpacked/` directory is the ONE case `--offline` still verifies and
    unpacks before answering." Entirely local: every byte comes from
    `source_root/blobs/sha256/*`, never the network. Returns `None` — never
    raises — for a missing, unreadable or untrusted entry, the same
    tolerant shape `_find_verified_signature` uses for a network referrer:
    a bad pre-seed is "nothing usable here," not a crash.

    The manifest blob is checked against `manifest_digest` (and against
    `manifest_size`, the index descriptor's size, when the caller has one)
    before it is parsed, and the layer blob against the manifest's layer
    descriptor (size and sha256) before it is decompressed: the same
    checks a download gets (§7.3), so no byte the signature does not cover
    reaches the install."""
    blobs_dir = source_root / "blobs" / "sha256"
    if not blobs_dir.is_dir():
        return None
    manifest_hex = parse_digest(manifest_digest)
    manifest_path = blobs_dir / manifest_hex
    if not manifest_path.is_file():
        return None
    try:
        manifest_bytes = manifest_path.read_bytes()
        verify_body_matches_digest(manifest_bytes, manifest_digest, what="pre-seeded manifest")
        if manifest_size is not None:
            verify_json_descriptor(
                manifest_bytes,
                Descriptor(media_type="", digest=manifest_digest, size=manifest_size),
                what="pre-seeded manifest",
            )
        manifest_doc = _local_document(manifest_bytes)
        layer_desc = manifest_layer_descriptor(manifest_doc)
    except (ValueError, OSError, FetchError):
        return None

    if referrers is None:
        referrers = _local_bundle_referrers(blobs_dir, {parse_digest(layer_desc.digest)})
    verified = None
    bundle_digest = None
    bundle_manifest_digest = None
    for referrer_name, doc in referrers.get(manifest_digest, ()):
        try:
            referrer_layer = manifest_single_layer(doc, expected_media_type=C.MEDIA_TYPE_BUNDLE)
            bundle_bytes = (blobs_dir / parse_digest(referrer_layer.digest)).read_bytes()
            candidate = check_bundle_bytes(bundle_bytes, trusted_keys)
        except (ValueError, OSError, FetchError):
            continue
        if (
            isinstance(candidate, VerifiedBundle)
            and candidate.statement.predicate_type == C.PREDICATE_TYPE_ARTIFACT
        ):
            verified = candidate
            bundle_digest = referrer_layer.digest
            bundle_manifest_digest = "sha256:" + referrer_name
            break
    if verified is None:
        return None

    predicate = verified.statement.predicate
    if visible_only and not _channel.visible(predicate):
        # A lookup never installs another fingerprint's pre-seeded build.
        return None
    layer_hex = parse_digest(layer_desc.digest)
    if layer_hex not in verified.statement.subject_sha256:
        return None
    platform_key = next(
        (
            p["key"]
            for p in C.PLATFORMS
            if p["os"] == predicate.get("os") and p["architecture"] == predicate.get("arch")
        ),
        None,
    )
    if platform_key is None:
        return None
    layer_path = blobs_dir / layer_hex
    if not layer_path.is_file():
        return None

    scratch = _scratch_root(cache_write_root)
    tmp_dir = tempfile.mkdtemp(dir=str(scratch))
    try:
        # Size and sha256 against the layer descriptor BEFORE decompressing
        # (§7.3), on a copy in scratch, which is then the file unpacked.
        verified_layer = os.path.join(tmp_dir, "layer")
        copy_blob_verified(
            str(layer_path),
            layer_desc,
            verified_layer,
            what=f"pre-seeded layer {layer_desc.digest}",
        )
        record = VerifiedRecord(
            manifest=manifest_digest,
            layer=layer_desc.digest,
            bundle=bundle_digest,
            bundle_manifest=bundle_manifest_digest,
            index=None,
            platform=platform_key,
            version=predicate["clickhouse_version"],
            build=predicate["build"],
            channel=predicate.get("channel"),
            predicate=predicate,
            signed_by=verified.signed_by,
            library=predicate["library"],
            library_sha256=predicate["library_sha256"],
            library_bytes=predicate["library_bytes"],
        )

        def install() -> Path:
            unpacked_dir = os.path.join(tmp_dir, "unpacked")
            unpack_tar_zst(
                verified_layer,
                unpacked_dir,
                library_name=predicate["library"],
                library_sha256=predicate["library_sha256"],
                library_bytes=predicate["library_bytes"],
                layer=layer_desc.digest,
            )
            return write_verified_install(
                cache_write_root,
                manifest_digest,
                record,
                unpacked_tmp_dir=unpacked_dir,
                keep=lambda existing: entry_policy.at_least_as_trusted(
                    existing.signed_by, record.signed_by
                ),
            )

        return _install_until_usable(
            unpacked_dir_for(cache_write_root, parse_digest(manifest_digest)),
            install,
            entry_policy.trusts,
        )[1]
    except (ArtifactCorruptError, ArtifactMissingError, CacheUnusableError, OSError):
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _verify_preseeded_entries(
    roots: Sequence[Path], trusted_keys: tuple[TrustedKey, ...], entry_policy: EntryPolicy
) -> None:
    """Scans every root's `index.json` for an entry with no trusted
    `verified.json` anywhere yet, and verifies+unpacks it from that root's OWN
    local blobs, writing the result into `roots[0]` (the writable cache)
    regardless of which root — including a read-only system directory — the
    blobs came from. An entry that already has a trusted record is passed over
    without reading a blob, and each root's signature referrers are read once,
    never by reading a candidate's layer (public issue #690). One whose record
    this call does not trust is verified again: the signed build replaces it."""
    cache_write_root = roots[0]
    already_verified = {
        record.manifest
        for _dir, record in list_entry_records(roots)
        if entry_policy.trusts(record.signed_by)
    }
    for root in roots:
        index_path = root / "index.json"
        try:
            index_doc = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        blobs_dir = root / "blobs" / "sha256"
        candidates: list[str] = []
        candidate_layers: set[str] = set()
        manifests_read: dict[str, bytes] = {}
        sizes: dict[str, int] = {}
        listed = index_doc.get("manifests") if isinstance(index_doc, dict) else None
        for m in listed if isinstance(listed, list) else []:
            digest = m.get("digest") if isinstance(m, dict) else None
            if not _checked.is_digest(digest) or digest in already_verified:
                continue  # one with no digest is no record
            candidates.append(digest)
            size = m.get("size")
            if isinstance(size, int) and not isinstance(size, bool):
                sizes[digest] = size
            try:
                manifest_hex = parse_digest(digest)
                manifest_bytes = (blobs_dir / manifest_hex).read_bytes()
                manifests_read[manifest_hex] = manifest_bytes
                layer = manifest_layer_descriptor(_local_document(manifest_bytes))
                candidate_layers.add(parse_digest(layer.digest))
            except (ValueError, OSError, FetchError):
                continue
        if not candidates:
            continue
        referrers = _local_bundle_referrers(blobs_dir, candidate_layers, manifests_read)
        for digest in candidates:
            if digest in already_verified:
                continue
            record = _verify_and_install_from_local_blobs(
                source_root=root,
                manifest_digest=digest,
                cache_write_root=cache_write_root,
                trusted_keys=trusted_keys,
                entry_policy=entry_policy,
                visible_only=True,
                referrers=referrers,
                manifest_size=sizes.get(digest),
            )
            if record is not None:
                already_verified.add(digest)


def missing_notes(options: Options) -> list[str]:
    """What a CHTYPES_ARTIFACT_MISSING answer from the cache `options` names
    adds to its message, each a complete sentence: the default mode's warning
    for every unusable root or unreadable entry, then the 0.x hint when the
    cache is a 0.x registry directory (docs/guides/fetch-v1.md §1 and
    "Upgrading from 0.x"; public issue #486). The registry's own MISSING adds
    the same notes as the offline fetch's, and the CLI's list and verify print
    them."""
    roots = search_roots(options.cache_dir, options.system_dirs)
    notes = probe_roots(roots, strict=False)
    hint = zero_x_hint(roots[0])
    return [*notes, hint] if hint is not None else notes


def with_notes(message: str, notes: Sequence[str]) -> str:
    """`message` with `notes`, each a complete sentence, appended."""
    if not notes:
        return message
    return f"{message}. {' '.join(notes)}"


def _cached_own_build(
    roots: Sequence[Path], platform_key: str, request_spelling: str, policy: EntryPolicy
) -> str | None:
    """The build id of the cached record of this SDK's OWN fingerprint that
    answers the request (`resolve_installed`'s filter and its choice), "" when it
    names none, or None when the cache holds no such record this call may use
    (public issue #581)."""
    candidates = [
        (dir_path, record)
        for dir_path, record in list_entry_records(roots)
        if record.platform == platform_key
        and version_within_request(record.version, request_spelling)
        and _channel.visible(record.predicate)
    ]
    best, _passed = _best_entry(candidates, policy)
    return None if best is None else best[1].build or ""


def resolve_installed(request: Request, platform: str, options: Options) -> Resolved | None:
    """Cache-only: never touches the network (docs/guides/fetch-v1.md "The seam").

    The source of truth is the immutable `unpacked/sha256/*/verified.json`
    records (PLAN §3.4), never `index.json` — a lost `index.json` race costs
    only `oras` interop, never correctness here. The ONE exception
    (docs/guides/fetch-v1.md §1/§6): a pre-seeded `index.json` entry with no
    `verified.json` of its own yet is verified-then-unpacked from local
    blobs before matching, so `--offline` still answers for a cache that
    was only ever pre-seeded (`oras copy --to-oci-layout`), never fetched.

    Of the installs that match, the answer is the newest this call trusts; only
    when there is none, and the call allows unsigned builds, the newest other
    one, with a warning. `None` is "nothing installed matches". When something
    does and this call may not use it, that is `ArtifactUntrustedError`
    (`EntryNotUsedError`), which a caller that may fetch treats as a miss.
    """
    _checked.asked_platform(platform)
    options = options.begin_call()
    roots = search_roots(options.cache_dir, options.system_dirs)
    warnings = probe_roots(roots, options.resolved_strict())
    policy = options.entry_policy()
    _verify_preseeded_entries(roots, options.resolved_trusted_keys(), policy)
    candidates = [
        (dir_path, record)
        for dir_path, record in list_entry_records(roots)
        if record.platform == platform
        and version_within_request(record.version, request.spelling)
        # Under the dev channel, only its own fingerprint's builds (_channel.visible).
        and _channel.visible(record.predicate)
    ]
    best, passed = _best_entry(candidates, policy)
    if best is None:
        if passed:
            raise passed.error(request.spelling, platform)
        return None
    dir_path, record = best
    return _serve_entry(
        policy,
        dir_path,
        record,
        request_spelling=request.spelling,
        already_installed=True,
        source=_source_for_dir(dir_path, roots),
        warnings=warnings,
    )


def list_installed(options: Options) -> list[Resolved]:
    """Every verified install across the cache and the read-only system
    directories, cache-only (docs/guides/fetch-v1.md "The seam"). It judges none of
    them, and needs no key."""
    options = options.begin_call(judges=False)
    roots = search_roots(options.cache_dir, options.system_dirs)
    warnings = probe_roots(roots, options.resolved_strict())
    return [
        _record_to_resolved(
            dir_path,
            record,
            request_spelling=record.version,
            already_installed=True,
            source=_source_for_dir(dir_path, roots),
            warnings=warnings,
        )
        for dir_path, record in list_verified_records(roots)
    ]


def verify_installed(options: Options) -> list[VerifyResult]:
    """Re-hash every installed library's on-disk bytes against its own
    `verified.json` record, cache-only."""
    options = options.begin_call()
    roots = search_roots(options.cache_dir, options.system_dirs)
    probe_roots(roots, options.resolved_strict())
    out = []
    rev_ctx = options.revocation_context()
    for dir_path, record in list_verified_records(roots):
        result = _verify_one(dir_path, record)
        if rev_ctx.enabled:
            result = _with_stored_revocation(rev_ctx, dir_path, record, result)
        out.append(result)
    return out


def _with_stored_revocation(
    ctx: _rev.Context, dir_path: Path, record: VerifiedRecord, result: VerifyResult
) -> VerifyResult:
    """`result`, reporting the build's stored revocation when one verifies."""
    resolved = _record_to_resolved(
        dir_path, record, request_spelling=record.version, already_installed=True, source="cache"
    )
    sub = _rev.subject_of(ctx, resolved)
    found = _rev.stored_revocation(ctx, sub, [])
    if found is None:
        return result
    return replace(result, revocation=found.rev, detail=_rev.revoked_text(sub, found.rev))


def _verify_one(dir_path: Path, record: VerifiedRecord) -> VerifyResult:
    """Re-hash one installed library's on-disk bytes against its own record."""
    lib_path = dir_path / record.library
    try:
        data = lib_path.read_bytes()
    except OSError as e:
        return VerifyResult(dir_path, record.platform, record.version, record.build, False, str(e))
    expected_sha = record.predicate.get("library_sha256")
    expected_bytes = record.predicate.get("library_bytes")
    actual_sha = hashlib.sha256(data).hexdigest()
    if len(data) != expected_bytes or actual_sha != expected_sha:
        return VerifyResult(
            dir_path,
            record.platform,
            record.version,
            record.build,
            False,
            "on-disk library no longer matches its verified record",
        )
    return VerifyResult(dir_path, record.platform, record.version, record.build, True, "")


def check_installed(resolved: Resolved, options: Options) -> list[str]:
    """The check a registry makes after `resolve_installed` answers and before it
    loads the build (docs/guides/fetch-v1.md §9, `check_installed`). It judges the
    build by the record its entry holds now: one that is gone, unreadable or of
    another manifest is `CHTYPES_ARTIFACT_MISSING`, with no request and in every mode,
    and the build is not loaded. Then that this call may use a build that record's
    signer signed, and the installed-build revocation check: the stored record, then,
    unless offline, the answer this process keeps or one check, shared by the calls
    that ask the same at the same time, with one attempt per base and one 5 s deadline.

    Returns the warnings the open prints beside `resolved.warnings`: a status that
    could not be checked is one on every call. Or raises `CHTYPES_ARTIFACT_MISSING`,
    `CHTYPES_ARTIFACT_UNTRUSTED`, `CHTYPES_ARTIFACT_REVOKED`, or in strict mode the
    transport's error (the warnings gathered before a failure are on the error's
    `warnings`). Under the v1 contract there is no revocation check, and the build is
    judged as it was looked up."""
    options = options.with_trust()
    options.check_sources()
    options = replace(options, call=CallState())
    policy = options.entry_policy()
    ctx = options.revocation_context()
    warned = resolved.warnings
    if ctx.enabled:
        resolved = _as_its_record_says_now(resolved, policy)
    elif not policy.serves(resolved.signed_by):
        passed = PassedOver()
        passed.add(resolved.signed_by)
        raise passed.error(resolved.request, resolved.platform)
    warnings: list[str] = []
    if not policy.trusts(resolved.signed_by) and not warns_unsigned(warned):
        warnings.append(C.TEXT_WARNING_UNSIGNED)

    def gathered() -> list[str]:
        return warnings + [w for w in options.call.warnings if w not in warnings]

    try:
        typed_failures(lambda: _rev.check_installed_once(ctx, resolved, warnings))
    except FetchError as e:
        e.warnings = tuple(gathered())  # type: ignore[attr-defined]
        raise
    except OSError as e:
        typed = unwritable(e, search_roots(options.cache_dir, options.system_dirs))
        if typed is None:
            raise
        raise typed from e
    return gathered()


def fetch_signed(repository: str, ref: str, predicate_type: str, options: Options) -> dict:
    """A generic signed-artifact fetch, for goldens and fetch fixtures.
    `repository` is a path suffix joined onto every configured base (`""`
    for the same repository as the platform artifact,
    `constants.FIXTURES_REPO_SUFFIX` for fixtures).

    What `ref` means depends on `predicate_type` (`decided-here`, since the
    frozen seam does not spell this split itself): goldens are an OCI
    REFERRER of a platform manifest (D7), never fetched by their own
    digest/tag directly, so when `predicate_type` is
    `constants.PREDICATE_TYPE_GOLDENS`, `ref` is the SUBJECT (the platform
    manifest)'s digest. The registry is append-only, so a corrected set is a
    SECOND goldens referrer of it: this verifies every candidate and returns
    the one with the highest predicate `revision` (§9; `_goldens.py`).
    For every other predicate type (fixtures today), `ref` is the artifact's
    OWN digest. It is a digest in either case: a tag is a `SpellingError`, before
    anything else is looked at.

    Returns `{"path": <verified layer bytes on disk>, "statement": <predicate
    dict, or None under allow-unsigned>, "digests": {"manifest", "layer",
    "bundle"}, "warnings": [...]}`. `warnings` is empty for a signed artifact;
    under allow-unsigned, an unsigned one carries one warning. One whose
    signature could not be read fails there with that failure's own code, as a
    build does (§4); goldens are not covered by that. Never dlopens or
    interprets the content — that is for the caller.
    """
    _checked.asked_digest(ref)
    options = options.begin_call()
    out = typed_failures(lambda: _fetch_signed_impl(repository, ref, predicate_type, options))
    out["warnings"] += [w for w in options.call.warnings if w not in out["warnings"]]
    return out


def _fetch_signed_impl(repository: str, ref: str, predicate_type: str, options: Options) -> dict:
    bases = tuple(b.beside(repository) for b in options.addresses())
    policy = options.fetch_policy()
    retry = options.retry
    cache_root_path = resolve_cache_root(options.cache_dir)
    scratch_root = _scratch_root(cache_root_path)
    trusted_keys = options.resolved_trusted_keys()

    if predicate_type == C.PREDICATE_TYPE_GOLDENS:
        return _fetch_goldens(
            bases,
            ref,
            policy=policy,
            retry=retry,
            trusted_keys=trusted_keys,
            allow_unsigned=options.resolved_allow_unsigned(),
            cache_root_path=cache_root_path,
            scratch_root=scratch_root,
        )
    doc, _raw = fetch_manifest_by_digest(bases, ref, policy=policy, retry=retry)
    manifest_digest = ref
    layer_desc = manifest_single_layer(doc)
    skipped = SkippedReferrers()
    found, listing = _find_verified_signature_listing(
        bases,
        manifest_digest,
        policy=policy,
        retry=retry,
        trusted_keys=trusted_keys,
        scratch_root=scratch_root,
        skipped=skipped,
    )
    bundle_digest: str | None = None
    statement_predicate: dict | None = None
    warnings: list[str] = []
    if found is None:
        if not options.resolved_allow_unsigned():
            raise ArtifactUntrustedError(
                f"chtypes: no trusted signature for {repository}@{ref}"
                f"{skipped_detail(skipped.unreadable)}{listing.refused}"
            )
        if skipped.unread is not None:
            raise skipped.unread
        warnings.append(C.TEXT_WARNING_UNSIGNED + listing.refused)
    else:
        verified, bundle_digest, _referrer_digest = found
        if verified.statement.predicate_type != predicate_type:
            raise ArtifactCorruptError(
                f"signed predicateType was "
                f"{signed_value('predicateType', verified.statement.predicate_type)}, want "
                f"{predicate_type!r}"
            )
        layer_hex = parse_digest(layer_desc.digest)
        if layer_hex not in verified.statement.subject_sha256:
            raise ArtifactCorruptError("signed subject digest did not match the fetched layer")
        statement_predicate = verified.statement.predicate

    dest_dir = cache_root_path / "fetched-signed"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = str(dest_dir / parse_digest(layer_desc.digest))
    fetch_blob_to_path(
        bases, layer_desc, dest_path, policy=policy, retry=retry, max_bytes=C.MAX_UNPACKED_BYTES
    )
    return {
        "path": dest_path,
        "statement": statement_predicate,
        "digests": {
            "manifest": manifest_digest,
            "layer": layer_desc.digest,
            "bundle": bundle_digest,
        },
        "warnings": warnings,
    }


def _fetch_goldens(
    bases: Sequence[Address],
    subject: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    trusted_keys: tuple[TrustedKey, ...],
    allow_unsigned: bool,
    cache_root_path: Path,
    scratch_root: Path,
) -> dict:
    """`fetch_signed` for the goldens predicate type: the highest-revision
    verified goldens referrer of the platform manifest `subject`.

    Every candidate is verified on its own (its blob against its descriptor,
    its own signature referrer, the statement's subject against the blob
    digest, the predicateType). A candidate that fails is skipped: never
    chosen, never a tie. If none verifies, the first failure's error is
    raised. A VERIFIED candidate whose `revision` is unusable is not skipped:
    it could be the newest document, and quietly choosing an older set is the
    stale pick this rule exists to prevent.

    A candidate with a bundle that verified is never an unsigned one: when the
    bundle is not about this document and no other candidate verifies, the call
    is CORRUPT, whatever the order and whatever the call allows."""
    listed = discover_referrers(bases, subject, C.GOLDENS_ARTIFACT_TYPE, policy=policy, retry=retry)
    if not listed:
        raise ArtifactUnpublishedError(f"chtypes: no goldens referrer for {subject}")

    verified: list[GoldensCandidate] = []
    unsigned: list[tuple[str, str, str]] = []  # (manifest digest, blob digest, scratch path)
    first_failure: Exception | None = None
    mismatch: ArtifactCorruptError | None = None  # a bundle verified, over something else
    seen: set[str] = set()
    tmp_dir = tempfile.mkdtemp(dir=str(scratch_root))
    try:
        for referrer in listed:
            if referrer.digest in seen:
                continue
            seen.add(referrer.digest)
            try:
                doc, _raw = fetch_manifest_by_digest(
                    bases, referrer.digest, policy=policy, retry=retry
                )
                blob_desc = manifest_single_layer(doc)
                if blob_desc.size > C.GOLDENS_MAX_BYTES:
                    raise ArtifactCorruptError(
                        f"goldens blob {blob_desc.digest}'s descriptor names {blob_desc.size} "
                        f"bytes, over the {C.GOLDENS_MAX_BYTES}-byte cap"
                    )
                blob_path = os.path.join(tmp_dir, parse_digest(blob_desc.digest))
                fetch_blob_to_path(
                    bases,
                    blob_desc,
                    blob_path,
                    policy=policy,
                    retry=retry,
                    max_bytes=C.GOLDENS_MAX_BYTES,
                )
            except CallEndedError:
                raise
            except (TransportError, FetchError) as e:
                first_failure = first_failure or e
                continue
            found = _verify_goldens_signature(
                bases,
                referrer.digest,
                blob_desc.digest,
                policy=policy,
                retry=retry,
                trusted_keys=trusted_keys,
                scratch_root=scratch_root,
            )
            if isinstance(found, ArtifactCorruptError):
                mismatch = mismatch or found
                continue
            if found is None:
                unsigned.append((referrer.digest, blob_desc.digest, blob_path))
                first_failure = first_failure or ArtifactUntrustedError(
                    f"chtypes: no goldens signature of {referrer.digest} verifies "
                    "under a trusted key"
                )
                continue
            verified_bundle, bundle_digest = found
            revision = statement_revision(verified_bundle.payload)
            verified.append(
                GoldensCandidate(
                    manifest=referrer.digest,
                    blob=blob_desc.digest,
                    revision=revision,
                    path=blob_path,
                    predicate=verified_bundle.statement.predicate,
                    signed_by=verified_bundle.signed_by,
                    bundle=bundle_digest,
                )
            )

        statement: dict | None
        bundle_out: str | None
        if verified:
            best = select_goldens(verified)
            manifest_digest, blob_digest, blob_path = best.manifest, best.blob, best.path
            statement, bundle_out = best.predicate, best.bundle
        elif mismatch is not None:
            raise mismatch
        elif allow_unsigned and len(unsigned) == 1:
            manifest_digest, blob_digest, blob_path = unsigned[0]
            statement, bundle_out = None, None
        elif allow_unsigned and len(unsigned) > 1:
            raise ArtifactCorruptError(
                f"{len(unsigned)} unsigned goldens documents of {subject}: no signature to "
                "read a revision from, so none can be chosen"
            )
        elif first_failure is not None:
            raise first_failure
        else:
            raise ArtifactUntrustedError(
                f"chtypes: no goldens referrer of {subject} verifies under a trusted key"
            )

        dest_dir = cache_root_path / "fetched-signed"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = str(dest_dir / parse_digest(blob_digest))
        os.replace(blob_path, dest_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return {
        "path": dest_path,
        "statement": statement,
        "digests": {"manifest": manifest_digest, "layer": blob_digest, "bundle": bundle_out},
        "warnings": [] if verified else [C.TEXT_WARNING_UNSIGNED],
    }


def _verify_goldens_signature(
    bases: Sequence[Address],
    goldens_manifest_digest: str,
    blob_digest: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    trusted_keys: tuple[TrustedKey, ...],
    scratch_root: Path,
):
    """The first signature referrer of one goldens manifest that verifies
    under a trusted key AND whose statement is a goldens statement about
    `blob_digest`. Returns `(VerifiedBundle, bundle blob digest)`; `None`
    when no bundle verifies at all; or the first `ArtifactCorruptError` a
    bundle that did verify produced, for the caller to skip this candidate
    with. A referrer that cannot be fetched, or whose bundle is not one this
    fetcher reads, is skipped; a `410 Gone` ends the search."""
    failure: ArtifactCorruptError | None = None
    referrers = discover_referrers(
        bases, goldens_manifest_digest, C.MEDIA_TYPE_BUNDLE, policy=policy, retry=retry
    )
    for ref in referrers:
        tmp_dir = tempfile.mkdtemp(dir=str(scratch_root))
        try:
            referrer_doc, _raw = fetch_manifest_by_digest(
                bases, ref.digest, policy=policy, retry=retry
            )
            bundle_desc = manifest_single_layer(
                referrer_doc, expected_media_type=C.MEDIA_TYPE_BUNDLE
            )
            bundle_path = os.path.join(tmp_dir, "bundle.json")
            fetch_blob_to_path(
                bases,
                bundle_desc,
                bundle_path,
                policy=policy,
                retry=retry,
                max_bytes=C.BUNDLE_MAX_BYTES,
                described=False,
            )
            with open(bundle_path, "rb") as f:
                bundle_bytes = f.read()
        except CallEndedError:
            raise
        except UnreadableDocumentError:
            policy.call.warn(_unread_signature(ref.digest, goldens_manifest_digest))
            continue
        except (TransportError, FetchError):
            continue
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        try:
            verified = check_bundle_bytes(bundle_bytes, trusted_keys)
        except ArtifactCorruptError as e:
            failure = failure or e
            continue
        if not isinstance(verified, VerifiedBundle):
            continue
        if verified.statement.predicate_type != C.PREDICATE_TYPE_GOLDENS:
            failure = failure or ArtifactCorruptError(
                f"signed predicateType was "
                f"{signed_value('predicateType', verified.statement.predicate_type)}, want "
                f"{C.PREDICATE_TYPE_GOLDENS!r}"
            )
            continue
        if parse_digest(blob_digest) not in verified.statement.subject_sha256:
            failure = failure or ArtifactCorruptError(
                "signed subject digest did not match the goldens blob"
            )
            continue
        return verified, bundle_desc.digest
    return failure
