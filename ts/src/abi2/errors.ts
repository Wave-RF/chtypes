/**
 * The error model (`docs/reference/bindings-v1.md` §4), over the fetch
 * layer's own error family.
 *
 * Two shapes (spec/abi-v2/sdk.json's two tables):
 *
 *   - a CALL error: the six fields of the library's error object, read
 *     verbatim. `errorForStatus` in `./errmap.gen.ts` picks the class from the
 *     raw status. The four classes are PEERS, never one a subtype of another:
 *     a decline that satisfied `instanceof SchemaError` would let a handler
 *     that forgot the distinction turn every decline into a rejection. They
 *     share one abstract base, `CallError`, under `ChtypesError`, which is the
 *     explicit way to catch all four.
 *   - a LOADER error: a refusal reason, the path, and want and got where the
 *     refusal names them (sdk.json `loader.refusals`), carried on the
 *     `ArtifactError` base as in Go and Python. A refusal is the fetch layer's
 *     own class for its code, so a caller catching `ArtifactCorruptError`
 *     catches the fetch layer's corruption and the loader's step 5 alike, and
 *     every artifact error (fetch or loader) is an `ArtifactError`.
 *
 * `messageBytes` and `column` are raw bytes, never assumed UTF-8. `chName` is
 * a plain string: its content is ASCII by the ABI's own promise. `message`
 * (the string every `Error` has) prints text as it is. When the bytes are not
 * all valid UTF-8, each byte that is not prints as `\xNN` and a backslash as
 * two. Compare the bytes, not the printed text.
 */

import { isUtf8 } from 'node:buffer';
import { ArtifactCorruptError, ChtypesError, CODE_ARTIFACT_INCOMPATIBLE, FetchV1Error, type RefusalFields } from '../ocifetch/index.js';
import { ABI_STABILITY } from './decls.gen.js';
import { Status } from './vocab.gen.js';

/** The base of every error this package throws on purpose: the call errors (under `CallError`) and the fetch and loader errors (under `ArtifactError`), so one `catch` on it takes them all. */
export { ChtypesError };

/** The base of every fetch error and every loader refusal: the fetch layer's own base class, re-exported under the name the rest of the family uses. */
export { FetchV1Error as ArtifactError };

/** Re-exported unchanged: the fetch layer's corruption error, which the loader's step-4 and step-5 refusals are too. */
export { ArtifactCorruptError };

/** The six fields of a library error object, read verbatim. */
export interface CallErrorFields {
  /** The raw status value; compare with `Status`. */
  readonly status: number;
  /** ClickHouse's own code; nonzero only for a refusal. */
  readonly chCode: number;
  /** The name this build's vendored table gives the code; ASCII; empty if none. */
  readonly chName: string;
  /** ClickHouse's own message for a refusal, the library's otherwise; bytes. */
  readonly messageBytes: Buffer;
  /** The column concerned, empty if none; bytes. */
  readonly column: Buffer;
  /** The catalog id of a decline or a library-side refusal (`chs_error_reason`); ASCII; empty if none. */
  readonly reason: string;
}

/** The form a message prints bytes in; the note at the top of this file says what it is. */
function shown(bytes: Buffer): string {
  if (isUtf8(bytes)) return bytes.toString('utf8');
  let out = '';
  for (let i = 0; i < bytes.length; ) {
    let size = 1;
    while (size <= 4 && !isUtf8(bytes.subarray(i, i + size))) size++;
    if (size > 4) out += `\\x${(bytes[i] as number).toString(16).padStart(2, '0')}`;
    else out += bytes[i] === 0x5c ? '\\\\' : bytes.toString('utf8', i, i + size);
    i += size > 4 ? 1 : size;
  }
  return out;
}

function renderCallMessage(label: string, f: CallErrorFields): string {
  const msg = shown(f.messageBytes);
  const col = f.column.length > 0 ? ` (column "${shown(f.column).replaceAll('"', '\\"')}")` : '';
  return f.chCode !== 0 ? `chtypes: ${label}: [${f.chCode}] ${f.chName}: ${msg}${col}` : `chtypes: ${label}: ${msg}${col}`;
}

/** The abstract base of the four call classes, under `ChtypesError`: catching it is the explicit way to catch all four. */
export abstract class CallError extends ChtypesError implements CallErrorFields {
  readonly status: number;
  readonly chCode: number;
  readonly chName: string;
  readonly messageBytes: Buffer;
  readonly column: Buffer;
  readonly reason: string;

  protected constructor(label: string, f: CallErrorFields) {
    super(renderCallMessage(label, f));
    this.status = f.status;
    this.chCode = f.chCode;
    this.chName = f.chName;
    this.messageBytes = f.messageBytes;
    this.column = f.column;
    this.reason = f.reason;
  }
}

