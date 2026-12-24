/**
 * The bytes a caller gives reach the library exactly, or the call is a `UsageError`, and never U+FFFD in their place.
 * The cases are `tests/fixtures/abi-v2/byte-cases.json`, which the four bindings read; what arrived is what the stub
 * library says it received. Without `$CHTYPES_ABI2_STUBS` every case SKIPS LOUDLY by name.
 */

import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { Format, type Library, openUnverified, ParamEncoding, type Schema, SchemaError, setup, UsageError } from '../../src/index.js';
import { errorForStatus } from '../../src/abi2/errmap.gen.js';
import { encodeServerProfile, validateDefaults } from '../../src/settings.js';
import { commitSetup, resetSetupForTests } from '../../src/setup.js';

interface ByteCase {
  readonly id: string;
  readonly b64: string;
  readonly utf8?: boolean;
}
interface Fixture {
  readonly schema: string;
  readonly values: readonly ByteCase[];
  readonly sql: readonly ByteCase[];
  readonly keys: readonly ByteCase[];
  readonly shown: readonly { readonly id: string; readonly b64: string; readonly text: string }[];
  readonly lone_surrogates: readonly (readonly number[])[];
}

const FIXTURE = path.resolve(import.meta.dirname, '../../../tests/fixtures/abi-v2/byte-cases.json');
const present = existsSync(FIXTURE);
const data: Fixture = present ? (JSON.parse(readFileSync(FIXTURE, 'utf8')) as Fixture) : { schema: '', values: [], sql: [], keys: [], shown: [], lone_surrogates: [] };
const bytes = (c: ByteCase): Buffer => Buffer.from(c.b64, 'base64');
const isText = (c: ByteCase): boolean => Buffer.from(bytes(c).toString('utf8'), 'utf8').equals(bytes(c));

const STUBS_DIR = process.env.CHTYPES_ABI2_STUBS;
const stubsAvailable = typeof STUBS_DIR === 'string' && STUBS_DIR.length > 0;
const CREATE = 'CREATE TABLE t (x Int32) ENGINE = Memory';
const JER = Format.JSONEachRow;

/** The argument the stub answered with: the message of its refusal. */
function arrived(call: () => unknown): Buffer {
  try {
    call();
  } catch (err) {
    if (err instanceof SchemaError) return err.messageBytes;
    throw err;
  }
  throw new Error('the stub answered no refusal');
}

type Wire = string | { readonly b64: string } | undefined;
function member(plain: Wire, b64?: string): string {
  if (typeof plain === 'string') return Buffer.from(plain, 'utf8').toString('base64');
  return Buffer.from(plain?.b64 ?? String(b64), 'base64').toString('base64');
}

function open(): Library {
  process.env.CHTYPES_ALLOW_UNVERIFIED_LIBRARY = '1';
  return openUnverified(path.join(STUBS_DIR as string, 'ok.so'), { allow: true });
}

it.runIf(!present && process.env.CHTYPES_REQUIRE_FIXTURES === '1')('the byte cases are present', () => {
  throw new Error(`CHTYPES_REQUIRE_FIXTURES=1 and the byte cases are absent: ${FIXTURE}`);
});

