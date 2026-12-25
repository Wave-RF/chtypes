/**
 * What a message may hold of what a server sent (`docs/guides/fetch-v1.md` §8,
 * "What an error may print"). A value no signature covers is named by its length
 * and hash, unless it has one of the few forms that can be printed; a signed one
 * is printed when it has its field's form, and named by its kind otherwise. The
 * config blob's values have the rule of §4 (`printServerValue`,
 * `printJsonValue`), and a 410's the one of §2 (`retired.ts`).
 */

import { createHash } from 'node:crypto';
import type { Json } from '../json.js';
import {
  PLATFORMS,
  PREDICATE_TYPE_ARTIFACT,
  PREDICATE_TYPE_CHANNEL,
  PREDICATE_TYPE_FIXTURES,
  PREDICATE_TYPE_GOLDENS,
  PREDICATE_TYPE_REVOCATION,
  STATEMENT_TYPE,
} from './constants.gen.js';

/** What a refusal calls the config blob. */
export const WHAT_CONFIG = 'config blob';
/** What a refusal calls a signed statement's predicate. */
export const WHAT_SIGNED = 'signed predicate';

/** A value named without showing any of it: its length in UTF-8 bytes and the first 16 hex digits of its sha256. */
export function lengthAndHash(text: string): string {
  const bytes = Buffer.from(text, 'utf8');
  return `(${bytes.length} bytes, sha256 ${createHash('sha256').update(bytes).digest('hex').slice(0, 16)})`;
}

const BARE_VALUE = /^[A-Za-z0-9._+-]{0,64}$/;

/**
 * A value of the config blob, of the lock, or of the document a pin disagrees
 * with, as a refusal prints it (§4): bare when it is at most 64 characters, all
 * from `[A-Za-z0-9._+-]`, otherwise its length and hash, so a value can never
 * carry a control sequence or an unbounded run into a message.
 */
export function printServerValue(text: string): string {
  return BARE_VALUE.test(text) ? text : lengthAndHash(text);
}

/** `printServerValue` of one member of the config blob, as the server sent it: a string's text, the received bytes of anything else, `null` when absent. */
export function printJsonValue(value: Json | undefined): string {
  if (value === undefined) return 'null';
  return printServerValue((value.kind === 'string' ? value.bytes : value.raw).toString('utf8'));
}

/** `sha256:` and 64 lowercase hex digits: the one form of a digest here. */
export function isDigest(text: string): boolean {
  return /^sha256:[0-9a-f]{64}$/.test(text);
}

/** A descriptor's digest: whole when it is one. */
export function printDigest(digest: string): string {
  return isDigest(digest) ? digest : lengthAndHash(digest);
}

/** Whether `text` has the form a signed statement's `field` requires. A field with no form here is never printed. */
function hasSignedForm(field: string, text: string): boolean {
  switch (field) {
    case '_type':
    case 'predicateType':
      return ([STATEMENT_TYPE, PREDICATE_TYPE_ARTIFACT, PREDICATE_TYPE_GOLDENS, PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_CHANNEL, PREDICATE_TYPE_REVOCATION] as readonly string[]).includes(text);
    case 'manifest':
      return isDigest(text);
    case 'library_sha256':
      return /^[0-9a-f]{64}$/.test(text);
    case 'abi_fingerprint':
      return /^(sha256:)?[0-9a-f]{64}$/.test(text);
    case 'clickhouse_version':
      return /^[0-9]{1,9}(\.[0-9]{1,9}){3}$/.test(text);
    case 'build':
      return /^[0-9]{8}\.[0-9]{6}$/.test(text);
    case 'os':
      return PLATFORMS.some((p) => p.os === text);
    case 'arch':
      return PLATFORMS.some((p) => p.architecture === text);
    default:
      return false;
  }
}

/** The value of a signed statement's `field`: itself when it has the field's form, else its JSON kind. */
export function printSigned(field: string, value: unknown): string {
  if (value === undefined || value === null) return 'absent or null';
  if (typeof value === 'string') return hasSignedForm(field, value) ? value : 'a string of another form';
  if (typeof value === 'number') return field === 'abi' && Number.isSafeInteger(value) ? String(value) : 'a number of another form';
  if (typeof value === 'boolean') return 'a boolean';
  return Array.isArray(value) ? 'an array' : 'an object';
}

/** The value of a `field` of the document a message calls `what`: the config blob's, or the signed predicate's. */
export function printOf(what: string, field: string, value: unknown): string {
  if (what !== WHAT_CONFIG) return printSigned(field, value);
  return printServerValue(typeof value === 'string' ? value : (JSON.stringify(value) ?? 'null'));
}
