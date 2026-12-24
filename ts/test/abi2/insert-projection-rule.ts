/**
 * The projection rule of `chs_preview_insert` as a function over this binding's
 * decoded results: `scripts/abi-v2/check-insert-projection.py`'s `evaluate`, rule
 * by rule and in the same order. A test helper, not public API.
 *
 * `projectionVerdict(insert, outputBytes, batch, exportBytes, outputFormat, rawInsert)`
 * returns the FIRST violated rule, or the carve-out the case is equal by, or
 * equal. The output and the export bytes are passed on their own because a
 * decoded result hides the buffer of an output that does not exist (as it
 * should), while the rule is about exactly the buffers a broken library could
 * hand out anyway. `rawInsert` is the insert document as parsed JSON: the public
 * `InsertResult` has no `export_declined*` member, and the rule must still see
 * one that a broken library wrote.
 *
 * Whether the batch carried a filter is read off its rows: a verdict is present
 * on every row exactly when the call had a filter (`batch.verdict_iff_filter`),
 * and `BatchResult.rowsPassed` defaults to 0, so it cannot say. A filtered batch
 * of no rows would read as unfiltered here; the fixture holds none.
 */

import { isDeepStrictEqual } from 'node:util';
import type { BatchResult, InsertResult } from '../../src/documents.js';

export const RULES = [
  'e_row_rejects',
  'where_before_later_steps',
  'where_block_throw',
  'export_decline_is_call_decline',
  'shared_members',
  'counts',
  'err_prefix',
  'err_suffix',
  'output_presence',
  'non_t_row',
  'line_output',
  'native_output',
] as const;
export const EXCEPTIONS = ['generator_draw'] as const;

/** A case's `facts`: one thing about the server that neither document says. */
export interface ProjectionFacts {
  readonly site_without_filter?: string;
  readonly refused_after_where?: boolean;
  readonly block_throw?: { readonly code: number; readonly err: string };
}

export type ProjectionVerdict =
  | { readonly kind: 'equal' }
  | { readonly kind: 'exception'; readonly name: (typeof EXCEPTIONS)[number] }
  | { readonly kind: 'violates'; readonly rule: (typeof RULES)[number] };

const EQUAL: ProjectionVerdict = { kind: 'equal' };
const violates = (rule: (typeof RULES)[number]): ProjectionVerdict => ({ kind: 'violates', rule });

// ClickHouse's own row-reader suffix: a colon, a space, `(at row N)` and a line feed. Matched on latin1
// text with no trimming, and `$` without the m flag matches only at the very end in JavaScript.
const SUFFIX = /^: \(at row [0-9]+\)\n$/;

/** A present, empty map (the document's `{}`), never `undefined`. */
function isEmptyMap(m: ReadonlyMap<string, number> | undefined): boolean {
  return m !== undefined && m.size === 0;
}

function buffersEqual(a: readonly Buffer[], b: readonly Buffer[]): boolean {
  return a.length === b.length && a.every((x, i) => x.equals(b[i] as Buffer));
}

function optBuffersEqual(a: readonly Buffer[] | undefined, b: readonly Buffer[] | undefined): boolean {
  return a === undefined || b === undefined ? a === b : buffersEqual(a, b);
}

/** The number of lines `bytes.splitlines(keepends=True)` yields: a terminator is `\n`, `\r` or `\r\n`. */
function lineCount(b: Buffer): number {
  let n = 0;
  let start = 0;
  for (let i = 0; i < b.length; i++) {
    if (b[i] === 0x0a || b[i] === 0x0d) {
      if (b[i] === 0x0d && b[i + 1] === 0x0a) i++;
      n++;
      start = i + 1;
    }
  }
  return start < b.length ? n + 1 : n;
}

