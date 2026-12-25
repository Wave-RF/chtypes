"""The rule for every object of this package (`Library`, `Registry`, `Schema`,
`Filter`, `Block`, `Server`, `CancelToken`), wherever a caller hands one over, as
a receiver, an argument or a keyword: one that can't be used is a `UsageError`
raised before any C call, never NULL in its place, and `None` is the keyword
left out. One handle is released exactly once, after the calls it was given to.

The tables are complete by construction: the parameters come from the package's
own signatures, so a new one fails here until it has its case. The stub counts
what a live count can't show (`validate_type(b"!D:")`: second frees, and handles
freed inside a call).
"""

from __future__ import annotations

import copy
import gc
import inspect
import json
import pickle
import re
import threading
import time
from collections.abc import Callable

import pytest

import chtypes
from chtypes import (
    CallCanceledError,
    CancelToken,
    Format,
    InternalError,
    ServerProfile,
    UsageError,
)
from chtypes.library import Block, Filter, Schema, Server

CREATE = b"CREATE TABLE t (a UInt8) ENGINE = Memory"
BODY = b"1\n"
HELD = b"!B:1\n"  # the stub holds a call given this body until its token fires
OBJECTS = ("Library", "Registry", "Schema", "Filter", "Block", "Server", "CancelToken")
C_CALLS = (
    "schema_create",
    "schema_describe",
    "preview_row",
    "preview_batch",
    "preview_insert",
    "block_create",
    "filter_create",
    "filter_eval_body",
    "filter_eval_block",
)


def _frees(lib) -> dict:
    return json.loads(lib.validate_type(b"!D:"))


def _inflight(lib) -> int:
    return json.loads(lib.validate_type(b"!C:"))["inflight"]


def _live(lib, cls: type) -> int:
    return lib.live_handles()["chs_" + cls.__name__.lower()]


class _World:
    """One good object of each kind."""

    def __init__(self, lib) -> None:
        self.lib = lib
        self.schema = lib.compile_table(CREATE)
        self.filter = self.schema.compile_filter("a > 1")
        self.block = self.schema.parse_block(Format.CSV, BODY)
        self.server = lib.new_server(ServerProfile(timezone="UTC"))

    def fresh(self, cls: type):
        if cls is Schema:
            return self.lib.compile_table(CREATE)
        if cls is Filter:
            return self.schema.compile_filter("a > 1")
        if cls is Block:
            return self.schema.parse_block(Format.CSV, BODY)
        return self.lib.new_server(ServerProfile(timezone="UTC"))


@pytest.fixture
def world(lib):
    w = _World(lib)
    yield w
    for obj in (w.block, w.filter, w.schema, w.server):
        obj.close()


# ------------------------------------------------ every way an object is broken


def _closed(w: _World, cls: type):
    obj = w.fresh(cls)
    obj.close()
    return obj


def _copied_then_closed(w: _World, cls: type):
    obj = w.fresh(cls)
    twin = copy.copy(obj)
    obj.close()
    return twin


def _handle_closed(w: _World, cls: type):
    obj = w.fresh(cls)
    obj._handle.close()
    return obj


def _unfinished_subclass(w: _World, cls: type):
    class Unfinished(cls):
        def __init__(self) -> None:
            pass

    return Unfinished()


BROKEN: dict[str, Callable] = {
    "closed": _closed,
    "copied, then the original closed": _copied_then_closed,
    "its handle closed": _handle_closed,
    "made without __init__": lambda w, cls: object.__new__(cls),
    "a subclass that skips __init__": _unfinished_subclass,
    "made around None": lambda w, cls: cls(w.lib, None),
}

# ---------------------------------------------- every parameter that takes one

