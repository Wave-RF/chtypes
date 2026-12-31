"""`Registry`: from a version request to a loaded `Library`
(docs/reference/bindings-v1.md section 6).

The sequence of `for_version(request)`:

1. the registry's memo: a request opened before returns the same `Library`, for
   the registry's life (a line request never moves mid-process);
2. `resolve_installed`, never the network;
3. on a miss, `ensure` when autofetch is on (it may use the network), else
   `ArtifactMissingError` naming the request and the platform. An installed build
   this registry's trust list does not cover is a miss too when autofetch is on,
   else `ArtifactUntrustedError`;
4. the adapter, `Resolved -> (path, predicate)`, which passes the predicate
   exactly as the fetch layer returned it;
5. loader steps 1 to 7, once per image.

Construction opens nothing. The binding orders and matches no versions itself:
which installed build a floating request means, and the spelling rules, are the
fetch layer's.

Opens of different requests never wait for each other's fetch (public issue
#491): the registry's lock guards its memo and the attempts in progress, and is
never held across steps 2 to 5. Concurrent opens of one request share one
attempt, and so one fetch, and each gets that attempt's `Library` or its error;
a failed attempt is never remembered, so the next open starts a new one. An
attempt whose own open was interrupted (Ctrl-C) has no answer: the opens that
waited make another.
`fetch(request)` installs a build without opening it, and shares that same one
fetch with a concurrent open (public issue #492).

Every build a registry opens or fetches is held by this process until it exits
(the fetch layer's `hold`, docs/guides/fetch-v1.md section 1), so `chtypes
prune` never removes it meanwhile (public issue #494).
"""

from __future__ import annotations

import os
import sys
import threading
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import _setup, errors
from ._ocifetch import (
    Options,
    Request,
    Resolved,
    check_installed,
    ensure,
    list_installed,
    resolve_installed,
)
from ._ocifetch import _channel as _fetch_channel
from ._ocifetch import _constants as _fetch_constants
from ._ocifetch._dsse import TrustedKey as _TrustedKey
from ._ocifetch._ensure import detect_host_platform, missing_notes, with_notes
from ._ocifetch._entrypolicy import EntryNotUsedError
from ._ocifetch._errors import FetchError
from ._ocifetch._hold import VANISHED, hold, removed_while_held
from ._ocifetch._layout import resolve_cache_root, search_roots
from ._ocifetch._oci import version_within_request
from ._ocifetch._printed import options_repr
from ._ocifetch._trust import trusted_keys_from_entries
from ._printed import printed
from .library import Library, open_image

__all__ = ["FetchOptions", "Registry", "Resolved", "cache_root", "search_dirs"]

_TRUTHY = ("1", "true", "yes", "on")

_FETCH_CLASSES: dict[str, type[errors.ArtifactError]] = {
    errors.CODE_ARTIFACT_MISSING: errors.ArtifactMissingError,
    errors.CODE_ARTIFACT_UNTRUSTED: errors.ArtifactUntrustedError,
    errors.CODE_ARTIFACT_CORRUPT: errors.ArtifactCorruptError,
    errors.CODE_ARTIFACT_PINNED: errors.ArtifactPinnedError,
    errors.CODE_ARTIFACT_UNPUBLISHED: errors.ArtifactUnpublishedError,
    errors.CODE_SOURCE_UNREACHABLE: errors.SourceUnreachableError,
    errors.CODE_SOURCE_UNAUTHORIZED: errors.SourceUnauthorizedError,
    errors.CODE_SOURCE_FORBIDDEN: errors.SourceForbiddenError,
    errors.CODE_SOURCE_INCOMPATIBLE: errors.SourceIncompatibleError,
    errors.CODE_CACHE_UNUSABLE: errors.CacheUnusableError,
    errors.CODE_SOURCE_RETIRED: errors.SourceRetiredError,
    errors.CODE_ARTIFACT_REVOKED: errors.ArtifactRevokedError,
}


