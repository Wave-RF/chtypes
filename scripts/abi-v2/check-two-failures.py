#!/usr/bin/env python3
"""check-two-failures.py: where a body and its filter both fail, one document
speaks of one failure.

spec/abi-v2/docs.md (`refusal_site`) does not promise which of the two is
reported, only that `err` and `refused_at` name the same one. So each case is
run three times on a real library: the body alone, which gives the body's
failure; the same body with its fault repaired, under the filter, which gives
the filter's; and the body under the filter. The third has to equal one of the
first two in all of `code`, `err`, `refused_at` and `refused_row` at once. A
batch reports a filter's failure on the row (`e`), so an accepted batch has to
carry the filter's code and text there.

    check-two-failures.py --selftest       prove the comparison, with no library
    check-two-failures.py 26.3 26.8        run the cases on these versions, through
                                           the Python binding (`chtypes`)
"""

from __future__ import annotations

import sys

WHERE = "throwIf(a = 1, 'where') = 0"
ENGINE = " ENGINE=MergeTree "
PLAIN = "CREATE TABLE t (k UInt32, a UInt8)" + ENGINE
DEFAULT = "CREATE TABLE t (k UInt32, a UInt8, d UInt8 DEFAULT throwIf(k = 5, 'default'))" + ENGINE + "ORDER BY k"
MATERIALIZED = DEFAULT.replace("DEFAULT", "MATERIALIZED")
CHECK = "CREATE TABLE t (k UInt32, a UInt8, CONSTRAINT c CHECK k != 5)" + ENGINE + "ORDER BY k"
PARTITION = PLAIN + "PARTITION BY throwIf(k = 5, 'part') ORDER BY k"
BLOCK_PER_ROW = {
    "max_insert_block_size": "1",
    "min_insert_block_size_rows": "1",
    "min_insert_block_size_bytes": "1",
    "max_block_size": "1",
}
LIMIT = {"max_partitions_per_insert_block": "1"}

BAD, FIVE, THROWS = '{"k":"x","a":0}', '{"k":5,"a":0}', '{"k":0,"a":1}'
FINE = '{"k":1,"a":0}'

# name, CREATE, the body, the same body without the body's own fault, settings
CASES = [
    ("filter, then a malformed row", PLAIN + "ORDER BY k", [THROWS, BAD], [THROWS, FINE], {}),
    ("a malformed row, then filter", PLAIN + "ORDER BY k", [BAD, THROWS], [FINE, THROWS], {}),
    ("filter, then DEFAULT", DEFAULT, [THROWS, FIVE], [THROWS, FINE], {}),
    ("DEFAULT, then filter", DEFAULT, [FIVE, THROWS], [FINE, THROWS], {}),
    ("DEFAULT and filter on one row", DEFAULT, ['{"k":5,"a":1}'], [THROWS], {}),
    ("filter, then MATERIALIZED", MATERIALIZED, [THROWS, FIVE], [THROWS, FINE], {}),
    ("MATERIALIZED, then filter", MATERIALIZED, [FIVE, THROWS], [FINE, THROWS], {}),
    ("CHECK, then filter", CHECK, [FIVE, THROWS], [FINE, THROWS], {}),
    ("filter, then CHECK", CHECK, [THROWS, FIVE], [THROWS, FINE], {}),
    ("partition key, then filter", PARTITION, [FIVE, THROWS], [FINE, THROWS], {}),
    ("filter, then partition key", PARTITION, [THROWS, FIVE], [THROWS, FINE], {}),
    (
        "partition limit, then filter",
        PLAIN + "PARTITION BY k ORDER BY k",
        [FINE, '{"k":2,"a":0}', '{"k":3,"a":1}'],
        [FINE, FINE, '{"k":1,"a":1}'],
        LIMIT,
    ),
]

# what one document says about its failure: outcome, code, err, refused_at, refused_row
Said = tuple


def judge(body: Said, filtered: Said, both: Said, row_errors: list[tuple] | None = None) -> str | None:
    """None when `both` speaks of exactly one of the two failures. `row_errors`
    is a batch's (code, err) of each `e` row; None for an insert."""
    if body[0] == "accepted":
        return f"the body alone does not fail: {body}"
    if row_errors is not None and both[0] == "accepted":
        if row_errors and all(e == filtered[1:3] for e in row_errors):
            return None
        return f"an accepted batch without the filter's failure on a row: {row_errors}"
    if body == filtered:
        return f"the two failures cannot be told apart: {body}"
    if both == body or (row_errors is None and both == filtered):
        return None
    return f"it speaks of no single failure: {both}; the body's is {body}, the filter's {filtered}"


