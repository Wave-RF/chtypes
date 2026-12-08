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

import hashlib
import json
import os
import platform as _platform_module
import re
import shutil
import tempfile
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from chtypes._advisory import Revocation
from chtypes._ocifetch import _channel
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch import _entrypolicy as _entry
from chtypes._ocifetch import _revocation as _rev
from chtypes._ocifetch._dsse import (
    TrustedKey,
    env_trusted_keys,
    verify_bundle,
)
from chtypes._ocifetch._errors import (
    ArtifactCorruptError,
    ArtifactMissingError,
    ArtifactPinnedError,
    ArtifactRevokedError,
    ArtifactUnpublishedError,
    ArtifactUntrustedError,
    FetchError,
    SourceForbiddenError,
    SourceRetiredError,
    SourceUnauthorizedError,
    SourceUnreachableError,
)
from chtypes._ocifetch._faults import probe_roots, unwritable
from chtypes._ocifetch._goldens import GoldensCandidate, select_goldens, statement_revision
from chtypes._ocifetch._http import (
    Clock,
    FetchPolicy,
    ForbiddenHttpError,
    GoneHttpError,
    NotFoundHttpError,
    OversizeHttpError,
    RetiredHttpError,
    RetryPolicy,
    RevokedHttpError,
    TransportError,
    UnauthorizedHttpError,
    UnreachableHttpError,
)
from chtypes._ocifetch._layout import (
    VerifiedRecord,
    list_verified_records,
    read_verified_record,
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
    copy_blob_verified,
    fetch_blob_bytes,
    fetch_blob_to_path,
    fetch_manifest_by_digest,
    fetch_manifest_by_tag,
    manifest_config_descriptor,
    manifest_layer_descriptor,
    manifest_single_layer,
    parse_digest,
    resolve_platform_manifest,
    spelling_components,
    validate_spelling,
    verify_body_matches_digest,
    verify_json_descriptor,
    version_within_request,
)
from chtypes._ocifetch._referrers import ReferrerListing, discover_referrers, read_listing
from chtypes._ocifetch._unpack import unpack_tar_zst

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
    "reset_revocation_memo_for_tests",
    "resolve_installed",
    "verify_installed",
    "with_notes",
]


@dataclass(frozen=True)
class Request:
    """A floating or exact version spelling: `26.8`, `26.8.15` or
    `26.8.15.10` (constants: `spelling.regex`)."""

    spelling: str

    def __post_init__(self) -> None:
        validate_spelling(self.spelling)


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
    bases: tuple[str, ...] = ()
    cache_dir: str | os.PathLike[str] | None = None
    # Read-only directories searched after the cache. None keeps the default
    # list (constants: cache.system_dirs); an empty tuple searches none.
    system_dirs: tuple[str | os.PathLike[str], ...] | None = None
    token: str | None = None
    trusted_keys: tuple[TrustedKey, ...] | None = None
    allow_unsigned: bool = False
    # Offline mode is on when this is set OR CHTYPES_OFFLINE=1; neither turns
    # the other off (public issue #528).
    offline: bool = False
    frozen: bool = False
    lock_path: str | os.PathLike[str] | None = None
    lock_write: bool = False
    update: bool = False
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
        env = os.environ.get(C.ENV_BASES_NAME)
        if env:
            bases = tuple(b.strip() for b in env.split(C.BASE_SEPARATOR) if b.strip())
            if bases:
                return bases
        return channel.bases

    def resolved_trusted_keys(self) -> tuple[TrustedKey, ...]:
        channel = _channel.active()
        if not channel.overridable:
            return _channel.trusted_keys(channel)
        if self.trusted_keys is not None:
            return self.trusted_keys
        return env_trusted_keys() or _channel.trusted_keys(channel)

    def resolved_allow_unsigned(self) -> bool:
        return _channel.active().overridable and self.allow_unsigned

    def entry_policy(self) -> _entry.EntryPolicy:
        """This call's trust policy over installed entries (`_entrypolicy`)."""
        return _entry.EntryPolicy(
            trusted_keyids=frozenset(k.keyid for k in self.resolved_trusted_keys()),
            allow_unsigned=self.resolved_allow_unsigned(),
        )

    def pinned_entry_policy(self) -> _entry.EntryPolicy:
        """`entry_policy` for a frozen or locked install. A lock pins a signed
        bundle, so the unsigned allowance never applies to one: a pinned bundle
        that does not verify under the call's trust list is refused, and so is
        an installed entry of the pin whose recorded signer the call does not
        trust."""
        return replace(self.entry_policy(), allow_unsigned=False)

    def resolved_platform(self) -> str:
        return self.platform or detect_host_platform()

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
            bases=self.resolved_bases(),
            policy=FetchPolicy(token=self.token, clock=self.clock),
            retry=self.retry,
            trusted_keys=self.resolved_trusted_keys(),
            allow_revoked=self.resolved_allow_revoked(),
            require_check=self.require_revocation_check,
            offline=self.resolved_offline(),
            cache_root=search_roots(self.cache_dir, self.system_dirs)[0],
        )


