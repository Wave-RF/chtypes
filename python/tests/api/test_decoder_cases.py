"""The documents every binding's decoders answer the same way
(`tests/fixtures/abi-v2/decoder-cases.json`): a member the description says is
always there is refused when it is missing, and a result never keeps what its
outcome does not carry. The four bindings read the same file. It needs no
library."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from chtypes import ArtifactCorruptError, InternalError
from chtypes import _decode as decode
from chtypes import _input as encode

FIXTURE = (
    Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "abi-v2" / "decoder-cases.json"
)
# A bare copy of the python/ directory (the packaged tree) has no shared fixture:
# the tests skip loudly, by name, below.
DATA: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8")) if FIXTURE.exists() else {}
needs_fixture = pytest.mark.skipif(
    not FIXTURE.exists(),
    reason=f"decoder cases absent ({FIXTURE}): the shared fixture is not in this tree",
)

DECODERS: dict[str, Callable[[bytes], Any]] = {
    "row": decode.decode_row_document,
    "batch": lambda raw: decode.decode_batch(raw, b"x"),
    "insert_result": lambda raw: decode.decode_insert_result(raw, b"x"),
    "error_code_table": decode.decode_error_codes,
}


def test_the_decoder_cases_are_present_where_they_are_required() -> None:
    if os.environ.get("CHTYPES_REQUIRE_FIXTURES") == "1":
        assert FIXTURE.exists(), f"CHTYPES_REQUIRE_FIXTURES=1 and {FIXTURE} is absent"


@needs_fixture
def test_the_decoder_cases_are_the_ones_this_test_reads() -> None:
    assert DATA["schema"] == "chtypes.abi-v2.decoder-cases/1"
    assert len(DATA["cases"]) >= 30 and len(DATA["memory_limits"]) >= 5
    assert len(DATA["raw"]) >= 10


@pytest.mark.parametrize("case", DATA.get("cases", []), ids=lambda c: c["id"])
def test_decoder_case(case: dict[str, Any]) -> None:
    raw = json.dumps(case["doc"]).encode()
    want = case["want"]
    if want == "internal":
        with pytest.raises(InternalError, match=case["names"]):
            DECODERS[case["document"]](raw)
        return
    got = DECODERS[case["document"]](raw)
    if "export_columns" in want:
        names = want["export_columns"]
        assert got.export_columns == (
            None
            if names is None
            else tuple(
                n["name"].encode() if "name" in n else base64.b64decode(n["name_b64"])
                for n in names
            )
        )
    if "payload" in want:
        buffer = got.output if case["document"] == "insert_result" else got.payload
        assert (buffer is not None) == want["payload"]
    if "spans" in want:
        assert (got.spans is not None) == want["spans"]


@pytest.mark.parametrize("case", DATA.get("raw", []), ids=lambda c: c["id"])
def test_a_document_string_that_is_not_text_is_refused(case: dict[str, Any]) -> None:
    raw = base64.b64decode(case["b64"])
    if case["want"] == "internal":
        with pytest.raises(InternalError):
            DECODERS[case["document"]](raw)
        return
    got = DECODERS[case["document"]](raw)
    row = got if case["document"] == "row" else got.rows[0]
    assert row.err_msg == base64.b64decode(case["want"]["err_msg"])


@pytest.mark.parametrize("digits", DATA.get("memory_limits", []))
def test_a_memory_limit_is_written_digit_for_digit(digits: str) -> None:
    for given in (int(digits), digits):
        doc = encode.insert_options_json(memory_limit_bytes=given)
        assert doc is not None and json.loads(doc) == {"memory_limit_bytes": digits}


@needs_fixture
def test_a_build_info_needs_every_member() -> None:
    """Without one it is the artifact's own fault, and never a build that reads
    as an empty one."""
    whole: dict[str, Any] = DATA["build_info"]
    caps: dict[str, Any] = whole["capabilities"]
    assert len(whole) == 14 and len(caps) == 4
    assert decode.build_info(b"", whole, "lib").channel == whole["channel"]
    bad = [{k: v for k, v in whole.items() if k != key} for key in whole]
    bad += [{**whole, "capabilities": {k: v for k, v in caps.items() if k != key}} for key in caps]
    bad.append({**whole, "toolchain": "clang"})
    for info in bad:
        with pytest.raises(ArtifactCorruptError):
            decode.build_info(b"", info, "lib")
