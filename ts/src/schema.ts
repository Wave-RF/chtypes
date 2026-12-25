/**
 * `Schema`, `Filter` and `Block`: the compiled objects of `docs/reference/bindings-v1.md` §2.
 *
 * Every public call makes exactly one ABI call over the generated, typed
 * layer, then decodes the document it returned (`./documents.ts`) and
 * computes nothing. The per-call zone is the `session_timezone` key of the
 * call's settings and nothing more (`./settings.ts`).
 *
 * Handles. Every use of an object, as the receiver, an argument or an option,
 * gets the generated layer's handle from `./objects.ts`, which raises a
 * `UsageError` before any C call for one that is closed or was not made here.
 * A filter or a block holds a counted reference to its schema inside the
 * library, so a binding object neither holds its parent alive nor orders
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
import { asRejection, Objects } from './objects.js';
import { checkOptions, OPTIONS } from './options.js';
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
import { checkFilterVerdicts, checkInsertVerdicts } from './verdicts.js';

/** Options of `Library.compileTable`: the profile settings a schema compiles under, and the zone that profile defaults to. */
export interface CompileOptions {
  readonly settings?: Settings | undefined;
  /** In a compile profile it is a default for later calls on the schema; a compiled type always takes the image zone, never the profile's. Bytes that are not valid UTF-8 are sent in the `{"b64": ...}` object form. */
  readonly sessionTimezone?: SettingValue | undefined;
  /**
   * Compile on this server (`Library.newServer`): the schema's home zone is the
   * server's timezone, the server's settings layer under the schema's own, and a
   * Replicated engine's ZooKeeper path and replica name expand the server's
   * macros. A server that can't be used (closed, `null`, or not made by `newServer`) is a
   * `UsageError`, raised before any call; a server from another library is that
   * library's own refusal, also a `UsageError`.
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
  /** A compiled filter evaluated over the body in the same call. A filter that can't be used (closed, `null`, or not made by `compileFilter`) is a `UsageError`; leave the option out, or `undefined`, for no filter. */
  readonly rowFilter?: Filter | undefined;
  /** Ask for an export in this format; absent means none. */
  readonly exportFormat?: Format | undefined;
  /** The document groups to carry; absent means 0, the lean result; pass `DocFlags.All` for every group. */
  readonly docFlags?: number | undefined;
}

/** Options of `Schema.insert`: the INSERT's settings, column list and `insert_options` members, and its row filter. */
export interface InsertCallOptions extends RowOptions {
  /** A compiled filter that judges each row as the INSERT computes it, with its `DEFAULT` and `MATERIALIZED` values: only the `t` rows are output. Absent (NULL to the library) outputs every accepted row. A filter that can't be used is a `UsageError`, as for `Schema.rows`. */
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

const filters = new Objects<FilterHandle>('Filter');
const blocks = new Objects<BlockHandle>('Block');
const schemas = new Objects<SchemaHandle>('Schema');

/**
 * The handle of a `rowFilter` option, `null` for none. Only `undefined` is the option left out: a `compileFilter` that
 * failed throws, and leaves no `undefined` behind (in Go, where it returns nil, a nil filter is an error). `null` and
 * every other value that is not a live filter is a `UsageError`.
 */
function filterOf(rowFilter: Filter | undefined): FilterHandle | null {
  return rowFilter === undefined ? null : filters.of(rowFilter);
}

/** A compiled `WHERE`-style expression bound to a schema. It holds its own zone, fixed at compile. */
export class Filter {
  readonly #calls: Calls;

  /** Not for callers: use `Schema.compileFilter`. */
  constructor(calls: Calls, handle: FilterHandle) {
    this.#calls = calls;
    filters.made(this, handle);
  }

  /** Evaluate over a body. */
  rows(format: Format, body: Uint8Array, options: EvalOptions = {}): FilterResult {
    checkOptions(options, OPTIONS.filterRows);
    const self = filters.of(this);
    return checkFilterVerdicts(
      decodeFilterResult(
        this.#calls.filterEvalBody(
          self,
          format,
          bodyIn(body),
          encodeSettings(options.settings, options.sessionTimezone),
          encodeColumns(options.columns),
          encodeInsertOptions(options),
        ),
      ),
    );
  }

