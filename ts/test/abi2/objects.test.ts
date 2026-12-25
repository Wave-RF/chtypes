/**
 * The rule for every object of this package (`Schema`, `Filter`, `Block`,
 * `Server`, `Library`), wherever a caller hands one over, as a receiver, an
 * argument or an option: one that can't be used is a `UsageError` raised before
 * any C call, never NULL in its place, and `undefined` is the option left out.
 * One handle is released exactly once, after the calls it was given to. Every
 * case runs over the generated v2 stub, which counts what a live count can't
 * show (`validateType('!D:')`: second frees, and handles freed inside a call).
 * The parameters come from the package's own source, so a new one fails here
 * until it has its case. Without `$CHTYPES_ABI2_STUBS` every stub case SKIPS
 * LOUDLY by name.
 */

import { copyFileSync, mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterAll, describe, expect, it, vi } from 'vitest';
import { SYMBOL } from '../../src/abi2/decls.gen.js';
import { type Abi2Handle, HANDLE_CLASSES } from '../../src/abi2/handles.js';
import { type LoadedImage, openAbi2, type Predicate } from '../../src/abi2/loader.js';
import { NULL_EXTERNAL } from '../../src/abi2/raw.js';
import { Block, CallCanceledError, EXPORT_NONE, Filter, Format, InternalError, type Library, Schema, Server, UsageError } from '../../src/index.js';
import { libraryOf } from '../../src/library.js';

const STUBS_DIR = process.env.CHTYPES_ABI2_STUBS;
const stubsAvailable = typeof STUBS_DIR === 'string' && STUBS_DIR.length > 0;
if (!stubsAvailable) console.warn('SKIP: test/abi2/objects.test.ts — every stub case: $CHTYPES_ABI2_STUBS is not set (scripts/abi-v1/build-stubs.sh --major 2)');

const CREATE = 'CREATE TABLE t (k UInt8) ENGINE = Memory';
const BODY = Buffer.from('1\n');
/** The stub holds a call given this body until its token fires. */
const HELD = Buffer.from('!B:1\n');

const copies = mkdtempSync(path.join(os.tmpdir(), 'objects-'));
afterAll(() => rmSync(copies, { recursive: true, force: true }));
let opened = 0;

/** A fresh image of a stub variant, so its counters are this case's own. */
function openStub(variant: string): { image: LoadedImage; library: Library } {
  const doc = JSON.parse(readFileSync(path.join(STUBS_DIR as string, 'stubs.json'), 'utf8')) as { variants: Record<string, { readonly predicate: Predicate }> };
  const v = doc.variants[variant];
  if (v === undefined) throw new Error(`no stub variant ${variant}`);
  opened += 1;
  const libraryPath = path.join(copies, `${variant}-${opened}.so`);
  copyFileSync(path.join(STUBS_DIR as string, `${variant}.so`), libraryPath);
  const image = openAbi2({ libraryPath, predicate: v.predicate, platform: `${v.predicate.os}-${v.predicate.arch}` });
  return { image, library: libraryOf(image, undefined) };
}

type Kind = 'Schema' | 'Filter' | 'Block' | 'Server';
type Closable = Schema | Filter | Block | Server;
const KINDS: Readonly<Record<Kind, { readonly cls: { readonly prototype: object }; readonly live: string }>> = {
  Schema: { cls: Schema, live: 'chs_schema' },
  Filter: { cls: Filter, live: 'chs_filter' },
  Block: { cls: Block, live: 'chs_block' },
  Server: { cls: Server, live: 'chs_server' },
};

/** One good object of each kind on one stub image. */
function world(variant = 'ok') {
  const { image, library } = openStub(variant);
  const schema = library.compileTable(CREATE);
  const filter = schema.compileFilter('k > 1');
  const block = schema.parseBlock(Format.CSV, BODY);
  const server = library.newServer({ timezone: 'UTC' });
  const fresh = (kind: Kind): Closable => {
    if (kind === 'Schema') return library.compileTable(CREATE);
    if (kind === 'Filter') return schema.compileFilter('k > 1');
    if (kind === 'Block') return schema.parseBlock(Format.CSV, BODY);
    return library.newServer({ timezone: 'UTC' });
  };
  return { image, library, schema, filter, block, server, fresh };
}
type World = ReturnType<typeof world>;

