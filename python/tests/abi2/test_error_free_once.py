"""A non-NULL chs_error is freed exactly once on every non-OK path, including
when reading its fields raises, and never on OK or for a NULL error.

Pure Python: a fake api whose `_raw` is a dict of recording stand-ins replaces
the library, so nothing is loaded.
"""

from __future__ import annotations

import ctypes

import pytest

from chtypes._abi2 import _errors
from chtypes._abi2._decls import Api, _decode_error

ERR = 0x1000
BUF_MSG = 0x2000
BUF_OTHER = 0x3000


class _FakeApi:
    def __init__(self, fail_on: str | None = None, exc: BaseException | None = None) -> None:
        self.calls: list[str] = []
        self.freed: list[int] = []
        self.buf_freed: list[int] = []
        self._keep = ctypes.create_string_buffer(b"boom")
        addr = ctypes.addressof(self._keep)

        def rec(name, value):
            def fn(*_a):
                self.calls.append(name)
                if name == fail_on:
                    raise exc if exc is not None else RuntimeError(name)
                return value

            return fn

        def error_free(ptr):
            self.calls.append("chs_error_free")
            self.freed.append(ptr)

        def buf_free(ptr):
            self.calls.append("chs_buf_free")
            self.buf_freed.append(ptr)

        self._raw = {
            "chs_error_status": rec("chs_error_status", 3),
            "chs_error_ch_code": rec("chs_error_ch_code", 7),
            "chs_error_ch_name": rec("chs_error_ch_name", BUF_OTHER),
            "chs_error_message": rec("chs_error_message", BUF_MSG),
            "chs_error_column": rec("chs_error_column", BUF_OTHER),
            "chs_error_reason": rec("chs_error_reason", BUF_OTHER),
            "chs_buf_data": rec("chs_buf_data", addr),
            "chs_buf_len": rec("chs_buf_len", 4),
            "chs_buf_free": buf_free,
            "chs_error_free": error_free,
        }

    # Api._check reads only these via self; bind it unbound.
    _check = Api._check


def test_non_ok_with_error_frees_once_and_raises_mapped_class() -> None:
    api = _FakeApi()
    with pytest.raises(_errors.ChtypesError) as ei:
        api._check(3, ctypes.c_void_p(ERR))
    assert type(ei.value) is _errors.UsageError
    assert api.freed == [ERR]


@pytest.mark.parametrize(
    "fail_on", ["chs_error_status", "chs_error_message", "chs_error_reason", "chs_buf_len"]
)
def test_read_failure_still_frees_once(fail_on: str) -> None:
    api = _FakeApi(fail_on=fail_on, exc=RuntimeError("read failed"))
    with pytest.raises(RuntimeError, match="read failed"):
        _decode_error(api, ERR)  # type: ignore[arg-type]
    assert api.freed == [ERR]


def test_interrupt_during_read_frees_once() -> None:
    api = _FakeApi(fail_on="chs_error_message", exc=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        api._check(3, ctypes.c_void_p(ERR))
    assert api.freed == [ERR]


def test_ok_with_null_error_reads_and_frees_nothing() -> None:
    api = _FakeApi()
    api._check(0, ctypes.c_void_p(None))
    assert api.calls == []


def test_non_ok_with_null_error_frees_nothing() -> None:
    api = _FakeApi()
    with pytest.raises(_errors.UsageError):
        api._check(3, ctypes.c_void_p(None))
    with pytest.raises(_errors.UsageError):
        api._check(3, None)
    assert api.calls == []
