"""The setup sentinel's plants (tests/_seams_sentinel.py, run by conftest.py at
session start): it passes on the real seams, and names each way a switch can
fail to take. Each plant first asserts that it changed what it plants into.

The plants that matter most are the ones a weaker check passes: "each switch
makes `_channel.active()` return its contract" holds for a module that kept the
shipped function, or a reader that kept an answer, and yet a test under a
switch would run that reader on the shipped channel. Only the sentinel names them.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest

import _fetch_seams
import _seams_sentinel
from chtypes._ocifetch import _channel, _layout, _revocation


@pytest.fixture(autouse=True)
def _guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no switch selected (the sentinel's precondition), and
    whatever a plant leaves in `_channel.active` is put back at teardown."""
    assert _channel.active is _seams_sentinel.SHIPPED_ACTIVE
    monkeypatch.setattr(_channel, "active", _seams_sentinel.SHIPPED_ACTIVE)


def _weaker_check_passes() -> bool:
    """The check the sentinel extends: each switch makes `_channel.active()`
    return the contract it names, and its restore puts the default back."""
    switches: list[tuple[Callable[[], Callable[[], None]], object]] = [
        (_fetch_seams.use_fetch_v1_for_tests, _fetch_seams.FETCH_V1_CHANNEL),
        (_fetch_seams.use_prod_v2_for_tests, _channel.PROD_V2_CHANNEL),
        (_fetch_seams.use_dev_channel_for_tests, _channel.DEV_CHANNEL),
    ]
    for switch, want in switches:
        restore = switch()
        try:
            if _channel.active() is not want:
                return False
        finally:
            restore()
    return _channel.active() is _seams_sentinel.SHIPPED_ACTIVE()


def _named(fragment: str) -> list[str]:
    found = _seams_sentinel.problems()
    assert any(fragment in p for p in found), found
    assert _channel.active is _seams_sentinel.SHIPPED_ACTIVE, "the sentinel left a switch"
    return found


def test_the_sentinel_passes_on_the_real_seams() -> None:
    assert _seams_sentinel.problems() == []
    assert _channel.active is _seams_sentinel.SHIPPED_ACTIVE
    assert _weaker_check_passes()


def test_a_module_that_imports_active_by_name_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """`from chtypes._ocifetch._channel import active` in a module of the package."""
    plant = types.ModuleType("chtypes._sentinel_plant")
    exec(  # noqa: S102 - the planted module's source
        "from chtypes._ocifetch._channel import active\ndef reader():\n    return active().name\n",
        plant.__dict__,
    )
    monkeypatch.setitem(sys.modules, plant.__name__, plant)
    # The plant took: the module holds the shipped function, so under the v1
    # switch it still reads this version's own channel.
    assert plant.active is _seams_sentinel.SHIPPED_ACTIVE
    restore = _fetch_seams.use_fetch_v1_for_tests()
    try:
        assert (
            _channel.channel_name() == "v1"
            and plant.reader() == _seams_sentinel.SHIPPED_ACTIVE().name
        )
    finally:
        restore()
    assert _weaker_check_passes()
    _named("chtypes._sentinel_plant.active holds the shipped _channel.active")


def test_a_reader_that_keeps_the_function_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A function of the package closed over the shipped function, as a
    decorator or a factory would leave it."""

    def make(read: Callable[[], _channel.Channel]) -> Callable[[], str]:
        return lambda: read().name

    monkeypatch.setattr(_layout, "_sentinel_plant", make(_channel.active), raising=False)
    restore = _fetch_seams.use_fetch_v1_for_tests()
    try:
        assert _channel.channel_name() == "v1"
        assert _layout._sentinel_plant() == _seams_sentinel.SHIPPED_ACTIVE().name
    finally:
        restore()
    assert _weaker_check_passes()
    _named("chtypes._ocifetch._layout._sentinel_plant (a closure) holds the shipped")


def test_a_reader_that_keeps_an_answer_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_layout.search_roots` reading the contract once, at import, rather than
    on each call: no function is kept, so only the probe sees it."""
    kept = _channel.active()
    original = _layout.search_roots

    def search_roots(
        cache_dir: str | None = None, system_dirs: tuple[str, ...] | None = None
    ) -> tuple[Path, ...]:
        dirs = kept.system_dirs if system_dirs is None else system_dirs
        return (original(cache_dir, ())[0], *(Path(d) for d in dirs))

    monkeypatch.setattr(_layout, "search_roots", search_roots)
    restore = _fetch_seams.use_fetch_v1_for_tests()
    try:
        planted = [str(p) for p in _layout.search_roots("/c")[1:]]
        assert planted == list(_seams_sentinel.SHIPPED_ACTIVE().system_dirs)
        assert planted != list(_fetch_seams.FETCH_V1_CHANNEL.system_dirs)
    finally:
        restore()
    assert _weaker_check_passes()
    _named("_layout.search_roots() system answered")


def test_a_switch_that_selects_nothing_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    def selects_nothing() -> Callable[[], None]:
        return lambda: None

    # The v1 switch, for no version's own channel is that one.
    monkeypatch.setattr(_fetch_seams, "use_fetch_v1_for_tests", selects_nothing)
    _fetch_seams.use_fetch_v1_for_tests()
    own = _seams_sentinel.SHIPPED_ACTIVE()
    assert _channel.active() is own
    _named(f"use_fetch_v1_for_tests: _channel.active() is {own.name!r}")


def test_a_restore_that_keeps_the_switch_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    real = _fetch_seams.use_fetch_v1_for_tests

    def keeps_it() -> Callable[[], None]:
        real()
        return lambda: None

    monkeypatch.setattr(_fetch_seams, "use_fetch_v1_for_tests", keeps_it)
    keeps_it()()
    assert _channel.active() is _fetch_seams.FETCH_V1_CHANNEL
    _channel.active = _seams_sentinel.SHIPPED_ACTIVE  # the autouse fixture's guard restores it too
    _named("use_fetch_v1_for_tests: its restore did not put back the function it replaced")


def test_a_memo_reset_that_clears_nothing_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_fetch_seams, "reset_revocation_memo_for_tests", lambda: None)
    with _revocation._memo_lock:
        _revocation._memo["sha256:plant", True] = _revocation._MemoEntry()
    try:
        _fetch_seams.reset_revocation_memo_for_tests()
        assert ("sha256:plant", True) in _revocation._memo
        _named("reset_revocation_memo_for_tests left _revocation._memo non-empty")
    finally:
        with _revocation._memo_lock:
            _revocation._memo.pop(("sha256:plant", True), None)