@dataclass(frozen=True)
class FetchOptions:
    """Everything the fetch layer configures that a caller may set: the bases to
    read, the cache directory, the read-only system directories searched after
    it (`None` keeps the default list, an empty sequence searches none), trust,
    offline and frozen modes, and the lock.

    The test hooks of the fetch layer (its clock, retry policy and
    pre-rename callback) are deliberately not here. A field left at its default
    falls back to the fetch layer's own defaults and environment
    (`CHTYPES_CACHE`, `CHTYPES_DOWNLOAD_TOKEN`).

    The version decides the channel. A development version, 2.0.0.devN
    (spec/abi-v2/docs.md, rules r5 and r6), fetches only from the staging dev
    channel and trusts only its key: `bases`, `trusted_keys` and `allow_unsigned`,
    and the variables of the same settings, are ignored, each with one warning, and
    `frozen`, `lock_path`, `lock_write` and `update` are refused before any network
    call, as a `UsageError`. A released version honors the fields. A `cache_dir` (or
    `CHTYPES_CACHE`) is used through the channel's subroot: `v2-dev` for a
    development version, `v2` for a released one.

    Printed, it shows of `token` only that it is set, `bases` without user
    information, query or fragment, and of `trusted_keys` only how many there are.
    `dataclasses.asdict` and `vars` return all three as they were given.
    """

    bases: Sequence[str] = field(default=(), repr=False)
    cache_dir: str | os.PathLike[str] | None = None
    system_dirs: Sequence[str | os.PathLike[str]] | None = None
    # The download token. None reads CHTYPES_DOWNLOAD_TOKEN, where an empty value is
    # none; an empty string means no token, and the variable is not read.
    token: str | None = field(default=None, repr=False)
    # Public keys, each `[<algorithm>:]<hex>`: the raw key in hex, with the name of its
    # algorithm (`Ed25519`, 32 bytes, or `MLDSA65-Ed25519-SHA512`, 1984) or, without
    # one, of the channel's. The key id is derived (sha256-first16hex). A list REPLACES
    # the default trust, and a call that uses one says so in one line on stderr. An
    # entry that is no such key, or is of another algorithm than the channel's, is a
    # UsageError.
    trusted_keys: Sequence[str] | None = field(default=None, repr=False)
    # Off unless set: no environment variable allows an unsigned build on any channel
    # (CHTYPES_ALLOW_UNSIGNED is named, once, and ignored).
    allow_unsigned: bool | None = None
    # Offline reads the cache only and makes no request. It is on when this is
    # set OR CHTYPES_OFFLINE=1; neither turns the other off (public issue #528).
    offline: bool = False
    frozen: bool = False
    lock_path: str | os.PathLike[str] | None = None
    lock_write: bool = False
    update: bool = False
    # Strict mode (public issue #486): every fault of the cache and of an
    # existing system dir is a `CacheUnusableError` naming the path, never
    # "not installed", and never a fall-through to a system dir. None reads
    # CHTYPES_CACHE_STRICT ("1" is on), else off.
    strict_cache: bool | None = None
    # Build-level revocation (generation 2; docs/guides/fetch-v1.md, "Build-level
    # revocation"). `allow_revoked` lets a call use a build a verified revocation
    # refuses, with one warning naming the advisory; it is per call, has no
    # environment variable, and never lets a lock or an update pin a revoked
    # build. `require_revocation_check` makes a revocation status that cannot be
    # read the transport's error rather than one warning.
    # The check asks the first server that lists a signature for this build. A mirror
    # that lags behind can miss a newer revocation; list the registry first if that
    # matters to you.
    allow_revoked: bool = False
    require_revocation_check: bool = False

    __repr__ = options_repr

    def _trusted_keys(self) -> tuple[_TrustedKey, ...] | None:
        if self.trusted_keys is None:
            return None
        if not _fetch_channel.active().overridable:
            # A channel that honors no trust override ignores the option, with
            # its one warning, whatever it holds (rule r6), as every binding does.
            return ()
        if isinstance(self.trusted_keys, str):
            raise errors._misuse("chtypes: trusted_keys is a sequence of keys, not one string")
        algorithm = _fetch_channel.active().signature_algorithm
        return trusted_keys_from_entries(self.trusted_keys, algorithm)

    def _to_options(self, platform: str | None = None) -> Options:
        token, token_setting = self.token, "the token option"
        if token is None:
            token = os.environ.get(_fetch_constants.ENV_TOKEN_NAME) or None
            token_setting = _fetch_constants.ENV_TOKEN_NAME
        return Options(
            platform=platform,
            bases=tuple(self.bases),
            cache_dir=self.cache_dir,
            system_dirs=None if self.system_dirs is None else tuple(self.system_dirs),
            token=token,
            token_setting=token_setting,
            trusted_keys=self._trusted_keys(),
            allow_unsigned=bool(self.allow_unsigned),
            offline=self.offline,
            frozen=self.frozen,
            lock_path=self.lock_path,
            lock_write=self.lock_write,
            update=self.update,
            strict_cache=self.strict_cache,
            allow_revoked=self.allow_revoked,
            require_revocation_check=self.require_revocation_check,
        )


