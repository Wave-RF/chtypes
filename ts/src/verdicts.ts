/**
 * An answer to a call that was given a filter is checked for a verdict on each
 * row and for its counts (`spec/abi-v2/docs.md`, `content:batch`,
 * `content:insert_result` and `content:filter_result`). One without them is no
 * answer: the call raises an `InternalError`, as for any document that breaks
 * the library's contract, and nothing of it is handed out. This reads the
 * document's shape and nothing else. Only an accepted outcome hands anything
 * out, so no other is an error here.
 */

import { FilterOutcome, internalError, Outcome } from './abi2/index.js';
import type { BatchResult, FilterResult, InsertResult } from './documents.js';

const NO_VERDICTS = "the library's answer has no verdicts although a filter was given";

const accepted = (outcome: Outcome): boolean => outcome === Outcome.Accepted || outcome === Outcome.AcceptedPoisoned;

/**
 * With a filter the document carries `rows_passed` and `rows_cut`, for an empty body too (`counted` says it does: the
 * result reads an absent count as 0), and every row carries a verdict, a skipped one too, whatever the document groups.
 */
export function checkBatchVerdicts(r: BatchResult, counted: boolean): void {
  if (!accepted(r.outcome)) return;
  if (!counted) throw internalError(`${NO_VERDICTS} (batch)`);
  for (const [i, row] of r.rows.entries()) {
    if (row.verdict === undefined) throw internalError(`${NO_VERDICTS} (batch, row ${i})`);
  }
}

/** With a filter the document carries `rows_passed`, `rows_cut` and `rows_undecided`, for an empty body too. */
export function checkInsertVerdicts(r: InsertResult): InsertResult {
  const counted = r.rowsPassed !== undefined && r.rowsCut !== undefined && r.rowsUndecided !== undefined;
  if (accepted(r.outcome) && !counted) throw internalError(`${NO_VERDICTS} (insert_result)`);
  return r;
}

/** An evaluation that answers has one verdict per row read. */
export function checkFilterVerdicts(r: FilterResult): FilterResult {
  if (r.outcome === FilterOutcome.Ok && r.verdicts.length !== r.rowsRead) {
    throw internalError(`${NO_VERDICTS} (filter_result, ${r.verdicts.length} verdicts for ${r.rowsRead} rows)`);
  }
  return r;
}