describe.skipIf(!present || !stubsAvailable)('the shared byte cases over the stub library', () => {
  it('are the ones this test reads', () => {
    expect(data.schema).toBe('chtypes.abi-v2.byte-cases/1');
    expect(data.values.length).toBeGreaterThanOrEqual(260);
    expect(Math.min(data.sql.length, data.keys.length)).toBeGreaterThanOrEqual(5);
    expect(data.lone_surrogates.length).toBeGreaterThanOrEqual(4);
  });

  const want = Object.fromEntries(data.values.map((c) => [c.id, c.b64]));
  const asBytes = Object.fromEntries(data.values.map((c) => [c.id, new Uint8Array(bytes(c))]));
  const asText = Object.fromEntries(data.values.map((c) => [c.id, isText(c) ? bytes(c).toString('utf8') : bytes(c)]));

  for (const [form, given] of [['bytes', asBytes], ['strings where they are text', asText]] as const) {
    it(`a value arrives as the bytes given: ${form}`, () => {
      const library = open();
      const schema = library.compileTable(CREATE);
      const filter = schema.compileFilter('x = 1');
      const ask = Buffer.from('!A:settings');
      const params = '!A:query_params';
      const docs: Record<string, Buffer> = {
        compile: arrived(() => library.compileTable(ask, { settings: given })),
        row: arrived(() => schema.row(JER, ask, { settings: given })),
        rows: arrived(() => schema.rows(JER, ask, { settings: given })),
        insert: arrived(() => schema.insert(JER, ask, JER, { settings: given })),
        parseBlock: arrived(() => schema.parseBlock(JER, ask, { settings: given })),
        'filter rows': arrived(() => filter.rows(JER, ask, { settings: given })),
        filter: arrived(() => schema.compileFilter(ask, { settings: given })),
        params: arrived(() => schema.compileFilter(params, { params: given })),
        'params escaped': arrived(() => schema.compileFilter(params, { params: given, paramEncoding: ParamEncoding.Escaped })),
        'params raw': arrived(() => schema.compileFilter(params, { params: given, paramEncoding: ParamEncoding.Raw })),
        'server profile': Buffer.from(JSON.stringify(JSON.parse(encodeServerProfile({ settings: given }).toString('utf8')).settings)),
        defaults: Buffer.from(JSON.stringify(validateDefaults(given))),
      };
      for (const [what, doc] of Object.entries(docs)) {
        const got = JSON.parse(doc.toString('utf8')) as Record<string, Wire>;
        expect(Object.fromEntries(Object.entries(got).map(([k, v]) => [k, member(v)])), what).toEqual(want);
      }
    });
  }

  it('a name and a column default arrive as the bytes given', () => {
    const schema = open().compileTable(CREATE);
    const names = data.values.map(bytes);
    const all = data.values.map((c) => c.b64);
    type Entry = { name?: string; name_b64?: string; value?: string; value_b64?: string };
    const listed = JSON.parse(arrived(() => schema.rows(JER, Buffer.from('!A:columns'), { columns: names })).toString('utf8')) as Entry[];
    expect(listed.map((e) => member(e.name, e.name_b64))).toEqual(all);
    const options = JSON.parse(
      arrived(() => schema.rows(JER, Buffer.from('!A:options'), { insertableColumns: names, columnDefaults: names.map((n) => ({ name: n, value: n })) })).toString('utf8'),
    ) as { insertable_columns: Entry[]; column_defaults: Entry[] };
    expect(options.insertable_columns.map((e) => member(e.name, e.name_b64))).toEqual(all);
    expect(options.column_defaults.map((e) => member(e.name, e.name_b64))).toEqual(all);
    expect(options.column_defaults.map((e) => member(e.value, e.value_b64))).toEqual(all);
  });

  const textCalls = (library: Library, schema: Schema): Record<string, (text: string | Uint8Array) => unknown> => ({
    'CREATE TABLE': (t) => library.compileTable(t),
    filter: (t) => schema.compileFilter(t),
    type: (t) => library.validateType(t),
    name: (t) => library.quoteIdentifier(t),
    'name, needed': (t) => library.quoteIdentifierIfNeeded(t),
    literal: (t) => library.quoteLiteral(t),
  });

  it('SQL text and the setup zone arrive as the bytes given', () => {
    const library = open();
    const schema = library.compileTable(CREATE);
    for (const c of data.sql) {
      // The stub's refusal repeats what follows its third colon.
      const given = Buffer.concat([Buffer.from('!S:CHS_REJECTED:0::'), bytes(c)]);
      for (const [what, call] of Object.entries(textCalls(library, schema))) {
        expect(arrived(() => call(given)).toString('base64'), `${what}: ${c.id}`).toBe(c.b64);
        if (isText(c)) expect(arrived(() => call(given.toString('utf8'))).toString('base64'), `${what}: ${c.id}, a string`).toBe(c.b64);
      }
      if (!isText(c)) continue;
      resetSetupForTests();
      setup({ timezone: bytes(c).toString('utf8') });
      expect(Buffer.from(commitSetup().timezone, 'utf8').toString('base64'), `setup zone: ${c.id}`).toBe(c.b64);
    }
    resetSetupForTests();
  });

  it('a lone surrogate is a UsageError wherever it is given', () => {
    const library = open();
    const schema = library.compileTable(CREATE);
    const body = Buffer.from('!A:options');
    const accepted: string[] = [];
    for (const units of data.lone_surrogates) {
      const bad = String.fromCharCode(...units);
      const calls: Record<string, () => unknown> = {
        columns: () => schema.rows(JER, Buffer.from('!A:columns'), { columns: [bad] }),
        insertableColumns: () => schema.rows(JER, body, { insertableColumns: [bad] }),
        'column default': () => schema.rows(JER, body, { columnDefaults: [{ name: 'a', value: bad }] }),
        zone: () => schema.rows(JER, Buffer.from('!A:settings'), { sessionTimezone: bad }),
        extra: () => schema.compileFilter('!A:options', { filterOptionsExtra: { k: `"${bad}"` } }),
        setup: () => {
          resetSetupForTests(); // or it is refused as a second, different setup
          setup({ timezone: bad });
        },
        setting: () => schema.compileFilter('!A:settings', { settings: { k: bad } }),
        param: () => schema.compileFilter('!A:query_params', { params: { k: bad } }),
      };
      for (const [what, call] of Object.entries(textCalls(library, schema))) calls[what] = () => call(`'${bad}'`);
      for (const [what, call] of Object.entries(calls)) {
        try {
          call();
          accepted.push(`${what}: ${JSON.stringify(bad)}`);
        } catch (err) {
          // The stub refuses a document that was sent, with its bytes.
          if (!(err instanceof UsageError)) accepted.push(`${what}: ${JSON.stringify(bad)} was sent: ${err instanceof SchemaError ? err.messageBytes.toString('utf8') : String(err)}`);
        }
      }
    }
    expect(accepted).toEqual([]);
    resetSetupForTests();
  });

  it('a key arrives as given', () => {
    const schema = open().compileTable(CREATE);
    for (const c of data.keys.filter((k) => k.utf8)) {
      const key = bytes(c).toString('utf8');
      const one = Object.fromEntries([[key, '1']]);
      for (const call of [
        () => schema.compileFilter('!A:settings', { settings: one }),
        () => schema.compileFilter('!A:query_params', { params: one }),
        () => schema.compileFilter('!A:options', { filterOptionsExtra: one }),
      ]) {
        expect(Object.keys(JSON.parse(arrived(call).toString('utf8'))), c.id).toEqual([key]);
      }
      expect(Object.keys(JSON.parse(encodeServerProfile({ settings: one }).toString('utf8')).settings), c.id).toEqual([key]);
    }
    for (const units of data.lone_surrogates) {
      const one = Object.fromEntries([[String.fromCharCode(...units), '1']]);
      expect(() => schema.compileFilter('!A:settings', { settings: one })).toThrow(UsageError);
      expect(() => schema.compileFilter('!A:query_params', { params: one })).toThrow(UsageError);
      expect(() => schema.compileFilter('!A:options', { filterOptionsExtra: one })).toThrow(UsageError);
      expect(() => encodeServerProfile({ settings: one })).toThrow(UsageError);
    }
  });
});