def cache_root(options: FetchOptions | None = None) -> Path:
    """The cache root a fetch, list or `chtypes where` with `options` would use:
    `options.cache_dir`, else `CHTYPES_CACHE`, each used through the subroot of this
    version's channel, else that directory under `${XDG_CACHE_HOME:-~/.cache}/chtypes`.
    It is `v2-dev` for a development version (spec/abi-v2/docs.md rule r5) and `v2`
    for a released one.

    It is the fetch layer's own resolution, `search_dirs(options)[0]`. It
    creates nothing and reads no cache."""
    return resolve_cache_root((options or FetchOptions()).cache_dir)


def search_dirs(options: FetchOptions | None = None) -> tuple[Path, ...]:
    """Every directory a lookup reads for installed builds, in the order it reads
    them: the cache root first, then each read-only system directory
    (`options.system_dirs`; `None` is the built-in list, an empty sequence none).
    The order is the fetch layer's own, and on a tie the earlier directory wins.
    It creates nothing and touches no file."""
    o = options or FetchOptions()
    return search_roots(o.cache_dir, o.system_dirs)


def _wrap(exc: FetchError) -> errors.ArtifactError:
    """The fetch layer's error as the public class of its code, one family with
    the loader's. The original stays as `__cause__`."""
    cls = _FETCH_CLASSES.get(exc.code, errors.ArtifactError)
    if cls is errors.ArtifactRevokedError:
        wrapped: errors.ArtifactError = errors.ArtifactRevokedError(
            str(exc), revocation=getattr(exc, "revocation", None)
        )
    elif cls is errors.CacheUnusableError:
        wrapped = errors.CacheUnusableError(
            str(exc),
            path=getattr(exc, "path", ""),
            reason=getattr(exc, "reason", ""),
            os_error=getattr(exc, "os_error", None),
        )
    else:
        wrapped = cls(str(exc))
    wrapped.__cause__ = exc
    return wrapped


class _Flight:
    """One attempt to open one request: the installed lookup, the fetch when
    there is one, and the load. Every open of that request made while it is in
    progress waits on it and gets its answer. Done with neither, its own open was
    interrupted, and the others go on without it."""

    __slots__ = ("done", "error", "library")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.library: Library | None = None
        self.error: Exception | None = None


class _FetchFlight:
    """One fetch of one request (the fetch layer's `ensure`): every open that
    misses the cache and every `fetch` of that request made while it is in
    progress waits on it and gets its answer, so they make one fetch. Done with
    neither, its own call was interrupted, and the others go on without it."""

    __slots__ = ("done", "error", "resolved")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.resolved: Resolved | None = None
        self.error: Exception | None = None


_registries: weakref.WeakSet[Registry] = weakref.WeakSet()