  /** `rows`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). */
  rowsAsync(format: Format, body: Uint8Array, options: EvalOptions & AsyncOptions = {}): Promise<FilterResult> {
    return asRejection(() => {
      checkOptions(options, OPTIONS.filterRowsAsync);
      const self = filters.of(this);
      return callAsync(this.#calls, options.signal, {
        name: SYMBOL.FILTER_EVAL_BODY,
        handles: [self],
        args: ([f], cancelId) => [
          f,
          format,
          asBuffer(bodyIn(body)),
          encodeSettings(options.settings, options.sessionTimezone),
          encodeColumns(options.columns),
          encodeInsertOptions(options, cancelId),
        ],
        decode: (outs) => checkFilterVerdicts(decodeFilterResult(outs.out as Buffer)),
      });
    });
  }

  /** Evaluate over a parsed block. The filter brings its zone and the block brought its parse zone, so there are no settings here. Not cancelable, and so with no asynchronous twin. */
  eval(block: Block): FilterResult {
    const self = filters.of(this);
    return checkFilterVerdicts(decodeFilterResult(this.#calls.filterEvalBlock(self, blocks.of(block))));
  }

  /** Release this filter; idempotent. */
  close(): void {
    filters.close(this);
  }

  [Symbol.dispose](): void {
    this.close();
  }
}

/** A body parsed once, evaluated by any number of filters. */
export class Block {
  /** Not for callers: use `Schema.parseBlock`. */
  constructor(handle: BlockHandle) {
    blocks.made(this, handle);
  }

  /** Release this block; idempotent. */
  close(): void {
    blocks.close(this);
  }

  [Symbol.dispose](): void {
    this.close();
  }
}

/** A compiled `CREATE TABLE`: describe it, preview rows and bodies against it, compile filters and parse blocks over it. */
export class Schema {
  readonly #calls: Calls;

  /** Not for callers: use `Library.compileTable`. */
  constructor(calls: Calls, handle: SchemaHandle) {
    this.#calls = calls;
    schemas.made(this, handle);
  }

  /** The columns, in declared order. */
  describe(): SchemaDescription {
    const self = schemas.of(this);
    return decodeSchemaDescription(this.#calls.schemaDescribe(self));
  }

  /** One row. */
  row(format: Format, body: Uint8Array, options: RowOptions = {}): RowResult {
    checkOptions(options, OPTIONS.row);
    const self = schemas.of(this);
    return decodeRow(
      this.#calls.previewRow(
        self,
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
    checkOptions(options, OPTIONS.rows);
    const self = schemas.of(this);
    const filter = filterOf(options.rowFilter);
    const exporting = options.exportFormat !== undefined;
    const out = this.#calls.previewBatch(
      self,
      format,
      bodyIn(body),
      encodeSettings(options.settings, options.sessionTimezone),
      encodeColumns(options.columns),
      filter,
      exporting ? (options.exportFormat as number) : EXPORT_NONE,
      options.docFlags ?? 0,
      encodeInsertOptions(options),
    );
    return decodeBatch(out.out, exporting ? out.outExport : undefined, filter !== null);
  }

  /**
   * One synchronous INSERT of a whole body (`chs_preview_insert`), streamed block by block as a server streams it:
   * the outcome, the counts and the output rows in `outFormat`, with no per-row documents. A refusal or a decline
   * is the result, never an error; only misuse and internal errors raise. `outFormat` is `EXPORT_NONE` (validate
   * only: `output` is `undefined`) or a `Format` the build can write. The output exists only if the whole call
   * succeeded; an `e` verdict from the filter fails the call. Synchronous; `insertAsync` is the cancelable twin.
   */
  insert(format: Format, body: Uint8Array, outFormat: Format | typeof EXPORT_NONE, options: InsertCallOptions = {}): InsertResult {
    checkOptions(options, OPTIONS.insert);
    const self = schemas.of(this);
    const filter = filterOf(options.rowFilter);
    const out = this.#calls.previewInsert(
      self,
      format,
      bodyIn(body),
      encodeSettings(options.settings, options.sessionTimezone),
      encodeColumns(options.columns),
      filter,
      outFormat as number,
      encodeInsertOptions(options),
    );
    const result = decodeInsert(out.out, outFormat === EXPORT_NONE ? undefined : out.outRows);
    return filter === null ? result : checkInsertVerdicts(result);
  }

  /** Compile a filter. Its zone is fixed here. */
  compileFilter(expr: BytesIn, options: FilterOptions = {}): Filter {
    checkOptions(options, OPTIONS.compileFilter);
    const self = schemas.of(this);
    return new Filter(
      this.#calls,
      this.#calls.filterCreate(
        self,
        bytesIn(expr, 'the filter expression'),
        encodeParams(options.params),
        encodeSettings(options.settings, options.sessionTimezone),
        encodeFilterOptions(options),
      ),
    );
  }

  /** Parse a body once. */
  parseBlock(format: Format, body: Uint8Array, options: RowOptions = {}): Block {
    checkOptions(options, OPTIONS.parseBlock);
    const self = schemas.of(this);
    return new Block(
      this.#calls.blockCreate(
        self,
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
    return asRejection(() => {
      checkOptions(options, OPTIONS.rowAsync);
      const self = schemas.of(this);
      return callAsync(this.#calls, options.signal, {
        name: SYMBOL.PREVIEW_ROW,
        handles: [self],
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
    });
  }

  /** `rows`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). */
  rowsAsync(format: Format, body: Uint8Array, options: RowsOptions & AsyncOptions = {}): Promise<BatchResult> {
    return asRejection(() => {
      checkOptions(options, OPTIONS.rowsAsync);
      const self = schemas.of(this);
      const filter = filterOf(options.rowFilter);
      const exporting = options.exportFormat !== undefined;
      return callAsync(this.#calls, options.signal, {
        name: SYMBOL.PREVIEW_BATCH,
        handles: [self, filter],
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
        decode: (outs) => decodeBatch(outs.out as Buffer, exporting ? (outs.out_export as Buffer) : undefined, filter !== null),
      });
    });
  }

  /** `insert`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). */
  insertAsync(
    format: Format,
    body: Uint8Array,
    outFormat: Format | typeof EXPORT_NONE,
    options: InsertCallOptions & AsyncOptions = {},
  ): Promise<InsertResult> {
    return asRejection(() => {
      checkOptions(options, OPTIONS.insertAsync);
      const self = schemas.of(this);
      const filter = filterOf(options.rowFilter);
      return callAsync(this.#calls, options.signal, {
        name: SYMBOL.PREVIEW_INSERT,
        handles: [self, filter],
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
        decode: (outs) => {
          const result = decodeInsert(outs.out as Buffer, outFormat === EXPORT_NONE ? undefined : (outs.out_rows as Buffer));
          return filter === null ? result : checkInsertVerdicts(result);
        },
      });
    });
  }

  /** `parseBlock`, off the event loop: the same call and the same answer, cancelable through `options.signal` (a `CallCanceledError`). A block parsed after the signal aborted is freed, never returned. */
  parseBlockAsync(format: Format, body: Uint8Array, options: RowOptions & AsyncOptions = {}): Promise<Block> {
    return asRejection(() => {
      checkOptions(options, OPTIONS.parseBlockAsync);
      const self = schemas.of(this);
      return callAsync(this.#calls, options.signal, {
        name: SYMBOL.BLOCK_CREATE,
        handles: [self],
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
    });
  }

  /** Release this schema; idempotent. Filters and blocks made from it keep working. An asynchronous call in flight keeps the schema until it returns; `close` does not cancel it. */
  close(): void {
    schemas.close(this);
  }

  [Symbol.dispose](): void {
    this.close();
  }
}
