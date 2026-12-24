/**
 * The documents every binding's decoders answer the same way (`tests/fixtures/abi-v2/decoder-cases.json`): a member the
 * description says is always there is refused when it is missing, and a result never keeps what its outcome does not
 * carry. The four bindings read the same file. It needs no library.
 */

import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { ArtifactCorruptError, decodeBuildInfo, InternalError } from '../src/abi2/index.js';
import { decodeBatch, decodeErrorCodes, decodeInsert, decodeRow } from '../src/documents.js';
import { encodeInsertOptions } from '../src/settings.js';

type Name = { readonly name?: string; readonly name_b64?: string };
interface Case {
  readonly id: string;
  readonly document: string;
  readonly doc: unknown;
  readonly want: 'internal' | { readonly export_columns?: readonly Name[] | null; readonly payload?: boolean; readonly spans?: boolean };
  readonly names?: string;
}
interface Fixture {
  readonly schema: string;
  readonly cases: readonly Case[];
  readonly raw: readonly { readonly id: string; readonly document: string; readonly b64: string; readonly want: 'internal' | { readonly err_msg: string } }[];
  readonly memory_limits: readonly string[];
  readonly build_info: Readonly<Record<string, unknown>>;
}

const FIXTURE = path.resolve(import.meta.dirname, '../../tests/fixtures/abi-v2/decoder-cases.json');
const present = existsSync(FIXTURE);
const data: Fixture = present ? (JSON.parse(readFileSync(FIXTURE, 'utf8')) as Fixture) : { schema: '', cases: [], raw: [], memory_limits: [], build_info: {} };

interface Answer {
  readonly exportColumns?: readonly Buffer[] | undefined;
  readonly payload?: Buffer | undefined;
  readonly spans?: readonly unknown[] | undefined;
}
const DECODERS: Readonly<Record<string, (raw: Buffer) => Answer>> = {
  row: (raw) => (decodeRow(raw), {}),
  batch: (raw) => decodeBatch(raw, Buffer.from('x')),
  insert_result: (raw) => {
    const r = decodeInsert(raw, Buffer.from('x'));
    return { exportColumns: r.exportColumns, payload: r.output };
  },
  error_code_table: (raw) => (decodeErrorCodes(raw), {}),
};

it.runIf(!present && process.env.CHTYPES_REQUIRE_FIXTURES === '1')('the decoder cases are present', () => {
  throw new Error(`CHTYPES_REQUIRE_FIXTURES=1 and the decoder cases are absent: ${FIXTURE}`);
});

describe.skipIf(!present)('the shared decoder cases', () => {
  it('are the ones this test reads', () => {
    expect(data.schema).toBe('chtypes.abi-v2.decoder-cases/1');
    expect(data.cases.length).toBeGreaterThanOrEqual(30);
    expect(data.raw.length).toBeGreaterThanOrEqual(10);
    expect(data.memory_limits.length).toBeGreaterThanOrEqual(5);
  });

  for (const c of data.cases) {
    it(c.id, () => {
      const decode = DECODERS[c.document];
      if (decode === undefined) throw new Error(`this test reads no ${c.document} document`);
      const raw = Buffer.from(JSON.stringify(c.doc));
      if (c.want === 'internal') {
        expect(() => decode(raw)).toThrow(InternalError);
        expect(() => decode(raw)).toThrow(c.names);
        return;
      }
      const got = decode(raw);
      if (c.want.export_columns !== undefined) {
        const names = c.want.export_columns?.map((n) => (n.name === undefined ? Buffer.from(String(n.name_b64), 'base64') : Buffer.from(n.name)));
        expect(got.exportColumns).toEqual(names);
      }
      if (c.want.payload !== undefined) expect(got.payload !== undefined).toBe(c.want.payload);
      if (c.want.spans !== undefined) expect(got.spans !== undefined).toBe(c.want.spans);
    });
  }

  for (const c of data.raw) {
    it(`a document whose strings are not text is refused: ${c.id}`, () => {
      const raw = Buffer.from(c.b64, 'base64');
      const message = () => (c.document === 'row' ? decodeRow(raw).errMsg : decodeBatch(raw, undefined).rows[0]?.errMsg);
      if (c.want === 'internal') expect(message).toThrow(InternalError);
      else expect(message()?.toString('base64')).toBe(c.want.err_msg);
    });
  }

  it('a build_info needs every member: without one it is the artifact\'s own fault, never a build that reads as an empty one', () => {
    const whole = data.build_info;
    const caps = whole.capabilities as Readonly<Record<string, unknown>>;
    const without = (o: Readonly<Record<string, unknown>>, key: string) => Object.fromEntries(Object.entries(o).filter(([k]) => k !== key));
    expect([Object.keys(whole).length, Object.keys(caps).length]).toEqual([14, 4]);
    expect(decodeBuildInfo('lib', JSON.stringify(whole)).channel).toBe(whole.channel);
    const bad = [
      ...Object.keys(whole).map((key) => without(whole, key)),
      ...Object.keys(caps).map((key) => ({ ...whole, capabilities: without(caps, key) })),
      { ...whole, toolchain: 'clang' },
    ];
    for (const info of bad) expect(() => decodeBuildInfo('lib', JSON.stringify(info)), JSON.stringify(info)).toThrow(ArtifactCorruptError);
  });

  it('a memory limit is written digit for digit', () => {
    for (const digits of data.memory_limits) {
      for (const given of [BigInt(digits), digits]) {
        expect(String(encodeInsertOptions({ memoryLimitBytes: given })), digits).toBe(`{"memory_limit_bytes":"${digits}"}`);
      }
    }
  });
});