@dataclass(frozen=True)
class Resolved:
    """What a successful fetch or cache hit returns (the seam's one output shape)."""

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
        raise ValueError(f"chtypes: unknown platform {platform_key!r}")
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


def _admit(policy: _entry.EntryPolicy, resolved: Resolved) -> Resolved | None:
    """Applies the call's policy to `resolved`, a result made from an installed
    entry's record. A trusted entry's result is returned as it is. An entry
    served only because the call allows unsigned artifacts names no signer and
    carries the unsigned warning, once. A refused entry gives None."""
    standing = policy.standing(resolved.signed_by)
    if standing == _entry.TRUSTED:
        return resolved
    if standing == _entry.UNVERIFIED:
        return replace(
            resolved, signed_by="", warnings=_entry.with_unsigned_warning(resolved.warnings)
        )
    return None


def _admitted(policy: _entry.EntryPolicy, resolved: Resolved) -> Resolved:
    """`_admit` for an entry the caller has already found its policy serves."""
    out = _admit(policy, resolved)
    if out is None:
        raise ArtifactUntrustedError(
            f"chtypes: the installed entry for manifest {resolved.digests['manifest']} is not "
            "one this call's trust policy serves"
        )
    return out


def _check_predicate_matches_request(predicate: dict, platform_key: str, spelling: str) -> None:
    spec = _platform_spec(platform_key)
    want_abi = _channel.abi()  # 2 on the dev channel (rule r6)
    if predicate.get("abi") != want_abi:
        raise ArtifactCorruptError(
            f"signed predicate abi={predicate.get('abi')!r}, want {want_abi}"
        )
    if predicate.get("os") != spec["os"] or predicate.get("arch") != spec["architecture"]:
        raise ArtifactCorruptError(
            f"signed predicate platform {predicate.get('os')}-{predicate.get('arch')} "
            f"disagreed with requested {platform_key!r}"
        )
    version = predicate.get("clickhouse_version")
    if not isinstance(version, str) or not version_within_request(version, spelling):
        raise ArtifactCorruptError(
            f"signed predicate version {version!r} does not lie within requested {spelling!r}"
        )
    for name in ("build", "library", "library_sha256"):
        if not isinstance(predicate.get(name), str):
            raise ArtifactCorruptError(f"signed predicate missing string field {name!r}")
    if not isinstance(predicate.get("library_bytes"), int):
        raise ArtifactCorruptError("signed predicate missing integer field 'library_bytes'")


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
    policy: _entry.EntryPolicy,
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

    Under the dev channel only an install of its own fingerprint counts
    (`_channel.visible`): a newer build of another fingerprint, installed by
    another dev SDK, is never kept over this one's own.

    Only an entry the call's trust policy serves counts (`_entrypolicy`): one
    it refuses is never kept over the registry's build.
    """
    if not re.match(C.SPELLING_REGEX, request_spelling):
        return None
    new_version = predicate.get("clickhouse_version")
    new_build = predicate.get("build")
    new_key = _version_key(new_version)
    if new_key is None or not isinstance(new_build, str):
        return None
    best: tuple[Path, VerifiedRecord] | None = None
    best_key: tuple[tuple[int, ...], str] | None = None
    for dir_, record in list_verified_records(roots):
        if record.platform != platform_key:
            continue
        if not _channel.visible(record.predicate):
            continue  # another fingerprint's build (_channel.visible): never kept over this one's
        if not version_within_request(record.version, request_spelling):
            continue
        if not policy.serves(record.signed_by):
            continue
        version_key = _version_key(record.version)
        if version_key is None:
            continue
        # build is a fixed-width UTC string: lexicographic == chronological.
        key = (version_key, record.build)
        if key <= (new_key, new_build):
            continue
        if best_key is None or key > best_key:
            best, best_key = (dir_, record), key
    if best is None:
        return None
    dir_, record = best
    warning = (
        f"monotonic warning: an already-installed build ({record.version}/"
        f"{record.build}) within {request_spelling} is newer than the one just "
        f"resolved ({new_version}/{new_build})"
    )
    return dir_, record, warning


def _tmp_dir_under(root: Path, subdir: str) -> str:
    """A temp directory on the SAME filesystem as `root` / `subdir`, so
    the final install is a same-filesystem `os.replace` (never a copy)."""
    parent = root / subdir
    parent.mkdir(parents=True, exist_ok=True)
    return tempfile.mkdtemp(dir=str(parent), prefix=".tmp-")


def _find_verified_signature(
    bases: Sequence[str],
    manifest_digest: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    trusted_keys: tuple[TrustedKey, ...],
    scratch_root: Path,
):
    """`_find_verified_signature_listing` without the listing."""
    return _find_verified_signature_listing(
        bases,
        manifest_digest,
        policy=policy,
        retry=retry,
        trusted_keys=trusted_keys,
        scratch_root=scratch_root,
    )[0]


def _find_verified_signature_listing(
    bases: Sequence[str],
    manifest_digest: str,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
    trusted_keys: tuple[TrustedKey, ...],
    scratch_root: Path,
) -> tuple[tuple | None, ReferrerListing]:
    """Try every referrer bundle of `manifest_digest` until one verifies.

    Returns what was found (or None) and the listing it read, whose revocation
    candidates an install, a lock and a cold `--frozen` fetch check at no extra
    listing request (`_revocation.py`).

    Tolerates a malformed or wrongly-typed referrer and moves to the next —
    PLAN §3.2's "multiple-referrers-one-valid" and "hint-names-unknown-key-
    but-valid" cases both depend on one bad or irrelevant referrer never
    stopping the search for a good one. Returns `None`, never raises, when
    nothing verifies and every failure was merely "didn't verify" or a
    transport hiccup; the caller then decides whether that is UNTRUSTED or
    an allow-unsigned fallback.

    A referrer whose bundle is itself STRUCTURALLY broken (bad base64, no
    envelope, a duplicate JSON key — `_dsse.verify_bundle`'s own
    `ArtifactCorruptError`) is not "try the next one" territory per that
    function's docstring: it is the same bundle either way, so that error
    propagates immediately rather than being swallowed into a misleading
    UNTRUSTED verdict (`statement-duplicate-key` expects
    `CHTYPES_ARTIFACT_CORRUPT`, not `CHTYPES_ARTIFACT_UNTRUSTED`).
    """
    listing = read_listing(bases, manifest_digest, policy=policy, retry=retry)
    for ref in listing.signatures:
        try:
            referrer_doc, _raw = fetch_manifest_by_digest(
                bases, ref.digest, policy=policy, retry=retry
            )
            blob_desc = manifest_single_layer(referrer_doc, expected_media_type=C.MEDIA_TYPE_BUNDLE)
        except (ArtifactCorruptError, GoneHttpError):
            raise
        except (TransportError, FetchError):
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
            )
            with open(bundle_path, "rb") as f:
                bundle_json = json.loads(f.read())
            verified = verify_bundle(bundle_json, trusted_keys)
        except (ArtifactCorruptError, GoneHttpError):
            raise
        except (TransportError, FetchError, json.JSONDecodeError):
            continue
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if verified is not None:
            return (verified, blob_desc.digest, ref.digest), listing
    return None, listing


def _scratch_root(cache_root_path: Path) -> Path:
    p = cache_root_path / "tmp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _unpack_and_install(
    *,
    cache_root_path: Path,
    scratch_root: Path,
    bases: Sequence[str],
    layer_desc: Descriptor,
    manifest_digest: str,
    layer_digest: str,
    bundle_digest: str | None,
    bundle_manifest_digest: str | None,
    index_digest: str | None,
    platform_key: str,
    predicate: dict,
    signed_by: str | None,
    policy: FetchPolicy,
    retry: RetryPolicy,
    entry_policy: _entry.EntryPolicy,
) -> Path:
    """Fetches the layer, checks it against `layer_desc` (the digest the signed
    statement covers), unpacks it and installs it. An entry already in place
    is kept only when the call's trust policy accepts it as what this call
    installs: under a verified signature (`signed_by`), an entry whose recorded
    signer the call trusts; without one, any entry. Every other entry is
    replaced."""

    def keep(existing: VerifiedRecord) -> bool:
        return signed_by is None or entry_policy.standing(existing.signed_by) == _entry.TRUSTED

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
        unpack_dest = os.path.join(tmp_dir, "unpacked")
        unpack_tar_zst(
            layer_path,
            unpack_dest,
            library_name=predicate["library"],
            library_sha256=predicate["library_sha256"],
            library_bytes=predicate["library_bytes"],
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
        return write_verified_install(
            cache_root_path, manifest_digest, record, unpacked_tmp_dir=unpack_dest, keep=keep
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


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
    bases: Sequence[str],
    policy: FetchPolicy,
    retry: RetryPolicy,
    trusted_keys: tuple[TrustedKey, ...],
    scratch_root: Path,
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
        plat = m.get("platform") or {}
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
        manifest_digest = m["digest"]
        other_manifest_doc, _raw = fetch_manifest_by_digest(
            bases, manifest_digest, policy=policy, retry=retry
        )
        layer_desc = manifest_layer_descriptor(other_manifest_doc)
        found, listing = _find_verified_signature_listing(
            bases,
            manifest_digest,
            policy=policy,
            retry=retry,
            trusted_keys=trusted_keys,
            scratch_root=scratch_root,
        )
        if found is None:
            raise ArtifactUntrustedError(
                f"chtypes: --lock: no trusted signature for {request_spelling} ({key})"
            )
        verified, bundle_digest, _referrer_digest = found
        statement = verified.statement
        if statement.predicate_type != C.PREDICATE_TYPE_ARTIFACT:
            raise ArtifactCorruptError(
                f"--lock: {key}'s signed predicateType was {statement.predicate_type!r}, want "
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
            out = _rev.check_candidates(
                rev_ctx, listing.revocations, sub, policy=policy, retry=retry
            )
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
    bases: Sequence[str],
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
            rev_ctx=options.revocation_context(),
            warnings=warnings,
        )
    _write_lock_pin(options, lock, request.spelling, platform_key, resolved, extra_pins=extra_pins)
    return warnings


def _check_used_installed(ctx: _rev.Context, resolved: Resolved) -> Resolved:
    """The installed-build revocation check of a build an ensure answers with no
    download; its warnings join the result's."""
    warnings: list[str] = []
    _rev.check_installed_once(ctx, resolved, warnings)
    return replace(resolved, warnings=(*resolved.warnings, *warnings)) if warnings else resolved


