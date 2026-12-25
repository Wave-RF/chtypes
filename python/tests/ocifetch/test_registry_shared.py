"""What a registry's opens and fetches share when the call that began the attempt is
interrupted, and in a child forked while one runs."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from types import SimpleNamespace

import pytest

import chtypes.registry as registry_module
from chtypes import Registry

from .test_revocation_memo import BOUND, _bounded, _in_a_child

ANSWER = SimpleNamespace(dir="held")


class _Attempts:
    """What stands for the attempt: the first is held until let go and then ends as
    `first` says; every other one answers at once."""

    def __init__(self, first: BaseException | None) -> None:
        self.made, self.first = 0, first
        self.reached, self.release = threading.Event(), threading.Event()
        self._lock = threading.Lock()

    def __call__(self, *_args: object) -> object:
        with self._lock:
            self.made += 1
            held = self.made == 1
        if held:
            self.reached.set()
            assert self.release.wait(BOUND)
            if self.first is not None:
                raise self.first
        return ANSWER


@pytest.fixture(params=["open", "fetch"])
def shared(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> tuple[Registry, Callable[[], object], Callable[..., _Attempts]]:
    """A registry, a call of it, and how to put the attempt in that call's place."""
    registry = Registry(autofetch=True)

    def attempts(first: BaseException | None = None) -> _Attempts:
        made = _Attempts(first)
        if request.param == "open":
            monkeypatch.setattr(registry, "_resolve_and_open", made)
        else:
            monkeypatch.setattr(registry_module, "ensure", made)
            monkeypatch.setattr(registry_module, "hold", lambda _dir: "held")
            monkeypatch.setattr(registry_module, "detect_host_platform", lambda: "linux-arm64")
        return made

    call = registry.for_version if request.param == "open" else registry.fetch
    return registry, lambda: call("26.8"), attempts


def test_an_interrupt_is_the_interrupted_calls_alone(shared) -> None:  # noqa: ANN001
    """The calls that waited for its attempt share another one."""
    registry, call, attempts = shared
    made = attempts(KeyboardInterrupt())
    got: list[object] = [None] * 4
    waiting = threading.Semaphore(0)
    registry._on_wait = registry._on_fetch_wait = lambda _request: waiting.release()

    def run(i: int) -> None:
        got[i] = _bounded(call)

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(4)]
    threads[0].start()
    assert made.reached.wait(BOUND)
    for thread in threads[1:]:
        thread.start()
    for _ in threads:
        assert waiting.acquire(timeout=BOUND)
    made.release.set()
    for thread in threads:
        thread.join(2 * BOUND)
    assert isinstance(got[0], KeyboardInterrupt), got
    assert got[1:] == [ANSWER] * 3, got


@pytest.mark.skipif(not hasattr(os, "fork"), reason="SKIPPED: this system has no fork")
def test_a_child_forked_during_an_attempt_makes_its_own(shared) -> None:  # noqa: ANN001
    registry, call, attempts = shared
    made = attempts()
    parent = threading.Thread(target=call, daemon=True)
    parent.start()
    try:
        assert made.reached.wait(BOUND)
        with registry._lock:
            assert _in_a_child(call) == repr(ANSWER)
    finally:
        made.release.set()
        parent.join(BOUND)