/** The library answered `rejected`: ClickHouse's own refusal, which a server would also give, carrying its own code and name. */
export class SchemaError extends CallError {
  constructor(f: CallErrorFields) {
    super('rejected', f);
  }
}

/** The library answered `declined`: this build will not answer; a server might accept. Never a refusal. */
export class UnsupportedError extends CallError {
  constructor(f: CallErrorFields) {
    super('declined', f);
  }
}

/** Caller misuse: the library's invalid-argument answer, or a misuse the binding detected itself before any call. */
export class UsageError extends CallError {
  constructor(f: CallErrorFields) {
    super('invalid argument', f);
  }
}

/**
 * The library answered `canceled`: the call's cancel token fired before it finished. Its `name` is
 * `'AbortError'`, the `AbortSignal` convention, so both `err.name === 'AbortError'` and
 * `err instanceof CallCanceledError` work.
 */
export class CallCanceledError extends CallError {
  override name = 'AbortError';

  constructor(f: CallErrorFields, options?: { cause?: unknown }) {
    super('canceled', f);
    if (options?.cause !== undefined) {
      this.cause = options.cause;
    }
  }
}

/** The library answered `internal`, or sent a status outside the closed set, or a document that does not decode: a library bug. */
export class InternalError extends CallError {
  constructor(f: CallErrorFields) {
    super('internal error', f);
  }
}

function binding(status: number, message: string | Buffer): CallErrorFields {
  return { status, chCode: 0, chName: '', messageBytes: typeof message === 'string' ? Buffer.from(message, 'utf8') : message, column: Buffer.alloc(0), reason: '' };
}

/** A misuse the binding detects itself: it carries the invalid-argument status, ch_code 0 and an empty name and column, so a handler sees one shape whichever side caught it. */
export function usageError(message: string | Buffer): UsageError {
  return new UsageError(binding(Status.InvalidArgument, message));
}

/** A `usageError` for a sentence that already names itself: its message is `message` as it stands, the words every binding gives. */
export function usageErrorAsWritten(message: string): UsageError {
  const err = usageError(message);
  err.message = message;
  return err;
}

/** A document or a value that breaks the library's own contract. */
export function internalError(message: string): InternalError {
  return new InternalError(binding(Status.Internal, message));
}

function renderLoaderMessage(label: string, f: RefusalFields): string {
  const detail = f.want !== undefined || f.got !== undefined ? ` (want ${f.want ?? '?'}, got ${f.got ?? '?'})` : '';
  return `chtypes: ${f.path}: ${label}: ${f.reason}${detail}`;
}

/**
 * Rule r6's exact refusal of a library whose fingerprint is not this dev SDK's
 * (`spec/abi-v2/docs.md`): `sdk` is this binding's own `ABI_FINGERPRINT`,
 * `library` the library's, both full `sha256:` spellings.
 */
export function devFingerprintMessage(sdk: string, library: string): string {
  return `this SDK speaks dev fingerprint ${sdk}; the library has ${library} — update your dev SDK`;
}

/** An incompatible-artifact refusal's message: rule r6's exact text for a fingerprint refusal while the description is unstable (a 2.0.0-dev SDK), the loader's own otherwise. */
function incompatibleMessage(f: RefusalFields): string {
  if (f.reason === 'fingerprint' && ABI_STABILITY === 'unstable' && f.want !== undefined && f.got !== undefined) {
    return devFingerprintMessage(f.want, f.got);
  }
  return renderLoaderMessage('incompatible artifact', f);
}

/** A loader step 1-4 or 6 refusal: the artifact is not one this binding can speak to (wrong ABI generation, a different fingerprint, a missing symbol, an unresolvable link). A fingerprint refusal by a 2.0.0-dev SDK carries rule r6's exact message. */
export class ArtifactIncompatibleError extends FetchV1Error {
  constructor(f: RefusalFields) {
    super(CODE_ARTIFACT_INCOMPATIBLE, incompatibleMessage(f), { refusal: f });
  }
}

/**
 * A loader step 4 (malformed build info) or step 5 (a cross-check mismatch)
 * refusal, or the load-time assertion's: the artifact's own signed statement
 * and its bytes disagree. It is the fetch layer's `ArtifactCorruptError`, with
 * the refusal's fields, so the two are one class to a caller who catches it.
 */
export function corruptRefusal(f: RefusalFields): ArtifactCorruptError {
  return new ArtifactCorruptError(renderLoaderMessage('corrupt artifact', f), { refusal: f });
}
