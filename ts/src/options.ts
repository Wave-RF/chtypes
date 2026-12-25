/**
 * The option objects this package's calls take, checked before the call: an
 * option object is a plain object, every name in it is an option of that call,
 * and an on/off option is `true` or `false`. Anything else is a `UsageError`.
 *
 * The names are the keys of the tables below. Each table is typed by the
 * option type it belongs to, so a member of the type that is missing here, or a
 * name here that the type doesn't have, does not compile.
 *
 * An option given as `undefined` is left out. A value whose keys are the
 * caller's own (`settings`, `params`, `defaults`, `macros`, the `...Extra`
 * members) is not an option object, and its keys are not checked here.
 */

import { usageError } from './abi2/index.js';
import type { AsyncOptions } from './cancel.js';
import type { FetchOptions, RegistryOptions } from './registry.js';
import type { CompileOptions, EvalOptions, FilterOptions, InsertCallOptions, RowOptions, RowsOptions } from './schema.js';
import type { ServerProfile } from './settings.js';
import type { SetupOptions } from './setup.js';

/** What a value is checked for here: `any` is checked where it is used. */
type Kind = 'any' | 'boolean' | 'string' | 'strings';

/** The kind an option's type asks for: an on/off option is always checked. */
type KindOf<V> = [Exclude<V, undefined>] extends [boolean] ? 'boolean' : Exclude<Kind, 'boolean'>;

/** Every option of `T`, by name. */
export type OptionNames<T> = { readonly [K in keyof Required<T>]: KindOf<T[K]> };

const ROW: OptionNames<RowOptions> = {
  settings: 'any',
  sessionTimezone: 'any',
  columns: 'any',
  insertableColumns: 'any',
  columnDefaults: 'any',
  verdictBasis: 'any',
  deferDefaults: 'any',
  memoryLimitBytes: 'any',
  insertOptionsExtra: 'any',
};
const ROWS: OptionNames<RowsOptions> = { ...ROW, rowFilter: 'any', exportFormat: 'any', docFlags: 'any' };
const INSERT: OptionNames<InsertCallOptions> = { ...ROW, rowFilter: 'any' };
const EVAL: OptionNames<EvalOptions> = {
  settings: 'any',
  sessionTimezone: 'any',
  columns: 'any',
  insertableColumns: 'any',
  columnDefaults: 'any',
  verdictBasis: 'any',
  deferDefaults: 'any',
  memoryLimitBytes: 'any',
  insertOptionsExtra: 'any',
};
const FILTER: OptionNames<FilterOptions> = { params: 'any', settings: 'any', sessionTimezone: 'any', paramEncoding: 'any', filterOptionsExtra: 'any' };
const COMPILE: OptionNames<CompileOptions> = { settings: 'any', sessionTimezone: 'any', server: 'any', posture: 'any', schemaOptionsExtra: 'any' };
const ASYNC: OptionNames<AsyncOptions> = { signal: 'any' };
const FETCH: OptionNames<FetchOptions> = {
  bases: 'strings',
  cacheDir: 'string',
  systemDirs: 'strings',
  trustedKeys: 'any',
  allowUnsigned: 'boolean',
  token: 'string',
  offline: 'boolean',
  frozen: 'boolean',
  lockPath: 'string',
  lockWrite: 'boolean',
  update: 'boolean',
  strictCache: 'boolean',
  allowRevoked: 'boolean',
  requireRevocationCheck: 'boolean',
};
const REGISTRY: OptionNames<RegistryOptions> = { fetch: 'any', autofetch: 'boolean', preload: 'strings' };
const SERVER: OptionNames<ServerProfile> = { timezone: 'any', settings: 'any', macros: 'any' };
const SETUP: OptionNames<SetupOptions> = { timezone: 'any', defaults: 'any' };
const UNVERIFIED: OptionNames<{ readonly allow: boolean }> = { allow: 'boolean' };

