"""`Library`, `Schema`, `Filter` and `Block`: the public v1 operations over the
generated layer (docs/reference/bindings-v1.md sections 2 and 3).

Every public call makes exactly one ABI call, plus the generated read-out of its
buffers and error. Nothing here contains a ClickHouse rule: no scalar,
comparison, coercion, timestamp, zone, quoting or classification logic. A
settings value is a string and is written verbatim; a document is decoded one
to one (`_decode`); a `UsageError` is raised before the call for a closed object.
"""

from __future__ import annotations

import contextlib
import functools
import os
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from types import TracebackType

from . import _decode, _setup, _verdicts
from ._abi2 import _decls, _loader
from ._abi2._vocab import EXPORT_NONE, DocFlags, Format, Posture
from ._cancel import CancelToken, armed, check_source
from ._guard import CloseGuard
from ._input import (
    BytesIn,
    ColumnDefault,
    DeferDefaults,
    ParamEncoding,
    ServerProfile,
    Settings,
    VerdictBasis,
    body_bytes,
    columns_json,
    filter_options_json,
    insert_options_json,
    schema_options_json,
    server_profile_json,
    settings_json,
    string_map_json,
    to_bytes,
)
from .errors import _misuse as misuse
from .results import (
    BatchResult,
    BuildInfo,
    Discovery,
    ErrorCodeTable,
    FilterResult,
    InsertResult,
    RowResult,
    SchemaDescription,
)

__all__ = ["Block", "Filter", "Library", "Schema", "Server", "open_unverified"]

# One image per file, process-wide: keyed on the realpath's device and inode, so
# two registries, two spellings or a hardlink of one artifact share one image
# and one Library. Guarded by the setup lock, which an open holds throughout.
# The batch preview's default `doc_flags`: 0, the lean result (no per-value documents).
_LEAN_DOC_FLAGS = DocFlags(0)
_IMAGES: dict[tuple[int, int], Library] = {}


def _image_key(path: str) -> tuple[int, int]:
    st = os.stat(os.path.realpath(path))
    return (st.st_dev, st.st_ino)


def open_image(path: str, predicate: object, resolved: object | None) -> Library:
    """Open (or find) the image at `path`, verified against `predicate`.

    A new image runs loader steps 1 to 7 once, under the setup in effect, and
    latches the setup when step 7 completes (`_setup.latch`). A failed load is
    never cached, so the next open of the same image runs every step again; the
    caller settles a failed attempt with `_setup.open_failed`. An
    image already open is still checked against this signed statement (steps 1,
    4 and 5): a mismatch refuses this request and leaves the image open for the
    requests it did match.
    """
    with _setup.LOCK:
        state = _setup.effective()
        key = _image_key(path)
        existing = _IMAGES.get(key)
        if existing is not None:
            _loader.recheck(existing._load, path, predicate)  # type: ignore[arg-type]
            return existing
        load = _loader.open(
            path,
            predicate,  # type: ignore[arg-type]
            timezone=state.zone_bytes(),
            defaults=state.defaults_json(),
        )
        _setup.latch()
        library = Library(load, resolved)
        _IMAGES[key] = library
        return library


def open_unverified(path: str | os.PathLike[str], *, allow: bool = False) -> Library:
    """Open a local build with no signed statement, for the artifact producer's own
    suites over an unpublished library. It refuses with a `UsageError` unless
    `allow` is passed AND `CHTYPES_ALLOW_UNVERIFIED_LIBRARY=1` is set, warns once
    per path, and skips loader steps 1 and 5. It runs step 7 under the process
    setup like any open. It is not reachable through a registry, and its
    `Library` has no `resolved`. Without both opt-ins it is misuse, refused
    before anything is attempted, and unlocks nothing; like any open, a failed
    attempt unlocks the setup record while no image has completed step 7
    (`_setup.open_failed`)."""
    spelled = os.fspath(path)
    _loader.check_unverified_allowed(spelled, allow)
    began = _setup.generation()
    try:
        with _setup.LOCK:
            state = _setup.effective()
            existing = _IMAGES.get(_image_key(spelled))
            if existing is not None:
                return existing
            load = _loader.open_unverified(
                spelled,
                allow=allow,
                timezone=state.zone_bytes(),
                defaults=state.defaults_json(),
            )
            _setup.latch()
            library = Library(load, None)
            _IMAGES[_image_key(spelled)] = library
            return library
    except Exception:
        _setup.open_failed(began)
        raise