def _in_a_forked_child() -> None:
    """A fork copies the attempts and fetches in progress without the threads that
    make them, and maybe a lock as another thread held it: the child waits for none
    of them."""
    for registry in list(_registries):
        registry._lock = threading.Lock()
        registry._flights.clear()
        registry._fetches.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_in_a_forked_child)


class Registry:
    """Opens versions. Safe across threads. `autofetch` defaults to
    `CHTYPES_AUTOFETCH`, and is off when that is unset.

    Construction opens nothing: only `for_version` and `preload` open an
    artifact. `preload` opens each listed request through the loader at
    construction, in list order, and never fetches, even with autofetch on.

    An open never waits for another request's fetch, and concurrent opens of
    one request share one fetch (public issue #491), which a `fetch` of the
    same request shares too (public issue #492).
    """

    def __init__(
        self,
        *,
        fetch: FetchOptions | None = None,
        autofetch: bool | None = None,
        preload: Sequence[str] = (),
    ) -> None:
        self._fetch = fetch if fetch is not None else FetchOptions()
        if autofetch is None:
            env = os.environ.get(_fetch_constants.ENV_AUTOFETCH_NAME, "")
            autofetch = env.strip().lower() in _TRUTHY
        self._autofetch = autofetch
        # Guards the memo and the attempts in progress, never a lookup, a fetch
        # or a load.
        self._lock = threading.Lock()
        self._memo: dict[str, Library] = {}
        self._flights: dict[str, _Flight] = {}
        self._fetches: dict[str, _FetchFlight] = {}
        # A test hook, None outside tests: called each time an open starts
        # waiting on an attempt, its own or another open's.
        self._on_wait: Callable[[str], None] | None = None
        # A test hook, None outside tests: called each time an open or a
        # `fetch` starts waiting on a fetch, its own or another's.
        self._on_fetch_wait: Callable[[str], None] | None = None
        _registries.add(self)
        if isinstance(preload, str):
            raise TypeError("preload must be a sequence of requests, not a single string")
        # One operation, whatever the number of requests: its keys are settled once.
        options: Options | None = None
        for request in preload:
            _asked(request)
            options = options or _begin(self._fetch._to_options())
            self._open(request, allow_fetch=False, options=options)

    def for_version(self, request: str) -> Library:
        """Open a version: `26.8`, `26.8.15` or `26.8.15.10` (no `v` prefix, no
        channel suffix). A request the registry opened before returns the same
        `Library`."""
        return self._open(request, allow_fetch=self._autofetch)

    def fetch(self, request: str) -> Resolved:
        """Resolve, fetch, verify and install the build `request` names into the
        cache, as `chtypes fetch` does, and open nothing: no library is loaded
        and the process setup is untouched, so it needs no `setup` (public
        issue #492). It honors the registry's fetch options (offline, the
        cache, and under the production channel the bases, the trust and the
        lock), and shares one fetch with a concurrent open or `fetch` of the
        same request. The `Resolved` names the installed version, build,
        digests and library path. The build is held by this process until it
        exits, so no `chtypes prune` removes it meanwhile. Errors are the fetch
        codes' classes, as an open raises them."""
        fetch_request = _asked(request)
        options = _begin(self._fetch._to_options())
        options = replace(options, platform=_host_platform())
        try:
            return self._ensure_held(request, fetch_request, options)
        except FetchError as exc:
            raise _wrap(exc) from exc

    def _ensure_shared(self, fetch_request: Request, options: Options) -> Resolved:
        """The request's one fetch: join the fetch in progress for it, or run
        it on this thread while every other caller waits on it. A failed fetch
        is never remembered, and an interrupt is its own caller's alone."""
        key = fetch_request.spelling
        while True:
            with self._lock:
                flight = self._fetches.get(key)
                lead = flight is None
                if flight is None:
                    flight = self._fetches[key] = _FetchFlight()
            on_fetch_wait = self._on_fetch_wait
            if on_fetch_wait is not None:
                on_fetch_wait(key)
            if lead:
                try:
                    flight.resolved = ensure(fetch_request, options)
                except Exception as exc:
                    flight.error = exc
                finally:
                    with self._lock:
                        if self._fetches.get(key) is flight:
                            del self._fetches[key]
                    flight.done.set()
            else:
                flight.done.wait()
            if flight.error is not None:
                raise flight.error
            if flight.resolved is not None:
                return flight.resolved

    def _ensure_held(self, request: str, fetch_request: Request, options: Options) -> Resolved:
        """The request's one fetch, then this process's hold on the build it
        installed. A build a concurrent prune removed between the two is
        fetched again, once; removed twice, it is `ArtifactMissingError`."""
        resolved = self._ensure_shared(fetch_request, options)
        if hold(resolved.dir) != VANISHED:
            return resolved
        resolved = self._ensure_shared(fetch_request, options)
        if hold(resolved.dir) != VANISHED:
            return resolved
        raise removed_while_held(request, resolved.dir)

    def installed(self) -> tuple[Resolved, ...]:
        """What is installed, from the fetch layer's own listing."""
        options = self._fetch._to_options()
        _enforce(options)
        try:
            return tuple(list_installed(options))
        except FetchError as exc:
            raise _wrap(exc) from exc

    def libraries(self) -> tuple[Library, ...]:
        """What is open in this registry, in the order it was opened."""
        with self._lock:
            seen: list[Library] = []
            for library in self._memo.values():
                if not any(library is other for other in seen):
                    seen.append(library)
            return tuple(seen)

    def _open(self, request: str, *, allow_fetch: bool, options: Options | None = None) -> Library:
        with self._lock:
            hit = self._memo.get(request)
        if hit is not None:
            return hit
        # A refused version spelling is the caller's own misuse, refused before
        # anything is attempted, and unlocks nothing.
        fetch_request = _asked(request)
        # So is a pinning request on the dev channel (rule r6), and a trust list the
        # channel cannot use.
        options = options or _begin(self._fetch._to_options())
        while True:
            with self._lock:
                hit = self._memo.get(request)
                if hit is not None:
                    return hit
                flight = self._flights.get(request)
                lead = flight is None
                if flight is None:
                    flight = self._flights[request] = _Flight()
            on_wait = self._on_wait
            if on_wait is not None:
                on_wait(request)
            if lead:
                self._attempt(flight, request, fetch_request, allow_fetch, options)
            else:
                flight.done.wait()
            if flight.error is not None:
                raise flight.error
            if flight.library is not None:
                return flight.library

    def _attempt(
        self,
        flight: _Flight,
        request: str,
        fetch_request: Request,
        allow_fetch: bool,
        options: Options,
    ) -> None:
        """Run an attempt on the leading open's thread, with no lock held, then
        release every open waiting on it. An attempt that tried a load and
        failed unlocks the setup record while no image has completed load step
        7, whatever failed: the resolve, the fetch, the signature or any load
        step (bindings-v1.md section 6, rule 4). It is never remembered. An
        interrupt is raised here, for the leading open alone."""
        began = _setup.generation()
        library: Library | None = None
        error: Exception | None = None
        try:
            library = self._resolve_and_open(request, fetch_request, allow_fetch, options)
        except Exception as exc:
            _setup.open_failed(began)
            error = exc
        finally:
            with self._lock:
                if self._flights.get(request) is flight:
                    del self._flights[request]
                if library is not None:
                    self._memo[request] = library
                flight.library, flight.error = library, error
            flight.done.set()

    def _resolve_and_open(
        self, request: str, fetch_request: Request, allow_fetch: bool, options: Options
    ) -> Library:
        platform = _host_platform()
        options = replace(options, platform=platform)
        try:
            try:
                resolved = _lookup_held(fetch_request, platform, options)
            except EntryNotUsedError:
                if not allow_fetch:
                    raise
                resolved = None  # a fetch looks for its signature, as on a first install
            if resolved is None:
                if not allow_fetch:
                    raise errors.ArtifactMissingError(
                        with_notes(
                            f"chtypes: no installed artifact for {request} ({platform}); "
                            "autofetch is off",
                            missing_notes(options),
                        )
                    )
                resolved = self._ensure_held(request, fetch_request, options)
                _print_warnings(resolved.warnings)
            else:
                # The installed-build check, before anything reads the library
                # (docs/guides/fetch-v1.md §9, `check_installed`): its warnings
                # are printed once on stderr, after the lookup's own, even when it
                # then refuses.
                _print_warnings(resolved.warnings)
                _check_installed(resolved, options)
        except FetchError as exc:
            raise _wrap(exc) from exc
        # The adapter: the fetch layer's record, passed on exactly as it came.
        # The predicate is the statement the signature covered, never re-encoded.
        library = open_image(str(Path(resolved.library_path)), resolved.predicate, resolved)
        _check_within_request(library, request)
        return library


