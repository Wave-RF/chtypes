/**
 * The trust list of a call (`docs/guides/fetch-v1.md` §4): the entries a caller
 * gives, in the option or in the file `--trusted-keys` names, the checks a call
 * makes of its list before it asks any server anything, and the one place a
 * signature is verified under a trusted key.
 *
 * A channel verifies one signature algorithm. Every key a call trusts is of
 * that algorithm, and a signature by any other never counts.
 *
 * Everything this module refuses is the caller's configuration
 * (`TrustConfigurationError`), never a verdict on an artifact, and no text here
 * holds anything of an entry.
 */

import { closeSync, constants as fsConstants, fstatSync, openSync, readSync } from 'node:fs';
import { field, type Json } from '../json.js';
import { activeChannel, allowUnsigned, type Channel, noteIgnoredOverrides } from './channel.js';
import {
  SIGNATURE_ALGORITHM_ED25519,
  SIGNATURE_ALGORITHMS,
  type SignatureAlgorithmName,
  TEXT_TRUST_FILE_MALFORMED,
  TEXT_TRUST_FILE_NO_KEYS,
  TEXT_TRUST_FILE_TOO_LARGE,
  TEXT_TRUST_FILE_UNREADABLE,
  TEXT_TRUST_FILE_WRONG_SHAPE,
  TEXT_TRUST_LIST_FILE,
  TEXT_TRUST_LIST_OPTION,
  TEXT_TRUST_NO_DEFAULT,
  TEXT_TRUST_NOT_HEX,
  TEXT_TRUST_SMALL_ORDER,
  TEXT_TRUST_UNKNOWN_ALGORITHM,
  TEXT_TRUST_WRONG_ALGORITHM,
  TEXT_TRUST_WRONG_KEYID,
  TEXT_TRUST_WRONG_LENGTH,
  TEXT_WARNING_TRUST_REPLACED,
  TRUSTED_KEYS_FILE_MAX_BYTES,
  TRUSTED_KEYS_FILE_SCHEMA,
} from './constants.gen.js';
import { isSmallOrderKey, keyIdOfRawKey, verifyEd25519 } from './ed25519.js';
import { TrustConfigurationError } from './errors.js';
import { readTextJsonObject, toPlain } from './strictjson.js';
import { algorithmUnavailable, fillText } from './texts.js';
import type { FetchV1Options, TrustedKey } from './types.js';

type Sizes = (typeof SIGNATURE_ALGORITHMS)[number];

function sizesOf(algorithm: SignatureAlgorithmName): Sizes {
  return SIGNATURE_ALGORITHMS.find((a) => a.name === algorithm)!;
}

// ------------------------------------------------------------------- entries

/** Refuses entry `n` of the list `where` names, for the reason `text` states. */
function refuse(text: string, where: string, n: number, more: Readonly<Record<string, string>> = {}): never {
  throw new TrustConfigurationError(fillText(text, { where, n: String(n), ...more }));
}

/** The key of an entry, `algorithm` as its tag says and `hex` its hex digits, checked against `want`, the channel's algorithm: tag, hex, length, small order. */
function checkedKey(algorithm: string, hex: unknown, want: SignatureAlgorithmName, where: string, n: number): TrustedKey {
  if (!SIGNATURE_ALGORITHMS.some((a) => a.name === algorithm)) refuse(TEXT_TRUST_UNKNOWN_ALGORITHM, where, n);
  if (algorithm !== want) refuse(TEXT_TRUST_WRONG_ALGORITHM, where, n, { got: algorithm, want });
  if (typeof hex !== 'string' || hex.length % 2 !== 0 || !/^[0-9a-fA-F]*$/.test(hex)) refuse(TEXT_TRUST_NOT_HEX, where, n);
  const raw = Buffer.from(hex, 'hex');
  const { publicKeyBytes } = sizesOf(want);
  if (raw.length !== publicKeyBytes) refuse(TEXT_TRUST_WRONG_LENGTH, where, n, { got: String(raw.length), algorithm: want, want: String(publicKeyBytes) });
  if (isSmallOrderKey(raw)) refuse(TEXT_TRUST_SMALL_ORDER, where, n);
  return { keyid: keyIdOfRawKey(hex), algorithm: want, publicKeyHex: hex.toLowerCase() };
}

