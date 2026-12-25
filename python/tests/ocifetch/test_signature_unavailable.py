"""An installation that cannot check a signature says so (docs/guides/fetch-v1.md §4): the
error of the check itself ends the call as a `UsageError`, wherever the signature came
from. It is never a signature that does not verify, which some callers pass over."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

import chtypes.registry as registry_module
from chtypes import FetchOptions, Registry, UsageError
from chtypes import __main__ as cli
from chtypes._ocifetch import _composite, _ensure
from chtypes._ocifetch import _constants as C
from chtypes._ocifetch._composite import CompositeUnavailableError
from chtypes._ocifetch._ensure import Options, ensure
from chtypes._ocifetch._errors import FetchError

from ._entry_support import PLATFORM, revocation_bundle
from ._judging import JUDGING, REQUEST, World, _installed, production, revoke, world, write_lock
from ._registry_support import build_tree
from ._sign_support import COMPOSITE, option_entry, trusted_key

WAYS = {
    "an error of the library": RuntimeError("zz"),
    "a refusal of a value": ValueError("zz"),
    "an error of the system": OSError("zz"),
    "a missing symbol": AttributeError("zz"),
}


@pytest.fixture
def composite(tmp_path: Path) -> Iterator[World]:
    with production(COMPOSITE), world(tmp_path, COMPOSITE) as w:
        write_lock(w)
        yield w


class _Broken:
    """Makes every check of a signature's halves fail after the known answer passed;
    `reached` counts them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
        self.reached = 0

        def broken(*_a: object) -> bool:
            self.reached += 1
            raise error

        _composite.require_composite()
        monkeypatch.setattr(_composite, "_verify_halves", broken)


def _revoked_beside(w: World, opts: Options) -> Path:
    """An installed build with its revocation stored beside it."""
    entry = _installed(w, opts)
    (entry / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(w.tree))
    return entry


def _with(before: Callable[[World, Options], object], name: str) -> Callable:
    def run(w: World, opts: Options) -> object:
        before(w, opts)
        return JUDGING[name](w, opts)

    return run


def _stored(call: Callable[[Options], object]) -> Callable:
    def run(w: World, opts: Options) -> object:
        _revoked_beside(w, opts)
        return call(opts)

    return run


def _another_platform(w: World, opts: Options) -> object:
    """A lock is written for every platform the index names: the host's build is
    installed, and the signature read is the other platform's."""
    index = json.loads((w.tree.root / "manifests" / "26.8").read_bytes())
    host = build_tree(
        w.tmp / "registry",
        abi=2,
        seed=w.tree.seed,
        os_name="darwin",
        library_bytes=b"the library of the host",
        extra_index_manifests=index["manifests"],
    )
    lock = w.tmp / "both.lock"
    opts = replace(opts, platform="darwin-arm64", lock_path=lock, lock_write=True)
    try:
        return ensure(REQUEST, opts)
    finally:
        assert host.manifest_digest != w.tree.manifest_digest and not lock.exists()


# Every place a signature is read from, by the call that reads it there.
PLACES: dict[str, Callable[[World, Options], object]] = {
    "a build's, by an install": JUDGING["ensure"],
    "a build's, by a resolve": JUDGING["resolve"],
    "a build's, by a resolve of each platform": JUDGING["resolve_each"],
    "a build's, by a call that writes a lock": JUDGING["ensure, writing a lock"],
    "a build's, by a call that updates a lock": JUDGING["ensure, updating a lock"],
    "another platform's, by a call that writes a lock": _another_platform,
    "the bundle a lock pins": JUDGING["ensure, frozen"],
    "a pre-seeded build's, by an offline fetch": JUDGING["ensure, pre-seeded, offline"],
    "a pre-seeded build's, by a lookup": JUDGING["resolve_installed, pre-seeded"],
    "a goldens document's": JUDGING["fetch_signed, goldens"],
    "a fixtures document's": JUDGING["fetch_signed, fixtures"],
    "a stored revocation's, by an offline fetch": _stored(
        lambda o: ensure(REQUEST, replace(o, offline=True))
    ),
    "a stored revocation's, by a fetch": _stored(lambda o: ensure(REQUEST, o)),
    "a stored revocation's, by verify": _stored(_ensure.verify_installed),
    "a stored revocation's, by a check": lambda w, o: _ensure.check_installed(
        _found(w, o), replace(o, offline=True)
    ),
    "a listed revocation's, by a fetch of an installed build": _with(
        lambda w, _o: revoke(w), "ensure, installed"
    ),
    "a listed revocation's, by a check": _with(lambda w, _o: revoke(w), "check_installed"),
    "a listed revocation's, by a frozen fetch": _with(
        lambda w, _o: revoke(w), "ensure, frozen, installed"
    ),
}


def _found(w: World, opts: Options):  # noqa: ANN202
    from ._judging import _resolved

    found = _resolved(w, opts)
    (found.dir / C.CACHE_REVOCATION_RECORD).write_bytes(revocation_bundle(w.tree))
    return found


@pytest.mark.parametrize("allow_unsigned", [False, True], ids=["", "allow unsigned"])
@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("place", PLACES)
def test_a_check_that_fails_is_the_calls_error(
    composite: World, monkeypatch: pytest.MonkeyPatch, place: str, way: str, allow_unsigned: bool
) -> None:
    broken = _Broken(monkeypatch, WAYS[way])
    opts = composite.options("cache", allow_unsigned=allow_unsigned)
    with pytest.raises(UsageError) as caught:
        PLACES[place](composite, opts)
    assert type(caught.value) is CompositeUnavailableError and broken.reached == 1
    assert f"the check failed ({type(WAYS[way]).__name__})" in str(caught.value)
    assert "zz" not in str(caught.value)