def _ensure_floating(
    request: Request, platform_key: str, options: Options, lock: Lock | None
) -> Resolved:
    bases = options.resolved_bases()
    policy = FetchPolicy(token=options.token, clock=options.clock)
    retry = options.retry
    roots = search_roots(options.cache_dir, options.system_dirs)
    cache_root_path = roots[0]
    scratch_root = _scratch_root(cache_root_path)
    rev_ctx = options.revocation_context()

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

    index_doc, index_bytes, index_digest, alias_absent = fetch_manifest_by_tag(
        bases,
        request.spelling,
        policy=policy,
        retry=retry,
        alias=_channel.alias_tag(request.spelling),
    )
    platform_desc = resolve_platform_manifest(index_doc, platform_key)
    manifest_hex = parse_digest(platform_desc.digest)

    entry_policy = options.entry_policy()
    existing_dir = unpacked_dir_for(cache_root_path, manifest_hex)
    existing_record = read_verified_record(existing_dir)
    if existing_record is not None and existing_record.platform != platform_key:
        existing_record = None

    def _serve_installed(record: VerifiedRecord, carried: Sequence[str]) -> Resolved:
        # An install of another fingerprint's build, reached through the tag
        # because the registry has none at this SDK's own, is never reported
        # installed (public issue #578): refused before the cache is touched.
        _channel.ahead_of_registry(
            alias_absent,
            record.predicate,
            cached_own_build=lambda: _cached_own_build(
                roots, platform_key, request.spelling, entry_policy
            ),
        )
        # A NEWER build within the request, installed beside it, is still the
        # answer ("monotonic-warning", docs/guides/fetch-v1.md §9).
        newer = _newer_installed(
            roots,
            platform_key,
            {"clickhouse_version": record.version, "build": record.build},
            request.spelling,
            entry_policy,
        )
        if newer is not None:
            newer_dir, newer_record, warning = newer
            resolved = _record_to_resolved(
                newer_dir,
                newer_record,
                request_spelling=request.spelling,
                already_installed=True,
                source="cache",
                warnings=(*carried, warning),
            )
        else:
            resolved = _record_to_resolved(
                existing_dir,
                record,
                request_spelling=request.spelling,
                already_installed=True,
                source="cache",
                warnings=carried,
            )
        resolved = _admitted(entry_policy, resolved)
        # A build used without a download is checked for a revocation, at most
        # once per process (docs/guides/fetch-v1.md, "Build-level revocation").
        resolved = _check_used_installed(rev_ctx, resolved)
        return _finish(resolved)

    # Installed counts only for an entry whose recorded signer the call's own
    # trust list holds (`_entrypolicy`). Any other entry counts as not
    # installed: its signature is looked for below, as on a first install.
    if (
        existing_record is not None
        and entry_policy.standing(existing_record.signed_by) == _entry.TRUSTED
    ):
        return _serve_installed(existing_record, ())

    manifest_doc, _manifest_bytes = fetch_manifest_by_digest(
        bases, platform_desc.digest, policy=policy, retry=retry
    )
    layer_desc = manifest_layer_descriptor(manifest_doc)

    trusted_keys = options.resolved_trusted_keys()
    found, listing = _find_verified_signature_listing(
        bases,
        platform_desc.digest,
        policy=policy,
        retry=retry,
        trusted_keys=trusted_keys,
        scratch_root=scratch_root,
    )

    warnings: list[str] = []
    if found is None:
        if not options.resolved_allow_unsigned():
            raise ArtifactUntrustedError(
                f"chtypes: no trusted signature for {request.spelling} ({platform_key})"
                + _channel.untrusted_hint()
            )
        warnings.append(C.WARNING_UNSIGNED)
        # No signature verified and the call allows unsigned artifacts: the
        # entry already installed is served as it is, with the unsigned
        # warning. With a verified signature the build is installed again
        # below, from a layer checked against the signed subject, and replaces
        # that entry: a signer is recorded only for content checked in this call.
        if existing_record is not None:
            return _serve_installed(existing_record, warnings)
        config_desc = manifest_config_descriptor(manifest_doc)
        if config_desc is None:
            raise ArtifactCorruptError(
                "no trusted signature and no config blob to identify the library"
            )
        config_bytes = fetch_blob_bytes(
            bases, config_desc.digest, policy=policy, retry=retry, max_bytes=C.MANIFEST_MAX_BYTES
        )
        predicate = json.loads(config_bytes)
        signed_by = None
        bundle_digest = None
        bundle_manifest_digest = None
    else:
        verified, bundle_digest, bundle_manifest_digest = found
        statement = verified.statement
        if statement.predicate_type != C.PREDICATE_TYPE_ARTIFACT:
            raise ArtifactCorruptError(
                f"signed predicateType was {statement.predicate_type!r}, want "
                f"{C.PREDICATE_TYPE_ARTIFACT!r}"
            )
        layer_hex = parse_digest(layer_desc.digest)
        if layer_hex not in statement.subject_sha256:
            raise ArtifactCorruptError("signed subject digest did not match the manifest's layer")
        predicate = statement.predicate
        signed_by = verified.signed_by

    _check_predicate_matches_request(predicate, platform_key, request.spelling)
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
    # installed, and its revocation stored beside it.
    pending: _rev.Found | None = None
    if rev_ctx.enabled and found is not None:
        sub = _rev.subject_of_statement(
            predicate, platform_desc.digest, layer_desc.digest, platform_key, request.spelling
        )
        out = _rev.check_candidates(rev_ctx, listing.revocations, sub, policy=policy, retry=retry)
        _rev.settle(rev_ctx, sub, out, warnings, store=False)
        pending = out.verified

    newer = _newer_installed(roots, platform_key, predicate, request.spelling, entry_policy)
    if newer is not None:
        newer_dir, newer_record, warning = newer
        resolved = _record_to_resolved(
            newer_dir,
            newer_record,
            request_spelling=request.spelling,
            already_installed=True,
            source="cache",
            warnings=(*warnings, warning),
        )
        resolved = _admitted(entry_policy, resolved)
        resolved = _check_used_installed(rev_ctx, resolved)
        return _finish(resolved)

    dest_dir = _unpack_and_install(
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
        policy=policy,
        retry=retry,
        entry_policy=entry_policy,
    )
    record = read_verified_record(dest_dir)
    assert record is not None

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

    resolved = _admitted(
        entry_policy,
        _record_to_resolved(
            dest_dir,
            record,
            request_spelling=request.spelling,
            already_installed=False,
            source=bases[0] if bases else "cache",
            warnings=warnings,
        ),
    )
    _rev.store_pending(rev_ctx, resolved, pending)
    return _finish(resolved)


