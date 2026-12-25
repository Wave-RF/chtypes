/**
 * The generic, data-driven call engine over the typed table `defineRawFunctions`
 * builds for one opened ABI v2 image (plan §3.3(d) happens in `./loader.ts`,
 * which calls `./libc.ts`'s `ffiOpen` then this file's `defineRawFunctions`).
 *
 * This is the "invoke by name" dispatcher the plan asks of this emitter
 * (scripts/abi-v1/emit/ts.py): given a `SYMBOL.*` name and a resolved
 * argument array, it marshals, calls and decodes GENERICALLY, reading only
 * `./decls.gen.ts`'s `FUNCTION_SPECS` to know a function's shape. See
 * emit/ts.py's module docstring for why this is ONE generic routine rather
 * than 38 generated near-duplicates: ffi-rs 1.3.7 can only call a symbol
 * already known BY NAME (there is no "call this resolved pointer" API), so
 * every chs_* call already goes through one mechanism (`define`/`load` by
 * name) — a per-function body would only restate the same few
 * parameter-kind branches 38 times.
 *
 * Every chs_* name this file ever sees comes from `./decls.gen.ts` (as a
 * `FUNCTION_SPECS`/`SYMBOL` value — `FUNCTION_SPECS`'s own keys, read
 * through `Object.entries`, double as the `define()` table's keys; see
 * `defineRawFunctions`'s own comment for why that must be the REAL chs_*
 * name) or from a caller's own runtime data (cases.json, parsed at
 * runtime); this file's own source never spells one.
 */

import {
  createExternalBuffer,
  createPointer,
  DataType,
  define,
  freePointer,
  isNullPointer,
  type JsExternal,
  PointerType,
  restorePointer,
} from 'ffi-rs';
import { BUF_HANDLE, FUNCTION_SPECS, type FunctionSpec, type ParamSpec, STATUS_NAMES, SYMBOL } from './decls.gen.js';
import { type CallErrorFields, internalError } from './errors.js';
import { errorForStatus } from './errmap.gen.js';
import { Status } from './vocab.gen.js';
import { readCString } from './libc.js';

const { External, I32, U32, I64, U64, Void, U8Array } = DataType;

function scalarDataType(type: string | null): DataType {
  switch (type) {
    case 'int32':
    case 'int':
      return I32;
    case 'uint32':
      return U32;
    case 'int64':
      return I64;
    case 'uint64':
    case 'size':
      return U64;
    case 'cstr_static':
    case 'u8ptr_const':
      return External;
    default:
      throw new Error(`chtypes abi2: raw.ts does not know the ffi-rs type for scalar ${String(type)}`);
  }
}

function retDataType(spec: FunctionSpec): DataType {
  switch (spec.returns.kind) {
    case 'status':
      return I32;
    case 'void':
      return Void;
    case 'enum':
      return I32;
    case 'handle':
      return External;
    case 'scalar':
      return scalarDataType(spec.returns.type);
    default:
      throw new Error(`chtypes abi2: unknown return kind ${spec.returns.kind}`);
  }
}

function paramDataTypes(p: ParamSpec): DataType[] {
  switch (p.kind) {
    case 'scalar':
      return [scalarDataType(p.type)];
    case 'enum':
      return [I32];
    case 'bytes_in':
      return [U8Array, U64];
    case 'handle':
    case 'out_handle':
    case 'out_error':
      return [External];
    case 'out_scalar':
      // Reserved: no FIRM or provisional function uses it today
      // (spec/abi-v2/abi.json); nothing to marshal yet.
      throw new Error('chtypes abi2: out_scalar has no described use yet');
    default:
      throw new Error(`chtypes abi2: unknown param kind ${p.kind}`);
  }
}

type RawFn = (args: unknown[]) => unknown;
export type RawApi = Readonly<Record<string, RawFn>>;