const frees = (w: World): unknown => JSON.parse(w.library.validateType('!D:').toString());
const inflight = (w: World): number => (JSON.parse(w.library.validateType('!C:').toString()) as { inflight: number }).inflight;
const live = (w: World, kind: Kind): number => w.library.liveHandles()[KINDS[kind].live] as number;
const CLEAN = { double_free: 0, freed_in_call: 0 };

/** Counts the calls that reach the library, on both of the image's native tables: the synchronous calls' and the asynchronous ones'. */
function watchCalls(w: World): () => number {
  const { SCHEMA_CREATE, SCHEMA_DESCRIBE, PREVIEW_ROW, PREVIEW_BATCH, PREVIEW_INSERT, BLOCK_CREATE, FILTER_CREATE, FILTER_EVAL_BODY, FILTER_EVAL_BLOCK } = SYMBOL;
  const names = [SCHEMA_CREATE, SCHEMA_DESCRIBE, PREVIEW_ROW, PREVIEW_BATCH, PREVIEW_INSERT, BLOCK_CREATE, FILTER_CREATE, FILTER_EVAL_BODY, FILTER_EVAL_BLOCK];
  const spies = [w.image.raw, w.image.threaded].flatMap((table) => names.map((n) => vi.spyOn(table as Record<string, (args: unknown[]) => unknown>, n)));
  return () => {
    const n = spies.reduce((sum, s) => sum + s.mock.calls.length, 0);
    for (const s of spies) s.mockRestore();
    return n;
  };
}

type Constructor = new (...args: unknown[]) => Closable;

/** An object of one kind, made by its public constructor around `handle`. */
function around(kind: Kind, handle: unknown): Closable {
  const Cls = KINDS[kind].cls as unknown as Constructor;
  return kind === 'Block' || kind === 'Server' ? new Cls(handle) : new Cls({}, handle);
}

/** A hand-made handle: the right `kind` and every member a call reads, over any pointer. */
function handMade(kind: Kind, ptr: unknown): object {
  return { kind: KINDS[kind].live, ptr, isClosed: false, isFreed: false, inflight: 0, lease: () => ptr, release: () => {}, close: () => {} };
}

/** A handle of the package's own class that holds the null pointer. */
function nullHandle(w: World, kind: Kind): Abi2Handle {
  const Handle = HANDLE_CLASSES[KINDS[kind].live];
  if (Handle === undefined) throw new Error(`no handle class for ${kind}`);
  return new Handle(w.image.raw, NULL_EXTERNAL);
}

/** The pointer of an open object of one kind, as the library made it. */
function livePointer(w: World, kind: Kind): unknown {
  const make = ({ Schema: 'schemaCreate', Filter: 'filterCreate', Block: 'blockCreate', Server: 'serverCreate' } as const)[kind];
  const made = vi.spyOn(w.image.calls as unknown as Record<string, () => Abi2Handle>, make);
  open.push(w.fresh(kind));
  const handle: Abi2Handle | undefined = made.mock.results[0]?.value;
  made.mockRestore();
  if (handle === undefined) throw new Error(`${make} was not called`);
  return handle.ptr;
}
/** Keeps what `livePointer` opened, so no collection releases it during a case. */
const open: Closable[] = [];

/** Every way one kind of object can be unusable, a value of another type included. */
const BROKEN: Readonly<Record<string, (w: World, kind: Kind) => unknown>> = {
  closed: (w, kind) => {
    const o = w.fresh(kind);
    o.close();
    return o;
  },
  'made from its prototype': (_w, kind) => Object.create(KINDS[kind].cls.prototype),
  'a Proxy of an open one': (w, kind) => new Proxy(w[kind.toLowerCase() as 'filter'], {}),
  'a spread of an open one': (w, kind) => ({ ...w[kind.toLowerCase() as 'filter'] }),
  'Object.assign of an open one to its prototype': (w, kind) => Object.assign(Object.create(KINDS[kind].cls.prototype), w[kind.toLowerCase() as 'filter']),
  'structuredClone of an open one': (w, kind) => structuredClone(w[kind.toLowerCase() as 'filter']),
  'constructed around null': (_w, kind) => around(kind, null),
  'constructed around undefined': (_w, kind) => around(kind, undefined),
  'constructed around a hand-made handle with the null pointer': (_w, kind) => around(kind, handMade(kind, NULL_EXTERNAL)),
  'constructed around a hand-made handle with an open one\'s pointer': (w, kind) => around(kind, handMade(kind, livePointer(w, kind))),
  'constructed around a hand-made handle without ptr and lease': (_w, kind) => around(kind, { kind: KINDS[kind].live }),
  'constructed around a handle with the null pointer': (w, kind) => around(kind, nullHandle(w, kind)),
  'an object of another kind': (w, kind) => (kind === 'Filter' ? w.server : w.filter),
  false: () => false,
  0: () => 0,
  '{}': () => ({}),
  'a string': () => 'k > 1',
};

