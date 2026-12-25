/**
 * The composite signature check against RFC 10073's own vector, the shared case
 * table (`tests/fixtures/signature-v2/cases.json`) and Wycheproof's ML-DSA-65
 * file. Each reader counts what it ran: a run that accepts nothing proves
 * nothing about its refusals.
 */

import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { UsageError } from '../../src/abi2/index.js';
import { trustedKeysOfHex } from '../../src/env.js';
import { CompositeCheck, CompositeUnavailableError, requireComposite, verifyComposite, verifyMlDsa65 } from '../../src/ocifetch/composite.js';
import {
  MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX,
  MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX,
  MLDSA65_ED25519_SHA512_LABEL,
  MLDSA65_ED25519_SHA512_PREFIX,
  SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512,
} from '../../src/ocifetch/constants.gen.js';
import { verifyEd25519 } from '../../src/ocifetch/ed25519.js';

interface RfcFile {
  readonly m: string;
  readonly ctx: string;
  readonly tests: readonly { readonly pk: string; readonly s: string; readonly sWithContext: string }[];
}
interface CaseTable {
  readonly algorithm: string;
  readonly cases: readonly {
    readonly name: string;
    readonly public_key: string;
    readonly message: string;
    readonly signature: string;
    readonly verifies: boolean;
    readonly refused_by: string;
  }[];
}
interface WycheproofFile {
  readonly numberOfTests: number;
  readonly testGroups: readonly {
    readonly publicKey: string;
    readonly tests: readonly { readonly tcId: number; readonly msg: string; readonly ctx?: string; readonly sig: string; readonly result: string }[];
  }[];
}

const DIR = fileURLToPath(new URL('../../../tests/fixtures/signature-v2/', import.meta.url));
const present = existsSync(path.join(DIR, 'cases.json'));
const read = (name: string): unknown => JSON.parse(readFileSync(path.join(DIR, name), 'utf8'));
const b64 = (s: string): Buffer => Buffer.from(s, 'base64');
const hex = (s: string): Buffer => Buffer.from(s, 'hex');

if (!present && process.env['CHTYPES_REQUIRE_FIXTURES'] === '1') throw new Error(`CHTYPES_REQUIRE_FIXTURES=1: ${DIR} is missing`);
if (!present) console.warn(`SKIPPED: the signature fixtures are not beside this checkout (${DIR})`);

describe.skipIf(!present)('the composite signature MLDSA65-Ed25519-SHA512', () => {
  it("verifies the RFC's vector, and refuses the one under another context", () => {
    const doc = read('vectors/rfc10073-mldsa65-ed25519.json') as RfcFile;
    expect(doc.tests).toHaveLength(1);
    const v = doc.tests[0]!;
    const [key, message, context, withContext] = [b64(v.pk), b64(doc.m), b64(doc.ctx), b64(v.sWithContext)];
    expect(verifyComposite(key, message, b64(v.s))).toBe(true);
    expect(verifyComposite(key, message, withContext)).toBe(false);
    // The control: that second signature is a real one, under its own context.
    const label = Buffer.from(MLDSA65_ED25519_SHA512_LABEL);
    const digest = createHash('sha512').update(message).digest();
    const framed = Buffer.concat([Buffer.from(MLDSA65_ED25519_SHA512_PREFIX), label, Buffer.from([context.length]), context, digest]);
    expect(verifyMlDsa65(key.subarray(0, 1952), framed, withContext.subarray(0, 3309), label)).toBe(true);
    expect(verifyEd25519(key.subarray(1952).toString('hex'), framed, withContext.subarray(3309))).toBe(true);
  });

  it('answers every shared case', () => {
    const doc = read('cases.json') as CaseTable;
    expect(doc.algorithm).toBe(SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512);
    const got = doc.cases.map((c) => ({ name: c.name, verifies: verifyComposite(b64(c.public_key), b64(c.message), b64(c.signature)) }));
    expect(got).toEqual(doc.cases.map((c) => ({ name: c.name, verifies: c.verifies })));
    const accepted = got.filter((c) => c.verifies).length;
    expect([got.length, accepted, got.length - accepted]).toEqual([47, 4, 43]);
  });

  it('takes no trust entry of small order, and takes the others', () => {
    const doc = read('cases.json') as CaseTable;
    let taken = 0;
    let refused = 0;
    for (const c of doc.cases) {
      const key = b64(c.public_key);
      if (key.length !== 1984) continue;
      const entry = [key.subarray(1952).toString('hex')];
      if (c.refused_by === 'key') {
        expect(() => trustedKeysOfHex(entry, 'the option'), c.name).toThrow(/the option: .*small order/);
        expect(() => trustedKeysOfHex(entry, 'the option'), c.name).toThrow(UsageError);
        refused++;
      } else {
        expect(trustedKeysOfHex(entry, 'the option'), c.name).toHaveLength(1);
        taken++;
      }
    }
    expect(taken).toBeGreaterThan(0);
    expect(refused).toBe(14);
  });

  it("answers Wycheproof's ML-DSA-65 file", () => {
    const doc = read('vectors/wycheproof-mldsa-65-verify.json') as WycheproofFile;
    let accepted = 0;
    let refused = 0;
    const wrong: number[] = [];
    for (const group of doc.testGroups) {
      for (const c of group.tests) {
        const context = hex(c.ctx ?? '');
        const run = (): boolean => verifyMlDsa65(hex(group.publicKey), hex(c.msg), hex(c.sig), context);
        let ok = false;
        // Over 255 bytes is not a context any caller here can pass: the library throws, naming it.
        if (context.length > 255) expect(run).toThrow(/context/i);
        else ok = run();
        if (ok !== (c.result === 'valid')) wrong.push(c.tcId);
        if (ok) accepted++;
        else refused++;
      }
    }
    expect(wrong).toEqual([]);
    expect([doc.numberOfTests, accepted, refused]).toEqual([210, 79, 131]);
  });
});

describe('the capability check', () => {
  const known = hex(MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX);
  const oneBit = Buffer.from(known);
  oneBit[0]! ^= 1;
  const highS = Buffer.concat([known.subarray(0, 3341), hex(MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX)]);

  it('needs the known answer accepted and both changed copies refused, and remembers only a pass', () => {
    const check = new CompositeCheck();
    let calls = 0;
    const accepting =
      (...accepted: readonly Buffer[]) =>
      (key: Buffer, _message: Buffer, signature: Buffer): boolean =>
        ++calls > 0 && key.length === 1984 && accepted.some((a) => a.equals(signature));
    const throwing = (): boolean => {
      calls++;
      throw new Error('not supported here');
    };
    for (let i = 0; i < 2; i++) {
      expect(() => check.require(throwing)).toThrow(CompositeUnavailableError);
      expect(() => check.require(throwing)).toThrow(/not supported here/);
      expect(() => check.require(accepting())).toThrow(/its known answer does not verify/);
      expect(() => check.require(accepting(known, oneBit))).toThrow(CompositeUnavailableError);
      expect(() => check.require(accepting(known, oneBit))).toThrow(/a changed copy of its known answer verifies/);
      expect(() => check.require(accepting(known, highS))).toThrow(/a changed copy of its known answer verifies/);
    }
    expect(calls).toBe(20);
    check.require(accepting(known));
    check.require(accepting(known));
    expect(calls).toBe(23);
  });

  it('passes with the installed library', () => {
    expect(() => requireComposite()).not.toThrow();
  });
});