/**
 * `define()` the whole described surface against one already-opened image
 * (`libraryKey`, via `./libc.ts`'s `ffiOpen` — call that FIRST). One call
 * builds every chs_* function this image exposes; `rawCall` below is the
 * only thing that ever invokes the result.
 *
 * The table is keyed by each function's OWN chs_* name, never
 * `CAMEL_NAMES`: `define()`'s per-entry type
 * (`Omit<FFIParams, 'paramsValue' | 'funcName'>`) OMITS `funcName`
 * entirely (measured against the installed ffi-rs 1.3.7 package) — the
 * symbol `define()` resolves IS the table entry's own key, so a
 * `funcName` alongside a differently-spelled key is silently ignored and
 * the real call fails at run time ("Cannot find `<key>` function"), not
 * at compile time (TypeScript's excess-property check does not see it
 * through this `table` variable). Every chs_* name here comes from
 * `Object.entries(FUNCTION_SPECS)` — this file's own source never spells
 * one (scripts/abi-v1/check-no-hand-decls.py's rule 3 matches a LITERAL
 * `chs_x: {`, never a key built from a loop variable).
 */
export function defineRawFunctions(libraryKey: string): RawApi {
  const table: Record<string, { library: string; retType: DataType; paramsType: DataType[] }> = {};
  for (const [name, spec] of Object.entries(FUNCTION_SPECS)) {
    table[name] = { library: libraryKey, retType: retDataType(spec), paramsType: spec.params.flatMap((p) => paramDataTypes(p)) };
  }
  return define(table) as unknown as RawApi;
}

/**
 * The same table as `defineRawFunctions`, every entry declared
 * `runInNewThread`: each call runs on a thread of ffi-rs's own and returns a
 * Promise, so the event loop stays free while the call is in flight. Only
 * `rawCallInNewThread` invokes it. A caller that must act while a call runs
 * (the conformance runner firing a cancel token at a call blocked in the
 * stub) is what this is for; `libraryKey` may be a second key `ffiOpen`
 * registered for the same path (dlopen dedupes it to the same image).
 */
export function defineThreadedRawFunctions(libraryKey: string): RawApi {
  const table: Record<string, { library: string; retType: DataType; paramsType: DataType[]; runInNewThread: true }> = {};
  for (const [name, spec] of Object.entries(FUNCTION_SPECS)) {
    table[name] = {
      library: libraryKey,
      retType: retDataType(spec),
      paramsType: spec.params.flatMap((p) => paramDataTypes(p)),
      runInNewThread: true,
    };
  }
  return define(table) as unknown as RawApi;
}

// ------------------------------------------------------------- pointer slots

type Slot = JsExternal[];

function u64Slot(): Slot {
  return createPointer({ paramsType: [U64], paramsValue: [0] });
}

function readExternalSlot(slot: Slot): JsExternal {
  // The generic parameter is a DataType VALUE (ffi-rs maps it through
  // DataTypeToType), not the JS type we want back — `External` here, not
  // `JsExternal`; passing the latter silently yields `never[]`, so a
  // noUncheckedIndexedAccess `[0]` reads as `undefined` always, which only
  // surfaces as a cast error rather than a wrong runtime value (measured
  // against ffi-rs 1.3.7's own .d.ts).
  return restorePointer<DataType.External>({ retType: [External], paramsValue: slot })[0] as JsExternal;
}

function dropSlot(slot: Slot): void {
  freePointer({ paramsType: [U64], paramsValue: slot, pointerType: PointerType.RsPointer });
}

/**
 * The null `External` value ffi-rs accepts for an optional (nullable)
 * handle parameter: a zeroed 8-byte slot read back as a pointer. `Str`
 * cannot carry a null (an input parameter typed `Str` throws before the
 * native call is made for a JS `null`/`undefined`), but `External` can —
 * the same technique v0 `ts/src/ffi.ts`'s `NULL_PTR` uses, re-derived here
 * rather than imported (this directory touches no v0 file; plan §3.4).
 */
