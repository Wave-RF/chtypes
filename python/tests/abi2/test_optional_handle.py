"""The generated layer's rule for an optional handle: only None is one that was
left out. A handle that was given but holds no pointer is a UsageError of this
layer, and the library is never called with NULL in its place."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from chtypes import UsageError
from chtypes._abi2 import _decls

from .conftest import REPO_ROOT

CREATE = b"CREATE TABLE t (k UInt8) ENGINE = Memory"
FUNCTIONS = json.loads((REPO_ROOT / "spec/abi-v2/abi.json").read_text())["functions"]

CALLS: dict[str, tuple[type[_decls.Handle], Callable]] = {
    "chs_schema_create server": (
        _decls.ServerHandle,
        lambda api, schema, h: api.schema_create(h, CREATE, None, None).close(),
    ),
    "chs_preview_batch filter": (
        _decls.FilterHandle,
        lambda api, schema, h: api.preview_batch(schema, 1, b"1\n", None, None, h, 0, 0, None),
    ),
    "chs_preview_insert filter": (
        _decls.FilterHandle,
        lambda api, schema, h: api.preview_insert(schema, 1, b"1\n", None, None, h, 1, None),
    ),
}


def _closed(cls: type[_decls.Handle]) -> _decls.Handle:
    handle = cls(0x1234, lambda ptr: None)
    handle.close()
    return handle


FORMS: dict[str, Callable[[type[_decls.Handle]], _decls.Handle]] = {
    "None": lambda cls: cls(None, lambda ptr: None),  # type: ignore[arg-type]
    "zero": lambda cls: cls(0, lambda ptr: None),
    "closed": _closed,
}


def test_every_optional_handle_of_the_description_has_a_case() -> None:
    described = [
        f"{f['name']} {p['name']}"
        for f in FUNCTIONS
        if f["returns"]["kind"] == "status"
        for p in f["params"]
        if p["kind"] == "handle" and p.get("nullable")
    ]
    assert sorted(described) == sorted(CALLS)


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("name", CALLS)
def test_an_optional_handle_without_a_pointer_never_crosses(lib, name: str, form: str) -> None:
    cls, call = CALLS[name]
    api = lib._api
    schema = api.schema_create(None, CREATE, None, None)
    try:
        call(api, schema, None)  # left out
        with pytest.raises(UsageError):
            call(api, schema, FORMS[form](cls))
    finally:
        schema.close()