PARAMS: dict[str, tuple[type, Callable]] = {
    "Schema.rows(row_filter)": (
        Filter,
        lambda w, x: w.schema.rows(Format.CSV, BODY, row_filter=x),
    ),
    "Schema.insert(row_filter)": (
        Filter,
        lambda w, x: w.schema.insert(Format.CSV, BODY, Format.CSV, row_filter=x),
    ),
    "Library.compile_table(server)": (Server, lambda w, x: w.lib.compile_table(CREATE, server=x)),
    "Filter.eval(block)": (Block, lambda w, x: w.filter.eval(x)),
}
# The keywords None leaves out, and what the library then receives in their place.
OPTIONAL = {
    "Schema.rows(row_filter)": ("preview_batch", 5),
    "Schema.insert(row_filter)": ("preview_insert", 5),
    "Library.compile_table(server)": ("schema_create", 0),
}
CANCELABLE: dict[str, Callable] = {
    "Schema.row(cancel)": lambda w, k: w.schema.row(Format.CSV, BODY, cancel=k),
    "Schema.rows(cancel)": lambda w, k: w.schema.rows(Format.CSV, BODY, cancel=k),
    "Schema.insert(cancel)": lambda w, k: w.schema.insert(Format.CSV, BODY, Format.CSV, cancel=k),
    "Schema.parse_block(cancel)": lambda w, k: w.schema.parse_block(Format.CSV, BODY, cancel=k),
    "Filter.rows(cancel)": lambda w, k: w.filter.rows(Format.CSV, BODY, cancel=k),
    "Library.compile_table(cancel)": lambda w, k: w.lib.compile_table(CREATE, cancel=k),
}


def _object_params(namespace: dict[str, object]) -> set[str]:
    """Every parameter of a public function or method whose annotation names one
    of the package's objects, as `Class.method(parameter)`."""
    names = re.compile(rf"\b({'|'.join(OBJECTS)})\b")
    found = set()

    def read(prefix: str, fn: object) -> None:
        for p in inspect.signature(fn).parameters.values():
            text = p.annotation if isinstance(p.annotation, str) else repr(p.annotation)
            if p.annotation is not inspect.Parameter.empty and names.search(text):
                found.add(f"{prefix}({p.name})")

    for name, obj in namespace.items():
        if inspect.isclass(obj):
            if issubclass(obj, BaseException):
                continue
            for attr in dir(obj):
                member = inspect.getattr_static(obj, attr)
                if isinstance(member, classmethod | staticmethod):
                    member = member.__func__
                if not attr.startswith("_") and inspect.isfunction(member):
                    read(f"{name}.{attr}", member)
        elif inspect.isfunction(obj):
            read(name, obj)
    return found


def test_every_object_parameter_has_a_case() -> None:
    public = {n: getattr(chtypes, n) for n in chtypes.__all__}
    assert _object_params(public) == PARAMS.keys() | CANCELABLE.keys()

    class Planted:
        def join(self, other: Schema | None = None) -> None: ...

    def planted(filters: list[Filter]) -> None: ...

    found = _object_params({**public, "Planted": Planted, "planted": planted})
    assert found - _object_params(public) == {"Planted.join(other)", "planted(filters)"}


def _no_c_call(lib, monkeypatch) -> None:
    for name in C_CALLS:
        monkeypatch.setattr(
            lib._api, name, lambda *a, _n=name, **k: pytest.fail(f"{_n} was called")
        )


@pytest.mark.parametrize("form", BROKEN)
@pytest.mark.parametrize("param", PARAMS)
def test_an_unusable_object_given_to_a_call_is_a_usage_error(
    lib, world, monkeypatch, param: str, form: str
) -> None:
    cls, call = PARAMS[param]
    broken = BROKEN[form](world, cls)
    _no_c_call(lib, monkeypatch)
    with pytest.raises(UsageError, match=cls.__name__):
        call(world, broken)


@pytest.mark.parametrize("param", PARAMS)
def test_a_value_that_is_no_object_is_a_type_error(lib, world, monkeypatch, param: str) -> None:
    _, call = PARAMS[param]
    _no_c_call(lib, monkeypatch)
    for value in (False, 0, "", {}, object(), world.schema):
        with pytest.raises(TypeError):
            call(world, value)


@pytest.mark.parametrize("param", OPTIONAL)
def test_none_leaves_the_keyword_out(lib, world, monkeypatch, param: str) -> None:
    """`None` is no filter and no server: the library receives NULL, as with no
    keyword at all; the control passes an open object, and it does not."""
    name, index = OPTIONAL[param]
    cls, call = PARAMS[param]
    real, seen = getattr(lib._api, name), []

    def spy(*args):
        seen.append(args[index])
        return real(*args)

    monkeypatch.setattr(lib._api, name, spy)
    call(world, None)
    call(world, getattr(world, cls.__name__.lower()))
    assert seen[0] is None and seen[1] is not None


