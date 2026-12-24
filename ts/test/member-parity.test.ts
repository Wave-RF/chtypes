/**
 * Every member of the ABI's documents reaches a caller under the name
 * `docs/reference/bindings-v1.md` gives it, and every option builds the member
 * it is named for. The shared fixture (`tests/fixtures/abi-v2/members.json`) is
 * generated from the description and that page by
 * `scripts/abi-v2/check-member-parity.py`, and the four bindings read the same
 * file. A field this package has and the page does not, or the other way round,
 * fails here too. A bare copy of `ts/` has no shared fixture: the suite is then
 * skipped by name, or fails where CHTYPES_REQUIRE_FIXTURES is "1".
 */

import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { decodeBuildInfo } from '../src/abi2/buildinfo.js';
import { UsageError } from '../src/abi2/index.js';
import {
  decodeBatch,
  decodeDiscovery,
  decodeErrorCodes,
  decodeFilterResult,
  decodeInsert,
  decodeRow,
  decodeSchemaDescription,
} from '../src/documents.js';
import { encodeFilterOptions, encodeInsertOptions, encodeSchemaOptions, encodeServerProfile } from '../src/settings.js';

interface Field {
  readonly field: string;
  readonly from: string | null;
  /** The type the field holds one or a list of: a TS result carries no type name of its own. */
  readonly holds: string | null;
  readonly ts: string;
}
type Json = null | boolean | number | string | readonly Json[] | { readonly [k: string]: Json };
type Doc = { readonly [k: string]: Json };
interface Fixture {
  readonly schema: string;
  readonly types: Readonly<Record<string, readonly Field[]>>;
  readonly documents: readonly { readonly id: string; readonly document: string; readonly type: string; readonly doc: Json; readonly want: Json }[];
  readonly inputs: Readonly<Record<string, Doc>>;
}

/** Every member, as `document.member`, of every document `spec/abi-v2/abi.json` marks as an options document. */
function describedMembers(): string[] {
  const file = path.resolve(import.meta.dirname, '../../spec/abi-v2/abi.json');
  const { inputs } = JSON.parse(readFileSync(file, 'utf8')) as {
    readonly inputs: Readonly<Record<string, { readonly options: boolean; readonly schema: { readonly properties: Doc } }>>;
  };
  const out = Object.entries(inputs)
    .filter(([, document]) => document.options)
    .flatMap(([name, document]) => Object.keys(document.schema.properties).map((key) => `${name}.${key}`));
  if (out.length === 0) throw new Error('spec/abi-v2/abi.json lists no options member');
  return out;
}

const FIXTURE = path.resolve(import.meta.dirname, '../../tests/fixtures/abi-v2/members.json');
const present = existsSync(FIXTURE);
if (!present) {
  console.error(`SKIP: member fixture absent (${FIXTURE}); the member parity suite did not run (a bare copy of ts/ does not carry tests/fixtures)`);
}
const data = (present ? JSON.parse(readFileSync(FIXTURE, 'utf8')) : { schema: '', types: {}, documents: [], inputs: {} }) as Fixture;

const DECODERS: Readonly<Record<string, (b: Buffer) => unknown>> = {
  row: decodeRow,
  batch: (b) => decodeBatch(b, undefined),
  insert_result: (b) => decodeInsert(b, undefined),
  filter_result: decodeFilterResult,
  schema_description: decodeSchemaDescription,
  discovery: decodeDiscovery,
  error_code_table: (b) => decodeErrorCodes(b).all(),
  build_info: (b) => decodeBuildInfo('members.json', b.toString('utf8')),
};

/** Decoded results against the fixture's, field by field. */
class Check {
  readonly bad: string[] = [];
  readonly seen = new Set<string>();
  values = 0;

  compare(at: string, type: string | undefined, want: Json | undefined, got: unknown): void {
    if (want === null || want === undefined) {
      const empty = got === undefined || got === null || got === '' || got === 0 || got === false || ((Array.isArray(got) || got instanceof Uint8Array) && got.length === 0);
      if (!empty) this.bad.push(`${at}: ${String(got)}, want nothing`);
    } else if (got instanceof Uint8Array || typeof got !== 'object' || got === null) {
      this.values++;
      const bytes = (v: unknown): unknown => (v instanceof Uint8Array ? Buffer.from(v).toString('latin1') : v);
      let wanted: unknown = want;
      if (typeof want === 'object') wanted = Buffer.from(String((want as Doc).b64), 'base64').toString('latin1');
      else if (typeof want === 'string' && got instanceof Uint8Array) wanted = Buffer.from(want).toString('latin1');
      if (bytes(got) !== wanted) this.bad.push(`${at}: ${JSON.stringify(bytes(got))}, want ${JSON.stringify(want)}`);
    } else if (Array.isArray(got)) {
      if (!Array.isArray(want) || want.length !== got.length) {
        this.bad.push(`${at}: ${got.length} entries, want ${JSON.stringify(want)}`);
        return;
      }
      for (const [i, w] of want.entries()) this.compare(`${at}[${i}]`, type, w as Json, got[i]);
    } else if (type !== undefined) {
      this.record(at, type, want as Doc, got as Record<string, unknown>);
    } else {
      const map = want as Doc;
      const o = (got instanceof Map ? Object.fromEntries(got) : got) as Record<string, unknown>;
      if (Object.keys(map).sort().join() !== Object.keys(o).sort().join()) this.bad.push(`${at}: keys ${Object.keys(o).join()}, want ${Object.keys(map).join()}`);
      for (const [k, w] of Object.entries(map)) this.compare(`${at}.${k}`, undefined, w, o[k]);
    }
  }

