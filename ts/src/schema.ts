/**
 * `Schema`, `Filter` and `Block`: the compiled objects of `docs/reference/bindings-v1.md` §2.
 *
 * Every public call makes exactly one ABI call over the generated, typed
 * layer, then decodes the document it returned (`./documents.ts`) and
 * computes nothing. The per-call zone is the `session_timezone` key of the
 * call's settings and nothing more (`./settings.ts`).
 *
 * Handles. Each object holds the generated layer's handle wrapper, whose
 * `ptr` raises a `UsageError` naming the object once it is closed, before any
 * C call. A filter or a block holds a counted reference to its schema inside
 * the library, so a binding object neither holds its parent alive nor orders
 * its frees: closing a schema while its filters are in use is legal, and
 * `close` is idempotent. A `FinalizationRegistry` per handle class frees what
 * the caller abandons.
 *
 * Asynchronous calls. `row`, `rows`, `insert`, `parseBlock`, `Filter.rows`
 * and `Library.compileTable` each have an `...Async` twin that runs off the
 * event loop and takes an `AbortSignal` (`./cancel.ts`); the synchronous
 * methods are unchanged. An asynchronous call leases every handle it passes,
 * so `close()` of a schema, filter or block while one runs refuses every later
 * call at once and frees once the last call in flight returns. `close()` does
 * NOT cancel those calls: abort their signal for that. `Filter.eval` has no
 * asynchronous twin; the library's block evaluation is not cancelable.
 */

import type { BlockHandle, Calls, FilterHandle, HandleRef, Posture, SchemaHandle } from './abi2/index.js';
import { asBuffer, EXPORT_NONE, type Format, NULL_EXTERNAL, wrapHandle } from './abi2/index.js';
import { SYMBOL } from './abi2/decls.gen.js';
import { type AsyncOptions, callAsync } from './cancel.js';
import {
  type BatchResult,
  decodeBatch,
  decodeFilterResult,
  decodeInsert,
  decodeRow,
  decodeSchemaDescription,
  type FilterResult,
  type InsertResult,
  type RowResult,
  type SchemaDescription,
} from './documents.js';
import type { Server } from './server.js';
import {
  type BytesIn,
  bytesIn,
  encodeColumns,
  encodeFilterOptions,
  encodeInsertOptions,
  encodeParams,
  encodeSettings,
  type ColumnDefault,
  type DeferDefaults,
  type ParamEncoding,
  type SettingValue,
  type Settings,
  type VerdictBasis,
} from './settings.js';

/** Options of `Library.compileTable`: the profile settings a schema compiles under, and the zone that profile defaults to. */
export interface CompileOptions {
  readonly settings?: Settings | undefined;
  /** In a compile profile it is a default for later calls on the schema; a compiled type always takes the image zone, never the profile's. Bytes that are not valid UTF-8 are sent in the `{"b64": ...}` object form. */
  readonly sessionTimezone?: SettingValue | undefined;
  /**
   * Compile on this server (`Library.newServer`): the schema's home zone is the
   * server's timezone, the server's settings layer under the schema's own, and a
   * Replicated engine's ZooKeeper path and replica name expand the server's
   * macros. A closed server is a `UsageError`, raised before any call; a server
   * from another library is that library's own refusal, also a `UsageError`.
   * Absent (or `undefined`) is no server: the schema is on the image's own server.
   */
  readonly server?: Server | undefined;
  /** `schema_options.posture` (ABI v2): how the statement is compiled, `Posture.Create` (the default) as a server's CREATE TABLE, or `Posture.Load` as a server loads the stored definition of a table it holds. */
  readonly posture?: Posture | undefined;
  /** Any other member of `schema_options`: key to its value as JSON text, passed through as given (rule r1; a key also named above keeps this value). Text that is not valid JSON is a `UsageError` before any call. */
  readonly schemaOptionsExtra?: Readonly<Record<string, string>> | undefined;
}

