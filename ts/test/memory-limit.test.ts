/**
 * `insert_options.memory_limit_bytes` on a real library, already installed:
 * nothing is fetched. The library judges the text of a limit: one that is not
 * its decimal form is refused, at every call that takes the document, and a
 * well-formed one is honored.
 */

import { describe, expect, it } from 'vitest';
import { ArtifactMissingError, EXPORT_NONE, FilterOutcome, Format, type Library, Outcome, Registry, UsageError } from '../src/index.js';

const BODY = Buffer.from('{"a":1}\n');

describe('a memory limit text is judged by the library', () => {
  for (const line of ['26.3', '26.8', '26.10']) {
    it(`on a library: ${line}`, async (ctx) => {
      let library: Library;
      try {
        library = await (await Registry.open({ autofetch: false })).for(line);
      } catch (err) {
        if (!(err instanceof ArtifactMissingError)) throw err;
        console.warn(`SKIP: memory limit: no library is installed for ${line}`);
        ctx.skip();
        return;
      }
      const schema = library.compileTable('CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a');
      const filter = schema.compileFilter('a < 10');
      for (const memoryLimitBytes of ['-1', '007', '1e3', '', '1000000000000000000']) {
        const options = { memoryLimitBytes };
        const calls = {
          row: () => schema.row(Format.JSONEachRow, BODY, options),
          rows: () => schema.rows(Format.JSONEachRow, BODY, options),
          insert: () => schema.insert(Format.JSONEachRow, BODY, EXPORT_NONE, options),
          parseBlock: () => schema.parseBlock(Format.JSONEachRow, BODY, options),
          'filter rows': () => filter.rows(Format.JSONEachRow, BODY, options),
        };
        for (const [name, call] of Object.entries(calls)) {
          const what = `${name} with the limit ${JSON.stringify(memoryLimitBytes)}`;
          expect(call, what).toThrow(UsageError);
          expect(call, what).toThrow('memory_limit_bytes');
        }
      }

      const options = { memoryLimitBytes: 512n << 20n };
      expect(schema.row(Format.JSONEachRow, BODY, options).outcome).toBe(Outcome.Accepted);
      expect(schema.rows(Format.JSONEachRow, BODY, options).outcome).toBe(Outcome.Accepted);
      expect(schema.insert(Format.JSONEachRow, BODY, EXPORT_NONE, options).outcome).toBe(Outcome.Accepted);
      schema.parseBlock(Format.JSONEachRow, BODY, options).close();
      expect(filter.rows(Format.JSONEachRow, BODY, options).outcome).toBe(FilterOutcome.Ok);
      filter.close();
      schema.close();
    });
  }
});
