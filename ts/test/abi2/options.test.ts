/**
 * The rule for the options of every call: an option object is a plain object
 * and every name in it is an option of that call. An unknown name, an argument
 * that is no option object, and a wrong type for an on/off option are each a
 * `UsageError` raised before anything else happens; `undefined` is the option,
 * or the options, left out.
 * The keys of the caller's own records (settings, parameters, macros) are not
 * option names.
 *
 * The calls and the names both come from the package's source, so a new call
 * and a new option fail here until they are held to the rule. The library's
 * calls run over the generated v2 stub: without `$CHTYPES_ABI2_STUBS` they SKIP
 * LOUDLY by name.
 */

import { mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterAll, describe, expect, it, vi } from 'vitest';
import { type LoadedImage, openAbi2, type Predicate } from '../../src/abi2/loader.js';
import { cacheRoot, Format, type Library, openUnverified, Registry, searchDirs, setup, UsageError } from '../../src/index.js';
import { libraryOf } from '../../src/library.js';

const STUBS_DIR = process.env.CHTYPES_ABI2_STUBS;
const stubsAvailable = typeof STUBS_DIR === 'string' && STUBS_DIR.length > 0;
if (!stubsAvailable) console.warn('SKIP: test/abi2/options.test.ts — every stub case: $CHTYPES_ABI2_STUBS is not set (scripts/abi-v1/build-stubs.sh --major 2)');

const SRC = path.join(import.meta.dirname, '..', '..', 'src');
const SOURCES = Object.fromEntries(
  readdirSync(SRC)
    .filter((f) => f.endsWith('.ts') && f !== 'cli.ts' && f !== 'tar.ts')
    .map((f) => [f, readFileSync(path.join(SRC, f), 'utf8')]),
);
const cacheDir = mkdtempSync(path.join(os.tmpdir(), 'options-'));
afterAll(() => rmSync(cacheDir, { recursive: true, force: true }));

const CREATE = 'CREATE TABLE t (k UInt8) ENGINE = Memory';
const BODY = Buffer.from('1\n');

function world() {
  const doc = JSON.parse(readFileSync(path.join(STUBS_DIR as string, 'stubs.json'), 'utf8')) as { variants: Record<string, { readonly predicate: Predicate }> };
  const predicate = (doc.variants.ok as { readonly predicate: Predicate }).predicate;
  const image: LoadedImage = openAbi2({ libraryPath: path.join(STUBS_DIR as string, 'ok.so'), predicate, platform: `${predicate.os}-${predicate.arch}` });
  const library: Library = libraryOf(image, undefined);
  const schema = library.compileTable(CREATE);
  return { image, library, schema, filter: schema.compileFilter('k > 1'), server: library.newServer({}) };
}
type World = ReturnType<typeof world>;

/** Every call that takes options: the types its parameter names, and the call itself. The ones that need no library take none. */
const CALLS: Readonly<Record<string, { readonly types: string; readonly call: (o: never, w: World) => unknown }>> = {
  'schema.ts row': { types: 'RowOptions', call: (o, w) => w.schema.row(Format.CSV, BODY, o) },
  'schema.ts rowAsync': { types: 'RowOptions & AsyncOptions', call: (o, w) => w.schema.rowAsync(Format.CSV, BODY, o) },
  'schema.ts Schema.rows': { types: 'RowsOptions', call: (o, w) => w.schema.rows(Format.CSV, BODY, o) },
  'schema.ts Schema.rowsAsync': { types: 'RowsOptions & AsyncOptions', call: (o, w) => w.schema.rowsAsync(Format.CSV, BODY, o) },
  'schema.ts insert': { types: 'InsertCallOptions', call: (o, w) => w.schema.insert(Format.CSV, BODY, Format.CSV, o) },
  'schema.ts insertAsync': { types: 'InsertCallOptions & AsyncOptions', call: (o, w) => w.schema.insertAsync(Format.CSV, BODY, Format.CSV, o) },
  'schema.ts parseBlock': { types: 'RowOptions', call: (o, w) => w.schema.parseBlock(Format.CSV, BODY, o) },
  'schema.ts parseBlockAsync': { types: 'RowOptions & AsyncOptions', call: (o, w) => w.schema.parseBlockAsync(Format.CSV, BODY, o) },
  'schema.ts compileFilter': { types: 'FilterOptions', call: (o, w) => w.schema.compileFilter('k > 1', o) },
  'schema.ts Filter.rows': { types: 'EvalOptions', call: (o, w) => w.filter.rows(Format.CSV, BODY, o) },
  'schema.ts Filter.rowsAsync': { types: 'EvalOptions & AsyncOptions', call: (o, w) => w.filter.rowsAsync(Format.CSV, BODY, o) },
  'library.ts compileTable': { types: 'CompileOptions', call: (o, w) => w.library.compileTable(CREATE, o) },
  'library.ts compileTableAsync': { types: 'CompileOptions & AsyncOptions', call: (o, w) => w.library.compileTableAsync(CREATE, o) },
  'library.ts newServer': { types: 'ServerProfile', call: (o, w) => w.library.newServer(o) },
  'library.ts openUnverified': { types: '{ readonly allow: boolean }', call: (o) => openUnverified('/nonexistent/lib.so', o) },
  'registry.ts open': { types: 'RegistryOptions', call: (o) => Registry.open(o) },
  'registry.ts cacheRoot': { types: 'FetchOptions', call: (o) => cacheRoot(o) },
  'registry.ts searchDirs': { types: 'FetchOptions', call: (o) => searchDirs(o) },
  'setup.ts setup': { types: 'SetupOptions', call: (o) => setup(o) },
};
/** Option objects nested in one of those: `fetch` is the only one. */
const NESTED: Readonly<Record<string, { readonly types: string; readonly call: (o: never) => unknown }>> = {
  'registry.ts open, its fetch': { types: 'FetchOptions', call: (fetch) => Registry.open({ fetch }) },
};
const needsLibrary = (name: string): boolean => name.startsWith('schema.ts') || (name.startsWith('library.ts') && !name.endsWith('openUnverified'));