/** Options of `Schema.row` and `Schema.parseBlock`: the settings, the zone, the INSERT column list and the `insert_options` members (ABI v2). */
export interface RowOptions {
  readonly settings?: Settings | undefined;
  /** The per-call zone: written into the settings as `session_timezone`, verbatim. */
  readonly sessionTimezone?: SettingValue | undefined;
  /** The INSERT column list. */
  readonly columns?: readonly BytesIn[] | undefined;
  /** `insert_options.insertable_columns` (ABI v2): the columns an INSERT may supply. Absent leaves the member out (every column); `[]` is sent as `[]` (no column). */
  readonly insertableColumns?: readonly BytesIn[] | undefined;
  /** `insert_options.column_defaults`: per-call DEFAULT overrides. Absent leaves the member out; `[]` is sent as `[]`. */
  readonly columnDefaults?: readonly ColumnDefault[] | undefined;
  /** `insert_options.verdict_basis`. */
  readonly verdictBasis?: VerdictBasis | undefined;
  /** `insert_options.defer_defaults`. */
  readonly deferDefaults?: DeferDefaults | undefined;
  /** `insert_options.memory_limit_bytes` (ABI v2): a per-call memory limit in bytes; `0` is no limit. Reaching it is the library's whole-call decline (`call-memory-budget`), with no partial output. */
  readonly memoryLimitBytes?: bigint | number | string | undefined;
  /** Any other member of `insert_options`: key to its value as JSON text, passed through as given (rule r1; a key also named above keeps this value). Text that is not valid JSON is a `UsageError` before any call. */
  readonly insertOptionsExtra?: Readonly<Record<string, string>> | undefined;
}

/** Options of `Schema.rows`. */
export interface RowsOptions extends RowOptions {
  /** A compiled filter evaluated over the body in the same call. */
  readonly rowFilter?: Filter | undefined;
  /** Ask for an export in this format; absent means none. */
  readonly exportFormat?: Format | undefined;
  /** The document groups to carry; absent means 0, the lean result; pass `DocFlags.All` for every group. */
  readonly docFlags?: number | undefined;
}

/** Options of `Schema.insert`: the INSERT's settings, column list and `insert_options` members, and its row filter. */
export interface InsertCallOptions extends RowOptions {
  /** A compiled filter that judges each row as the INSERT computes it, with its `DEFAULT` and `MATERIALIZED` values: only the `t` rows are output. Absent (NULL to the library) outputs every accepted row. A closed filter is a `UsageError`, never a NULL. */
  readonly rowFilter?: Filter | undefined;
}

/** Options of `Schema.compileFilter`. */
export interface FilterOptions {
  /** Query parameters the expression names (`{p:Type}`). */
  readonly params?: Settings | undefined;
  /** The filter's own zone and profile: fixed when it is compiled, and every evaluation of it runs its WHERE under them. */
  readonly settings?: Settings | undefined;
  readonly sessionTimezone?: SettingValue | undefined;
  /** `filter_options.param_encoding` (ABI v2): how a query parameter's value is read. */
  readonly paramEncoding?: ParamEncoding | undefined;
  /** Any other member of `filter_options`, as `insertOptionsExtra` is for `insert_options`. */
  readonly filterOptionsExtra?: Readonly<Record<string, string>> | undefined;
}

/**
 * Options of `Filter.rows`. The settings are the body's INSERT settings: they decide how the body is parsed and the
 * expressions the INSERT evaluates, never the filter's WHERE.
 * `columns` and the `insert_options` members model the same INSERT as on `Schema.rows` (ABI v2).
 */
export interface EvalOptions {
  readonly settings?: Settings | undefined;
  readonly sessionTimezone?: SettingValue | undefined;
  /** The INSERT column list. */
  readonly columns?: readonly BytesIn[] | undefined;
  /** `insert_options.insertable_columns` (ABI v2): the columns an INSERT may supply. Absent leaves the member out (every column); `[]` is sent as `[]` (no column). */
  readonly insertableColumns?: readonly BytesIn[] | undefined;
  /** `insert_options.column_defaults`: per-call DEFAULT overrides. Absent leaves the member out; `[]` is sent as `[]`. */
  readonly columnDefaults?: readonly ColumnDefault[] | undefined;
  /** `insert_options.verdict_basis`. */
  readonly verdictBasis?: VerdictBasis | undefined;
  /** `insert_options.defer_defaults`. */
  readonly deferDefaults?: DeferDefaults | undefined;
  /** `insert_options.memory_limit_bytes` (ABI v2): a per-call memory limit in bytes; `0` is no limit. Reaching it is the library's whole-call decline (`call-memory-budget`), with no partial output. */
  readonly memoryLimitBytes?: bigint | number | string | undefined;
  /** Any other member of `insert_options`: key to its value as JSON text, passed through as given (rule r1; a key also named above keeps this value). Text that is not valid JSON is a `UsageError` before any call. */
  readonly insertOptionsExtra?: Readonly<Record<string, string>> | undefined;
}

function bodyIn(body: Uint8Array): Uint8Array {
  if (typeof body === 'string') throw new TypeError('chtypes: a body is bytes (a Uint8Array); it never accepts the text type');
  return body;
}