it.skipIf(!present)('an error shows the bytes of its message: text as it is, and one that is not valid UTF-8 as \\xNN', () => {
  expect(data.shown.length).toBeGreaterThanOrEqual(15);
  for (const c of data.shown) {
    const messageBytes = Buffer.from(c.b64, 'base64');
    for (const status of [1, 99]) {
      const err = errorForStatus(status, { status, chCode: 0, chName: '', messageBytes, column: messageBytes, reason: '' });
      const column = c.text.replaceAll('"', '\\"');
      expect(err.message.endsWith(`${c.text} (column "${column}")`), `${c.id}: ${err.message}`).toBe(true);
      expect((err as SchemaError).messageBytes.subarray(-messageBytes.length || Infinity), c.id).toEqual(messageBytes);
    }
  }
});

it('an error of many bytes that are not text is built without an exception for each', () => {
  const decode = vi.spyOn(TextDecoder.prototype, 'decode');
  try {
    const messageBytes = Buffer.alloc(1000, 0xff);
    const err = errorForStatus(1, { status: 1, chCode: 0, chName: '', messageBytes, column: Buffer.alloc(0), reason: '' });
    expect(err.message.endsWith('\\xff'.repeat(1000))).toBe(true);
    expect(decode.mock.calls.length).toBeLessThan(10);
  } finally {
    decode.mockRestore();
  }
});