def _installed_by_pin(
    request: Request, platform_key: str, options: Options, pin: LockPin
) -> Resolved | None:
    return _lookup_by_pin(request, platform_key, options, pin)[0]


def _lookup_by_pin(
    request: Request, platform_key: str, options: Options, pin: LockPin
) -> tuple[Resolved | None, bool, _entry.PassedOver]:
    """The installed build a lock pin names, with no network: an unpacked
    directory named by the pinned manifest digest, in the cache or a system
    directory, whose `verified.json` is for this platform and records exactly
    the pinned manifest, layer and bundle digests (public issues #414, #487),
    and which the call's trust policy serves (`_entrypolicy`). `None` when no
    installed build matches; the flag is true when a record exists under the
    pinned manifest but disagrees with the pin; the last value names the
    entries matching the pin that the policy refused."""
    roots = search_roots(options.cache_dir, options.system_dirs)
    manifest_hex = parse_digest(pin.manifest)
    entry_policy = options.pinned_entry_policy()
    mismatch = False
    over = _entry.PassedOver()
    for root in roots:
        udir = unpacked_dir_for(root, manifest_hex)
        record = read_verified_record(udir)
        if record is None:
            continue
        if (
            record.platform == platform_key
            and record.manifest == pin.manifest
            and record.layer == pin.layer
            and record.bundle == pin.bundle
        ):
            resolved = _admit(
                entry_policy,
                _record_to_resolved(
                    udir,
                    record,
                    request_spelling=request.spelling,
                    already_installed=True,
                    source=_source_for_dir(udir, roots),
                ),
            )
            if resolved is None:
                over.note(record.signed_by)
                continue
            return resolved, False, over
        mismatch = True
    return None, mismatch, over


