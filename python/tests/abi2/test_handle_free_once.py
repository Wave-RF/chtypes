"""A generated handle frees its pointer at most once, whatever the free does.

The handle marks itself closed and clears its pointer BEFORE the native free,
so an interrupt or exception during the free leaks at worst and never frees a
second time (which could release another call's live handle if the allocator
reused the address). Pure Python: a recording stand-in replaces the free, so
no library is loaded.
"""

from __future__ import annotations

import gc
import threading

import pytest

from chtypes._abi2._decls import BufHandle

PTR = 0x1234


def _recording_free(freed: list[int]):
    def free(ptr: int) -> None:
        freed.append(ptr)

    return free


def _collect() -> None:
    gc.collect()


def test_close_twice_then_collect_frees_once() -> None:
    freed: list[int] = []
    h = BufHandle(PTR, _recording_free(freed))
    h.close()
    h.close()
    del h
    _collect()
    assert freed == [PTR]


def test_finalizer_alone_frees_once() -> None:
    freed: list[int] = []
    h = BufHandle(PTR, _recording_free(freed))
    del h
    _collect()
    assert freed == [PTR]


def test_interrupt_as_the_free_returns_does_not_free_twice() -> None:
    freed: list[int] = []

    def free(ptr: int) -> None:
        freed.append(ptr)
        raise KeyboardInterrupt

    h = BufHandle(PTR, free)
    with pytest.raises(KeyboardInterrupt):
        h.close()
    del h
    _collect()
    assert freed == [PTR]


def test_free_that_raises_before_freeing_leaks_and_never_escapes_del() -> None:
    freed: list[int] = []

    def free(ptr: int) -> None:
        raise RuntimeError("failed before freeing")

    h = BufHandle(PTR, free)
    with pytest.raises(RuntimeError):
        h.close()
    assert h.value is None
    del h
    _collect()
    assert freed == []  # a leak, which the rule accepts


def test_sixteen_threads_closing_one_handle_free_once() -> None:
    freed: list[int] = []
    h = BufHandle(PTR, _recording_free(freed))
    barrier = threading.Barrier(16)

    def run(handle: BufHandle) -> None:
        barrier.wait()
        handle.close()

    threads = [threading.Thread(target=run, args=(h,)) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    del h
    _collect()
    assert freed == [PTR]


@pytest.mark.parametrize("ptr", [0, None])
def test_null_handle_never_frees(ptr: int | None) -> None:
    freed: list[int] = []
    h = BufHandle(ptr, _recording_free(freed))  # type: ignore[arg-type]
    h.close()
    del h
    _collect()
    assert freed == []