def _lookup_held(fetch_request: Request, platform: str, options: Options) -> Resolved | None:
    """The installed lookup, then this process's hold on the build it found,
    taken before anything reads the library. A build a concurrent prune
    removed between the two is looked up again, once; removed twice, it is a
    miss."""
    for _ in range(2):
        resolved = resolve_installed(fetch_request, platform, options)
        if resolved is None or hold(resolved.dir) != VANISHED:
            return resolved
    return None


def _check_installed(resolved: Resolved, options: Options) -> None:
    """Run the installed-build check of a build the cache answered, and print the
    warnings it gathered on stderr, whether or not it refuses."""
    try:
        warnings = check_installed(resolved, options)
    except FetchError as exc:
        _print_warnings(getattr(exc, "warnings", ()))
        raise
    _print_warnings(warnings)


def _print_warnings(warnings: Sequence[str]) -> None:
    """Print what a load's lookup, fetch or check warned of, one line each on
    stderr, every line starting `chtypes: `. A memoized open gets here never. A
    warning can name a path or quote a registry: it prints as `printed` gives it."""
    for warning in warnings:
        line = warning if warning.startswith("chtypes: ") else f"chtypes: {warning}"
        sys.stderr.write(printed(line) + "\n")


def _asked(request: str) -> Request:
    try:
        return Request(request)
    except errors.SpellingError as exc:
        raise errors._misuse(str(exc)) from exc