def _resolve_frozen_offline(
    request: Request, platform_key: str, options: Options, lock: Lock | None
) -> Resolved:
    """`--frozen --offline`: verify the installed build against the lock with
    zero network. No lock entry for the request, or an installed record that
    does not match the pin, is `CHTYPES_ARTIFACT_PINNED`; a pinned build that
    is not installed is `CHTYPES_ARTIFACT_MISSING`."""
    if lock is None:
        raise ArtifactPinnedError("chtypes: --frozen requires a lock file; none was given")
    pin = lock.pin_for(request.spelling, platform_key)
    if pin is None:
        raise ArtifactPinnedError(
            f"chtypes: --frozen: no pin for {request.spelling!r} ({platform_key}) in the lock"
        )
    roots = search_roots(options.cache_dir, options.system_dirs)
    warnings = probe_roots(roots, options.resolved_strict())
    installed, mismatch, over = _lookup_by_pin(request, platform_key, options, pin)
    if installed is None:
        if over:
            raise over.error(request.spelling, platform_key)
        if mismatch:
            raise ArtifactPinnedError(
                f"chtypes: --frozen --offline: the installed build for {request.spelling} "
                f"({platform_key}) does not match the lock's pin {pin.manifest}"
            )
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
    if lock is None:
        raise ArtifactPinnedError("chtypes: --frozen requires a lock file; none was given")
    pin = lock.pin_for(request.spelling, platform_key)
    if pin is None:
        raise ArtifactPinnedError(
            f"chtypes: --frozen: no pin for {request.spelling!r} ({platform_key}) in the lock"
        )
    bases = options.resolved_bases()
    policy = FetchPolicy(token=options.token, clock=options.clock)
    retry = options.retry
    roots = search_roots(options.cache_dir, options.system_dirs)
    cache_root_path = roots[0]
    scratch_root = _scratch_root(cache_root_path)

    rev_ctx = options.revocation_context()
    installed = _installed_by_pin(request, platform_key, options, pin)
    if installed is not None:
        # Under generation 2, the one listing a warm --frozen fetch makes
        # (docs/guides/fetch-v1.md §6, "Build-level revocation").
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
        bases, pin.bundle, policy=policy, retry=retry, max_bytes=C.BUNDLE_MAX_BYTES
    )
    trusted_keys = options.resolved_trusted_keys()
    verified = verify_bundle(json.loads(bundle_bytes), trusted_keys)
    if verified is None:
        raise ArtifactUntrustedError(
            "chtypes: --frozen: the pinned bundle did not verify under a trusted key"
        )
    predicate = verified.statement.predicate
    _check_predicate_matches_request(predicate, platform_key, request.spelling)
    if predicate.get("clickhouse_version") != pin.version or predicate.get("build") != pin.build:
        raise ArtifactPinnedError(
            "chtypes: --frozen: the signed predicate's version/build disagreed with the lock"
        )
    layer_hex = parse_digest(layer_desc.digest)
    if layer_hex not in verified.statement.subject_sha256:
        raise ArtifactCorruptError(
            "chtypes: --frozen: signed subject digest did not match the pinned layer"
        )

    # The bundle, then (generation 2) the one revocation listing, and only then
    # the layer, so a revoked pin is never downloaded.
    warnings: list[str] = []
    pending: _rev.Found | None = None
    if rev_ctx.enabled:
        sub = _rev.subject_of_statement(
            predicate, pin.manifest, pin.layer, platform_key, request.spelling
        )
        out = _rev.check_listing(rev_ctx, sub, policy=policy, retry=retry)
        _rev.settle(rev_ctx, sub, out, warnings, store=False)
        pending = out.verified

    dest_dir = _unpack_and_install(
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
        policy=policy,
        retry=retry,
        entry_policy=options.pinned_entry_policy(),
    )
    record = read_verified_record(dest_dir)
    assert record is not None
    resolved = _admitted(
        options.pinned_entry_policy(),
        _record_to_resolved(
            dest_dir,
            record,
            request_spelling=request.spelling,
            already_installed=False,
            source=bases[0] if bases else "cache",
            warnings=warnings,
        ),
    )
    _rev.store_pending(rev_ctx, resolved, pending)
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
    # The active contract first, the network above all: the dev channel refuses
    # every pinning request and names each override it ignores (rule r6).
    _channel.enforce(options)
    platform_key = options.resolved_platform()
    lock: Lock | None = None
    if options.lock_path is not None and os.path.exists(options.lock_path):
        lock = load_lock(options.lock_path)

    roots = search_roots(options.cache_dir, options.system_dirs)
    try:
        return _ensure(request, platform_key, options, lock, roots)
    except OSError as e:
        # A write the fetch layer needed that failed, under the cache: one
        # class in every mode, never a raw OSError (public issue #486).
        typed = unwritable(e, roots)
        if typed is None:
            raise
        raise typed from e