export const NULL_EXTERNAL: JsExternal = (() => {
  const slot = u64Slot();
  const p = readExternalSlot(slot);
  dropSlot(slot);
  if (!isNullPointer(p)) {
    throw new Error('chtypes abi2: internal — the null External constant did not come back null');
  }
  return p;
})();

/** Whether a pointer is NULL. The handle layer (`./handles.ts`) asks here, so only this file knows what a pointer is made of. */
export function isNull(ptr: JsExternal): boolean {
  return isNullPointer(ptr);
}

// --------------------------------------------------------------- buf reading

function rawFn(raw: RawApi, chsName: string): RawFn {
  if (FUNCTION_SPECS[chsName] === undefined) throw new Error(`chtypes abi2: ${chsName} is not a described symbol`);
  const fn = raw[chsName];
  if (fn === undefined) throw new Error(`chtypes abi2: ${chsName} was not declared on this image`);
  return fn;
}

/** Read `buf`'s bytes (via the raw `chs_buf_data`/`chs_buf_len` accessors) into an owned copy, then free `buf`. Returns an empty Buffer for a null handle (never dereferenced). */
export function readOwnedBuf(raw: RawApi, buf: JsExternal): Buffer {
  if (isNullPointer(buf)) return Buffer.alloc(0);
  const len = Number(rawFn(raw, SYMBOL.BUF_LEN)([buf]));
  const out = len === 0 ? Buffer.alloc(0) : Buffer.from(createExternalBuffer(rawFn(raw, SYMBOL.BUF_DATA)([buf]) as JsExternal, len));
  rawFn(raw, SYMBOL.BUF_FREE)([buf]);
  return out;
}

/** Release a handle directly through its `SYMBOL.*_FREE` function (for a handle this caller minted but never passed through `rawCall`'s own out-handle decoding, or to close early). Freeing a null handle is a documented no-op (D2). */
export function freeHandle(raw: RawApi, chsFreeSymbol: string, ptr: JsExternal): void {
  rawFn(raw, chsFreeSymbol)([ptr]);
}

/** A NUL-terminated, guaranteed-ASCII static string (`chs_build_info`/`chs_clickhouse_version`'s `cstr_static` return): null for a null pointer (a malformed or hostile build; never normative, but must not crash the reader). `strlen` lives on the libc library key (`./libc.ts`), which is always open by the time a chs_* image has been loaded at all. */
function readStaticCString(ptr: JsExternal): string | null {
  if (isNullPointer(ptr)) return null;
  return readCString(ptr);
}

// ------------------------------------------------------------------- rawCall

export type HandleRef = { readonly kind: string; readonly ptr: JsExternal };

export type RawCallResult =
  | { readonly outcome: 'void' }
  | { readonly outcome: 'value'; readonly value: number | string | null }
  | { readonly outcome: 'handle'; readonly handle: HandleRef }
  | {
      readonly outcome: 'status';
      readonly status: number;
      readonly statusName: string;
      readonly outs: Readonly<Record<string, Buffer | HandleRef>>;
      readonly error: CallErrorFields | null;
    };

function inputParams(spec: FunctionSpec): ParamSpec[] {
  return spec.params.filter((p) => p.kind !== 'out_handle' && p.kind !== 'out_error');
}

