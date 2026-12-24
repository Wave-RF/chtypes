"""`insert_options.memory_limit_bytes` on a real library, already installed:
nothing is fetched. The library judges the text of a limit: one that is not its
decimal form is refused, at every call that takes the document, and a
well-formed one is honored.
"""

from __future__ import annotations

from functools import partial

import pytest

from chtypes import (
    ArtifactMissingError,
    FilterOutcome,
    Format,
    Outcome,
    Registry,
    UsageError,
)

BODY = b'{"a":1}\n'


@pytest.mark.parametrize("line", ["26.3", "26.8", "26.10"])
def test_a_memory_limit_text_is_judged_by_the_library(line: str) -> None:
    try:
        library = Registry(autofetch=False).for_version(line)
    except ArtifactMissingError:
        pytest.skip(f"SKIP: memory limit: no library is installed for {line}")
    with (
        library.compile_table("CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a") as schema,
        schema.compile_filter("a < 10") as rows_filter,
    ):
        for text in ["-1", "007", "1e3", "", "1000000000000000000"]:
            json_rows = (Format.JSONEachRow, BODY)
            calls: dict[str, partial[object]] = {
                "row": partial(schema.row, *json_rows, memory_limit_bytes=text),
                "rows": partial(schema.rows, *json_rows, memory_limit_bytes=text),
                "insert": partial(schema.insert, *json_rows, None, memory_limit_bytes=text),
                "parse_block": partial(schema.parse_block, *json_rows, memory_limit_bytes=text),
                "filter rows": partial(rows_filter.rows, *json_rows, memory_limit_bytes=text),
            }
            for name, call in calls.items():
                with pytest.raises(UsageError, match="memory_limit_bytes"):
                    call()
                    pytest.fail(f"{name} took the limit {text!r}")

        limit = 512 << 20
        row = schema.row(Format.JSONEachRow, BODY, memory_limit_bytes=limit)
        assert row.outcome == Outcome.ACCEPTED, row
        batch = schema.rows(Format.JSONEachRow, BODY, memory_limit_bytes=limit)
        assert batch.outcome == Outcome.ACCEPTED, batch
        insert = schema.insert(Format.JSONEachRow, BODY, None, memory_limit_bytes=limit)
        assert insert.outcome == Outcome.ACCEPTED, insert
        schema.parse_block(Format.JSONEachRow, BODY, memory_limit_bytes=limit).close()
        filtered = rows_filter.rows(Format.JSONEachRow, BODY, memory_limit_bytes=limit)
        assert filtered.outcome == FilterOutcome.OK, filtered