const filterHandles = new WeakMap<Filter, FilterHandle>();

/** A compiled `WHERE`-style expression bound to a schema. It holds its own zone, fixed at compile. */
export class Filter {
  readonly #calls: Calls;
  readonly #h: FilterHandle;

  /** Not for callers: use `Schema.compileFilter`. */
  constructor(calls: Calls, handle: FilterHandle) {
    this.#calls = calls;
    this.#h = handle;
    filterHandles.set(this, handle);
  }

  /** Evaluate over a body. */
  rows(format: Format, body: Uint8Array, options: EvalOptions = {}): FilterResult {
    return decodeFilterResult(
      this.#calls.filterEvalBody(
        this.#h,
        format,
        bodyIn(body),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeColumns(options.columns),
        encodeInsertOptions(options),
      ),
    );
  }

  /** `rows`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). */
  rowsAsync(format: Format, body: Uint8Array, options: EvalOptions & AsyncOptions = {}): Promise<FilterResult> {
    return callAsync(this.#calls, options.signal, {
      name: SYMBOL.FILTER_EVAL_BODY,
      handles: [this.#h],
      args: ([f], cancelId) => [
        f,
        format,
        asBuffer(bodyIn(body)),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeColumns(options.columns),
        encodeInsertOptions(options, cancelId),
      ],
      decode: (outs) => decodeFilterResult(outs.out as Buffer),
    });
  }

  /** Evaluate over a parsed block. The filter brings its zone and the block brought its parse zone, so there are no settings here. Not cancelable, and so with no asynchronous twin. */
  eval(block: Block): FilterResult {
    return decodeFilterResult(this.#calls.filterEvalBlock(this.#h, blockHandles.get(block) as BlockHandle));
  }

  /** Release this filter; idempotent. */
  close(): void {
    this.#h.close();
  }

  [Symbol.dispose](): void {
    this.close();
  }
}

const blockHandles = new WeakMap<Block, BlockHandle>();

/** A body parsed once, evaluated by any number of filters. */
export class Block {
  readonly #h: BlockHandle;

  /** Not for callers: use `Schema.parseBlock`. */
  constructor(handle: BlockHandle) {
    this.#h = handle;
    blockHandles.set(this, handle);
  }

  /** Release this block; idempotent. */
  close(): void {
    this.#h.close();
  }

  [Symbol.dispose](): void {
    this.close();
  }
}

/** A compiled `CREATE TABLE`: describe it, preview rows and bodies against it, compile filters and parse blocks over it. */
export class Schema {
  readonly #calls: Calls;
  readonly #h: SchemaHandle;

  /** Not for callers: use `Library.compileTable`. */
  constructor(calls: Calls, handle: SchemaHandle) {
    this.#calls = calls;
    this.#h = handle;
  }

  /** The columns, in declared order. */
  describe(): SchemaDescription {
    return decodeSchemaDescription(this.#calls.schemaDescribe(this.#h));
  }

  /** One row. */
  row(format: Format, body: Uint8Array, options: RowOptions = {}): RowResult {
    return decodeRow(
      this.#calls.previewRow(
        this.#h,
        format,
        bodyIn(body),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeColumns(options.columns),
        encodeInsertOptions(options),
      ),
    );
  }