/**
 * The trust list `entries` spell, each `[<algorithm>:]<hex>`: a public key as
 * hex digits, of the channel's algorithm, which its tag may name. The key id is
 * derived. An entry is not trimmed, and one that is not such a key is refused,
 * named by its place in the list, from 1.
 */
export function trustListOf(entries: readonly unknown[], where: string): readonly TrustedKey[] {
  const want = activeChannel().signatureAlgorithm;
  return [...entries].map((entry, i) => {
    const colon = typeof entry === 'string' ? entry.indexOf(':') : -1;
    if (typeof entry !== 'string' || colon < 0) return checkedKey(want, entry, want, where, i + 1);
    return checkedKey(entry.slice(0, colon), entry.slice(colon + 1), want, where, i + 1);
  });
}

// ------------------------------------------------------------------ the file

function refuseFile(text: string): never {
  throw new TrustConfigurationError(fillText(text, { where: TEXT_TRUST_LIST_FILE, limit: String(TRUSTED_KEYS_FILE_MAX_BYTES) }));
}

/** The regular file at `file`, one byte over the limit at most, or `undefined` when it cannot be read. Opening never waits: a FIFO is refused, not read. */
function readFileCapped(file: string): Buffer | undefined {
  let fd: number | undefined;
  try {
    fd = openSync(file, fsConstants.O_RDONLY | fsConstants.O_NONBLOCK);
    if (!fstatSync(fd).isFile()) return undefined;
    const bytes = Buffer.alloc(TRUSTED_KEYS_FILE_MAX_BYTES + 1);
    let length = 0;
    while (length < bytes.length) {
      const read = readSync(fd, bytes, length, bytes.length - length, null);
      if (read === 0) break;
      length += read;
    }
    return bytes.subarray(0, length);
  } catch {
    return undefined; // the error names the path, which no text here prints
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
}

/** Whether `value` is an object with exactly `names` as its members. */
function hasExactly(value: unknown, names: readonly string[]): value is Record<string, unknown> {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return false;
  return Object.keys(value).length === names.length && names.every((name) => Object.hasOwn(value, name));
}

/** Whether `value` is the JSON integer `n` as an integer is written: `1.0` and `1e0` are not `1`. */
function isWritten(value: Json | undefined, n: number): boolean {
  return value?.kind === 'number' && value.raw.toString('utf8').trim() === String(n);
}

interface FileEntry {
  readonly keyid: string;
  readonly algorithm: string;
  readonly public_key_hex: string;
}

function isFileEntry(value: unknown): value is FileEntry {
  if (!hasExactly(value, ['keyid', 'algorithm', 'public_key_hex'])) return false;
  const { keyid, algorithm, public_key_hex: hex } = value;
  return (
    typeof keyid === 'string' && /^[0-9a-f]{16}$/.test(keyid) && typeof algorithm === 'string' && typeof hex === 'string' && hex.length % 2 === 0 && /^[0-9a-f]+$/.test(hex)
  );
}

/**
 * The trust list of the file at `file` (`spec/fetch-v1/schema/trusted-keys.schema.json`):
 * a regular file of at most `TRUSTED_KEYS_FILE_MAX_BYTES` bytes, one JSON
 * document in UTF-8 that names each member once and holds what its schema says
 * and nothing else. The whole document's shape is checked first, then entry by
 * entry the algorithm, the length, small order, and that the key id is the
 * key's own.
 */
export function readTrustedKeysFile(file: string): readonly TrustedKey[] {
  const bytes = readFileCapped(file);
  if (bytes === undefined) refuseFile(TEXT_TRUST_FILE_UNREADABLE);
  if (bytes.length > TRUSTED_KEYS_FILE_MAX_BYTES) refuseFile(TEXT_TRUST_FILE_TOO_LARGE);
  const { value, failure } = readTextJsonObject(bytes);
  if (value === undefined) refuseFile(failure === 'not an object' ? TEXT_TRUST_FILE_WRONG_SHAPE : TEXT_TRUST_FILE_MALFORMED);
  const doc = toPlain(value);
  if (!hasExactly(doc, ['schema', 'keys']) || !isWritten(field(value, 'schema'), TRUSTED_KEYS_FILE_SCHEMA)) refuseFile(TEXT_TRUST_FILE_WRONG_SHAPE);
  const keys = doc['keys'];
  if (!Array.isArray(keys) || !keys.every(isFileEntry)) refuseFile(TEXT_TRUST_FILE_WRONG_SHAPE);
  if (keys.length === 0) refuseFile(TEXT_TRUST_FILE_NO_KEYS);
  const want = activeChannel().signatureAlgorithm;
  return keys.map((entry, i) => {
    const key = checkedKey(entry.algorithm, entry.public_key_hex, want, TEXT_TRUST_LIST_FILE, i + 1);
    if (key.keyid !== entry.keyid) refuse(TEXT_TRUST_WRONG_KEYID, TEXT_TRUST_LIST_FILE, i + 1);
    return key;
  });
}

// ------------------------------------------------------------------ the call

/** What `prepareTrust` left in a call's options: the list the call trusts, and what it was resolved from. */
interface Prepared {
  readonly channel: Channel;
  readonly given: readonly TrustedKey[] | undefined;
  readonly allowUnsigned: boolean;
  readonly keys: readonly TrustedKey[];
}

/** The member `prepareTrust` adds. A symbol of this module, so no caller's object has it, and a copy of the options keeps it. */
const PREPARED = Symbol('chtypes.trust');

type PreparedOptions = FetchV1Options & { readonly [PREPARED]?: Prepared };

/** The trust list of a call with `options`: the caller's when the active contract honors one, else the contract's own (rule r6 for the dev channel). */
export function resolvedTrust(options: FetchV1Options): readonly TrustedKey[] {
  const channel = activeChannel();
  return channel.overridable && options.trustedKeys !== undefined ? options.trustedKeys : channel.keys;
}

function sameKeys(a: readonly TrustedKey[], b: readonly TrustedKey[]): boolean {
  const [one, other] = [new Set(a.map((k) => k.publicKeyHex)), new Set(b.map((k) => k.publicKeyHex))];
  return one.size === other.size && [...one].every((k) => other.has(k));
}

/**
 * The checks a call makes of its trust before it reads what it judges or asks a
 * server anything, online or offline, in this order:
 *
 *   1. every key of the caller's list is one of the channel's algorithm, whole
 *      and named by its own id;
 *   2. with no list given, the channel has a default one, or the call's own
 *      option allows unsigned artifacts;
 *   3. this installation verifies the channel's algorithm: its known answer
 *      (`requireAlgorithm`). A call with no key at all that allows unsigned
 *      artifacts has nothing to verify and skips it;
 *   4. a list that is not the channel's default gets one line on standard error.
 *
 * Every call that judges a signature or an installed record runs it, and
 * `trustOf`, the only way to the list, refuses options it has not seen. It
 * returns the options for the rest of the call. Options it has already prepared
 * come back as they are, so an operation made of several calls prepares once,
 * checks once and says so once.
 */
export async function prepareTrust(options: FetchV1Options): Promise<FetchV1Options> {
  noteIgnoredOverrides(options);
  const channel = activeChannel();
  const given = channel.overridable ? options.trustedKeys : undefined;
  const unsigned = allowUnsigned(options);
  const before = (options as PreparedOptions)[PREPARED];
  if (before !== undefined && before.channel === channel && before.given === given && before.allowUnsigned === unsigned) return options;

  const source = options.trustedKeysFrom ?? TEXT_TRUST_LIST_OPTION;
  given?.forEach((k, i) => {
    const key = checkedKey(k.algorithm, k.publicKeyHex, channel.signatureAlgorithm, source, i + 1);
    if (key.keyid !== k.keyid) refuse(TEXT_TRUST_WRONG_KEYID, source, i + 1);
  });
  const keys = given ?? channel.keys;
  if (given === undefined && keys.length === 0 && !unsigned) throw new TrustConfigurationError(TEXT_TRUST_NO_DEFAULT);
  if (keys.length > 0 || !unsigned) await requireAlgorithm(channel.signatureAlgorithm);
  if (given !== undefined && !channel.trustVariable && !sameKeys(given, channel.keys)) {
    channel.warn(`${fillText(TEXT_WARNING_TRUST_REPLACED, { n: String(given.length), source, keyids: given.map((k) => k.keyid).join(', ') })}\n`);
  }
  const prepared: Prepared = { channel, given, allowUnsigned: unsigned, keys };
  return { ...options, [PREPARED]: prepared } as PreparedOptions;
}

/** The trust list of a call whose options `prepareTrust` has seen. Any other is a fault of this package, and an error: nothing is judged by an unchecked list. */
export function trustOf(options: FetchV1Options): readonly TrustedKey[] {
  const prepared = (options as PreparedOptions)[PREPARED];
  if (prepared === undefined) throw new TypeError('chtypes: internal: a trust list was read before it was checked');
  return prepared.keys;
}

// ------------------------------------------------------------- the algorithms

/** The composite check, loaded by the first call whose channel needs it: its library costs a process that never does more than ten milliseconds. */
let composite: typeof import('./composite.js') | undefined;

function unavailable(algorithm: string, missing: string, cause?: unknown): TrustConfigurationError {
  return new TrustConfigurationError(algorithmUnavailable(algorithm, missing), { cause });
}

/** Refuses the call unless this installation verifies `algorithm`: for the composite one, the capability check over its known answer. */
export async function requireAlgorithm(algorithm: SignatureAlgorithmName): Promise<void> {
  if (algorithm === SIGNATURE_ALGORITHM_ED25519) return;
  let loaded: typeof import('./composite.js');
  try {
    loaded = composite ?? (await import('./composite.js'));
  } catch (err) {
    throw unavailable(algorithm, 'its verifier cannot be loaded', err);
  }
  try {
    loaded.requireComposite();
  } catch (err) {
    throw unavailable(algorithm, err instanceof loaded.CompositeUnavailableError ? err.missing : 'its known answer cannot be checked', err);
  }
  composite = loaded;
}

/**
 * Whether `signature` is `key`'s signature of `message` under the active
 * channel's algorithm: a key of another algorithm, and a signature of another
 * length, never verify. A check that itself fails, or that `requireAlgorithm`
 * has not passed in this process, is a `TrustConfigurationError`, never an answer.
 */
export function verifySignature(key: TrustedKey, message: Buffer, signature: Buffer): boolean {
  const algorithm = activeChannel().signatureAlgorithm;
  const verifier = algorithm === SIGNATURE_ALGORITHM_ED25519 ? undefined : composite;
  if (algorithm !== SIGNATURE_ALGORITHM_ED25519 && verifier === undefined) throw unavailable(algorithm, 'its known answer has not been checked');
  if (key.algorithm !== algorithm || signature.length !== sizesOf(algorithm).signatureBytes) return false;
  if (verifier === undefined) return verifyEd25519(key.publicKeyHex, message, signature);
  try {
    return verifier.verifyComposite(Buffer.from(key.publicKeyHex, 'hex'), message, signature);
  } catch (err) {
    throw unavailable(algorithm, 'its check failed', err);
  }
}
