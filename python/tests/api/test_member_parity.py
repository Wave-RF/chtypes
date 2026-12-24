"""Every member of the ABI's documents reaches a caller under the name
docs/reference/bindings-v1.md gives it, and every option builds the member it is
named for. The shared fixture (tests/fixtures/abi-v2/members.json) is generated
from the description and that page by scripts/abi-v2/check-member-parity.py, and
the four bindings read the same file. A field this package has and the page does
not, or the other way round, fails here too.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from chtypes import ColumnDefault, ServerProfile, UsageError
from chtypes import _decode as decode
from chtypes import _input as encode

FIXTURE = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "abi-v2" / "members.json"
# A bare copy of the python/ directory (the packaged tree) has no shared fixture:
# the tests skip loudly, by name, below.
DATA: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8")) if FIXTURE.exists() else {}
needs_fixture = pytest.mark.skipif(
    not FIXTURE.exists(),
    reason=f"member fixture absent ({FIXTURE}): the shared fixture is not in this tree",
)

DECODERS: dict[str, Callable[[bytes], Any]] = {
    "row": decode.decode_row_document,
    "batch": lambda raw: decode.decode_batch(raw, None),
    "insert_result": lambda raw: decode.decode_insert_result(raw, None),
    "filter_result": decode.decode_filter_result,
    "schema_description": decode.decode_schema_description,
    "discovery": decode.decode_discovery,
    "error_code_table": lambda raw: decode.decode_error_codes(raw).all(),
    "build_info": lambda raw: decode.build_info(raw, json.loads(raw), "members.json"),
}


def public_fields(cls: type) -> set[str]:
    """A result type's fields, and the properties it derives from them."""
    derived = {n for n, v in vars(cls).items() if isinstance(v, property) and n[0] != "_"}
    return {f.name for f in dataclasses.fields(cls)} | derived


class Check:
    """Decoded results against the fixture's, field by field."""

    def __init__(self) -> None:
        self.bad: list[str] = []
        self.seen: set[str] = set()
        self.values = 0

    def compare(self, at: str, want: Any, got: Any) -> None:
        if want is None:
            if got not in (None, "", b"", 0, False, (), {}):
                self.bad.append(f"{at}: {got!r}, want nothing")
        elif dataclasses.is_dataclass(got):
            self.record(at, want, got)
        elif isinstance(got, tuple):
            if not isinstance(want, list) or len(want) != len(got):
                self.bad.append(f"{at}: {len(got)} entries, want {want!r}")
                return
            for i, (w, g) in enumerate(zip(want, got, strict=True)):
                self.compare(f"{at}[{i}]", w, g)
        elif isinstance(got, Mapping):
            if set(want) != set(got):
                self.bad.append(f"{at}: keys {sorted(got)}, want {sorted(want)}")
                return
            for key, w in want.items():
                self.compare(f"{at}.{key}", w, got[key])
        else:
            self.values += 1
            if isinstance(want, dict):
                want = base64.b64decode(want["b64"])
            if isinstance(want, bytes) and isinstance(got, str):
                got = got.encode("utf-8", "surrogateescape")
            elif isinstance(want, str) and isinstance(got, bytes):
                want = want.encode()
            if want != got or isinstance(want, bool) != isinstance(got, bool):
                self.bad.append(f"{at}: {got!r}, want {want!r}")

    def record(self, at: str, want: dict[str, Any], got: Any) -> None:
        name = type(got).__name__
        fields = DATA["types"].get(name)
        if fields is None:
            self.bad.append(f"{at}: {name} is not a result type of the reference")
            return
        have = public_fields(type(got))
        if name not in self.seen:
            self.seen.add(name)
            listed = {f["python"] for f in fields}
            for missing in sorted(listed - have):
                self.bad.append(f"{name} has no field {missing}, which the reference gives it")
            for extra in sorted(have - listed):
                self.bad.append(f"{name}.{extra} is not a field the reference gives it")
        for f in fields:
            derived = f["from"] is None and f["field"] not in want
            if f["python"] in have and not derived:
                self.compare(f"{at}.{f['python']}", want.get(f["field"]), getattr(got, f["python"]))


