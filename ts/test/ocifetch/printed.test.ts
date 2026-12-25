/**
 * What a message may hold of what a server sent (`docs/guides/fetch-v1.md` §8),
 * and the one reader of JSON documents (§4).
 */

import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { STATEMENT_TYPE } from '../../src/ocifetch/constants.gen.js';
import { readLock } from '../../src/ocifetch/lock.js';
import { fetchBlobBytesByDigest, fetchBundleByDigest, fetchManifestBytesByDigest } from '../../src/ocifetch/oci.js';
import { lengthAndHash, printDigest, printServerValue, printSigned } from '../../src/ocifetch/printed.js';
import { readJson, readJsonObject, readTextJsonObject, repeatsAKey, toPlain } from '../../src/ocifetch/strictjson.js';
import { answerRequests, recordingClock } from '../support/wire.js';

const HEX = 'ab'.repeat(32);

describe('printSigned', () => {
  it.each([
    ['_type', STATEMENT_TYPE],
    ['manifest', `sha256:${HEX}`],
    ['library_sha256', HEX],
    ['abi_fingerprint', HEX],
    ['clickhouse_version', '26.8.15.10'],
    ['build', '20261109.134249'],
    ['os', 'linux'],
    ['arch', 'arm64'],
  ])('prints a %s of its own form', (field, value) => {
    expect(printSigned(field, value)).toBe(value);
    expect(printSigned(field, `${value}\n`)).toBe('a string of another form');
    expect(printSigned(field, 'Zq7Marker')).toBe('a string of another form');
  });

  it('names anything else by its kind', () => {
    expect(printSigned('abi', 2)).toBe('2');
    expect([2.5, 1e300].map((v) => printSigned('abi', v))).toEqual(['a number of another form', 'a number of another form']);
    expect(printSigned('build', 2)).toBe('a number of another form');
    expect(printSigned('library', 'libchtypes.so')).toBe('a string of another form');
    expect([undefined, null, true, [], {}].map((v) => printSigned('abi', v))).toEqual(['absent or null', 'absent or null', 'a boolean', 'an array', 'an object']);
  });
});

describe('values no signature covers', () => {
  it('are named by their length and hash', () => {
    expect(lengthAndHash('Zq7Marker')).toMatch(/^\(9 bytes, sha256 [0-9a-f]{16}\)$/);
    expect(printDigest(`sha256:${HEX}`)).toBe(`sha256:${HEX}`);
    expect(printDigest('sha256:Zq7Marker')).toBe(lengthAndHash('sha256:Zq7Marker'));
    expect(printServerValue('a\n')).toBe(lengthAndHash('a\n'));
  });
});

describe('readJson', () => {
  const failure = (text: string | Buffer): string | undefined => readJson(Buffer.from(text as string)).failure;

  it('refuses a repeated key at any depth, however it is spelled, before any value is read', () => {
    for (const text of ['{"a":1,"a":1}', '[{"x":{"a":1,"\\u0061":2}}]', '{"a":[{"b":1,"b":2}]}']) {
      expect(failure(text)).toBe('duplicate key');
      expect(repeatsAKey(Buffer.from(text))).toBe(true);
    }
    expect(failure('[{"a":1},{"a":1}]')).toBeUndefined();
    expect(failure('{"a":1} x')).toBe('syntax error');
  });

  it('answers a document nested past the stack as a class, never a RangeError', () => {
    expect(failure(`${'['.repeat(2_000_000)}${']'.repeat(2_000_000)}`)).toBe('syntax error');
    // Every depth up to there is one the value can be used at, or that class.
    for (let n = 500; n < 12_000; n += 100) {
      const { value, failure: why } = readJson(Buffer.from(`${'{"a":'.repeat(n)}1${'}'.repeat(n)}`));
      if (value === undefined) expect(why).toBe('syntax error');
      else expect(() => toPlain(value)).not.toThrow();
    }
  });

  it('tells an object, and text, from what is none', () => {
    expect(readJsonObject(Buffer.from('[]')).failure).toBe('not an object');
    const text = (json: string | Buffer): string | undefined => readTextJsonObject(Buffer.from(json as string)).failure;
    expect(text('{"a":"\\ud83d\\ude00 \\\\ud800"}')).toBeUndefined();
    for (const half of ['\\ud800', '\\udc00', '\\ud800\\ud800\\udc00', '\\udc00\\ud800', '\\ud800x\\udc00', '\\ud800\\n']) expect(text(`{"a":"${half}"}`), half).toBe('a lone surrogate escape');
    expect(text(Buffer.from([0x7b, 0x22, 0xff, 0x22, 0x3a, 0x31, 0x7d]))).toBe('not UTF-8');
    expect(text('null')).toBe('not an object');
  });

  it('keeps __proto__ a key like any other', () => {
    const plain = toPlain(readJson(Buffer.from('{"__proto__":{"abi":2}}')).value!) as Record<string, unknown>;
    expect(Object.keys(plain)).toEqual(['__proto__']);
    expect(plain['abi']).toBeUndefined();
  });
});

describe('a lock', () => {
  it('that repeats a key is CORRUPT, one that is no JSON PINNED, and neither shows its text', async () => {
    const dir = await mkdtemp(path.join(os.tmpdir(), 'lock-'));
    try {
      const file = path.join(dir, 'chtypes.lock');
      for (const [text, code, why] of [
        ['{"schema":3,"Zq7Marker":1,"Zq7Marker":2}', 'CHTYPES_ARTIFACT_CORRUPT', 'duplicate key'],
        ['{"Zq7Marker"', 'CHTYPES_ARTIFACT_PINNED', 'syntax error'],
      ] as const) {
        await writeFile(file, text);
        await expect(readLock(file)).rejects.toMatchObject({ code, message: `chtypes: ${file} is not valid JSON: ${why}` });
      }
      await writeFile(file, '{"schema":"Zq7 Marker"}');
      await expect(readLock(file)).rejects.not.toThrow(/Zq7/);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});

describe('a document named by no digest', () => {
  it('is not requested', async () => {
    const wire = answerRequests(() => ({ status: 200 }));
    try {
      const options = { maxBytes: 0, clock: recordingClock() };
      for (const digest of ['', 'Zq7Marker', '../Zq7Marker', `sha256:${HEX}/../x`, `sha256:${HEX}\n`, `sha512:${HEX}`]) {
        for (const read of [fetchManifestBytesByDigest, fetchBlobBytesByDigest, fetchBundleByDigest]) {
          await expect(read(['https://a.test/r'], { mediaType: '', digest }, options)).rejects.toMatchObject({
            code: 'CHTYPES_ARTIFACT_CORRUPT',
            message: `chtypes: a document is named by ${lengthAndHash(digest)}, which is not a digest`,
          });
        }
      }
      expect(wire.sent).toEqual([]);
    } finally {
      wire.restore();
    }
  });
});