/** Every argument and option that takes an object, by the call it is given to. */
const PARAMS: Readonly<Record<string, { readonly kind: Kind; readonly call: (w: World, x: never) => unknown }>> = {
  'Schema.rows({ rowFilter })': { kind: 'Filter', call: (w, rowFilter) => w.schema.rows(Format.CSV, BODY, { rowFilter }) },
  'Schema.rows({ rowFilter, exportFormat })': { kind: 'Filter', call: (w, rowFilter) => w.schema.rows(Format.CSV, BODY, { rowFilter, exportFormat: Format.CSV }) },
  'Schema.rowsAsync({ rowFilter })': { kind: 'Filter', call: (w, rowFilter) => w.schema.rowsAsync(Format.CSV, BODY, { rowFilter }) },
  'Schema.insert({ rowFilter })': { kind: 'Filter', call: (w, rowFilter) => w.schema.insert(Format.CSV, BODY, Format.CSV, { rowFilter }) },
  'Schema.insertAsync({ rowFilter })': { kind: 'Filter', call: (w, rowFilter) => w.schema.insertAsync(Format.CSV, BODY, EXPORT_NONE, { rowFilter }) },
  'Library.compileTable({ server })': { kind: 'Server', call: (w, server) => w.library.compileTable(CREATE, { server }) },
  'Library.compileTableAsync({ server })': { kind: 'Server', call: (w, server) => w.library.compileTableAsync(CREATE, { server }) },
  'Filter.eval(block)': { kind: 'Block', call: (w, block) => w.filter.eval(block) },
};

/** What a call raised, thrown or rejected; undefined when it answered. */
async function raised(call: () => unknown): Promise<unknown> {
  try {
    await call();
    return undefined;
  } catch (err) {
    return err;
  }
}

/** The members and parameters of the public source whose type names one of the objects, as `file: name: Type`. */
function objectMembers(sources: Readonly<Record<string, string>>): string[] {
  const out: string[] = [];
  const type = String.raw`[^,;(){}=]*\b(?:Schema|Filter|Block|Server|Library|Registry)\b(?!\s*\()[^,;(){}=]*`;
  for (const [file, text] of Object.entries(sources)) {
    const code = text.replace(/\/\*[\s\S]*?\*\//g, '').replace(/\/\/.*$/gm, '');
    for (const m of code.matchAll(new RegExp(String.raw`^  readonly (\w+)\??: (${type});`, 'gm'))) out.push(`${file}: ${m[1]}: ${(m[2] as string).trim()}`);
    for (const m of code.matchAll(/^ {2}(?:async |static )*(\w+)\(([^)]*)\)/gm)) {
      for (const p of (m[2] as string).matchAll(new RegExp(String.raw`(\w+)\??: (${type})(?:,|$)`, 'g'))) out.push(`${file}: ${m[1]}(${p[1]}): ${(p[2] as string).trim()}`);
    }
  }
  return out.sort();
}

describe('the table of object parameters', () => {
  it('has a case for every member and parameter of the source that takes an object', () => {
    const dir = path.join(import.meta.dirname, '..', '..', 'src');
    const sources = Object.fromEntries(
      readdirSync(dir)
        .filter((f) => f.endsWith('.ts'))
        .map((f) => [f, readFileSync(path.join(dir, f), 'utf8')]),
    );
    const known = ['schema.ts: eval(block): Block', 'schema.ts: rowFilter: Filter | undefined', 'schema.ts: rowFilter: Filter | undefined', 'schema.ts: server: Server | undefined'];
    expect(objectMembers(sources)).toEqual(known);
    // Planted: a new option and a new argument are each found.
    const planted = 'export interface JoinOptions {\n  readonly right?: Schema | undefined;\n}\nexport class X {\n  join(other: Schema, n: number): void {}\n}\n';
    expect(objectMembers({ ...sources, 'x.ts': planted })).toEqual([...known, 'x.ts: join(other): Schema', 'x.ts: right: Schema | undefined'].sort());
  });
});