RECEIVER_CALLS: dict[type, dict[str, Callable]] = {
    Schema: {
        "describe": lambda w, x: x.describe(),
        "row": lambda w, x: x.row(Format.CSV, BODY),
        "rows": lambda w, x: x.rows(Format.CSV, BODY),
        "insert": lambda w, x: x.insert(Format.CSV, BODY, Format.CSV),
        "compile_filter": lambda w, x: x.compile_filter("a > 1"),
        "parse_block": lambda w, x: x.parse_block(Format.CSV, BODY),
    },
    Filter: {
        "rows": lambda w, x: x.rows(Format.CSV, BODY),
        "eval": lambda w, x: x.eval(w.block),
    },
    Block: {},
    Server: {},
}


def test_every_method_of_an_object_has_a_case() -> None:
    for cls, calls in RECEIVER_CALLS.items():
        public = {n for n in dir(cls) if not n.startswith("_") and callable(getattr(cls, n))}
        assert public == calls.keys() | {"close"}, cls.__name__


@pytest.mark.parametrize("form", BROKEN)
@pytest.mark.parametrize(
    ("cls", "method"),
    [(c, m) for c, calls in RECEIVER_CALLS.items() for m in calls],
    ids=lambda v: v if isinstance(v, str) else v.__name__,
)
def test_a_method_of_an_unusable_object_is_a_usage_error(
    lib, world, monkeypatch, cls: type, method: str, form: str
) -> None:
    broken = BROKEN[form](world, cls)
    _no_c_call(lib, monkeypatch)
    with pytest.raises(UsageError, match=cls.__name__):
        RECEIVER_CALLS[cls][method](world, broken)


@pytest.mark.parametrize("cls", RECEIVER_CALLS, ids=lambda c: c.__name__)
def test_close_is_idempotent_and_refuses_an_object_that_was_never_made(world, cls: type) -> None:
    for form in ("closed", "copied, then the original closed"):
        BROKEN[form](world, cls).close()
    for form in ("made without __init__", "a subclass that skips __init__", "made around None"):
        with pytest.raises(UsageError, match=cls.__name__):
            BROKEN[form](world, cls).close()


@pytest.mark.parametrize("call", CANCELABLE)
def test_an_unfinished_cancel_token_is_a_usage_error(lib, world, monkeypatch, call: str) -> None:
    _no_c_call(lib, monkeypatch)
    for form in ("made without __init__", "a subclass that skips __init__"):
        with pytest.raises(UsageError, match="CancelToken"):
            CANCELABLE[call](world, BROKEN[form](world, CancelToken))
    with pytest.raises(TypeError):
        CANCELABLE[call](world, False)


# ------------------------------------------------------- copies and releases


@pytest.mark.parametrize("cls", RECEIVER_CALLS, ids=lambda c: c.__name__)
def test_a_copy_is_the_same_object_and_is_released_once(lib, world, cls: type) -> None:
    base, frees = _live(lib, cls), _frees(lib)
    for order in ("original first", "copy first", "at once"):
        pair = [world.fresh(cls)]
        pair.append(copy.copy(pair[0]))
        assert _live(lib, cls) == base + 1
        if order == "at once":
            start = threading.Barrier(2)

            def close_at_once(obj, start=start) -> None:
                start.wait()
                obj.close()

            threads = [threading.Thread(target=close_at_once, args=(o,)) for o in pair]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        else:
            for obj in pair if order == "original first" else reversed(pair):
                obj.close()
                assert _live(lib, cls) == base, order
        assert _frees(lib) == frees, order


@pytest.mark.parametrize("cls", RECEIVER_CALLS, ids=lambda c: c.__name__)
def test_a_copy_keeps_the_handle_when_the_original_is_collected(lib, world, cls: type) -> None:
    base, frees = _live(lib, cls), _frees(lib)
    twin = copy.copy(world.fresh(cls))
    gc.collect()
    gc.collect()
    assert _live(lib, cls) == base + 1
    for param, (takes, call) in PARAMS.items():
        if takes is cls:
            assert call(world, twin) is not None, param
    del twin
    gc.collect()
    assert _live(lib, cls) == base
    assert _frees(lib) == frees