export function projectionVerdict(
  ins: InsertResult,
  out: Buffer | undefined,
  batch: BatchResult,
  exp: Buffer | undefined,
  outputFormat: string,
  rawInsert: Record<string, unknown>,
  facts: ProjectionFacts = {},
): ProjectionVerdict {
  const rows = batch.rows;
  const verdicts = rows.map((r) => r.verdict);
  const filtered = rows.length > 0 && verdicts.every((v) => v !== undefined);

  // partition_count is 0 on a rejected insert when the batch carries it.
  const wantPartitions = batch.partitionCount !== undefined && ins.outcome === 'rejected' ? 0 : batch.partitionCount;
  const partitionsOk = ins.partitionCount === wantPartitions;

  // e_row_rejects, where_before_later_steps, where_block_throw: the call is rejected with the throw's own
  // code and err, and carries no row's result.
  const accepted = batch.outcome === 'accepted';
  const first = accepted || facts.refused_after_where === true ? rows[verdicts.indexOf('e')] : undefined;
  const thrown =
    facts.block_throw !== undefined
      ? { rule: 'where_block_throw' as const, code: facts.block_throw.code, err: Buffer.from(facts.block_throw.err) }
      : first !== undefined
        ? { rule: accepted ? ('e_row_rejects' as const) : ('where_before_later_steps' as const), code: first.verdictCode, err: first.verdictErr }
        : undefined;
  if (thrown !== undefined) {
    const ok =
      ins.outcome === 'rejected' &&
      ins.errCode === thrown.code &&
      ins.errMsg.equals(thrown.err ?? Buffer.alloc(0)) &&
      ins.refusedAt === (facts.site_without_filter ?? 'where') &&
      ins.rowsPassed === 0 &&
      ins.rowsCut === 0 &&
      ins.rowsUndecided === 0 &&
      isEmptyMap(ins.rowsUndecidedReasons) &&
      (thrown.rule !== 'e_row_rejects' || ins.rowsRead === batch.rowsRead) &&
      partitionsOk &&
      out === undefined;
    return ok ? EQUAL : violates(thrown.rule);
  }

  // export_decline_is_call_decline: a declined export of an accepted batch is the insert's whole-call decline.
  const declined = batch.outcome === 'accepted' && (batch.exportDeclined.length > 0 || batch.exportDeclinedReason !== undefined);
  if (declined) {
    if (
      !(
        ins.outcome === 'unsupported' &&
        ins.reason === batch.exportDeclinedReason &&
        ins.errCode === -2 &&
        ins.refusedAt === 'body_step' &&
        ins.exportColumns === undefined &&
        out === undefined &&
        ins.errMsg.equals(batch.exportDeclined) &&
        (!filtered || (ins.rowsPassed === 0 && ins.rowsCut === 0 && ins.rowsUndecided === 0 && isEmptyMap(ins.rowsUndecidedReasons)))
      )
    ) {
      return violates('export_decline_is_call_decline');
    }
  }

  // shared_members: every member both documents may carry, equal and absent where absent.
  // An insert document never carries export_declined*; a declined output replaces the call's decline members.
  if (['export_declined', 'export_declined_b64', 'export_declined_reason'].some((k) => k in rawInsert)) return violates('shared_members');
  // The batch decoder reads an absent count as 0, so a count is absent on the batch exactly when it had no filter.
  const batchPassed = filtered ? batch.rowsPassed : undefined;
  const batchCut = filtered ? batch.rowsCut : undefined;
  if (
    !(
      (declined || (batch.outcome === ins.outcome && batch.errCode === ins.errCode && batch.reason === ins.reason && batch.refusedAt === ins.refusedAt)) &&
      batch.rowsRead === ins.rowsRead &&
      batch.rowsSkipped === ins.rowsSkipped &&
      buffersEqual(batch.unsupportedSettings, ins.unsupportedSettings) &&
      isDeepStrictEqual(batch.framing, ins.framing) &&
      partitionsOk &&
      (declined || optBuffersEqual(batch.exportColumns, ins.exportColumns)) &&
      (declined || (batchPassed === ins.rowsPassed && batchCut === ins.rowsCut))
    )
  ) {
    return violates('shared_members');
  }

  // counts
  const t = verdicts.filter((v) => v === 't').length;
  const f = verdicts.filter((v) => v === 'f').length;
  // The d rows are the accepted rows whose verdict is d, counted by verdict_reason (a record skipped under
  // the error allowance is in rows_skipped only).
  const dRows = rows.filter((r) => r.verdict === 'd' && r.outcome === 'accepted');
  const d = dRows.length;
  if (filtered) {
    const good = batch.outcome === 'accepted' ? batch.rowsPassed === t && batch.rowsCut === f + d : batch.rowsPassed === 0 && batch.rowsCut === 0;
    const want = ins.outcome === 'accepted' ? [t, f + d, d] : [0, 0, 0];
    const wantReasons = new Map<string, number>();
    if (ins.outcome === 'accepted') {
      for (const r of dRows) {
        const k = r.verdictReason ?? '';
        wantReasons.set(k, (wantReasons.get(k) ?? 0) + 1);
      }
    }
    const got = ins.rowsUndecidedReasons;
    const sum = got === undefined ? 0 : [...got.values()].reduce((a, b) => a + b, 0);
    if (
      !(
        good &&
        ins.rowsPassed === want[0] &&
        ins.rowsCut === want[1] &&
        ins.rowsUndecided === want[2] &&
        got !== undefined &&
        got.size === wantReasons.size &&
        [...wantReasons].every(([k, n]) => got.get(k) === n) &&
        sum === ins.rowsUndecided
      )
    ) {
      return violates('counts');
    }
  } else if (ins.rowsPassed !== undefined || ins.rowsCut !== undefined || ins.rowsUndecided !== undefined || ins.rowsUndecidedReasons !== undefined) {
    return violates('counts');
  }

  // err: the batch's, plus a remainder that is empty or the row-reader suffix (a declined output's err is the decline text, checked above)
  if (!declined) {
    const be = batch.errMsg;
    const ie = ins.errMsg;
    if (ie.length < be.length || !ie.subarray(0, be.length).equals(be)) return violates('err_prefix');
    const rest = ie.subarray(be.length);
    if (rest.length > 0 && !SUFFIX.test(rest.toString('latin1'))) return violates('err_suffix');
  }

  // output
  if ((exp === undefined) !== (out === undefined)) return violates('output_presence');
  if (out === undefined || exp === undefined) return EQUAL;
  if (rows.some((r) => r.columns.some((c) => c.source === 'default_generated'))) {
    return { kind: 'exception', name: 'generator_draw' };
  }
  if (outputFormat === 'Native') return out.equals(exp) ? EQUAL : violates('native_output');
  const spans = batch.spans ?? [];
  const tLines: Buffer[] = [];
  verdicts.forEach((v, i) => {
    const s = spans[i];
    if ((v === undefined || v === 't') && s !== null && s !== undefined) tLines.push(exp.subarray(s.off, s.off + s.len));
  });
  // The spans of non-t rows are null, so a stray row is seen as a line beyond the t rows.
  if (lineCount(out) > tLines.length) return violates('non_t_row');
  return out.equals(Buffer.concat(tLines)) ? EQUAL : violates('line_output');
}