describe.skipIf(!stubsAvailable)('an object given to a call', () => {
  for (const [name, { kind, call }] of Object.entries(PARAMS)) {
    for (const [form, make] of Object.entries(BROKEN)) {
      it(`${name}: ${form} is a UsageError before any call`, async () => {
        const w = world();
        const broken = make(w, kind);
        const before = w.library.liveHandles();
        const calls = watchCalls(w);
        const err = await raised(() => call(w, broken as never));
        expect(calls()).toBe(0);
        expect(err).toBeInstanceOf(UsageError);
        expect((err as Error).message.toLowerCase()).toContain(kind.toLowerCase());
        expect(w.library.liveHandles()).toEqual(before);
      });
    }
    it(`${name}: the control, an open one, is answered`, async () => {
      const w = world();
      expect(await raised(() => call(w, w[kind.toLowerCase() as 'filter'] as never))).toBeUndefined();
    });
  }

  it('null is a UsageError in every call that takes an object', async () => {
    const w = world();
    const calls = watchCalls(w);
    for (const [name, { call }] of Object.entries(PARAMS)) expect(await raised(() => call(w, null as never)), name).toBeInstanceOf(UsageError);
    expect(calls()).toBe(0);
  });

  it('undefined leaves the option out: the library receives no filter and no server', () => {
    const w = world();
    const batch = vi.spyOn(w.image.calls, 'previewBatch');
    const insert = vi.spyOn(w.image.calls, 'previewInsert');
    const create = vi.spyOn(w.image.calls, 'schemaCreate');
    for (const rowFilter of [undefined, w.filter]) {
      w.schema.rows(Format.CSV, BODY, { rowFilter });
      w.schema.insert(Format.CSV, BODY, Format.CSV, { rowFilter });
    }
    for (const server of [undefined, w.server]) w.library.compileTable(CREATE, { server }).close();
    const given = (spy: { mock: { calls: unknown[][] } }, i: number): boolean[] => spy.mock.calls.map((a) => a[i] !== null);
    expect(given(batch as never, 5)).toEqual([false, true]);
    expect(given(insert as never, 5)).toEqual([false, true]);
    expect(given(create as never, 0)).toEqual([false, true]);
    for (const s of [batch, insert, create]) s.mockRestore();
  });

  it('an open filter reaches the library in every call that takes one, and none does when it is left out', async () => {
    // This variant answers rows_passed 1 when a filter reached it, and for NULL 0 (rows) or no count at all (insert).
    const { schema, filter } = world('filter-observable');
    for (const [rowFilter, passed, inserted] of [
      [filter, 1, 1],
      [undefined, 0, undefined],
    ] as const) {
      const answers = {
        rows: schema.rows(Format.CSV, BODY, { rowFilter }).rowsPassed,
        rowsAsync: (await schema.rowsAsync(Format.CSV, BODY, { rowFilter })).rowsPassed,
        insert: schema.insert(Format.CSV, BODY, Format.CSV, { rowFilter }).rowsPassed,
        insertAsync: (await schema.insertAsync(Format.CSV, BODY, Format.CSV, { rowFilter })).rowsPassed,
      };
      expect(answers).toEqual({ rows: passed, rowsAsync: passed, insert: inserted, insertAsync: inserted });
    }
  });

  it('an open server reaches the library in both compiles, and none does when it is left out', async () => {
    for (const given of [true, false]) {
      const w = world();
      w.server.close();
      const server = w.library.newServer({ timezone: 'UTC' });
      const options = { server: given ? server : undefined };
      const schemas = [w.library.compileTable(CREATE, options), await w.library.compileTableAsync(CREATE, options)];
      server.close();
      // A schema holds the server it was compiled on, and the last one releases it.
      schemas[0]?.close();
      expect(live(w, 'Server')).toBe(given ? 1 : 0);
      schemas[1]?.close();
      expect(live(w, 'Server')).toBe(0);
    }
  });
});

const METHODS: Readonly<Record<Kind, Readonly<Record<string, (w: World, x: never) => unknown>>>> = {
  Schema: {
    describe: (_w, x: Schema) => x.describe(),
    row: (_w, x: Schema) => x.row(Format.CSV, BODY),
    rows: (_w, x: Schema) => x.rows(Format.CSV, BODY),
    insert: (_w, x: Schema) => x.insert(Format.CSV, BODY, Format.CSV),
    compileFilter: (_w, x: Schema) => x.compileFilter('k > 1'),
    parseBlock: (_w, x: Schema) => x.parseBlock(Format.CSV, BODY),
    rowAsync: (_w, x: Schema) => x.rowAsync(Format.CSV, BODY),
    rowsAsync: (_w, x: Schema) => x.rowsAsync(Format.CSV, BODY),
    insertAsync: (_w, x: Schema) => x.insertAsync(Format.CSV, BODY, Format.CSV),
    parseBlockAsync: (_w, x: Schema) => x.parseBlockAsync(Format.CSV, BODY),
  },
  Filter: {
    rows: (_w, x: Filter) => x.rows(Format.CSV, BODY),
    rowsAsync: (_w, x: Filter) => x.rowsAsync(Format.CSV, BODY),
    eval: (w, x: Filter) => x.eval(w.block),
  },
  Block: {},
  Server: {},
};

