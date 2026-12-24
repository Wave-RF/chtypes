/**
 * The row numbers of a Native export (`row_positions`), against the cases all four bindings read:
 * tests/fixtures/abi-v2/row-positions.json. The calls themselves run on a build that is already installed and fetch
 * nothing; without one they SKIP LOUDLY by name.
 */

import { existsSync, readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { decodeBatch } from '../src/documents.js';
import { ArtifactMissingError, Format, InternalError, type Library, Registry } from '../src/index.js';

interface Case {
  readonly id: string;
  readonly settings: Readonly<Record<string, string>>;
  readonly filter: string | null;
  readonly body: string;
  readonly document: unknown;
  readonly row_positions: readonly (number | null)[] | null;
  readonly exported: readonly number[];
}

const path = new URL('../../tests/fixtures/abi-v2/row-positions.json', import.meta.url);
const present = existsSync(path);
const data: { readonly table: string; readonly cases: readonly Case[] } = present ? JSON.parse(readFileSync(path, 'utf8')) : { table: '', cases: [] };

describe.skipIf(!present)('the row numbers of a Native export', () => {
  it('are decoded, one entry per row', () => {
    expect(data.cases.length).toBeGreaterThanOrEqual(10);
    for (const c of data.cases) {
      const got = decodeBatch(Buffer.from(JSON.stringify(c.document)), undefined);
      expect(got.rowPositions, c.id).toEqual(c.row_positions ?? undefined);
      expect(got.spans, c.id).toBeUndefined();
      if (got.rowPositions !== undefined) expect(got.rowPositions.length, c.id).toBe(got.rows.length);
    }
  });

  it('are absent when the export was declined, and never a span', () => {
    const doc = (text: string) => decodeBatch(Buffer.from(text), undefined);
    expect(doc('{"outcome":"rejected","code":27,"row_positions":[0],"export_declined":"refused"}').rowPositions).toBeUndefined();
    expect(() => doc('{"outcome":"accepted","code":0,"row_positions":[{"off":0,"len":1}],"rows":[]}')).toThrow(InternalError);
  });

  for (const line of ['26.3', '26.8', '26.10']) {
    it(`index the block a library writes: ${line}`, async (ctx) => {
      let library: Library;
      try {
        library = await (await Registry.open({ autofetch: false })).for(line);
      } catch (err) {
        if (!(err instanceof ArtifactMissingError)) throw err;
        console.warn(`SKIP: row-positions: no library is installed for ${line}`);
        ctx.skip();
        return;
      }
      const schema = library.compileTable(data.table);
      for (const c of data.cases) {
        const got = schema.rows(Format.JSONEachRow, Buffer.from(c.body), {
          settings: c.settings,
          exportFormat: Format.Native,
          ...(c.filter === null ? {} : { rowFilter: schema.compileFilter(c.filter) }),
        });
        expect(got.rowPositions, c.id).toEqual(c.row_positions ?? undefined);
        // The block's first column is `a`, a UInt8: two counts, a name, a type, then one byte a row.
        const block = got.payload ?? Buffer.alloc(0);
        expect(block.length === 0 ? [] : [...block.subarray(10, 10 + (block[1] as number))], c.id).toEqual(c.exported);
      }
    });
  }
});
