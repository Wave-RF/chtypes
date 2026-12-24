"""The bytes a caller gives reach the library exactly, or the call is a
`UsageError`, and never U+FFFD in their place. The cases are
`tests/fixtures/abi-v2/byte-cases.json`, which the four bindings read; what
arrived is what the stub library says it received."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import chtypes
from chtypes import ColumnDefault, Format, ParamEncoding, SchemaError, ServerProfile, UsageError
from chtypes import _input as encode
from chtypes import _setup as setup_state

FIXTURE = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "abi-v2" / "byte-cases.json"
DATA: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8")) if FIXTURE.exists() else {}
needs_fixture = pytest.mark.skipif(
    not FIXTURE.exists(),
    reason=f"byte cases absent ({FIXTURE}): the shared fixture is not in this tree",
)
VALUES = {c["id"]: base64.b64decode(c["b64"]) for c in DATA.get("values", [])}
SQL = {c["id"]: base64.b64decode(c["b64"]) for c in DATA.get("sql", [])}
KEYS = [(c["id"], base64.b64decode(c["b64"]), c["utf8"]) for c in DATA.get("keys", [])]
SURROGATES = ["".join(map(chr, units)) for units in DATA.get("lone_surrogates", [])]
# The form `surrogateescape` gives undecodable bytes: text that carries them.
ESCAPED = {k: v.decode("utf-8", "surrogateescape") for k, v in VALUES.items()}
JER = Format.JSON_EACH_ROW


def arrived(call: Callable[[], object]) -> bytes:
    """The argument the stub answered with: the message of its refusal."""
    with pytest.raises(SchemaError) as refused:
        call()
    return refused.value.message


def member(value: Any, key: str = "") -> bytes:
    """One byte-string member: a JSON string, or its base64 form."""
    if key:
        value = value[key] if key in value else {"b64": value[f"{key}_b64"]}
    return value.encode() if isinstance(value, str) else base64.b64decode(value["b64"])


def test_the_byte_cases_are_present_where_they_are_required() -> None:
    if os.environ.get("CHTYPES_REQUIRE_FIXTURES") == "1":
        assert FIXTURE.exists(), f"CHTYPES_REQUIRE_FIXTURES=1 and {FIXTURE} is absent"


@needs_fixture
def test_the_byte_cases_are_the_ones_this_test_reads() -> None:
    assert DATA["schema"] == "chtypes.abi-v2.byte-cases/1"
    assert len(VALUES) >= 260 and len(SQL) >= 5 and len(KEYS) >= 5 and len(SURROGATES) >= 4


@needs_fixture
@pytest.mark.parametrize("given", [VALUES, ESCAPED], ids=["bytes", "str"])
def test_a_value_arrives_as_the_bytes_given(lib, given: dict[str, Any]) -> None:
    schema = lib.compile_table("CREATE TABLE t (x Int32) ENGINE = Memory")
    row_filter = schema.compile_filter("x = 1")
    ask, params = b"!A:settings", "!A:query_params"
    calls: dict[str, Callable[[], object]] = {
        "compile": lambda: lib.compile_table(ask, settings=given),
        "row": lambda: schema.row(JER, ask, settings=given),
        "rows": lambda: schema.rows(JER, ask, settings=given),
        "insert": lambda: schema.insert(JER, ask, None, settings=given),
        "parse_block": lambda: schema.parse_block(JER, ask, settings=given),
        "filter rows": lambda: row_filter.rows(JER, ask, settings=given),
        "filter": lambda: schema.compile_filter(ask, settings=given),
        "params": lambda: schema.compile_filter(params, params=given),
        "params escaped": lambda: schema.compile_filter(
            params, params=given, param_encoding=ParamEncoding.ESCAPED
        ),
        "params raw": lambda: schema.compile_filter(
            params, params=given, param_encoding=ParamEncoding.RAW
        ),
    }
    docs = {what: json.loads(arrived(call)) for what, call in calls.items()}
    profile = encode.server_profile_json(ServerProfile(settings=given))
    docs["server profile"] = json.loads(profile)["settings"]
    docs["defaults"] = json.loads(encode.string_map_json(given, "defaults") or b"")
    for what, doc in docs.items():
        assert {k: member(v) for k, v in doc.items()} == VALUES, what


@needs_fixture
def test_a_name_and_a_column_default_arrive_as_the_bytes_given(lib) -> None:
    schema = lib.compile_table("CREATE TABLE t (x Int32) ENGINE = Memory")
    names = list(VALUES.values())
    listed = json.loads(arrived(lambda: schema.rows(JER, b"!A:columns", columns=names)))
    assert [member(e, "name") for e in listed] == names
    options = json.loads(
        arrived(
            lambda: schema.insert(
                JER,
                b"!A:options",
                None,
                insertable_columns=names,
                column_defaults=[ColumnDefault(n, n) for n in names],
            )
        )
    )
    assert [member(e, "name") for e in options["insertable_columns"]] == names
    assert [member(e, "name") for e in options["column_defaults"]] == names
    assert [member(e, "value") for e in options["column_defaults"]] == names


def text_calls(lib, schema) -> dict[str, Callable[[Any], object]]:
    return {
        "CREATE TABLE": lib.compile_table,
        "filter": schema.compile_filter,
        "type": lib.validate_type,
        "name": lib.quote_identifier,
        "name, needed": lib.quote_identifier_if_needed,
        "literal": lib.quote_literal,
    }


@needs_fixture
def test_sql_text_arrives_as_the_bytes_given(lib) -> None:
    schema = lib.compile_table("CREATE TABLE t (x Int32) ENGINE = Memory")
    for what, call in text_calls(lib, schema).items():
        for name, text in SQL.items():
            # The stub's refusal repeats what follows its third colon.
            given = b"!S:CHS_REJECTED:0::" + text
            assert arrived(lambda c=call, g=given: c(g)) == text, (what, name)
            if text.isascii() or name in ("beyond-ascii", "replacement-character"):
                assert arrived(lambda c=call, g=given: c(g.decode())) == text, (what, name)


@needs_fixture
def test_the_setup_zone_is_the_bytes_given(clean_process) -> None:
    for name, text in SQL.items():
        try:
            zone = text.decode()
        except UnicodeDecodeError:
            continue
        state = setup_state.SetupState(zone, {})
        assert state.zone_bytes() == text, name


@pytest.mark.parametrize("bad", SURROGATES, ids=ascii)
def test_a_lone_surrogate_is_a_usage_error_wherever_it_is_given(lib, bad: str) -> None:
    schema = lib.compile_table("CREATE TABLE t (x Int32) ENGINE = Memory")
    calls: dict[str, Callable[[], object]] = {
        what: (lambda c=call: c(f"'{bad}'")) for what, call in text_calls(lib, schema).items()
    }
    calls["columns"] = lambda: schema.rows(JER, b"!A:columns", columns=[bad])
    calls["column default"] = lambda: schema.rows(
        JER, b"!A:options", column_defaults=[ColumnDefault("a", bad)]
    )
    calls["zone"] = lambda: schema.rows(JER, b"!A:settings", session_timezone=bad)
    calls["extra"] = lambda: schema.compile_filter(
        "!A:options", filter_options_extra={"k": f'"{bad}"'}
    )
    calls["setting"] = lambda: schema.compile_filter("!A:settings", settings={"k": bad})
    calls["param"] = lambda: schema.compile_filter("!A:query_params", params={"k": bad})
    for what, call in calls.items():
        with pytest.raises(UsageError):
            print(what, ascii(bad), call())


@pytest.mark.parametrize("bad", SURROGATES, ids=ascii)
def test_a_lone_surrogate_in_the_setup_zone_is_a_usage_error(clean_process, bad: str) -> None:
    # No setup is recorded yet, so this is not the refusal of a second one.
    with pytest.raises(UsageError, match="lone surrogate"):
        chtypes.setup(timezone=bad)


@pytest.mark.parametrize(("name", "raw", "utf8"), KEYS, ids=[k[0] for k in KEYS])
def test_a_key_that_is_not_utf8_is_a_usage_error(lib, name: str, raw: bytes, utf8: bool) -> None:
    schema = lib.compile_table("CREATE TABLE t (x Int32) ENGINE = Memory")
    key = raw.decode("utf-8", "surrogateescape")
    calls: dict[str, Callable[[], object]] = {
        "settings": lambda: schema.compile_filter("!A:settings", settings={key: "1"}),
        "params": lambda: schema.compile_filter("!A:query_params", params={key: "1"}),
        "extra": lambda: schema.compile_filter("!A:options", filter_options_extra={key: "1"}),
    }
    encoded: dict[str, Callable[[], object]] = {
        "server": lambda: encode.server_profile_json(ServerProfile(settings={key: "1"})),
        "macros": lambda: encode.server_profile_json(ServerProfile(macros={key: "1"})),
        "defaults": lambda: encode.string_map_json({key: "1"}, "defaults"),
    }
    if not utf8:
        for call in [*calls.values(), *encoded.values()]:
            with pytest.raises(UsageError):
                call()
        return
    for what, call in calls.items():
        assert list(json.loads(arrived(call))) == [key], (what, name)
    for call in encoded.values():
        call()


@needs_fixture
def test_an_error_shows_the_bytes_of_its_message() -> None:
    """A byte that is not valid UTF-8 as `\\xNN` and a backslash as two."""
    assert len(DATA["shown"]) >= 15
    for case in DATA["shown"]:
        error = SchemaError(1, message=base64.b64decode(case["b64"]))
        assert str(error) == case["text"], case["id"]