  /** A whole body. */
  rows(format: Format, body: Uint8Array, options: RowsOptions = {}): BatchResult {
    const filter = options.rowFilter === undefined ? null : (filterHandles.get(options.rowFilter) as FilterHandle);
    const exporting = options.exportFormat !== undefined;
    const out = this.#calls.previewBatch(
      this.#h,
      format,
      bodyIn(body),
      encodeSettings(options.settings, options.sessionTimezone),
      encodeColumns(options.columns),
      filter,
      exporting ? (options.exportFormat as number) : EXPORT_NONE,
      options.docFlags ?? 0,
      encodeInsertOptions(options),
    );
    return decodeBatch(out.out, exporting ? out.outExport : undefined);
  }

  /**
   * One synchronous INSERT of a whole body (`chs_preview_insert`), streamed block by block as a server streams it:
   * the outcome, the counts and the output rows in `outFormat`, with no per-row documents. A refusal or a decline
   * is the result, never an error; only misuse and internal errors raise. `outFormat` is `EXPORT_NONE` (validate
   * only: `output` is `undefined`) or a `Format` the build can write. The output exists only if the whole call
   * succeeded; an `e` verdict from the filter fails the call. Synchronous; `insertAsync` is the cancelable twin.
   */
  insert(format: Format, body: Uint8Array, outFormat: Format | typeof EXPORT_NONE, options: InsertCallOptions = {}): InsertResult {
    const filter = options.rowFilter === undefined ? null : (filterHandles.get(options.rowFilter) as FilterHandle);
    const out = this.#calls.previewInsert(
      this.#h,
      format,
      bodyIn(body),
      encodeSettings(options.settings, options.sessionTimezone),
      encodeColumns(options.columns),
      filter,
      outFormat as number,
      encodeInsertOptions(options),
    );
    return decodeInsert(out.out, outFormat === EXPORT_NONE ? undefined : out.outRows);
  }

  /** Compile a filter. Its zone is fixed here. */
  compileFilter(expr: BytesIn, options: FilterOptions = {}): Filter {
    return new Filter(
      this.#calls,
      this.#calls.filterCreate(
        this.#h,
        bytesIn(expr, 'the filter expression'),
        encodeParams(options.params),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeFilterOptions(options),
      ),
    );
  }

  /** Parse a body once. */
  parseBlock(format: Format, body: Uint8Array, options: RowOptions = {}): Block {
    return new Block(
      this.#calls.blockCreate(
        this.#h,
        format,
        bodyIn(body),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeColumns(options.columns),
        encodeInsertOptions(options),
      ),
    );
  }

  /** `row`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). */
  rowAsync(format: Format, body: Uint8Array, options: RowOptions & AsyncOptions = {}): Promise<RowResult> {
    return callAsync(this.#calls, options.signal, {
      name: SYMBOL.PREVIEW_ROW,
      handles: [this.#h],
      args: ([s], cancelId) => [
        s,
        format,
        asBuffer(bodyIn(body)),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeColumns(options.columns),
        encodeInsertOptions(options, cancelId),
      ],
      decode: (outs) => decodeRow(outs.out as Buffer),
    });
  }

  /** `rows`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). */
  rowsAsync(format: Format, body: Uint8Array, options: RowsOptions & AsyncOptions = {}): Promise<BatchResult> {
    const exporting = options.exportFormat !== undefined;
    return callAsync(this.#calls, options.signal, {
      name: SYMBOL.PREVIEW_BATCH,
      handles: [this.#h, options.rowFilter === undefined ? null : (filterHandles.get(options.rowFilter) as FilterHandle)],
      args: ([s, f], cancelId) => [
        s,
        format,
        asBuffer(bodyIn(body)),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeColumns(options.columns),
        f ?? NULL_EXTERNAL,
        exporting ? (options.exportFormat as number) : EXPORT_NONE,
        options.docFlags ?? 0,
        encodeInsertOptions(options, cancelId),
      ],
      decode: (outs) => decodeBatch(outs.out as Buffer, exporting ? (outs.out_export as Buffer) : undefined),
    });
  }

  /** `insert`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). */
  insertAsync(
    format: Format,
    body: Uint8Array,
    outFormat: Format | typeof EXPORT_NONE,
    options: InsertCallOptions & AsyncOptions = {},
  ): Promise<InsertResult> {
    return callAsync(this.#calls, options.signal, {
      name: SYMBOL.PREVIEW_INSERT,
      handles: [this.#h, options.rowFilter === undefined ? null : (filterHandles.get(options.rowFilter) as FilterHandle)],
      args: ([s, f], cancelId) => [
        s,
        format,
        asBuffer(bodyIn(body)),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeColumns(options.columns),
        f ?? NULL_EXTERNAL,
        outFormat as number,
        encodeInsertOptions(options, cancelId),
      ],
      decode: (outs) => decodeInsert(outs.out as Buffer, outFormat === EXPORT_NONE ? undefined : (outs.out_rows as Buffer)),
    });
  }

  /** `parseBlock`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). A block parsed after the signal aborted is freed, never returned. */
  parseBlockAsync(format: Format, body: Uint8Array, options: RowOptions & AsyncOptions = {}): Promise<Block> {
    return callAsync(this.#calls, options.signal, {
      name: SYMBOL.BLOCK_CREATE,
      handles: [this.#h],
      args: ([s], cancelId) => [
        s,
        format,
        asBuffer(bodyIn(body)),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeColumns(options.columns),
        encodeInsertOptions(options, cancelId),
      ],
      decode: (outs) => new Block(wrapHandle(this.#calls.raw, outs.out as HandleRef) as BlockHandle),
    });
  }

  /** Release this schema; idempotent. Filters and blocks made from it keep working. An asynchronous call in flight keeps the schema until it returns; `close` does not cancel it. */
  close(): void {
    this.#h.close();
  }

  [Symbol.dispose](): void {
    this.close();
  }
}
