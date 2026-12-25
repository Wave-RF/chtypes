/**
 * The one reader of JSON a document of a registry, a lock or a statement is
 * read with (`docs/guides/fetch-v1.md` §4): a repeated key, at any depth and
 * however it is spelled, makes the document invalid before any of its values is
 * used. What a document fails on is a class, never a key or any other text of
 * it (§8, "What an error may print").
 */

import { isUtf8 } from 'node:buffer';
import { type Json, parseJsonValue } from '../json.js';

/** Why a document could not be read, as a message says it. */
export type JsonFailure = 'syntax error' | 'duplicate key' | 'a lone surrogate escape' | 'not UTF-8' | 'not an object';

/** Whether `value` repeats a key in any object of it. Two spellings of one key are the same key. */
function repeatsKey(value: Json): boolean {
  if (value.kind === 'object') {
    const seen = new Set<string>();
    for (const k of value.keys) {
      const key = k.toString('utf8');
      if (seen.has(key)) return true;
      seen.add(key);
    }
  }
  return (value.kind === 'object' || value.kind === 'array') && value.items.some(repeatsKey);
}

/** `bytes` as one JSON value no object of which repeats a key, or why it is none. */
export function readJson(bytes: Buffer): { readonly value: Json; readonly failure?: undefined } | { readonly value?: undefined; readonly failure: JsonFailure } {
  try {
    const value = parseJsonValue(bytes);
    if (value === null) return { failure: 'syntax error' };
    if (repeatsKey(value)) return { failure: 'duplicate key' };
    toPlain(value); // so that no reader of the value finds it nested too deep
    return { value };
  } catch (err) {
    if (err instanceof RangeError) return { failure: 'syntax error' }; // nested deeper than the stack
    throw err;
  }
}

/** `readJson` of a document that is an object. */
export function readJsonObject(bytes: Buffer): ReturnType<typeof readJson> {
  const read = readJson(bytes);
  return read.value !== undefined && read.value.kind !== 'object' ? { failure: 'not an object' } : read;
}

/** `readJsonObject` of a document whose strings are all text: it is UTF-8, and no escape in it is half a surrogate pair. */
export function readTextJsonObject(bytes: Buffer): ReturnType<typeof readJson> {
  if (!isUtf8(bytes)) return { failure: 'not UTF-8' };
  const read = readJson(bytes);
  if (read.value === undefined) return read;
  if (hasLoneSurrogateEscape(bytes)) return { failure: 'a lone surrogate escape' };
  return read.value.kind === 'object' ? read : { failure: 'not an object' };
}

/** Whether JSON holds a `\u` escape of a surrogate that is not half of a high-then-low pair. A backslash stands only in a string there. */
function hasLoneSurrogateEscape(json: Buffer): boolean {
  let high = false; // the escape just before is a high surrogate
  for (const [, hex] of json.toString('latin1').matchAll(/\\u([0-9a-fA-F]{4})|\\.|[^\\]+/gs)) {
    const unit = hex === undefined ? -1 : Number.parseInt(hex, 16);
    const isLow = unit >= 0xdc00 && unit <= 0xdfff;
    if (high !== isLow) return true;
    high = unit >= 0xd800 && unit <= 0xdbff;
  }
  return high;
}

/** Whether `bytes` are one JSON value that repeats a key. */
export function repeatsAKey(bytes: Buffer): boolean {
  return readJson(bytes).failure === 'duplicate key';
}

/** A value `readJson` answered, as a plain JS one. A number JS cannot hold is its text. */
export function toPlain(json: Json): unknown {
  switch (json.kind) {
    case 'bool':
      return json.raw[0] === 0x74;
    case 'number': {
      const text = json.raw.toString('utf8');
      return Number.isFinite(Number(text)) ? Number(text) : text;
    }
    case 'string':
      return json.bytes.toString('utf8');
    case 'array':
      return json.items.map(toPlain);
    case 'object': {
      const out: Record<string, unknown> = {};
      json.keys.forEach((key, i) => {
        // Defined, not assigned: `__proto__` is a key like any other.
        Object.defineProperty(out, key.toString('utf8'), { value: toPlain(json.items[i]!), enumerable: true, configurable: true, writable: true });
      });
      return out;
    }
    default:
      return null;
  }
}