  record(at: string, type: string, want: Doc, got: Record<string, unknown>): void {
    const fields = data.types[type];
    if (fields === undefined) {
      this.bad.push(`${at}: ${type} is not a result type of the reference`);
      return;
    }
    const have = new Set(Object.keys(got));
    if (!this.seen.has(type)) {
      this.seen.add(type);
      const listed = new Set(fields.map((f) => f.ts));
      for (const f of listed) if (!have.has(f)) this.bad.push(`${type} has no field ${f}, which the reference gives it`);
      for (const f of have) if (!listed.has(f)) this.bad.push(`${type}.${f} is not a field the reference gives it`);
    }
    for (const f of fields) {
      const derived = f.from === null && want[f.field] === undefined;
      if (have.has(f.ts) && !derived) this.compare(`${at}.${f.ts}`, f.holds ?? undefined, want[f.field], got[f.ts]);
    }
  }
}

const bytesOf = (e: Doc, key: string): Uint8Array | string => (typeof e[key] === 'string' ? e[key] : Buffer.from(String(e[`${key}_b64`]), 'base64'));
const camel = (key: string): string => key.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase());

/** How a caller writes the members that are no plain string; every other member is passed as it is. */
const CALLER: Readonly<Record<string, (v: Json) => unknown>> = {
  insertable_columns: (v) => (v as readonly Doc[]).map((e) => bytesOf(e, 'name')),
  column_defaults: (v) => (v as readonly Doc[]).map((e) => ({ name: bytesOf(e, 'name'), value: bytesOf(e, 'value') })),
  memory_limit_bytes: (v) => BigInt(String(v)),
};

it.runIf(!present && process.env.CHTYPES_REQUIRE_FIXTURES === '1')('the member fixture is present', () => {
  throw new Error(`CHTYPES_REQUIRE_FIXTURES=1 and the member fixture is absent: ${FIXTURE}`);
});

describe.skipIf(!present)('member parity over the shared fixture', () => {
  it('gives every document member as the field the reference names', () => {
    expect(data.schema).toBe('chtypes.abi-v2.members-fixture/1');
    const check = new Check();
    for (const s of data.documents) {
      const decode = DECODERS[s.document];
      if (decode === undefined) throw new Error(`this test reads no ${s.document} document`);
      check.compare(s.id, s.type, s.want, decode(Buffer.from(JSON.stringify(s.doc))));
    }
    for (const t of Object.keys(data.types)) if (!check.seen.has(t)) check.bad.push(`no sample reached ${t}`);
    expect(check.bad).toEqual([]);
    expect(check.values).toBeGreaterThan(1000);
  });

  it('builds every option as the member it is named for', () => {
    // An option's name is its member's, in camelCase; `cancel` is the call's own token (an AbortSignal's).
    const builders: Readonly<Record<string, (o: Record<string, unknown>, cancel: string | undefined) => Buffer>> = {
      insert_options: encodeInsertOptions,
      schema_options: encodeSchemaOptions,
      filter_options: encodeFilterOptions,
      server_profile: encodeServerProfile,
    };
    expect(Object.keys(data.inputs).sort()).toEqual(Object.keys(builders).sort());
    for (const [name, want] of Object.entries(data.inputs)) {
      const { cancel, ...members } = want;
      const given = Object.fromEntries(Object.entries(members).map(([k, v]) => [camel(k), (CALLER[k] ?? ((x: Json): unknown => x))(v)]));
      const got = builders[name]?.(given, cancel as string | undefined);
      expect(JSON.parse(String(got)), name).toEqual(want);
    }
  });

  it('refuses an extra member under a key the call sets itself, over every member', () => {
    const builders: Readonly<Record<string, readonly [(o: Record<string, unknown>, cancel: string | undefined) => Buffer, string]>> = {
      insert_options: [encodeInsertOptions, 'insertOptionsExtra'],
      schema_options: [encodeSchemaOptions, 'schemaOptionsExtra'],
      filter_options: [encodeFilterOptions, 'filterOptionsExtra'],
    };
    const tried = new Set<string>();
    for (const [name, [build, extra]] of Object.entries(builders)) {
      for (const [key, value] of Object.entries(data.inputs[name] ?? {})) {
        tried.add(`${name}.${key}`);
        const given = key === 'cancel' ? {} : { [camel(key)]: (CALLER[key] ?? ((x: Json): unknown => x))(value) };
        const both = { ...given, [extra]: { [key]: JSON.stringify(value) } };
        const cancel = key === 'cancel' ? String(value) : undefined;
        expect(() => build(both, cancel), `${name}.${key}`).toThrow(UsageError);
        expect(() => build(both, cancel), `${name}.${key}`).toThrow(key);
        // Alone it goes through: the call sets no such member.
        expect(JSON.parse(String(build({ [extra]: { [key]: JSON.stringify(value) } }, undefined)))).toEqual({ [key]: value });
      }
    }
    const described = describedMembers();
    expect(described.filter((m) => !tried.has(m)), 'in spec/abi-v2/abi.json and not tried').toEqual([]);
    expect([...tried].filter((m) => !described.includes(m)), 'tried and not in spec/abi-v2/abi.json').toEqual([]);
  });
});