def _ensure(
    request: Request, platform_key: str, options: Options, lock: Lock | None, roots: Sequence[Path]
) -> Resolved:
    try:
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
    except TransportError as e:
        raise _translate_transport_error(e) from e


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
        if blob_path.name in skip:
            continue
        try:
            body = known.get(blob_path.name) if known is not None else None
            if body is None:
                if blob_path.stat().st_size > C.MANIFEST_MAX_BYTES:
                    continue
                body = blob_path.read_bytes()
            doc = json.loads(body)
        except (ValueError, OSError, UnicodeDecodeError):
            continue
        if not isinstance(doc, dict) or doc.get("mediaType") != C.MEDIA_TYPE_MANIFEST:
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
        manifest_doc = json.loads(manifest_bytes)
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
            candidate = verify_bundle(json.loads(bundle_bytes), trusted_keys)
        except (ValueError, OSError, FetchError):
            continue
        if candidate is not None:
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
        unpacked_dir = os.path.join(tmp_dir, "unpacked")
        unpack_tar_zst(
            verified_layer,
            unpacked_dir,
            library_name=predicate["library"],
            library_sha256=predicate["library_sha256"],
            library_bytes=predicate["library_bytes"],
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
        write_verified_install(
            cache_write_root, manifest_digest, record, unpacked_tmp_dir=unpacked_dir
        )
        return record
    except (ArtifactCorruptError, OSError):
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _verify_preseeded_entries(roots: Sequence[Path], trusted_keys: tuple[TrustedKey, ...]) -> None:
    """Scans every root's `index.json` for an entry with no `verified.json`
    anywhere yet, and verifies+unpacks it from that root's OWN local blobs,
    writing the result into `roots[0]` (the writable cache) regardless of
    which root — including a read-only system directory — the blobs came
    from. An entry that already has a record is passed over without reading
    a blob, and each root's signature referrers are read once, never by
    reading a candidate's layer (public issue #690)."""
    cache_write_root = roots[0]
    already_verified = {record.manifest for _dir, record in list_verified_records(roots)}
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
        for m in index_doc.get("manifests") or []:
            digest = m.get("digest")
            if not digest or digest in already_verified:
                continue
            candidates.append(digest)
            size = m.get("size")
            if isinstance(size, int) and not isinstance(size, bool):
                sizes[digest] = size
            try:
                manifest_hex = parse_digest(digest)
                manifest_bytes = (blobs_dir / manifest_hex).read_bytes()
                manifests_read[manifest_hex] = manifest_bytes
                layer = manifest_layer_descriptor(json.loads(manifest_bytes))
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
    roots: Sequence[Path],
    platform_key: str,
    request_spelling: str,
    policy: _entry.EntryPolicy,
) -> str | None:
    """The build id of the newest cached record of this SDK's OWN fingerprint
    that answers the request (`resolve_installed`'s filter, the call's trust
    policy included), "" when it names none, or None when the cache holds no
    such record (public issue #581)."""
    candidates = [
        record
        for _dir, record in list_verified_records(roots)
        if record.platform == platform_key
        and version_within_request(record.version, request_spelling)
        and _channel.visible(record.predicate)
        and policy.serves(record.signed_by)
    ]
    if not candidates:
        return None
    best = max(candidates, key=lambda r: (spelling_components(r.version), r.build))
    return best.build or ""