describe.skipIf(!stubsAvailable)('an optional handle of the generated calls', () => {
  const EMPTY = Buffer.alloc(0);
  const OPTIONAL: Readonly<Record<string, { readonly kind: Kind; readonly call: (w: World, schema: never, handle: never) => unknown }>> = {
    'chs_schema_create server': { kind: 'Server', call: (w, _schema, server) => w.image.calls.schemaCreate(server, Buffer.from(CREATE), EMPTY, EMPTY).close() },
    'chs_preview_batch filter': { kind: 'Filter', call: (w, schema, filter) => w.image.calls.previewBatch(schema, 1, BODY, EMPTY, EMPTY, filter, 0, 0, EMPTY) },
    'chs_preview_insert filter': { kind: 'Filter', call: (w, schema, filter) => w.image.calls.previewInsert(schema, 1, BODY, EMPTY, EMPTY, filter, 1, EMPTY) },
  };

  it('has a case for every one of the description', () => {
    const abi = JSON.parse(readFileSync(path.join(import.meta.dirname, '../../../spec/abi-v2/abi.json'), 'utf8')) as {
      functions: { name: string; returns: { kind: string }; params?: { name: string; kind: string; nullable?: boolean }[] }[];
    };
    const described = abi.functions
      .filter((f) => f.returns.kind === 'status')
      .flatMap((f) => (f.params ?? []).filter((p) => p.kind === 'handle' && p.nullable === true).map((p) => `${f.name} ${p.name}`));
    expect(described.sort()).toEqual(Object.keys(OPTIONAL).sort());
  });

  for (const [name, { kind, call }] of Object.entries(OPTIONAL)) {
    it(`${name}: one that holds the null pointer never crosses`, () => {
      const w = world();
      const schema = w.image.calls.schemaCreate(null, Buffer.from(CREATE), EMPTY, EMPTY);
      call(w, schema as never, null as never); // left out
      const calls = watchCalls(w);
      for (const handle of [nullHandle(w, kind), handMade(kind, NULL_EXTERNAL)]) expect(() => call(w, schema as never, handle as never)).toThrow(UsageError);
      expect(calls()).toBe(0);
      schema.close();
    });
  }
});

describe.skipIf(!stubsAvailable)('a method of an object', () => {
  for (const kind of Object.keys(KINDS) as Kind[]) {
    it(`${kind}: every method has a case`, () => {
      const names = Object.getOwnPropertyNames(KINDS[kind].cls.prototype).filter((n) => n !== 'constructor' && n !== 'close');
      expect(names.sort()).toEqual(Object.keys(METHODS[kind]).sort());
    });

    for (const form of [
      'closed',
      'made from its prototype',
      'constructed around null',
      'constructed around undefined',
      'constructed around a hand-made handle with the null pointer',
      "constructed around a hand-made handle with an open one's pointer",
      'constructed around a hand-made handle without ptr and lease',
    ] as const) {
      it(`${kind}: ${form}: every method is a UsageError before any call`, async () => {
        const w = world();
        const broken = (BROKEN[form] as (w: World, kind: Kind) => unknown)(w, kind);
        const calls = watchCalls(w);
        for (const [name, call] of Object.entries(METHODS[kind])) {
          const err = await raised(() => call(w, broken as never));
          expect(err, name).toBeInstanceOf(UsageError);
          expect((err as Error).message, name).toContain(kind);
        }
        expect(calls()).toBe(0);
        // Closing twice is a no-op; closing what was never made is misuse.
        const closing = await raised(() => (broken as Closable).close());
        if (form === 'closed') expect(closing).toBeUndefined();
        else expect(closing).toBeInstanceOf(UsageError);
      });
    }

    it(`${kind}: closed twice, it is released once`, () => {
      const w = world();
      const before = live(w, kind);
      const o = w.fresh(kind);
      o.close();
      o.close();
      expect(live(w, kind)).toBe(before);
      expect(frees(w)).toEqual(CLEAN);
    });
  }
});