/** Every public call of the source with a parameter of an exported option type, as `file name` (with the class where two share it) to that type. */
function optionCalls(sources: Readonly<Record<string, string>>): Record<string, string> {
  const found: [string, string, string, string][] = [];
  for (const [file, text] of Object.entries(sources)) {
    let cls = '';
    let head = '';
    for (const line of text.replace(/\/\*[\s\S]*?\*\//g, '').split('\n')) {
      const c = /^export class (\w+)/.exec(line);
      if (c !== null) cls = c[1] as string;
      const f = /^(?:export (?:async )?function | {2}(?:static |async )*)(\w+)\(/.exec(line);
      if (f !== null) head = /^\S/.test(line) ? `${f[1]}` : `${f[1]}`;
      const p = /(?:options|profile)\??: ((?:\w+(?:Options|Profile)(?: & )?)+|\{ readonly allow: boolean \})(?: = \{\})?[,)]?/.exec(line);
      if (p !== null && !/^(?:async )?function |^const |^\s+(?:private |const )/.test(line) && !/^export function encode/.test(line)) found.push([file, cls, head, p[1] as string]);
    }
  }
  const twice = (n: string): boolean => found.filter((f) => f[2] === n).length > 1;
  return Object.fromEntries(found.map(([file, cls, name, type]) => [`${file} ${twice(name) ? `${cls}.` : ''}${name}`, type]));
}

/** The members of an exported option type, those it extends included, each as name to type. */
function members(type: string): Record<string, string> {
  const out: Record<string, string> = {};
  if (type.startsWith('{')) return { allow: 'boolean' };
  for (const one of type.split(' & ')) {
    const text = Object.values(SOURCES).find((t) => t.includes(`export interface ${one} `)) as string;
    const m = new RegExp(String.raw`export interface ${one} (?:extends (\w+) )?\{([\s\S]*?)\n\}`).exec(text) as RegExpExecArray;
    if (m[1] !== undefined) Object.assign(out, members(m[1]));
    for (const f of (m[2] as string).matchAll(/^ {2}readonly (\w+)\??: (.*);$/gm)) out[f[1] as string] = (f[2] as string).replace(/ \| undefined$/, '');
  }
  return out;
}

/** A value each option takes; every member of every option type needs one. */
const VALUES: Readonly<Record<string, (w: World) => unknown>> = {
  settings: () => ({ banana: '1' }),
  sessionTimezone: () => 'UTC',
  columns: () => ['k'],
  insertableColumns: () => ['k'],
  columnDefaults: () => [{ name: 'k', value: '1' }],
  verdictBasis: () => 'input',
  deferDefaults: () => 'none',
  memoryLimitBytes: () => 0,
  insertOptionsExtra: () => ({ verdict_basis: '"input"' }),
  rowFilter: (w) => w.filter,
  exportFormat: () => Format.CSV,
  docFlags: () => 0,
  params: () => ({ banana: '1' }),
  paramEncoding: () => 'raw',
  filterOptionsExtra: () => ({ param_encoding: '"raw"' }),
  server: (w) => w.server,
  posture: () => 'load',
  schemaOptionsExtra: () => ({ posture: '"load"' }),
  signal: () => new AbortController().signal,
  timezone: () => 'UTC',
  macros: () => ({ banana: '1' }),
  defaults: () => ({}),
  fetch: () => ({}),
  autofetch: () => false,
  preload: () => [],
  allow: () => false,
  bases: () => ['http://127.0.0.1:9/chtypes'],
  cacheDir: () => cacheDir,
  systemDirs: () => [],
  trustedKeys: () => [],
  allowUnsigned: () => false,
  token: () => 'x',
  offline: () => true,
  frozen: () => false,
  lockPath: () => '',
  lockWrite: () => false,
  update: () => false,
  strictCache: () => false,
  allowRevoked: () => false,
  requireRevocationCheck: () => false,
};

/** What a call raised; an `...Async` call and `Registry.open` reject, and never throw. */
async function raised(name: string, call: () => unknown): Promise<unknown> {
  let answer: unknown;
  try {
    answer = call();
  } catch (err) {
    if (/Async$|registry\.ts open/.test(name)) throw new Error(`${name} threw instead of rejecting`, { cause: err });
    return err;
  }
  try {
    await answer;
    return undefined;
  } catch (err) {
    return err;
  }
}

describe('the table of calls that take options', () => {
  it('has every one in the source, with its option type', () => {
    expect(optionCalls(SOURCES)).toEqual(Object.fromEntries(Object.entries(CALLS).map(([n, c]) => [n, c.types])));
    // Planted: a new call is found.
    const planted = 'export function join(options: RowOptions = {}): void {}\n';
    expect(Object.keys(optionCalls({ ...SOURCES, 'x.ts': planted }))).toContain('x.ts join');
  });

  it('has a value for every option of every type, and no other name', () => {
    const all = new Set([...Object.values(CALLS)].flatMap((c) => Object.keys(members(c.types))));
    expect([...all].sort()).toEqual(Object.keys(VALUES).sort());
  });
});

for (const [name, { types, call }] of [...Object.entries(CALLS), ...Object.entries(NESTED)]) {
  describe.skipIf(needsLibrary(name) && !stubsAvailable)(`the options of ${name}`, () => {
    const known = members(types);
    const setupOf = (): World => (needsLibrary(name) ? world() : (undefined as unknown as World));
    /** The error of the call with these options; for a library's call, also that it reached no ABI call. */
    const refused = async (w: World, options: unknown, what: string): Promise<Error> => {
      const calls = needsLibrary(name)
        ? Object.keys(w.image.calls)
            .filter((k) => /^(schema|preview|block|filter|server)[A-Z]/.test(k))
            .map((k) => vi.spyOn(w.image.calls as unknown as Record<string, (...a: unknown[]) => unknown>, k))
        : [];
      const err = await raised(name, () => call(options as never, w));
      const made = calls.reduce((n, s) => n + s.mock.calls.length, 0);
      for (const s of calls) s.mockRestore();
      expect(err, what).toBeInstanceOf(UsageError);
      expect(made, what).toBe(0);
      return err as Error;
    };

    it('an unknown name is a UsageError that names it, and the option it is closest to', async () => {
      const w = setupOf();
      expect((await refused(w, { banana: 1 }, 'banana')).message).toMatch(/"banana"(?!.*did you mean)/);
      for (const option of Object.keys(known)) {
        const snake = option.replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`);
        const near = new Set([option.toLowerCase(), option.toUpperCase(), snake, `${option}s`, `${option.slice(0, -2)}${option.at(-1)}${option.at(-2)}`]);
        for (const wrong of near) {
          if (Object.hasOwn(known, wrong)) continue;
          const { message } = await refused(w, { [wrong]: VALUES[option]?.(w) }, wrong);
          expect(message, wrong).toContain(JSON.stringify(wrong));
          expect(message, wrong).toContain(JSON.stringify(option));
        }
      }
    });

    it("another call's option is a UsageError", async () => {
      const w = setupOf();
      for (const option of Object.keys(VALUES)) {
        if (!Object.hasOwn(known, option)) await refused(w, { [option]: 1 }, option);
      }
    });

    it('an argument that is no option object is a UsageError', async () => {
      const w = setupOf();
      for (const value of [null, false, true, 0, 'x', [], [{}], new Map(), new Date(0), () => ({})]) await refused(w, value, String(value));
    });

    it('an on/off option takes true, false or undefined, and nothing else', async () => {
      const w = setupOf();
      for (const [option, type] of Object.entries(known)) {
        if (type !== 'boolean') continue;
        for (const value of ['false', 'true', 'no', '', 0, 1, null, {}, []]) {
          expect((await refused(w, { [option]: value }, `${option}: ${JSON.stringify(value)}`)).message).toContain(option);
        }
      }
    });

    it('every option of its own is taken, and undefined is the option left out', async () => {
      const w = setupOf();
      const taken = async (options: unknown, what: string): Promise<void> => {
        const err = await raised(name, () => call(options as never, w));
        // openUnverified is refused for the opt-in that is missing, and a second, different setup for the first one: never for the option.
        if (/openUnverified$|setup$/.test(name)) expect(String(err), what).not.toMatch(/unknown option|must be/);
        else expect(err, what).toBeUndefined();
      };
      if (!name.endsWith('openUnverified') && !name.endsWith('newServer')) await taken(undefined, 'undefined');
      await taken({}, '{}');
      await taken(Object.create(null), 'an object with no prototype');
      await taken({ banana: undefined }, 'an unknown name left out');
      for (const option of Object.keys(known)) {
        await taken({ [option]: (VALUES[option] as (w: World) => unknown)(w) }, option);
        await taken({ [option]: undefined }, `${option}: undefined`);
      }
    });
  });
}