def _live(obj: _Handle) -> CloseGuard:
    """The close guard of one of this module's objects, or a `UsageError` for one
    that never had a handle: made without `__init__`, or given None as its handle.
    Whether it is closed is the guard's to say."""
    guard = getattr(obj, "_guard", None)
    if not isinstance(guard, CloseGuard) or not isinstance(
        getattr(obj, "_handle", None), _decls.Handle
    ):
        raise misuse(f"{type(obj)._what} has no handle: it was not made by this package")
    return guard


@contextlib.contextmanager
def _hold(*objects: _Handle | None) -> Iterator[None]:
    """Hold every object one call uses: its receiver, its parameters and its
    options (None, an option left out, holds nothing). The one way to an object's
    handle: each is entered through its close guard, so a closed one, or one with
    no live handle, is a `UsageError` before any C call, and `close` waits for the
    call. Each is released on the way out, including when a later one refuses."""
    with contextlib.ExitStack() as stack:
        for obj in objects:
            if obj is None:
                continue
            stack.enter_context(_live(obj))
            if not obj._handle.value:
                raise misuse(f"{type(obj)._what} has no live handle")
        yield


def _opts(build: Callable[..., bytes | None], base: bytes | None, cid: str | None) -> bytes | None:
    """The call's options document: `base` (built, and so validated, before any
    ABI call) with no cancel source, else the same members plus the call's own
    cancel id."""
    return base if cid is None else build(cancel=cid)


class _Handle:
    """Shared plumbing of `Schema`, `Filter` and `Block`: the close guard, the
    context manager, and the finalizer (the generated handle frees itself when
    nothing refers to it)."""

    __slots__ = ("__weakref__", "_guard", "_handle", "_library")

    _what = "object"

    def __init__(self, library: Library, handle: _decls.Handle) -> None:
        self._library = library
        self._handle = handle
        self._guard = CloseGuard(self._what)

    def close(self) -> None:
        """Release this object's reference. Idempotent, any order is safe: the
        library counts references, so a filter or block outlives a closed
        schema. Waits for calls already inside this object. An object this package
        did not make is a `UsageError`."""
        _live(self).close(self._handle.close)

    @property
    def _api(self) -> _decls.Api:
        """The library's calls, for an object that has a handle."""
        _live(self)
        return self._library._api

    def __enter__(self):  # noqa: ANN204 - returns the concrete subclass
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class Server(_Handle):
    """One ClickHouse server (`chs_server`), made by `Library.new_server` and
    passed to `Library.compile_table(server=)`. Immutable once made, so safe to
    share across threads: any number of threads may compile tables on one server
    at once. `close` releases the caller's reference, after the compiles already
    using the server have returned; a schema compiled on the server holds its own
    counted reference inside the library, so a server and its schemas close in
    any order."""

    __slots__ = ()
    _what = "Server"


class Block(_Handle):
    """A body parsed once, for evaluating many filters over it. It holds a counted
    reference to its schema inside the library."""

    __slots__ = ()
    _what = "Block"