function decodeError(raw: RawApi, status: number, errSlot: Slot): CallErrorFields | null {
  const errPtr = readExternalSlot(errSlot);
  if (isNullPointer(errPtr)) return null;
  // The error object is the caller's to free exactly once, whether or not a field read below throws.
  try {
    const chCode = Number(rawFn(raw, SYMBOL.ERROR_CH_CODE)([errPtr]));
    const chName = readOwnedBuf(raw, rawFn(raw, SYMBOL.ERROR_CH_NAME)([errPtr]) as JsExternal).toString('utf8');
    const messageBytes = readOwnedBuf(raw, rawFn(raw, SYMBOL.ERROR_MESSAGE)([errPtr]) as JsExternal);
    const column = readOwnedBuf(raw, rawFn(raw, SYMBOL.ERROR_COLUMN)([errPtr]) as JsExternal);
    // The catalog id: ASCII by the ABI's own promise, empty for an error that has none. The generator
    // emits no error construction for this binding, so the field is read here, by hand, beside the others.
    const reason = readOwnedBuf(raw, rawFn(raw, SYMBOL.ERROR_REASON)([errPtr]) as JsExternal).toString('utf8');
    return { status, chCode, chName, messageBytes, column, reason };
  } finally {
    rawFn(raw, SYMBOL.ERROR_FREE)([errPtr]);
  }
}

/**
 * Call `name` (a `SYMBOL.*` value) with `args`, one JS value per INPUT
 * parameter in declaration order — `number` for a scalar/enum, `Buffer` for
 * bytes_in, `JsExternal` (or `NULL_EXTERNAL`) for a handle. Marshals every
 * `out_handle`/`out_error` automatically and decodes the result generically
 * from `FUNCTION_SPECS[name]`.
 *
 * Refuses a function whose return is a borrowed `u8ptr_const`
 * (`chs_buf_data`): its length lives in a SEPARATE call (`chs_buf_len`),
 * which this generic engine has no way to know about for an arbitrary
 * function. `./raw.ts`'s own `readOwnedBuf` calls that pair directly; no
 * described function other than `chs_buf_data` has this shape today.
 */
export function rawCall(raw: RawApi, name: string, args: readonly unknown[]): RawCallResult {
  const prepared = prepareCall(name, args);
  return finishCall(raw, name, prepared, rawFn(raw, name)(prepared.paramsValue));
}

/**
 * `rawCall`, with the native call itself made through `threaded` (a
 * `defineThreadedRawFunctions` table for the same image) on a thread of
 * ffi-rs's own; marshaling and decoding are `rawCall`'s, through `raw`.
 */
export async function rawCallInNewThread(
  raw: RawApi,
  threaded: RawApi,
  name: string,
  args: readonly unknown[],
): Promise<RawCallResult> {
  const prepared = prepareCall(name, args);
  let result: unknown;
  try {
    const pending = rawFn(threaded, name)(prepared.paramsValue);
    if (!threadedKeepAlive.enabled) prepared.paramsValue.length = 0;
    result = await pending;
  } catch (err) {
    for (const { slot } of prepared.outSlots) dropSlot(slot);
    throw err;
  } finally {
    // Keep-alive: ffi-rs hands each Buffer's bytes to the native thread
    // without holding the Buffer, so this frame holds every argument (the
    // bodies, the documents, the handles) until the native call has returned.
    keepReferenced(prepared.paramsValue);
  }
  return finishCall(raw, name, prepared, result);
}

/**
 * Test-only: `enabled: false` drops this frame's references to a threaded
 * call's arguments as soon as the call is dispatched, the planted red of the
 * keep-alive rule (`test/abi2/cancel.test.ts`). Never set outside a test.
 */
export const threadedKeepAlive = { enabled: true };

/** A use of `v` after the await, so the frame keeps it reachable; it does nothing else. */
function keepReferenced(v: unknown): void {
  if (v === keepReferenced) throw new Error('unreachable');
}

interface PreparedCall {
  readonly spec: FunctionSpec;
  readonly paramsValue: unknown[];
  readonly outSlots: { param: ParamSpec; slot: Slot }[];
}