def resolve_installed(request: Request, platform: str, options: Options) -> Resolved | None:
    """Cache-only: never touches the network (docs/guides/fetch-v1.md "The seam").

    The source of truth is the immutable `unpacked/sha256/*/verified.json`
    records (PLAN §3.4), never `index.json` — a lost `index.json` race costs
    only `oras` interop, never correctness here. The ONE exception
    (docs/guides/fetch-v1.md §1/§6): a pre-seeded `index.json` entry with no
    `verified.json` of its own yet is verified-then-unpacked from local
    blobs before matching, so `--offline` still answers for a cache that
    was only ever pre-seeded (`oras copy --to-oci-layout`), never fetched.

    An entry the call's trust policy refuses is skipped, in every root
    (`_entrypolicy`). When nothing else answers and such an entry satisfied
    the request, this raises CHTYPES_ARTIFACT_UNTRUSTED, naming which kind of
    entry was not used; the entry itself is left as it is.
    """
    _channel.enforce(options)
    roots = search_roots(options.cache_dir, options.system_dirs)
    warnings = probe_roots(roots, options.resolved_strict())
    _verify_preseeded_entries(roots, options.resolved_trusted_keys())
    entry_policy = options.entry_policy()
    over = _entry.PassedOver()
    candidates = []
    for dir_path, record in list_verified_records(roots):
        if not (
            record.platform == platform
            and version_within_request(record.version, request.spelling)
            # Under the dev channel, only its own fingerprint's builds (_channel.visible).
            and _channel.visible(record.predicate)
        ):
            continue
        if not entry_policy.serves(record.signed_by):
            over.note(record.signed_by)
            continue
        candidates.append((dir_path, record))
    if not candidates:
        if over:
            raise over.error(request.spelling, platform)
        return None
    dir_path, record = max(
        candidates, key=lambda item: (spelling_components(item[1].version), item[1].build)
    )
    return _admitted(
        entry_policy,
        _record_to_resolved(
            dir_path,
            record,
            request_spelling=request.spelling,
            already_installed=True,
            source=_source_for_dir(dir_path, roots),
            warnings=warnings,
        ),
    )


def list_installed(options: Options) -> list[Resolved]:
    """Every verified install across the cache and the read-only system
    directories, cache-only (docs/guides/fetch-v1.md "The seam")."""
    _channel.enforce(options)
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
    _channel.enforce(options)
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
    """`result`, reporting the entry's stored revocation when it verifies."""
    try:
        body = (dir_path / C.CACHE_REVOCATION_RECORD).read_bytes()
    except OSError:
        return result
    resolved = _record_to_resolved(
        dir_path, record, request_spelling=record.version, already_installed=True, source="cache"
    )
    sub = _rev.subject_of(ctx, resolved)
    rev, _reason = _rev.verify_revocation(body, ctx.trusted_keys, sub)
    if rev is None:
        return result
    return replace(result, revocation=rev, detail=_rev.revoked_text(sub, rev))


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
    """The installed-build revocation check a registry makes after
    `resolve_installed` answers and before it loads the build
    (docs/guides/fetch-v1.md §9, `check_installed`): the stored record, then,
    unless offline, at most one check per build per process, one attempt per base
    and one 5 s deadline. Returns the warnings the open prints, or raises
    `CHTYPES_ARTIFACT_REVOKED`, or in strict mode the transport's error (the
    warnings gathered before a failure are on the error's `warnings`). Under the
    v1 contract it makes no revocation check.

    Before that, on every contract, it applies the call's trust policy to the
    entry's record (`_entrypolicy`): an entry the call refuses is
    CHTYPES_ARTIFACT_UNTRUSTED, and one served only because the call allows
    unsigned artifacts adds the unsigned warning. An entry whose record cannot
    be read is left to the load that follows."""
    ctx = options.revocation_context()
    warnings: list[str] = []
    record = read_verified_record(Path(resolved.dir))
    if record is not None:
        standing = options.entry_policy().standing(record.signed_by)
        if standing == _entry.REFUSED:
            raise _entry.refused_entry_error(record.signed_by, resolved.dir)
        if standing == _entry.UNVERIFIED:
            warnings.append(C.WARNING_UNSIGNED)
    try:
        _rev.check_installed_once(ctx, resolved, warnings)
    except TransportError as e:
        err: FetchError = _translate_transport_error(e)
        err.warnings = tuple(warnings)  # type: ignore[attr-defined]
        raise err from e
    except FetchError as e:
        e.warnings = tuple(warnings)  # type: ignore[attr-defined]
        raise
    except OSError as e:
        typed = unwritable(e, search_roots(options.cache_dir, options.system_dirs))
        if typed is None:
            raise
        raise typed from e
    return warnings