class Filter(_Handle):
    """A compiled boolean SQL expression over a schema's columns, with its query
    parameters bound. It holds a counted reference to its schema, so closing the
    schema first is legal.

    `rows` takes `cancel=` (a `CancelToken`), as `Schema.row` does; `eval` over
    a parsed block is not cancelable."""

    __slots__ = ()
    _what = "Filter"

    def rows(
        self,
        format: Format | int,
        body: bytes,
        *,
        settings: Settings | None = None,
        session_timezone: str | None = None,
        columns: Sequence[BytesIn] | None = None,
        insertable_columns: Sequence[BytesIn] | None = None,
        column_defaults: Sequence[ColumnDefault] | None = None,
        verdict_basis: VerdictBasis | str | None = None,
        defer_defaults: DeferDefaults | str | None = None,
        memory_limit_bytes: int | str | None = None,
        insert_options_extra: Mapping[str, str] | None = None,
        cancel: CancelToken | None = None,
    ) -> FilterResult:
        """Evaluate over a body. `settings` and `session_timezone` are the body's
        INSERT settings: they govern its parse and the expressions the INSERT
        evaluates, never the WHERE, whose zone was fixed when the filter compiled.
        `columns` is the INSERT column list and the keywords after it the
        `insert_options` members, as for `Schema.rows`."""
        payload = body_bytes(body)
        settings_bytes = settings_json(settings, session_timezone)
        columns_bytes = columns_json(columns)
        options = functools.partial(
            insert_options_json,
            insertable_columns=insertable_columns,
            column_defaults=column_defaults,
            verdict_basis=verdict_basis,
            defer_defaults=defer_defaults,
            memory_limit_bytes=memory_limit_bytes,
            insert_options_extra=insert_options_extra,
        )
        base = options()
        source = check_source(cancel)
        api = self._api
        with _hold(self), armed(api, source) as cid:
            raw = api.filter_eval_body(
                self._handle,
                int(format),
                payload,
                settings_bytes,
                columns_bytes,
                _opts(options, base, cid),
            )
        return _verdicts.evaluation(_decode.decode_filter_result(raw))

    def eval(self, block: Block) -> FilterResult:
        """Evaluate over a parsed block. It takes no settings: the filter brings
        its zone, and the block brought its parse zone when it was parsed."""
        if not isinstance(block, Block):
            raise TypeError(f"block must be a Block, not {type(block).__name__}")
        with _hold(self, block):
            raw = self._api.filter_eval_block(self._handle, block._handle)
        return _verdicts.evaluation(_decode.decode_filter_result(raw))