def selftest() -> int:
    body = ("rejected", 27, b"cannot parse", "row", 1)
    filt = ("rejected", 395, b"where", "where", None)
    cases = [
        ("the body's failure", (body, filt, body), True),
        ("the filter's failure", (body, filt, filt), True),
        ("the filter's code under the body's site", (body, filt, ("rejected", 395, b"where", "row", 1)), False),
        ("the body's text beside the filter's code", (body, filt, ("rejected", 395, b"cannot parse", "where", None)), False),
        ("another row", (body, filt, ("rejected", 27, b"cannot parse", "row", 0)), False),
        ("a row beside `where`", (body, filt, ("rejected", 395, b"where", "where", 0)), False),
        ("a third failure", (body, filt, ("rejected", 252, b"parts", "body_step", None)), False),
        ("an accepted insert", (body, filt, ("accepted", 0, b"", None, None)), False),
        ("a body that does not fail", (("accepted", 0, b"", None, None), filt, filt), False),
        ("two failures that look alike", (filt, filt, filt), False),
        ("a batch with the filter's failure on its row", (body, filt, ("accepted", 0, b"", None, None), [(395, b"where")]), True),
        ("an accepted batch with no failed row", (body, filt, ("accepted", 0, b"", None, None), []), False),
        ("an accepted batch with another code on its row", (body, filt, ("accepted", 0, b"", None, None), [(27, b"where")]), False),
        ("a batch refused at `where`", (body, filt, filt, []), False),
    ]
    bad = [name for name, args, good in cases if (judge(*args) is None) != good]
    for name in bad:
        print(f"check-two-failures selftest FAILED: {name}", file=sys.stderr)
    if not bad:
        print(f"check-two-failures selftest: ok ({len(cases)} cases, {sum(not g for _, _, g in cases)} planted reds)")
    return 1 if bad else 0


def run(versions: list[str]) -> int:
    import chtypes

    chtypes.setup(timezone="UTC")
    registry = chtypes.Registry()
    ran = failed = 0

    def said(r) -> Said:
        site = None if r.refused_at is None else str(getattr(r.refused_at, "value", r.refused_at))
        return (str(getattr(r.outcome, "value", r.outcome)), int(r.err_code), bytes(r.err_msg), site, getattr(r, "refused_row", None))

    for version in versions:
        library = registry.for_version(version)
        for name, ddl, rows, repaired, settings in CASES:
            schema = library.compile_table(ddl)
            row_filter = schema.compile_filter(WHERE)
            for blocks, more in (("one block", {}), ("a block per row", BLOCK_PER_ROW)):
                st = {**settings, **more}
                text, fine = (("\n".join(r) + "\n").encode() for r in (rows, repaired))
                fmt = chtypes.Format.JSON_EACH_ROW

                def insert(body, f, schema=schema, st=st, fmt=fmt):
                    return said(schema.insert(fmt, body, None, settings=st, row_filter=f))

                alone = insert(text, None)
                filtered = insert(fine, row_filter)
                wrong = [] if filtered[0] == "rejected" and filtered[3] == "where" else [f"the filter alone does not fail: {filtered}"]
                if not wrong:
                    batch = schema.rows(fmt, text, settings=st, row_filter=row_filter)
                    errors = [(int(r.verdict_code), bytes(r.verdict_err)) for r in batch.rows if str(getattr(r.verdict, "value", r.verdict)) == "e"]
                    wrong = [
                        f"{call}: {w}"
                        for call, w in (
                            ("insert", judge(alone, filtered, insert(text, row_filter))),
                            ("batch", judge(said(schema.rows(fmt, text, settings=st)), filtered, said(batch), errors)),
                        )
                        if w
                    ]
                ran += 1
                failed += bool(wrong)
                for w in wrong:
                    print(f"{version}: {name}, {blocks}: {w}", file=sys.stderr)
    want = len(versions) * len(CASES) * 2
    if ran != want or not ran:
        print(f"check-two-failures: ran {ran} of {want} cases", file=sys.stderr)
        return 1
    print(f"check-two-failures: {ran - failed} of {ran} cases ok on {', '.join(versions)}")
    return 1 if failed else 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["--selftest"]:
        sys.exit(selftest())
    if not args or any(a.startswith("-") for a in args):
        sys.exit(__doc__)
    sys.exit(run(args))