def reset_revocation_memo_for_tests() -> None:
    """Forget every kept revocation outcome, as a new process would. A conformance
    runner calls it before every case. Raises outside a test run."""
    _rev.reset_memo_for_tests()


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
    OWN digest or tag to fetch directly — fixtures are pinned by digest with
    no tag fallback ever tried (§7.7).

    Returns `{"path": <verified layer bytes on disk>, "statement": <predicate
    dict, or None under allow-unsigned>, "digests": {"manifest", "layer",
    "bundle"}}`. Never dlopens or interprets the content — that is for the
    caller.
    """
    _channel.enforce(options)
    try:
        return _fetch_signed_impl(repository, ref, predicate_type, options)
    except TransportError as e:
        raise _translate_transport_error(e) from e


def _fetch_signed_impl(repository: str, ref: str, predicate_type: str, options: Options) -> dict:
    bases = tuple(b.rstrip("/") + repository for b in options.resolved_bases())
    policy = FetchPolicy(token=options.token, clock=options.clock)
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
    if ref.startswith("sha256:"):
        doc, _raw = fetch_manifest_by_digest(bases, ref, policy=policy, retry=retry)
        manifest_digest = ref
    else:
        doc, _raw, manifest_digest, _alias_absent = fetch_manifest_by_tag(
            bases, ref, policy=policy, retry=retry
        )

    layer_desc = manifest_single_layer(doc)
    found = _find_verified_signature(
        bases,
        manifest_digest,
        policy=policy,
        retry=retry,
        trusted_keys=trusted_keys,
        scratch_root=scratch_root,
    )
    bundle_digest: str | None = None
    statement_predicate: dict | None = None
    if found is None:
        if not options.resolved_allow_unsigned():
            raise ArtifactUntrustedError(f"chtypes: no trusted signature for {repository}@{ref}")
    else:
        verified, bundle_digest, _referrer_digest = found
        if verified.statement.predicate_type != predicate_type:
            raise ArtifactCorruptError(
                f"signed predicateType was {verified.statement.predicate_type!r}, want "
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
    }


def _fetch_goldens(
    bases: Sequence[str],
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
    stale pick this rule exists to prevent."""
    if not subject.startswith("sha256:"):
        raise ArtifactCorruptError(
            f"a goldens fetch names a platform manifest by digest, not {subject!r}"
        )
    listed = discover_referrers(bases, subject, C.GOLDENS_ARTIFACT_TYPE, policy=policy, retry=retry)
    if not listed:
        raise ArtifactUnpublishedError(f"chtypes: no goldens referrer for {subject}")

    verified: list[GoldensCandidate] = []
    unsigned: list[tuple[str, str, str]] = []  # (manifest digest, blob digest, scratch path)
    first_failure: Exception | None = None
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
                blob_path = os.path.join(tmp_dir, parse_digest(blob_desc.digest))
                fetch_blob_to_path(
                    bases,
                    blob_desc,
                    blob_path,
                    policy=policy,
                    retry=retry,
                    max_bytes=C.MAX_UNPACKED_BYTES,
                )
            except GoneHttpError:
                raise
            except (TransportError, FetchError) as e:
                first_failure = first_failure or e
                continue
            unsigned.append((referrer.digest, blob_desc.digest, blob_path))
            found = _verify_goldens_signature(
                bases,
                referrer.digest,
                blob_desc.digest,
                policy=policy,
                retry=retry,
                trusted_keys=trusted_keys,
                scratch_root=scratch_root,
            )
            if isinstance(found, Exception):
                first_failure = first_failure or found
                continue
            if found is None:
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
    }


def _verify_goldens_signature(
    bases: Sequence[str],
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
    bundle that did verify (or could not be parsed) produced, for the caller
    to skip this candidate with."""
    failure: Exception | None = None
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
            )
            with open(bundle_path, "rb") as f:
                bundle_json = json.loads(f.read())
            verified = verify_bundle(bundle_json, trusted_keys)
        except ArtifactCorruptError as e:
            failure = failure or e
            continue
        except GoneHttpError:
            raise
        except (TransportError, FetchError, json.JSONDecodeError):
            continue
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if verified is None:
            continue
        if verified.statement.predicate_type != C.PREDICATE_TYPE_GOLDENS:
            failure = failure or ArtifactCorruptError(
                f"signed predicateType was {verified.statement.predicate_type!r}, want "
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