class Schema(_Handle):
    """A compiled table: exactly one `CREATE TABLE` statement, immutable once
    created. Safe to share across threads; calls run in parallel (ctypes releases
    the GIL), and `close` waits for the calls already inside.

    `cancel=` (a `CancelToken`) makes a call cancelable: `row`, `rows`,
    `insert` and `parse_block` take it (`Filter.rows` too; `Filter.eval` is not
    cancelable). A canceled call raises `CallCanceledError` and answers nothing;
    without `cancel=` nothing changes. `close` does not cancel the calls inside
    the object: it waits for them."""

    __slots__ = ()
    _what = "Schema"

    def describe(self) -> SchemaDescription:
        with _hold(self):
            raw = self._api.schema_describe(self._handle)
        return _decode.decode_schema_description(raw)

    def row(
        self,
        format: Format | int,
        body: bytes,
        *,
        settings: Settings | None = None,
        session_timezone: str | None = None,
        columns: Sequence[BytesIn] | None = None,
        insertable_columns: Sequence[BytesIn] | None = None,
        column_defaults: Sequence[ColumnDefault] | None = None,
        verdict_basis: VerdictBasis | str | None = None,
        defer_defaults: DeferDefaults | str | None = None,
        memory_limit_bytes: int | str | None = None,
        insert_options_extra: Mapping[str, str] | None = None,
        cancel: CancelToken | None = None,
    ) -> RowResult:
        """One row, as a server's INSERT would validate and coerce it. The keywords
        after `columns` are the `insert_options` members (rule r1), passed through
        unvalidated: `insertable_columns`, `column_defaults`, `verdict_basis`,
        `defer_defaults`, and `insert_options_extra` (JSON text by key) for a
        member this binding has no name for."""
        payload = body_bytes(body)
        settings_bytes = settings_json(settings, session_timezone)
        columns_bytes = columns_json(columns)
        options = functools.partial(
            insert_options_json,
            insertable_columns=insertable_columns,
            column_defaults=column_defaults,
            verdict_basis=verdict_basis,
            defer_defaults=defer_defaults,
            memory_limit_bytes=memory_limit_bytes,
            insert_options_extra=insert_options_extra,
        )
        base = options()
        source = check_source(cancel)
        api = self._api
        with _hold(self), armed(api, source) as cid:
            raw = api.preview_row(
                self._handle,
                int(format),
                payload,
                settings_bytes,
                columns_bytes,
                _opts(options, base, cid),
            )
        return _decode.decode_row_document(raw)

    def rows(
        self,
        format: Format | int,
        body: bytes,
        *,
        settings: Settings | None = None,
        session_timezone: str | None = None,
        columns: Sequence[BytesIn] | None = None,
        insertable_columns: Sequence[BytesIn] | None = None,
        column_defaults: Sequence[ColumnDefault] | None = None,
        verdict_basis: VerdictBasis | str | None = None,
        defer_defaults: DeferDefaults | str | None = None,
        memory_limit_bytes: int | str | None = None,
        insert_options_extra: Mapping[str, str] | None = None,
        row_filter: Filter | None = None,
        cancel: CancelToken | None = None,
        export: Format | int | None = None,
        doc_flags: DocFlags = _LEAN_DOC_FLAGS,
    ) -> BatchResult:
        """A whole body. `export` asks for the accepted rows serialized in that
        format (`payload`, and `spans`); to insert a body whose rows carry a
        `default_generated` column, insert `payload`, never the original input.

        `doc_flags` chooses the document groups; absent means 0, the lean result
        (no per-value documents). Pass `DocFlags.ALL` for every group.

        `row_filter` adds each row's verdict. A filter that can't be used (closed, or
        not made by `compile_filter`) is a `UsageError` before any call; leave the
        keyword out, or pass None, for no filter."""
        payload = body_bytes(body)
        settings_bytes = settings_json(settings, session_timezone)
        columns_bytes = columns_json(columns)
        options = functools.partial(
            insert_options_json,
            insertable_columns=insertable_columns,
            column_defaults=column_defaults,
            verdict_basis=verdict_basis,
            defer_defaults=defer_defaults,
            memory_limit_bytes=memory_limit_bytes,
            insert_options_extra=insert_options_extra,
        )
        base = options()
        source = check_source(cancel)
        # None is the filter left out. It can be, because a compile that failed
        # raises and leaves no None behind; in Go, where it returns nil, a nil
        # filter is an error.
        if row_filter is not None and not isinstance(row_filter, Filter):
            raise TypeError(f"row_filter must be a Filter, not {type(row_filter).__name__}")
        api = self._api
        with _hold(self, row_filter), armed(api, source) as cid:
            raw, exported = api.preview_batch(
                self._handle,
                int(format),
                payload,
                settings_bytes,
                columns_bytes,
                None if row_filter is None else row_filter._handle,
                EXPORT_NONE if export is None else int(export),
                int(doc_flags),
                _opts(options, base, cid),
            )
        payload = exported if export is not None else None
        return _decode.decode_batch(raw, payload, filtered=row_filter is not None)

    def insert(
        self,
        format: Format | int,
        body: bytes,
        out_format: Format | int | None,
        *,
        settings: Settings | None = None,
        session_timezone: str | None = None,
        columns: Sequence[BytesIn] | None = None,
        insertable_columns: Sequence[BytesIn] | None = None,
        column_defaults: Sequence[ColumnDefault] | None = None,
        verdict_basis: VerdictBasis | str | None = None,
        defer_defaults: DeferDefaults | str | None = None,
        memory_limit_bytes: int | str | None = None,
        insert_options_extra: Mapping[str, str] | None = None,
        row_filter: Filter | None = None,
        cancel: CancelToken | None = None,
    ) -> InsertResult:
        """One INSERT of a whole body, streamed block by block as a server's INSERT
        streams it (`chs_preview_insert`): the `insert_result` document and, when
        `out_format` names a format, the output rows in it.

        `row_filter` judges each row as the INSERT computes it, with its `DEFAULT`
        and `MATERIALIZED` values: only its `t` rows are output, in body order;
        with none, every accepted row is. A filter that can't be used is a
        `UsageError`, as for `rows`. `out_format=None` validates only
        (`CHS_EXPORT_NONE`): no output and no `export_columns`. The other keywords
        are `rows`'. The output exists only when the whole call is accepted; a
        refusal or a decline (a `rejected` outcome, an `e` row, a memory limit
        reached, a declined output) is the result, with `output` None, never an
        exception. Only misuse and an internal error raise."""
        payload = body_bytes(body)
        settings_bytes = settings_json(settings, session_timezone)
        columns_bytes = columns_json(columns)
        options = functools.partial(
            insert_options_json,
            insertable_columns=insertable_columns,
            column_defaults=column_defaults,
            verdict_basis=verdict_basis,
            defer_defaults=defer_defaults,
            memory_limit_bytes=memory_limit_bytes,
            insert_options_extra=insert_options_extra,
        )
        base = options()
        source = check_source(cancel)
        # None is the filter left out. It can be, because a compile that failed
        # raises and leaves no None behind; in Go, where it returns nil, a nil
        # filter is an error.
        if row_filter is not None and not isinstance(row_filter, Filter):
            raise TypeError(f"row_filter must be a Filter, not {type(row_filter).__name__}")
        api = self._api
        with _hold(self, row_filter), armed(api, source) as cid:
            raw, output = api.preview_insert(
                self._handle,
                int(format),
                payload,
                settings_bytes,
                columns_bytes,
                None if row_filter is None else row_filter._handle,
                EXPORT_NONE if out_format is None else int(out_format),
                _opts(options, base, cid),
            )
        result = _decode.decode_insert_result(raw, output)
        return result if row_filter is None else _verdicts.insert(result)

    def compile_filter(
        self,
        expr: BytesIn,
        *,
        params: Settings | None = None,
        settings: Settings | None = None,
        session_timezone: str | None = None,
        param_encoding: ParamEncoding | str | None = None,
        filter_options_extra: Mapping[str, str] | None = None,
    ) -> Filter:
        """Compile a boolean expression over this schema's columns. The filter's
        zone is its own, fixed here: its WHERE runs in the session this call's
        `session_timezone` (or `settings`) names, on every evaluation.
        `param_encoding` and `filter_options_extra` (JSON text by key, for a
        member this binding has no name for) are the `filter_options` members,
        passed through unvalidated (rule r1)."""
        expr_bytes = to_bytes(expr, "expr")
        params_bytes = string_map_json(params, "query parameters")
        settings_bytes = settings_json(settings, session_timezone)
        options = filter_options_json(
            param_encoding=param_encoding, filter_options_extra=filter_options_extra
        )
        with _hold(self):
            handle = self._api.filter_create(
                self._handle, expr_bytes, params_bytes, settings_bytes, options
            )
        return Filter(self._library, handle)

    def parse_block(
        self,
        format: Format | int,
        body: bytes,
        *,
        settings: Settings | None = None,
        session_timezone: str | None = None,
        columns: Sequence[BytesIn] | None = None,
        insertable_columns: Sequence[BytesIn] | None = None,
        column_defaults: Sequence[ColumnDefault] | None = None,
        verdict_basis: VerdictBasis | str | None = None,
        defer_defaults: DeferDefaults | str | None = None,
        memory_limit_bytes: int | str | None = None,
        insert_options_extra: Mapping[str, str] | None = None,
        cancel: CancelToken | None = None,
    ) -> Block:
        """Parse a body once, for evaluating many filters over it. The keywords
        after `columns` are the `insert_options` members, as for `row`."""
        payload = body_bytes(body)
        settings_bytes = settings_json(settings, session_timezone)
        columns_bytes = columns_json(columns)
        options = functools.partial(
            insert_options_json,
            insertable_columns=insertable_columns,
            column_defaults=column_defaults,
            verdict_basis=verdict_basis,
            defer_defaults=defer_defaults,
            memory_limit_bytes=memory_limit_bytes,
            insert_options_extra=insert_options_extra,
        )
        base = options()
        source = check_source(cancel)
        api = self._api
        with _hold(self), armed(api, source) as cid:
            handle = api.block_create(
                self._handle,
                int(format),
                payload,
                settings_bytes,
                columns_bytes,
                _opts(options, base, cid),
            )
        return Block(self._library, handle)


