"""An answer to a call that was given a filter is checked for a verdict on each
row and for its counts (spec/abi-v2/docs.md, content:batch, content:insert_result,
content:filter_result). One without them is no answer: the call raises
`InternalError`, as for any document that breaks the library's contract, and
nothing of it is handed out. This reads the document's shape and nothing else. Only
an accepted outcome hands anything out, so no other is an error here."""

from __future__ import annotations

from .errors import _internal
from .results import BatchResult, FilterOutcome, FilterResult, InsertResult, Outcome

_NO_VERDICTS = "the library's answer has no verdicts although a filter was given"
_ACCEPTED = (Outcome.ACCEPTED, Outcome.ACCEPTED_POISONED)


def batch(result: BatchResult, counted: bool) -> None:
    """With a filter the document carries `rows_passed` and `rows_cut`, for an empty
    body too (`counted` says it does: the result reads an absent count as 0), and
    every row carries a verdict, a skipped one too, whatever the document groups."""
    if result.outcome in _ACCEPTED:
        if not counted:
            raise _internal(f"{_NO_VERDICTS} (batch)")
        for i, row in enumerate(result.rows):
            if row.verdict is None:
                raise _internal(f"{_NO_VERDICTS} (batch, row {i})")


def insert(result: InsertResult) -> InsertResult:
    """With a filter the document carries `rows_passed`, `rows_cut` and
    `rows_undecided`, for an empty body too."""
    counts = (result.rows_passed, result.rows_cut, result.rows_undecided)
    if result.outcome in _ACCEPTED and None in counts:
        raise _internal(f"{_NO_VERDICTS} (insert_result)")
    return result


def evaluation(result: FilterResult) -> FilterResult:
    """An evaluation that answers has one verdict per row read."""
    if result.outcome is FilterOutcome.OK and len(result.verdicts) != result.rows_read:
        raise _internal(
            f"{_NO_VERDICTS} (filter_result, {len(result.verdicts)} verdicts"
            f" for {result.rows_read} rows)"
        )
    return result