const HELD_CALLS: Readonly<Record<string, { readonly kind: Kind; readonly call: (w: World, x: never, signal: AbortSignal) => Promise<unknown> }>> = {
  'rowsAsync, its rowFilter': { kind: 'Filter', call: (w, rowFilter, signal) => w.schema.rowsAsync(Format.CSV, HELD, { rowFilter, signal }) },
  'insertAsync, its rowFilter': { kind: 'Filter', call: (w, rowFilter, signal) => w.schema.insertAsync(Format.CSV, HELD, Format.CSV, { rowFilter, signal }) },
  'compileTableAsync, its server': { kind: 'Server', call: (w, server, signal) => w.library.compileTableAsync('!B:x', { server, signal }) },
  "the filter's own rowsAsync": { kind: 'Filter', call: (_w, x: Filter, signal) => x.rowsAsync(Format.CSV, HELD, { signal }) },
  "the schema's own rowsAsync": { kind: 'Schema', call: (_w, x: Schema, signal) => x.rowsAsync(Format.CSV, HELD, { signal }) },
};

describe.skipIf(!stubsAvailable)('an object closed while a call runs', () => {
  for (const [name, { kind, call }] of Object.entries(HELD_CALLS)) {
    it(`${name}: is released once, after the call`, async () => {
      const w = world();
      const before = live(w, kind);
      const o = w.fresh(kind);
      const abort = new AbortController();
      const answer = raised(() => call(w, o as never, abort.signal));
      const until = async (done: () => boolean): Promise<void> => {
        for (let i = 0; i < 5000 && !done(); i++) await new Promise((r) => setTimeout(r, 1));
      };
      await until(() => inflight(w) === 1);
      expect(inflight(w)).toBe(1);
      o.close();
      expect(live(w, kind)).toBe(before + 1);
      abort.abort();
      expect(await answer).toBeInstanceOf(CallCanceledError);
      await until(() => live(w, kind) === before);
      expect(live(w, kind)).toBe(before);
      expect(frees(w)).toEqual(CLEAN);
    });
  }
});

describe.skipIf(!stubsAvailable)('an answer without its verdicts', () => {
  it('is an InternalError in the synchronous and the asynchronous call, an export asked for included', async () => {
    const w = world('filter-answers');
    const rowFilter = w.filter;
    const made: [string, () => unknown][] = [];
    for (const id of ['no_verdicts', 'one_verdict_missing', 'skipped_row_without_verdict', 'no_rows_and_no_counts']) {
      const body = Buffer.from(`!V:${id}`);
      made.push([`rows ${id}`, () => w.schema.rows(Format.CSV, body, { rowFilter, exportFormat: Format.CSV })]);
      made.push([`rowsAsync ${id}`, () => w.schema.rowsAsync(Format.CSV, body, { rowFilter, exportFormat: Format.CSV })]);
    }
    for (const id of ['no_counts', 'no_rows_cut', 'no_rows_undecided']) {
      const body = Buffer.from(`!V:${id}`);
      made.push([`insert ${id}`, () => w.schema.insert(Format.CSV, body, Format.CSV, { rowFilter })]);
      made.push([`insertAsync ${id}`, () => w.schema.insertAsync(Format.CSV, body, Format.CSV, { rowFilter })]);
    }
    for (const id of ['no_verdicts', 'one_verdict_missing']) {
      const body = Buffer.from(`!V:${id}`);
      made.push([`filter.rows ${id}`, () => w.filter.rows(Format.CSV, body)]);
      made.push([`filter.rowsAsync ${id}`, () => w.filter.rowsAsync(Format.CSV, body)]);
    }
    const wrong: string[] = [];
    for (const [name, call] of made) if (!((await raised(call)) instanceof InternalError)) wrong.push(name);
    expect(wrong).toEqual([]);
    // The controls: complete answers are results, whatever their outcome.
    for (const id of ['answered', 'rejected', 'unsupported', 'empty']) {
      expect(await raised(() => w.schema.rowsAsync(Format.CSV, Buffer.from(`!V:${id}`), { rowFilter })), id).toBeUndefined();
      expect(await raised(() => w.schema.insertAsync(Format.CSV, Buffer.from(`!V:${id}`), Format.CSV, { rowFilter })), id).toBeUndefined();
      expect(await raised(() => w.filter.rowsAsync(Format.CSV, Buffer.from(`!V:${id}`))), id).toBeUndefined();
    }
  });
});