class Library:
    """One loaded ClickHouse build. Never unloaded, never closed; safe for
    concurrent use. Construct one through `Registry.for_version`, or
    `open_unverified` for a local build."""

    def __init__(self, load: _loader.LoadResult, resolved: object | None) -> None:
        self._load = load
        self._api = load.api
        self._resolved = resolved
        self._build_info = _decode.build_info(load.raw, load.build_info, load.path)
        self._path = Path(load.path)
        self._error_codes: ErrorCodeTable | None = None
        self._error_codes_lock = threading.Lock()

    def __repr__(self) -> str:
        return f"Library(version={self.version!r}, path={str(self._path)!r})"

    @property
    def build_info(self) -> BuildInfo:
        """What the library is: `chs_build_info`, read once by the loader."""
        return self._build_info

    @property
    def version(self) -> str:
        """The four-part ClickHouse version (`clickhouse_version`), no channel."""
        return self._build_info.clickhouse_version

    @property
    def minor(self) -> str:
        """The release line (`clickhouse_minor`)."""
        return self._build_info.clickhouse_minor

    @property
    def path(self) -> Path:
        return self._path

    @property
    def resolved(self):  # noqa: ANN201 - the fetch layer's own record type
        """The fetch record that first opened this image; None when unverified."""
        return self._resolved

    def validate_type(self, type_expr: BytesIn) -> bytes:
        """Canonicalize a type."""
        return self._api.type_validate(to_bytes(type_expr, "type_expr"))

    def quote_identifier(self, name: BytesIn) -> bytes:
        """Quote an identifier, always."""
        return self._api.back_quote(to_bytes(name, "name"))

    def quote_identifier_if_needed(self, name: BytesIn) -> bytes:
        """Quote an identifier only if it needs it."""
        return self._api.back_quote_if_needed(to_bytes(name, "name"))

    def quote_literal(self, text: BytesIn) -> bytes:
        """Quote a string literal."""
        return self._api.quote_string(to_bytes(text, "text"))

    def error_codes(self) -> ErrorCodeTable:
        """This build's error-code table. Built on the first call and kept for the
        library's life on success only."""
        with self._error_codes_lock:
            if self._error_codes is None:
                self._error_codes = _decode.decode_error_codes(self._api.error_codes())
            return self._error_codes

    def discover_query(self) -> bytes:
        """The query a caller runs against its server to read a table's
        `system.columns` rows (two query parameters, `{database:String}` and
        `{table:String}`). The caller binds them with its own client."""
        return self._api.discover_query()

    def discover_columns(self, rows: bytes) -> Discovery:
        """Read a server's answer to `discover_query()`."""
        return _decode.decode_discovery(self._api.discover_columns(body_bytes(rows, "rows")))

    def live_handles(self) -> dict[str, int]:
        """Live handle counts per kind in this image (a diagnostic)."""
        return _decode.decode_live_handles(self._api.live_handles())

    def new_server(self, profile: ServerProfile) -> Server:
        """Describe one ClickHouse server from a profile (`chs_server_create`). The
        library validates the whole profile here, once: a zone DateLUT cannot
        load, or a setting the server's SET check refuses, is the library's own
        refusal (`SchemaError`); a malformed macro set is a `UsageError`; a build
        that will not describe the profile declines it (`UnsupportedError`). The
        binding checks none of it first. No server option is defined yet, so the
        options document is empty."""
        document = server_profile_json(profile)
        return Server(self, self._api.server_create(document, None))

    def compile_table(
        self,
        create_table: BytesIn,
        *,
        settings: Settings | None = None,
        session_timezone: str | None = None,
        server: Server | None = None,
        posture: Posture | str | None = None,
        schema_options_extra: Mapping[str, str] | None = None,
        cancel: CancelToken | None = None,
    ) -> Schema:
        """Compile exactly one `CREATE TABLE` statement. `settings` is the profile;
        a compiled type always takes the image zone, never the profile's.

        `server` (from `new_server`) compiles the table on that server: the
        schema's home zone is the server's timezone, the server's settings layer
        under the schema's own, and a Replicated engine's ZooKeeper path and
        replica name expand the server's macros. A server that can't be used
        (closed, or not made by `new_server`) is a `UsageError`, raised before any
        call; a server from another library is that library's own refusal, also a
        `UsageError`. `None` is no server: the schema is on the image's own server.

        `posture` (`Posture.CREATE`, the default, or `Posture.LOAD`) and
        `schema_options_extra` (JSON text by key, for a member this binding has no
        name for) are the `schema_options` members, passed through unvalidated
        (rule r1).

        `cancel` (a `CancelToken`) makes the compile cancelable: a canceled
        compile raises `CallCanceledError` and returns no schema."""
        statement = to_bytes(create_table, "create_table")
        settings_bytes = settings_json(settings, session_timezone)
        # None is the server left out, as with row_filter: a new_server that
        # failed raises, and leaves no None behind.
        if server is not None and not isinstance(server, Server):
            raise TypeError(f"server must be a Server, not {type(server).__name__}")
        options = functools.partial(
            schema_options_json, posture=posture, schema_options_extra=schema_options_extra
        )
        base = options()
        source = check_source(cancel)
        # A server that cannot be used is refused here, before the call: NULL
        # means the image's own server, so it must never stand for one given.
        with _hold(server), armed(self._api, source) as cid:
            handle = self._api.schema_create(
                None if server is None else server._handle,
                statement,
                settings_bytes,
                _opts(options, base, cid),
            )
        return Schema(self, handle)
