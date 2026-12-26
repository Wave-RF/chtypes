"""Build-level revocation (docs/guides/fetch-v1.md, "Build-level revocation";
public issue #625).

A revocation is a signed referrer of a platform manifest, read from the listing
its signature lookup reads; one that verifies refuses the build with
`CHTYPES_ARTIFACT_REVOKED` and is stored in the build's cache entry, and one that
does not is ignored with one warning. A 410 whose body's
`errors[0].detail.revoked` is an object is the same code (`_retired.revoked_410`,
`_http.gone_error`). A status that cannot be read fails open with one warning, or
in strict mode is the transport's error. Generation 2 only (`Channel.revocation`):
the v1 contract has none of it.

Four paths check, each with its own budget:

* an install reads its revocation candidates from the trust listing it already
  made (`_ensure._ensure_floating`), under the retry table;
* `--frozen` reads one listing, warm or cold, under the retry table;
* a build already installed and used without a download (a registry open,
  preload, an ensure that finds it installed) is checked by a check that calls with
  one question share (`check_installed_once`), with one attempt per base, no backoff,
  and one deadline (`REVOCATION_CHECK_S`) for the whole check; the process keeps the
  answer of one that completed, and a verified revocation;
* `--lock` refuses a revoked build on every platform it pins.

The functions here take what they need in a `Context` rather than an `Options`
(which lives in `_ensure`, and imports this module). A function that can fail
after it has warned appends to the `warnings` list it is given, so a caller that
catches the failure still has them.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from chtypes._advisory import Advisory, Revocation
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._checked import Address
from chtypes._ocifetch._dsse import (
    TrustedKey,
    UnreadableBundle,
    check_bundle_bytes,
)
from chtypes._ocifetch._errors import (
    ArtifactCorruptError,
    ArtifactRevokedError,
    FetchError,
    RepeatedKeyError,
    SourceForbiddenError,
    SourceIncompatibleError,
    SourceUnauthorizedError,
    SourceUnreachableError,
    UnreadableDocumentError,
)
from chtypes._ocifetch._http import (
    CallState,
    FetchPolicy,
    ForbiddenHttpError,
    GoneHttpError,
    OversizeHttpError,
    RetryPolicy,
    SourceRefusedError,
    TransportError,
    UnauthorizedHttpError,
    fetch_from_bases,
)
from chtypes._ocifetch._layout import _atomic_write
from chtypes._ocifetch._oci import (
    Descriptor,
    WrongBytesError,
    descriptor_of,
    fetch_referrer_manifest,
    parse_digest,
    verify_json_descriptor,
)
from chtypes._ocifetch._printed import options_repr, printable_digest, signed_value
from chtypes._ocifetch._referrers import ReferrerListing, read_listing
from chtypes._ocifetch._retired import sanitize
from chtypes._ocifetch._urls import printable_url
from chtypes.errors import UsageError

__all__ = [
    "Context",
    "Found",
    "Outcome",
    "Subject",
    "Unread",
    "already_unread",
    "check_candidates",
    "check_frozen_installed",
    "check_installed_once",
    "check_installed_stored",
    "check_listing",
    "check_stored",
    "outcome_of_listing",
    "revoked_text",
    "settle",
    "store_pending",
    "stored_revocation",
    "subject_of",
    "subject_of_statement",
    "verify_revocation",
    "write_revocation_record",
]

# The installed-build check's one deadline, in seconds: `REVOCATION_CHECK_S`; a
# module variable so a test can shorten it.
_check_deadline_s: float = C.REVOCATION_CHECK_S

# How long a check that ran into that deadline is remembered, in seconds, for the
# bases it asked; a module variable so a test can shorten it.
_check_retry_s: float = C.REVOCATION_RETRY_S


@dataclass(frozen=True)
class Context:
    """What the checks read of a call's options: whether the contract has
    revocation at all, the bases and transport, the trust, the override and strict
    mode, offline, and the searched roots: the user cache, the only place a record
    is written, then the system directories, in the order a lookup reads them."""

    enabled: bool
    bases: tuple[Address, ...] = field(repr=False)
    policy: FetchPolicy
    retry: RetryPolicy
    trusted_keys: tuple[TrustedKey, ...] = field(repr=False)
    allow_revoked: bool
    require_check: bool
    offline: bool
    roots: tuple[Path, ...]

    __repr__ = options_repr

    @property
    def cache_root(self) -> Path:
        return self.roots[0]


@dataclass(frozen=True)
class Subject:
    """The build a check concerns: its own digests, its signed predicate, and its
    installed entry (`dir`) when it has one, `writable` when that entry is in the
    user cache.

    `predicate` is None for a build this call takes unsigned. Its two digests are
    then all that is known of it: nobody this call trusts signed the document that
    names its version and build, so a revocation is never compared with that."""

    manifest: str
    layer: str
    predicate: dict | None
    platform: str
    request: str
    dir: Path | None
    writable: bool


@dataclass(frozen=True)
class Found:
    """One verified revocation: the bundle, for the stored record, and what it
    says."""

    bundle: bytes
    rev: Revocation


@dataclass(frozen=True)
class Unread:
    """Why a status could not be read: the cause's text, and the code strict mode
    gives it (`unauthorized`, `forbidden`, `incompatible` or `unreachable`)."""

    text: str
    kind: str


@dataclass
class Outcome:
    """What one check learned: a verified revocation, the warnings for the
    candidates it ignored, and, when it could not read the status, why. `late` is
    that it ran into its deadline, and `said` what its requests warned of
    (`CallState`)."""

    verified: Found | None = None
    warnings: list[str] | None = None
    unread: Unread | None = None
    late: bool = False
    said: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.warnings is None:
            self.warnings = []


def _under(root: Path, path: Path) -> bool:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    return str(rel) != "."


def subject_of(ctx: Context, res) -> Subject:  # noqa: ANN001 - a _ensure.Resolved
    """The subject an installed build's `Resolved` names. It is an unsigned one
    unless the signer `res` names is in this call's trust list: a call that uses an
    untrusted entry reports no signer, and `chtypes verify` reports the signer the
    record names, whoever that is."""
    directory = Path(res.dir) if res.dir else None
    trusted = any(key.keyid == res.signed_by for key in ctx.trusted_keys)
    return Subject(
        manifest=res.digests["manifest"],
        layer=res.digests["layer"],
        predicate=res.predicate if trusted else None,
        platform=res.platform,
        request=res.request,
        dir=directory,
        writable=directory is not None and _under(ctx.cache_root, directory),
    )


def subject_of_statement(
    predicate: dict | None, manifest: str, layer: str, platform: str, request: str
) -> Subject:
    """The subject of a build not yet installed: the signed statement verified
    for it, or None when none was (`Subject.predicate`)."""
    return Subject(
        manifest=manifest,
        layer=layer,
        predicate=predicate,
        platform=platform,
        request=request,
        dir=None,
        writable=False,
    )


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def verify_revocation(
    body: bytes, keys: tuple[TrustedKey, ...], sub: Subject
) -> tuple[Revocation | None, str]:
    """Check one revocation bundle against `sub` (the guide's five rules): the
    signature under `keys`, the statement and predicate types, the subject and
    manifest, the build's identity, and the advisory's shape. For a build taken
    unsigned the layer and the manifest are the identity: the members that name it
    must still be there, each of its type. It returns the Revocation, or None and
    why it does not verify. A signed payload that is not JSON is ignored too. One
    that repeats a key is not: `RepeatedKeyError`, whatever the call would otherwise
    answer (docs/guides/fetch-v1.md §4)."""
    try:
        verified = check_bundle_bytes(body, keys)
    except RepeatedKeyError:
        raise
    except ArtifactCorruptError as exc:
        return None, str(exc)
    if isinstance(verified, UnreadableBundle):
        return None, "its bundle could not be read"
    if verified is None:
        return None, "no signature verifies under a trusted key"
    st = verified.statement
    if st.statement_type != C.STATEMENT_TYPE:
        return None, (
            f"statement _type is {signed_value('_type', st.statement_type)}, "
            f"expected {C.STATEMENT_TYPE!r}"
        )
    if st.predicate_type != C.PREDICATE_TYPE_REVOCATION:
        return None, (
            f"predicateType is {signed_value('predicateType', st.predicate_type)}, "
            f"expected {C.PREDICATE_TYPE_REVOCATION!r}"
        )
    if parse_digest(sub.layer) not in st.subject_sha256:
        return None, f"no subject digest is the build's layer {sub.layer}"
    pred = st.predicate
    manifest = pred.get("manifest")
    if manifest != sub.manifest:
        return None, (
            f"predicate manifest is {signed_value('manifest', manifest)}, "
            f"not the build's {sub.manifest}"
        )
    abi = _as_int(pred.get("abi"))
    if abi is None:
        return None, "predicate abi is not an integer"
    if sub.predicate is not None and abi != _as_int(sub.predicate.get("abi")):
        return None, (
            f"predicate abi is {signed_value('abi', abi)}, "
            f"not the build's {signed_value('abi', sub.predicate.get('abi'))}"
        )
    identity: dict[str, str] = {}
    for name in ("abi_fingerprint", "os", "arch", "clickhouse_version", "build"):
        value = pred.get(name)
        if not isinstance(value, str):
            return None, f"predicate {name} is not a string"
        if sub.predicate is not None and value != sub.predicate.get(name):
            return None, (
                f"predicate {name} is {signed_value(name, value)}, "
                f"not the build's {signed_value(name, sub.predicate.get(name))}"
            )
        identity[name] = value
    advisory = pred.get("advisory")
    advisory = advisory if isinstance(advisory, dict) else {}
    adv_id, adv_url = advisory.get("id"), advisory.get("url")
    if not isinstance(adv_id, str) or not adv_id or not isinstance(adv_url, str) or not adv_url:
        return None, "predicate advisory does not name an id and a URL"
    strs: dict[str, str] = {}
    for name in ("class", "summary", "superseded_by", "revoked_at"):
        value = pred.get(name)
        if not isinstance(value, str):
            return None, f"predicate {name} is not a string"
        strs[name] = value
    return (
        Revocation(
            signed=True,
            manifest=sub.manifest,
            advisories=(
                Advisory(
                    id=sanitize(adv_id),
                    url=sanitize(adv_url),
                    class_=sanitize(strs["class"]),
                    summary=sanitize(strs["summary"]),
                    build=sanitize(identity["build"]),
                    superseded_by=sanitize(strs["superseded_by"]),
                    revoked_at=sanitize(strs["revoked_at"]),
                ),
            ),
            _version=sanitize(identity["clickhouse_version"]),
        ),
        "",
    )


def revoked_text(sub: Subject, rev: Revocation) -> str:
    """The guide's message for a verified revocation: `<version> <platform> build
    <build> (manifest <digest>) is revoked: <id> <url> (<class>); superseded by
    build <superseded_by>: <summary>`, a part whose field is empty left out. The
    version and the build are the ones the revocation signs."""
    a = rev.advisories[0]
    msg = (
        f"{rev._version} {sub.platform} build {a.build} (manifest {sub.manifest}) "
        f"is revoked: {a.id} {a.url}"
    )
    if a.class_:
        msg += f" ({a.class_})"
    if a.superseded_by:
        msg += f"; superseded by build {a.superseded_by}"
    if a.summary:
        msg += f": {a.summary}"
    return msg


_NOT_CHECKED = "revocation status not checked for manifest"


def already_unread(warnings: Sequence[str], manifest: str) -> bool:
    """Whether `warnings` says already that `manifest`'s status was not checked."""
    start = f"chtypes: {_NOT_CHECKED} {manifest} "
    return any(w.startswith(start) for w in warnings)


def _not_checked_text(ctx: Context, sub: Subject, cause: str) -> str:
    """The guide's fail-open warning, without the `chtypes: ` every warning starts
    with: `revocation status not checked for manifest <digest> (bases: <base>,
    <base>): <cause>`."""
    shown = ", ".join(printable_url(b) for b in ctx.bases)
    return f"{_NOT_CHECKED} {sub.manifest} (bases: {shown}): {cause}"


def _unread_of(exc: BaseException, text: str | None = None) -> Unread:
    kind = "unreachable"
    if isinstance(exc, SourceRefusedError):
        kind = "incompatible"
    elif isinstance(exc, (UnauthorizedHttpError, SourceUnauthorizedError)):
        kind = "unauthorized"
    elif isinstance(exc, (ForbiddenHttpError, SourceForbiddenError)):
        kind = "forbidden"
    return Unread(text if text is not None else str(exc), kind)


def write_revocation_record(directory: Path, bundle: bytes) -> None:
    """Store a verified revocation's bundle, byte for byte, in an installed
    build's entry: a temporary file, then a rename."""
    dest = directory / C.CACHE_REVOCATION_RECORD
    try:
        if dest.read_bytes() == bundle:
            return
    except OSError:
        pass
    _atomic_write(dest, bundle)


def store_pending(ctx: Context, res, pending: Found | None) -> None:  # noqa: ANN001
    """Store the revocation an override let a call install past, in the entry it
    installed."""
    if pending is not None and res is not None and res.dir and _under(ctx.cache_root, res.dir):
        try:
            write_revocation_record(Path(res.dir), pending.bundle)
        except OSError:
            pass  # a read-only cache still refuses, for this call and process


def settle(ctx: Context, sub: Subject, out: Outcome, warnings: list[str], *, store: bool) -> None:
    """Turn an outcome into the call's answer: a verified revocation is stored in
    an installed, writable entry (unless `store` is false) and refuses the build,
    or with the override becomes one warning; an unread status is one warning, or
    in strict mode the transport's error."""
    warnings.extend(out.warnings or [])
    if out.verified is not None:
        if store and sub.writable and sub.dir is not None:
            try:
                write_revocation_record(sub.dir, out.verified.bundle)
            except OSError:
                pass  # a read-only cache still refuses, for this call and process
        text = revoked_text(sub, out.verified.rev)
        if ctx.allow_revoked:
            warnings.append("chtypes: allowing a revoked build: " + text)
            return
        raise ArtifactRevokedError(f"chtypes: {text}", revocation=out.verified.rev)
    if out.unread is not None:
        text = _not_checked_text(ctx, sub, out.unread.text)
        if ctx.require_check:
            if out.unread.kind == "unauthorized":
                raise SourceUnauthorizedError(f"chtypes: {text}")
            if out.unread.kind == "forbidden":
                raise SourceForbiddenError(f"chtypes: {text}")
            if out.unread.kind == "incompatible":
                raise SourceIncompatibleError(f"chtypes: {text}")
            raise SourceUnreachableError(f"chtypes: {text}")
        warnings.append("chtypes: " + text)


def stored_revocation(ctx: Context, sub: Subject, warnings: list[str]) -> Found | None:
    """The stored revocation of `sub`, or None: the one place every stored record is
    read. `revocation.json` is looked for at the build's manifest in its own entry,
    then in every other searched root in order, so a revocation known in one root
    holds for the build wherever it answers from. The first that verifies is the
    answer, and one that does not is a warning.

    A record whose signed statement repeats a key is `ArtifactCorruptError`.

    Each is verified against `sub`, the build that would answer, never against the
    `verified.json` beside it: that record may be any writer's."""
    unpacked = [root / C.CACHE_UNPACKED_DIR / parse_digest(sub.manifest) for root in ctx.roots]
    entries = [sub.dir, *unpacked] if sub.dir is not None else unpacked
    for entry in dict.fromkeys(entries):
        path = entry / C.CACHE_REVOCATION_RECORD
        try:
            body = path.read_bytes()
        except OSError:
            continue
        rev, reason = _judged(ctx, body, sub, f"record {path}")
        if rev is not None:
            return Found(body, rev)
        warnings.append(
            f"chtypes: revocation record {path} for manifest {sub.manifest} "
            f"does not verify and is ignored: {reason}"
        )
    return None


def _judged(ctx: Context, body: bytes, sub: Subject, name: str) -> tuple[Revocation | None, str]:
    """`verify_revocation`, with the error of a statement no call goes past naming
    the revocation, by where it was read."""
    try:
        return verify_revocation(body, ctx.trusted_keys, sub)
    except RepeatedKeyError as exc:
        text = str(exc)
    raise ArtifactCorruptError(f"chtypes: revocation {name} for manifest {sub.manifest}: {text}")


def check_stored(ctx: Context, sub: Subject, warnings: list[str]) -> bool:
    """Read `sub`'s stored revocation (`stored_revocation`): one that verifies
    decides the call (True, or the refusal raised). With none, the call goes on
    (False)."""
    found = stored_revocation(ctx, sub, warnings)
    if found is None:
        return False
    settle(ctx, sub, Outcome(verified=found), warnings, store=False)
    return True


def check_installed_stored(ctx: Context, res, warnings: list[str]) -> None:  # noqa: ANN001
    """The check every call that answers from the cache with no request makes
    (`--offline`, `--frozen --offline`): the stored record."""
    if not ctx.enabled or res is None:
        return
    check_stored(ctx, subject_of(ctx, res), warnings)


def _fetch_candidate(
    ctx: Context, cand: Descriptor, *, policy: FetchPolicy, retry: RetryPolicy
) -> bytes:
    """A revocation referrer's bundle bytes: its manifest by digest, checked
    against the listing's descriptor, then its one layer, at most
    `BUNDLE_MAX_BYTES`, checked against its own descriptor. A base that refuses
    either with a 401 or a 403 is passed over for the next, as a signature's is."""
    policy = replace(policy, past_refusal=True)
    doc, raw = fetch_referrer_manifest(ctx.bases, cand.digest, policy=policy, retry=retry)
    verify_json_descriptor(raw, cand, what=f"referrer manifest {cand.digest}")
    layers = doc.get("layers")
    if not isinstance(layers, list) or len(layers) != 1 or not isinstance(layers[0], dict):
        raise ArtifactCorruptError(
            f"referrer manifest {cand.digest} carries "
            f"{len(layers) if isinstance(layers, list) else 'no'} layers, expected exactly 1"
        )
    layer_desc = descriptor_of(layers[0])
    parse_digest(layer_desc.digest)
    resp = fetch_from_bases(
        ctx.bases,
        f"/blobs/{layer_desc.digest}",
        mode="digest",
        accept=None,
        max_bytes=C.BUNDLE_MAX_BYTES,
        policy=policy,
        retry=retry,
    )
    verify_json_descriptor(resp.body, layer_desc, what=f"referrer blob {layer_desc.digest}")
    return resp.body


def check_candidates(
    ctx: Context,
    cands: Sequence[Descriptor],
    sub: Subject,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
) -> Outcome:
    """Fetch and verify each revocation candidate in turn; the first that
    verifies is the answer. A 410 is raised (`GoneHttpError`), and so is the
    `ArtifactCorruptError` of a signed statement that repeats a key. One whose name
    in the listing is no digest is not asked for. One served as other bytes than the
    listing names, or as more than its cap, was not read: the status is unread."""
    out = Outcome()
    for cand in cands:
        name = printable_digest(cand.digest)
        body, rev, reason = b"", None, ""
        try:
            body = _fetch_candidate(ctx, cand, policy=policy, retry=retry)
        except GoneHttpError:
            raise
        except UnreadableDocumentError as exc:
            reason = f"its manifest could not be read: {str(exc).rpartition(': ')[2]}"
        except (WrongBytesError, OversizeHttpError) as exc:
            out.unread = _unread_of(exc, f"revocation {name} could not be read: {exc}")
            continue
        except ArtifactCorruptError as exc:
            reason = str(exc)
        except (TransportError, FetchError) as exc:
            out.unread = _unread_of(exc, f"revocation {name} could not be read: {exc}")
            continue
        if not reason:
            rev, reason = _judged(ctx, body, sub, name)
        if rev is None:
            out.warnings.append(
                f"chtypes: revocation {name} for manifest {sub.manifest} "
                f"does not verify and is ignored: {reason}"
            )
            continue
        out.verified = Found(bundle=body, rev=rev)
        return out
    return out


def check_listing(
    ctx: Context, sub: Subject, *, policy: FetchPolicy, retry: RetryPolicy
) -> Outcome:
    """One network check of `sub`: its listing, then its candidates. A listing that this
    package does not read, or does not ask for through the proxy that is set, is an
    unread status that says so, as one that no server answers is."""
    try:
        listing = read_listing(ctx.bases, sub.manifest, policy=policy, retry=retry)
    except SourceRefusedError as exc:
        return Outcome(unread=_unread_of(exc))
    return outcome_of_listing(ctx, listing, sub, policy=policy, retry=retry)


def outcome_of_listing(
    ctx: Context,
    listing: ReferrerListing,
    sub: Subject,
    *,
    policy: FetchPolicy,
    retry: RetryPolicy,
) -> Outcome:
    """`check_listing` over a listing already read, as an install has it. The status
    is unread when no listing names a signature, and when a base asked before the one
    that decided gave no listing: nobody knows what that one lists. A verified
    revocation is the answer whatever was skipped."""
    skipped = ", ".join(printable_url(b) for b in listing.skipped)
    failure = listing.failure
    if not listing.found:
        if failure is None:
            return Outcome(unread=Unread("the listing names no signature", "unreachable"))
        text = f"{skipped} could not be asked for its listing: {failure}"
        return Outcome(unread=_unread_of(failure, text))
    out = check_candidates(ctx, listing.revocations, sub, policy=policy, retry=retry)
    if failure is not None and out.verified is None and out.unread is None:
        text = str(failure)
        if listing.decided not in listing.skipped:
            decided = printable_url(listing.decided)
            text = (
                f"{skipped} gave no listing, and {decided}, asked after it, shows no valid "
                f"revocation; try again, take {skipped} out of the list, or put {decided} "
                f"first: {text}"
            )
        out.unread = _unread_of(failure, text)
    return out


def check_frozen_installed(ctx: Context, res, warnings: list[str]) -> None:  # noqa: ANN001
    """`--frozen`'s check of the build installed under its pin: the stored record,
    then one listing under the retry table."""
    if not ctx.enabled:
        return
    sub = subject_of(ctx, res)
    if check_stored(ctx, sub, warnings):
        return
    out = check_listing(ctx, sub, policy=ctx.policy, retry=ctx.retry)
    settle(ctx, sub, out, warnings, store=True)


class _Key:
    """What a check's answer is kept under: one SHA-256 over all it depends on. The
    parts are not kept, and neither they nor the digest are ever printed."""

    __slots__ = ("_digest",)

    def __init__(self, *parts: object) -> None:
        self._digest = hashlib.sha256(json.dumps(parts).encode()).digest()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Key) and other._digest == self._digest

    def __hash__(self) -> int:
        return hash(self._digest)

    def __repr__(self) -> str:
        return "<the key of a revocation check>"


class _MemoEntry:
    """One check: running until `done`, then its outcome, or the error that is every
    waiting call's own. It is late once `ends` has passed."""

    __slots__ = ("done", "ends", "error", "out")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.ends = time.monotonic() + _check_deadline_s
        self.out: Outcome | None = None
        self.error: GoneHttpError | ArtifactCorruptError | UsageError | None = None


_memo_lock = threading.Lock()

# The checks that run and those that completed, by `_build_key`; and by `_bases_key`,
# for a list of bases whose check ran into its deadline, the `time.monotonic()` until
# which only a call that requires the check asks them.
_memo: dict[object, _MemoEntry | float] = {}


def _in_a_forked_child() -> None:
    """A fork copies the entries of checks whose threads it does not copy, and maybe
    the lock as another thread held it: the child starts with nothing kept."""
    global _memo_lock
    _memo_lock = threading.Lock()
    _memo.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_in_a_forked_child)


def _fact(predicate: dict, name: str) -> object:
    value = predicate.get(name)
    if value is None or isinstance(value, (str, int, float)):
        return value
    return [type(value).__name__]  # equal to no revocation's, whatever it holds


def _texts(ctx: Context) -> list[str]:
    return [base.text for base in ctx.bases]


def _build_key(ctx: Context, sub: Subject) -> _Key:
    """Every input the answer of a check depends on (docs/guides/fetch-v1.md, "What a
    process keeps of a check"). The repository is part of each base."""
    facts = None
    if sub.predicate is not None:
        names = ("abi", "abi_fingerprint", "os", "arch", "clickhouse_version", "build")
        facts = [_fact(sub.predicate, name) for name in names]
    keys = [[key.keyid, key.algorithm, key.public_key.hex()] for key in ctx.trusted_keys]
    return _Key(
        "build", sub.manifest, sub.layer, facts, _texts(ctx), keys, ctx.policy.token or None
    )


def _bases_key(ctx: Context) -> _Key:
    return _Key("bases", _texts(ctx), ctx.policy.token or None)


def _check_by(ctx: Context, sub: Subject, deadline: float) -> Outcome:
    """One network check under the installed-build check's budget: one attempt
    per request, no backoff, one deadline for the whole. Passing the deadline is
    an unread status."""
    policy = replace(ctx.policy, deadline=deadline)
    retry = replace(ctx.retry, attempts=1)
    out = check_listing(ctx, sub, policy=policy, retry=retry)
    if out.verified is None and out.unread is not None and time.monotonic() >= deadline:
        out.unread = Unread(f"{_passed_its_deadline()}: {out.unread.text}", out.unread.kind)
        out.late = True
    return out


def _passed_its_deadline() -> str:
    return f"the check passed its {_check_deadline_s:g}s deadline"


def _end(
    ctx: Context,
    key: _Key,
    entry: _MemoEntry,
    out: Outcome | None,
    error: GoneHttpError | ArtifactCorruptError | UsageError | None = None,
    *,
    crashed: bool = False,
) -> None:
    """End `entry`'s check for every call that waits for it, once: whoever comes
    second changes nothing. Only a check that completed is kept, and a verified
    revocation is, whatever else could not be read. One that ran into its deadline is
    remembered for its bases, and any other that ended by itself ends that."""
    with _memo_lock:
        if entry.done.is_set():
            return
        entry.out, entry.error = out, error
        answered = out is not None and (out.unread is None or out.verified is not None)
        if not answered and _memo.get(key) is entry:
            del _memo[key]
        if out is not None and out.late:
            _memo[_bases_key(ctx)] = time.monotonic() + _check_retry_s
        elif not crashed:
            _memo.pop(_bases_key(ctx), None)
        entry.done.set()


def _crash(ctx: Context, key: _Key, entry: _MemoEntry, exc: BaseException) -> None:
    """End a check that failed by itself. The text names the exception's class alone:
    its own text may hold what a server sent."""
    text = f"the check itself failed ({type(exc).__name__})"
    _end(ctx, key, entry, Outcome(unread=Unread(text, "unreachable")), crashed=True)


def _run_check(ctx: Context, sub: Subject, key: _Key, entry: _MemoEntry) -> None:
    """The check, on a thread that is no call's own, so what ends a call leaves the
    check to the others."""
    call = CallState()
    out, error = None, None
    try:
        out = _check_by(replace(ctx, policy=replace(ctx.policy, call=call)), sub, entry.ends)
        out.said = tuple(call.warnings)
    except (GoneHttpError, ArtifactCorruptError, UsageError) as exc:
        error = exc  # a signature that cannot be checked at all is no unread status
    except BaseException as exc:  # noqa: BLE001 - nothing may leave a call waiting
        _crash(ctx, key, entry, exc)
        return
    _end(ctx, key, entry, out, error)


# How long past its deadline a check may take to say so itself. After that the first
# call that waits ends it for all: a step no limit reaches, such as a read from a file
# system that hangs, holds the check's thread and no call.
_LATE_S = 0.5


def check_installed_once(ctx: Context, res, warnings: list[str]) -> None:  # noqa: ANN001
    """The installed-build check of `res`, whose record the caller has just read: the
    stored record, then, unless offline, the kept answer of a completed check, or one
    check, with one attempt per base, no backoff and one deadline. Calls with equal
    keys at the same time share one check, and each settles its answer by its own
    options: a check that could not be completed is a warning for each, or in strict
    mode its refusal, and is not kept. While a check of the same bases, with the same
    token or none, that ran into its deadline is remembered, a call without strict mode
    goes on with the warning and no request.

    Raises the refusal, or in strict mode the transport's error; a 410 is raised as
    `GoneHttpError`, a signed statement that repeats a key as
    `ArtifactCorruptError`, and signatures this installation cannot check as the
    `UsageError`, for every call that waited."""
    if not ctx.enabled or res is None:
        return
    sub = subject_of(ctx, res)
    if check_stored(ctx, sub, warnings) or ctx.offline:
        return
    key, bases = _build_key(ctx, sub), _bases_key(ctx)
    mine = _MemoEntry()
    entry, waited = None, True
    try:
        with _memo_lock:
            entry = _memo.get(key)
            if entry is None and (
                ctx.require_check or time.monotonic() >= _memo.get(bases, float("-inf"))
            ):
                entry = _memo[key] = mine
            elif entry is not None:
                waited = not entry.done.is_set()
        if entry is mine:
            threading.Thread(
                target=_run_check, args=(ctx, sub, key, mine), name="chtypes check", daemon=True
            ).start()
    except Exception as exc:  # noqa: BLE001 - no thread can be started
        _crash(ctx, key, mine, exc)
    except BaseException as exc:  # this call was interrupted; others may wait already
        _crash(ctx, key, mine, exc)
        raise
    if entry is None:
        text = (
            f"a check of these servers ran into its deadline less than {_check_retry_s:g}s ago, "
            f"and they are not asked again yet"
        )
        settle(ctx, sub, Outcome(unread=Unread(text, "unreachable")), warnings, store=True)
        return
    if not entry.done.wait(max(0.0, entry.ends + _LATE_S - time.monotonic())):
        late = Outcome(unread=Unread(_passed_its_deadline(), "unreachable"), late=True)
        _end(ctx, key, entry, late)
    if entry.error is not None:
        raise entry.error
    out = entry.out
    assert out is not None
    for text in out.said if waited else ():
        ctx.policy.call.warn(text)
    # A kept answer has no more to say of the revocations its check ignored.
    settle(ctx, sub, out if waited else Outcome(verified=out.verified), warnings, store=True)
