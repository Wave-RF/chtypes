"""The row numbers of a Native export (`row_positions`), against the cases all four
bindings read: tests/fixtures/abi-v2/row-positions.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from chtypes import ArtifactMissingError, Format, InternalError, Registry
from chtypes._decode import decode_batch

FIXTURE = Path(__file__).resolve().parents[3] / "tests/fixtures/abi-v2/row-positions.json"
DATA: dict[str, Any] = json.loads(FIXTURE.read_text()) if FIXTURE.exists() else {"cases": []}
CASES: list[dict[str, Any]] = DATA["cases"]


def _tuple(positions: list[int | None] | None) -> tuple[int | None, ...] | None:
    return None if positions is None else tuple(positions)


@pytest.mark.skipif(not CASES, reason="no shared fixtures here (a copy of python/ alone)")
def test_row_positions_are_decoded() -> None:
    assert len(CASES) >= 10
    for case in CASES:
        got = decode_batch(json.dumps(case["document"]).encode(), b"")
        assert got.row_positions == _tuple(case["row_positions"]), case["id"]
        assert got.spans is None, case["id"]
        assert got.row_positions is None or len(got.row_positions) == len(got.rows), case["id"]


def test_a_declined_export_has_no_row_positions() -> None:
    declined = decode_batch(
        b'{"outcome":"rejected","code":27,"row_positions":[0],"export_declined":"refused"}', b""
    )
    assert declined.row_positions is None


def test_a_row_position_is_a_number() -> None:
    with pytest.raises(InternalError):
        decode_batch(
            b'{"outcome":"accepted","code":0,"row_positions":[{"off":0,"len":1}],"rows":[]}', b""
        )


@pytest.mark.skipif(not CASES, reason="no shared fixtures here (a copy of python/ alone)")
@pytest.mark.parametrize("line", ["26.3", "26.8", "26.10"])
def test_row_positions_index_the_native_block(line: str) -> None:
    """The same calls on a real library, already installed: nothing is fetched."""
    try:
        library = Registry(autofetch=False).for_version(line)
    except ArtifactMissingError:
        pytest.skip(f"SKIP: no library is installed for {line}")
    schema = library.compile_table(DATA["table"])
    for case in CASES:
        got = schema.rows(
            Format.JSON_EACH_ROW,
            case["body"].encode(),
            settings=case["settings"],
            export=Format.NATIVE,
            row_filter=schema.compile_filter(case["filter"]) if case["filter"] else None,
        )
        assert got.row_positions == _tuple(case["row_positions"]), case["id"]
        # The block's first column is `a`, a UInt8: two counts, a name, a type, then
        # one byte a row.
        block = got.payload or b""
        exported = list(block[10 : 10 + block[1]]) if block else []
        assert exported == case["exported"], case["id"]