def test_the_member_fixture_is_present_where_it_is_required() -> None:
    if os.environ.get("CHTYPES_REQUIRE_FIXTURES") == "1":
        assert FIXTURE.exists(), f"CHTYPES_REQUIRE_FIXTURES=1 and {FIXTURE} is absent"


@needs_fixture
def test_every_document_member_is_the_field_the_reference_names() -> None:
    assert DATA["schema"] == "chtypes.abi-v2.members-fixture/1"
    check = Check()
    for sample in DATA["documents"]:
        raw = json.dumps(sample["doc"]).encode()
        check.compare(sample["id"], sample["want"], DECODERS[sample["document"]](raw))
    check.bad += [f"no sample reached {t}" for t in sorted(set(DATA["types"]) - check.seen)]
    assert not check.bad, "\n".join(check.bad)
    assert check.values >= 1000


def _bytes(entry: dict[str, str], key: str) -> bytes:
    return entry[key].encode() if key in entry else base64.b64decode(entry[f"{key}_b64"])


# How a fixture's value is written by a caller, for the members that are no
# plain string. Every other member is passed as it is, under its own name: the
# keyword of an option is its member's.
CALLER: dict[str, Callable[[Any], Any]] = {
    "insertable_columns": lambda v: [_bytes(e, "name") for e in v],
    "column_defaults": lambda v: [
        ColumnDefault(name=_bytes(e, "name"), value=_bytes(e, "value")) for e in v
    ],
    "memory_limit_bytes": int,
}


@needs_fixture
def test_every_option_builds_the_member_it_is_named_for() -> None:
    builders: dict[str, Callable[..., bytes | None]] = {
        "insert_options": encode.insert_options_json,
        "schema_options": encode.schema_options_json,
        "filter_options": encode.filter_options_json,
        "server_profile": lambda **kw: encode.server_profile_json(ServerProfile(**kw)),
    }
    assert set(builders) == set(DATA["inputs"])
    for name, want in DATA["inputs"].items():
        given = {k: CALLER.get(k, lambda v: v)(v) for k, v in want.items()}
        got = builders[name](**given)
        assert got is not None and json.loads(got) == want, name
    assert public_fields(ServerProfile) == set(DATA["inputs"]["server_profile"])


def described_members() -> set[str]:
    """Every member, as "document.member", of every document
    spec/abi-v2/abi.json marks as an options document."""
    path = Path(__file__).resolve().parents[3] / "spec" / "abi-v2" / "abi.json"
    inputs = json.loads(path.read_text(encoding="utf-8"))["inputs"]
    out = {
        f"{name}.{key}"
        for name, document in inputs.items()
        if document["options"]
        for key in document["schema"]["properties"]
    }
    assert out, "spec/abi-v2/abi.json lists no options member"
    return out


@needs_fixture
def test_an_extra_member_never_replaces_one_the_call_sets() -> None:
    builders: dict[str, tuple[Callable[..., bytes | None], str]] = {
        "insert_options": (encode.insert_options_json, "insert_options_extra"),
        "schema_options": (encode.schema_options_json, "schema_options_extra"),
        "filter_options": (encode.filter_options_json, "filter_options_extra"),
    }
    tried: set[str] = set()
    for name, (build, extra) in builders.items():
        for key, value in DATA["inputs"][name].items():
            tried.add(f"{name}.{key}")
            given = {key: CALLER.get(key, lambda v: v)(value)}
            with pytest.raises(UsageError, match=key):
                build(**given, **{extra: {key: json.dumps(value)}})
            # Alone it goes through: the call sets no such member.
            alone = build(**{extra: {key: json.dumps(value)}})
            assert alone is not None and json.loads(alone) == {key: value}
    described = described_members()
    assert not described - tried, (
        f"in spec/abi-v2/abi.json and not tried: {sorted(described - tried)}"
    )
    assert not tried - described, (
        f"tried and not in spec/abi-v2/abi.json: {sorted(tried - described)}"
    )