function prepareCall(name: string, args: readonly unknown[]): PreparedCall {
  const spec = FUNCTION_SPECS[name];
  if (spec === undefined) throw new Error(`chtypes abi2: no such described function ${name}`);
  const inputs = inputParams(spec);
  if (inputs.length !== args.length) {
    throw new Error(`chtypes abi2: ${name} takes ${inputs.length} input argument(s), got ${args.length}`);
  }
  const paramsValue: unknown[] = [];
  const outSlots: { param: ParamSpec; slot: Slot }[] = [];
  let i = 0;
  for (const p of spec.params) {
    if (p.kind === 'out_handle' || p.kind === 'out_error') {
      const slot = u64Slot();
      // `slot` is the length-1 JsExternal[] createPointer returns: SPREAD it
      // into paramsValue (one positional arg), never pushed as the array
      // itself — measured: pushing the array gives ffi-rs an Object where it
      // expects an External ("expect External, got: Object"). v0's own
      // ts/src/ffi.ts calls every slot this same way (`...errSlot`).
      paramsValue.push(...slot);
      outSlots.push({ param: p, slot });
      continue;
    }
    const v = args[i++];
    if (p.kind === 'bytes_in') {
      const b = v as Buffer;
      // DataType.U64 maps to a plain JS `number` (ffi-rs's own DataTypeToType),
      // not `bigint` — measured: passing a BigInt here throws "NumberExpected".
      paramsValue.push(b, b.length);
    } else {
      paramsValue.push(v);
    }
  }
  return { spec, paramsValue, outSlots };
}

function finishCall(raw: RawApi, name: string, prepared: PreparedCall, result: unknown): RawCallResult {
  const { spec, outSlots } = prepared;
  try {
    switch (spec.returns.kind) {
      case 'void':
        return { outcome: 'void' };
      case 'status': {
        const status = Number(result);
        const statusName = STATUS_NAMES[status] ?? `UNKNOWN(${String(result)})`;
        const outs: Record<string, Buffer | HandleRef> = {};
        let error: CallErrorFields | null = null;
        for (const { param, slot } of outSlots) {
          if (param.kind === 'out_error') {
            // Never on OK: the library sets the error object only on a non-OK status, so on OK there is none to free.
            error = status === Status.Ok ? null : decodeError(raw, status, slot);
            continue;
          }
          const ptr = readExternalSlot(slot);
          outs[param.name] = param.type === BUF_HANDLE ? readOwnedBuf(raw, ptr) : { kind: param.type as string, ptr };
        }
        return { outcome: 'status', status, statusName, outs, error };
      }
      case 'scalar':
        if (spec.returns.type === 'cstr_static') {
          return { outcome: 'value', value: readStaticCString(result as JsExternal) };
        }
        if (spec.returns.type === 'u8ptr_const') {
          throw new Error(
            `chtypes abi2: ${name} returns a borrowed u8ptr_const (its length lives in a different ` +
              'described call); call it directly through the raw table, not through rawCall',
          );
        }
        return { outcome: 'value', value: Number(result) };
      case 'enum':
        return { outcome: 'value', value: Number(result) };
      case 'handle':
        return { outcome: 'handle', handle: { kind: spec.returns.type as string, ptr: result as JsExternal } };
      default:
        throw new Error(`chtypes abi2: unknown return kind ${spec.returns.kind}`);
    }
  } finally {
    for (const { slot } of outSlots) dropSlot(slot);
  }
}

/** A `Uint8Array` as the `Buffer` ffi-rs marshals, without copying. */
export function asBuffer(bytes: Uint8Array): Buffer {
  return Buffer.isBuffer(bytes) ? bytes : Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength);
}

/**
 * The outputs of a status call that came back OK; anything else throws the
 * class `spec/abi-v2/sdk.json`'s status table gives (`./errmap.gen.ts`). A
 * non-OK status with no error object is the library's bug, never a silent
 * success.
 */
export function checkStatus(result: RawCallResult): Readonly<Record<string, Buffer | HandleRef>> {
  if (result.outcome !== 'status') throw internalError('a status call returned no status');
  if (result.status === Status.Ok) return result.outs;
  if (result.error === null) {
    throw internalError(`the library answered status ${result.status} (${result.statusName}) with no error object`);
  }
  throw errorForStatus(result.status, result.error);
}