/** The options of every call that takes them. */
export const OPTIONS = {
  row: ROW,
  rowAsync: { ...ROW, ...ASYNC },
  rows: ROWS,
  rowsAsync: { ...ROWS, ...ASYNC },
  insert: INSERT,
  insertAsync: { ...INSERT, ...ASYNC },
  parseBlock: ROW,
  parseBlockAsync: { ...ROW, ...ASYNC },
  compileFilter: FILTER,
  filterRows: EVAL,
  filterRowsAsync: { ...EVAL, ...ASYNC },
  compileTable: COMPILE,
  compileTableAsync: { ...COMPILE, ...ASYNC },
  newServer: SERVER,
  setup: SETUP,
  openUnverified: UNVERIFIED,
  registry: REGISTRY,
  fetch: FETCH,
} as const;

/** Refuse, with a `UsageError`, an options argument that is not a plain object of `names`. `undefined` is no options. */
export function checkOptions(options: unknown, names: Readonly<Record<string, Kind>>): void {
  if (options === undefined) return;
  if (!isPlainObject(options)) throw usageError(`the options must be a plain object, got ${kindOf(options)}`);
  // `in`, not own keys: an option read below may come from the object's prototype, so its names count too.
  for (const name in options) {
    const value = options[name];
    if (value === undefined) continue;
    if (!Object.hasOwn(names, name)) {
      const near = nearest(name, Object.keys(names));
      throw usageError(`unknown option ${JSON.stringify(name)}${near === undefined ? '' : `; did you mean ${JSON.stringify(near)}?`}`);
    }
    const kind = names[name];
    if (kind === 'boolean' && typeof value !== 'boolean') throw usageError(`the option ${name} must be true or false, got ${kindOf(value)}`);
    if (kind === 'string' && typeof value !== 'string') throw usageError(`the option ${name} must be a string, got ${kindOf(value)}`);
    if (kind === 'strings' && !(Array.isArray(value) && value.every((v) => typeof v === 'string'))) {
      throw usageError(`the option ${name} must be a list of strings, got ${kindOf(value)}`);
    }
  }
}

/** As `checkOptions`, for an argument the call can't do without. */
export function checkRequiredOptions(options: unknown, names: Readonly<Record<string, Kind>>): void {
  if (options === undefined) throw usageError('the options must be a plain object, got undefined');
  checkOptions(options, names);
}

/** An object literal, or one with no prototype, of any realm: never an array or an instance of a class. */
function isPlainObject(v: unknown): v is Record<string, unknown> {
  if (typeof v !== 'object' || v === null || Array.isArray(v)) return false;
  const proto: unknown = Object.getPrototypeOf(v);
  return proto === null || Object.getPrototypeOf(proto) === null;
}

function kindOf(v: unknown): string {
  if (v === null) return 'null';
  if (Array.isArray(v)) return 'an array';
  if (typeof v === 'object') return isPlainObject(v) ? 'an object' : 'an instance of a class';
  return `a ${typeof v}`;
}

/** The option a misspelled name is closest to: the same letters in another case or with `_` or `-`, else at most two edits away. */
function nearest(name: string, names: readonly string[]): string | undefined {
  const bare = (s: string): string => s.replace(/[_-]/g, '').toLowerCase();
  let best: string | undefined;
  let least = 3;
  for (const candidate of names) {
    const d = name.length > 64 ? 3 : edits(bare(name), bare(candidate));
    if (d < least && d < candidate.length / 2) {
      best = candidate;
      least = d;
    }
  }
  return best;
}

/** The Levenshtein distance. */
function edits(a: string, b: string): number {
  let row = Array.from({ length: b.length + 1 }, (_, j) => j);
  for (let i = 1; i <= a.length; i++) {
    const next = [i];
    for (let j = 1; j <= b.length; j++) {
      next.push(Math.min((row[j] as number) + 1, (next[j - 1] as number) + 1, (row[j - 1] as number) + (a[i - 1] === b[j - 1] ? 0 : 1)));
    }
    row = next;
  }
  return row[b.length] as number;
}