@pytest.mark.parametrize("duplicate", [copy.deepcopy, pickle.dumps], ids=["deepcopy", "pickle"])
def test_no_deep_copy_owns_a_handle_of_its_own(lib, world, duplicate: Callable) -> None:
    live = lib.live_handles()
    for obj in (world.schema, world.filter, world.block, world.server, lib, CancelToken()):
        # Before Python 3.14 a class made inside a function is an AttributeError to pickle.
        with pytest.raises((TypeError, ValueError, AttributeError, pickle.PicklingError)):
            duplicate(obj)
    gc.collect()
    assert lib.live_handles() == live


# ---------------------------------------------------------- closed during a call

HELD_CALLS: dict[str, tuple[type, Callable]] = {
    "rows, its row_filter": (
        Filter,
        lambda w, x, k: w.schema.rows(Format.CSV, HELD, row_filter=x, cancel=k),
    ),
    "insert, its row_filter": (
        Filter,
        lambda w, x, k: w.schema.insert(Format.CSV, HELD, Format.CSV, row_filter=x, cancel=k),
    ),
    "compile_table, its server": (
        Server,
        lambda w, x, k: w.lib.compile_table(b"!B:x", server=x, cancel=k),
    ),
    "the filter's own rows": (Filter, lambda w, x, k: x.rows(Format.CSV, HELD, cancel=k)),
    "the schema's own rows": (Schema, lambda w, x, k: x.rows(Format.CSV, HELD, cancel=k)),
}


@pytest.mark.parametrize("through", ["the object", "a copy of it"])
@pytest.mark.parametrize("name", HELD_CALLS)
def test_close_waits_for_the_call_the_object_was_given_to(
    lib, world, name: str, through: str
) -> None:
    cls, call = HELD_CALLS[name]
    base, frees = _live(lib, cls), _frees(lib)
    obj, token, raised = world.fresh(cls), CancelToken(), []
    closes = obj if through == "the object" else copy.copy(obj)

    def run() -> None:
        try:
            call(world, obj, token)
        except CallCanceledError as exc:
            raised.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    for _ in range(5000):
        if _inflight(lib):
            break
        time.sleep(0.001)
    closer = threading.Thread(target=closes.close)
    closer.start()
    closer.join(0.05)
    waited, held = closer.is_alive(), _live(lib, cls)
    token.cancel()
    worker.join(10)
    closer.join(10)
    assert waited, "close returned while the call still ran"
    assert held == base + 1
    assert len(raised) == 1
    assert _live(lib, cls) == base
    assert _frees(lib) == frees


# ----------------------------------------------- an answer without its verdicts


def test_an_answer_without_its_verdicts_hands_nothing_out(stub_copy, monkeypatch) -> None:
    """With an export asked for, too: the call raises, so neither the rows nor the
    bytes reach the caller."""
    monkeypatch.setenv("CHTYPES_ALLOW_UNVERIFIED_LIBRARY", "1")
    with pytest.warns(UserWarning):
        lib = chtypes.open_unverified(stub_copy("filter-answers")[0], allow=True)
    with lib.compile_table(CREATE) as schema, schema.compile_filter("a > 1") as flt:
        for body in (
            b"!V:no_verdicts",
            b"!V:one_verdict_missing",
            b"!V:skipped_row_without_verdict",
            b"!V:no_rows_and_no_counts",
        ):
            with pytest.raises(InternalError):
                schema.rows(Format.CSV, body, row_filter=flt, export=Format.CSV)
        for body in (b"!V:no_counts", b"!V:no_rows_cut", b"!V:no_rows_undecided"):
            with pytest.raises(InternalError):
                schema.insert(Format.CSV, body, Format.CSV, row_filter=flt)
        for body in (b"!V:no_verdicts", b"!V:one_verdict_missing"):
            with pytest.raises(InternalError):
                flt.rows(Format.CSV, body)
