/**
 * A filter's text on a real library: a string that has no UTF-8 bytes is refused, and never compared as U+FFFD, which
 * is a value a row can hold. It uses a build that is already installed and fetches nothing; without one it SKIPS LOUDLY
 * by name.
 */

import { expect, it } from 'vitest';
import { ArtifactMissingError, Format, type Library, Registry, UsageError } from '../src/index.js';

async function installed(): Promise<Library | undefined> {
  const registry = await Registry.open({ autofetch: false });
  for (const line of ['26.10', '26.8', '26.3']) {
    try {
      return await registry.for(line);
    } catch (err) {
      if (!(err instanceof ArtifactMissingError)) throw err;
    }
  }
  return undefined;
}

it('a filter on a lone surrogate is a UsageError, and never matches a row that holds U+FFFD', async (ctx) => {
  const library = await installed();
  if (library === undefined) {
    console.warn('SKIP: filter-text: no library is installed for 26.10, 26.8 or 26.3');
    ctx.skip();
    return;
  }
  const schema = library.compileTable('CREATE TABLE t (a String) ENGINE = Memory');
  const rows = Buffer.from('{"a":"\ufffd"}\n{"a":"x"}\n');
  const verdicts = (expr: string | Uint8Array) => schema.compileFilter(expr).rows(Format.JSONEachRow, rows).verdicts;
  expect(() => verdicts("a = '\ud800'")).toThrow(UsageError);
  // What it was read as before, and the bytes a caller can give instead.
  expect([...verdicts("a = '\ufffd'")]).toEqual(['t', 'f']);
  expect([...verdicts(Buffer.from("a = '\xed\xa0\x80'", 'latin1'))]).toEqual(['f', 'f']);
});