def _host_platform() -> str:
    try:
        return detect_host_platform()
    except ValueError as exc:
        raise errors.ArtifactIncompatibleError(str(exc), reason="host_platform") from None


def _begin(options: Options) -> Options:
    """`options` for one operation of the registry, an open or a fetch, before any of
    its calls: its keys are settled, and its notice printed, once for all of them."""
    _enforce(options)
    return options.with_trust()


def _enforce(options: Options) -> None:
    """The fetch layer's contract check, ahead of everything else: a 2.0.0-dev
    SDK refuses a lock, frozen or update request as the caller's misuse, before
    any network call, and names each ignored override once (rule r6)."""
    try:
        _fetch_channel.enforce(options)
    except _fetch_channel.PinningRefusedError as exc:
        raise errors._misuse(str(exc)) from None


def _check_within_request(library: Library, request: str) -> None:
    """The load-time assertion (docs/guides/fetch-v1.md section 9; public
    issue #481): the library opened for `request` must report, in its own
    build_info, a clickhouse_version within that request (equal to an exact
    request, within a line one), whatever the cache answered. Otherwise the
    open fails as `ArtifactCorruptError` with reason
    `build_info_mismatch:clickhouse_version`, the code section 4 gives a
    signed version outside the request. A request that is not a version
    spelling names no version and is not checked. The image stays loaded for
    the requests it does answer."""
    try:
        ok = version_within_request(library.version, request)
    except ValueError:
        ok = False
    if not ok:
        raise errors.ArtifactCorruptError(
            f"chtypes: {library.path} refused: build_info_mismatch:clickhouse_version "
            f"(want a build within {request!r}, got {library.version!r}): the library "
            f"opened for ClickHouse {request} reports another version",
            reason="build_info_mismatch:clickhouse_version",
            path=str(library.path),
            want=request,
            got=library.version,
        )