@pytest.mark.parametrize("place", ["on install", "of an untrusted build"])
def test_a_check_that_fails_for_a_revocation_alone(
    composite: World, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """The build's own signature is read first, so only the revocation's check fails."""
    w, real, seen = composite, _composite._verify_halves, []
    if place == "of an untrusted build":
        listing = w.tree.root / "referrers" / w.tree.manifest_digest
        unsigned = json.loads(listing.read_bytes())["manifests"]
        broken_bundle = w.signature({"not": "a bundle"})
        revoke(w)
        listed = json.loads(listing.read_bytes())["manifests"][len(unsigned) :]
        w.list(w.tree.manifest_digest, [broken_bundle, *listed])
    else:
        revoke(w)

    def second(*args: object) -> bool:
        seen.append(args)
        if place == "on install" and len(seen) == 1:
            return real(*args)  # type: ignore[arg-type]
        raise RuntimeError

    monkeypatch.setattr(_composite, "_verify_halves", second)
    with pytest.raises(CompositeUnavailableError):
        ensure(REQUEST, w.options("cache"))
    assert len(seen) == (2 if place == "on install" else 1)


def test_every_waiter_of_one_check_has_the_error(
    composite: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calls that share the check of an installed build, which a thread makes."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    w, go = composite, Event()
    revoke(w)
    _composite.require_composite()

    def broken(*_a: object) -> bool:
        go.wait(20)
        raise RuntimeError

    monkeypatch.setattr(_composite, "_verify_halves", broken)
    from ._judging import _resolved

    found, opts = _resolved(w, w.options("cache")), w.options("cache")
    with ThreadPoolExecutor(4) as pool:
        calls = [pool.submit(_ensure.check_installed, found, opts) for _ in range(4)]
        go.set()
        errors = [c.exception(timeout=20) for c in calls]
    assert [type(e) for e in errors] == [CompositeUnavailableError] * 4


def test_a_registry_raises_it(composite: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry_module, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.setattr(_ensure, "detect_host_platform", lambda: PLATFORM)
    _Broken(monkeypatch, RuntimeError())
    fetch = FetchOptions(
        bases=(composite.host.base,),
        cache_dir=composite.tmp / "cache",
        system_dirs=(),
        trusted_keys=[option_entry(composite.tree.public_key)],
    )
    for call in ("for_version", "fetch"):
        with pytest.raises(UsageError, match="cannot verify"):
            getattr(Registry(fetch=fetch, autofetch=True), call)("26.8")


def test_a_command_ends_with_two(
    composite: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ._sign_support import write_trusted_keys

    monkeypatch.setattr(_ensure, "detect_host_platform", lambda: PLATFORM)
    monkeypatch.setenv(C.ENV_BASES_NAME, composite.host.base)
    monkeypatch.setenv(C.ENV_CACHE_NAME, str(composite.tmp / "cache"))
    keys = write_trusted_keys(composite.tmp / "keys.json", composite.tree.public_key)
    _Broken(monkeypatch, RuntimeError())
    for command in ("fetch", "resolve"):
        assert cli.main([command, "26.8", "--trusted-keys", str(keys)]) == 2
        out, err = capsys.readouterr()
        assert out == "" and "cannot verify" in err and "CHTYPES_" not in err


# --- before any request -----------------------------------------------------------


@pytest.mark.parametrize("name", JUDGING)
@pytest.mark.parametrize("why", ["no ML-DSA-65", "no cryptography"])
def test_a_missing_capability_ends_the_call_before_any_request(
    composite: World, monkeypatch: pytest.MonkeyPatch, name: str, why: str
) -> None:
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import mldsa

    monkeypatch.setattr(_composite, "_checked", False)
    if why == "no cryptography":
        monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.asymmetric.mldsa", None)
        monkeypatch.delattr("cryptography.hazmat.primitives.asymmetric.mldsa")
        want = "does not import"
    else:

        class _None:
            @staticmethod
            def from_public_bytes(_raw: bytes) -> object:
                raise UnsupportedAlgorithm("ML-DSA-65 is not supported")

        monkeypatch.setattr(mldsa, "MLDSA65PublicKey", _None)
        want = "no ML-DSA-65"
    composite.host.requests.clear()
    with pytest.raises(UsageError, match=want) as caught:
        JUDGING[name](composite, composite.options("cache"))
    first, _, _ = C.TEXT_ALGORITHM_UNAVAILABLE.partition("{missing}")
    assert str(caught.value).startswith(first.format(algorithm=COMPOSITE))
    assert not isinstance(caught.value, (ValueError, OSError, FetchError))
    assert not composite.host.requests


def test_an_interrupt_of_a_check_is_the_interrupt(
    composite: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Broken(monkeypatch, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        ensure(REQUEST, composite.options("cache"))


def test_a_panic_of_the_library_is_an_unavailable_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a panic inside `cryptography` raises is no `Exception`."""
    panic = type("PanicException", (BaseException,), {})
    broken = _Broken(monkeypatch, panic("zz"))
    key = trusted_key("a", bytes.fromhex(C.MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX))
    signature = bytes.fromhex(C.MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX)
    with pytest.raises(CompositeUnavailableError, match="PanicException"):
        key.verifies(b"", signature)
    assert broken.reached == 1
