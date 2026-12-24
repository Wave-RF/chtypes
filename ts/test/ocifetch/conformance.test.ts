/**
 * The v1 conformance runner (`docs/guides/fetch-v1.md` §10, the v1
 * fetch-layer plan's §3.3): `CHTYPES_V1_CONFORMANCE=<path to
 * tests/fixtures/fetch-v1>` runs every case in `cases.json` on every
 * transport it lists for this binding (`file`, `http`; `registry` is the
 * `v1-network` job's own leg, not attempted here), against this binding's
 * `ensure`/`fetchSigned` seam (a `resolve-build-` case runs `resolveBuilds`,
 * a `prune-` case `prune`), and writes `CHTYPES_V1_REPORT`. Unset, it
 * **skips loudly by name**.
 *
 * A run produces one row for every (case, transport) pair it has to execute:
 * `file` and `http` always, `registry` only where the corpus's own variable
 * (`CHTYPES_V1_REGISTRY_BASE` for fetch-v1, `CHTYPES_V2_REGISTRY_BASE` for
 * fetch-v2) names a registry. A pair that throws is that pair's FAIL row and the run
 * goes on; rows that are not exactly the expected pairs, each once, fail the
 * run. The plant tests at the end of this file plant each of those and require
 * the run's own named failure.
 *
 * CI runs this exact command (plan §3.3, `.github/workflows/v1.yml`):
 * `cd ts && pnpm exec vitest run test/ocifetch/conformance.test.ts`.
 */

import { type ChildProcessByStdio, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { appendFile, chmod, cp, lstat, mkdir, mkdtemp, readdir, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import path from 'node:path';
import type { Readable } from 'node:stream';
import { pathToFileURL } from 'node:url';
import { afterAll, describe, expect, it, vi } from 'vitest';
import { withEnvironment } from '../../src/env.js';
import { checkInstalled, ensure, fetchSigned, listTags, resolveInstalled } from '../../src/ocifetch/ensure.js';
import { onRequestForTests, readFileUrl, requestBuffered, USER_AGENT } from '../../src/ocifetch/http.js';
import { CACHE_VERIFIED_RECORD, FIXTURES_REPO_SUFFIX, PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_GOLDENS, RELEASE_KEYS } from '../../src/ocifetch/constants.gen.js';
import { TEST_KEYS } from '../support/fixture-keys.gen.js';
import { ArtifactMissingError, type FetchV1ErrorCode } from '../../src/ocifetch/errors.js';
import { hold } from '../../src/ocifetch/hold.js';
import { readIndexEntries } from '../../src/ocifetch/layout.js';
import { verifyAndInstallFromLocalBlobs } from '../../src/ocifetch/localverify.js';
import { readLock, type LockFile } from '../../src/ocifetch/lock.js';
import { prune, type Superseded } from '../../src/ocifetch/prune.js';
import { resetRevocationMemoForTests, useFetchV1ForTests, useOwnFingerprintForTests, useProdV2ForTests } from '../support/active.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import { type Clock, isPlatformKey, type PlatformKey, type TrustedKey } from '../../src/ocifetch/types.js';
import { activeChannel, channelName } from '../../src/ocifetch/channel.js';

// This file tests the v1 fetch contract that the ABI v2 dev channel narrows
// (src/ocifetch/channel.ts): its fixtures name their own registry and key, and
// write schema-1 records, abi-1 predicates and locks. The dev channel's own
// rules (spec/abi-v2/docs.md r5, r6) are test/ocifetch/devchannel.test.ts and
// test/cli-devchannel.test.ts.
useFetchV1ForTests();


/**
 * One conformance run: which corpus, which report, which channel. The v1 corpus
 * runs under the v1 contract it specifies; the production-v2 corpus is the same
 * cases regenerated for generation 2 (tests/fixtures/fetch-v2: abi 2 predicates,
 * schema-2 records), run under the production generation-2 channel
 * (docs/guides/fetch-v1.md, "Generation 2 after the lock").
 */
interface Run {
  readonly label: string;
  readonly dir: string | undefined;
  readonly report: string | undefined;
  readonly channel: string;
  /** Where an explicit cache directory's layout lives (none for the v1 contract). */
  readonly subroot: string;
  readonly select: (() => () => void) | undefined;
  /** The variable that names this corpus's registry, and what it names: unset or empty, the registry pairs are not run. */
  readonly registryVar: string;
  readonly registryBase: string | undefined;
}

/** A variable's value, with an empty one read as unset. */
function envValue(name: string): string | undefined {
  const v = process.env[name];
  return v === undefined || v === '' ? undefined : v;
}

const RUNS: readonly Run[] = [
  {
    label: 'v1',
    dir: process.env['CHTYPES_V1_CONFORMANCE'],
    report: process.env['CHTYPES_V1_REPORT'],
    channel: 'v1',
    subroot: '',
    select: undefined,
    registryVar: 'CHTYPES_V1_REGISTRY_BASE',
    registryBase: envValue('CHTYPES_V1_REGISTRY_BASE'),
  },
  {
    label: 'production-v2',
    dir: process.env['CHTYPES_V2_CONFORMANCE'],
    report: process.env['CHTYPES_V2_REPORT'],
    channel: 'v2',
    subroot: 'v2',
    select: useProdV2ForTests,
    // Its own registry: the fetch-v2 trees carry other digests under the same tags.
    registryVar: 'CHTYPES_V2_REGISTRY_BASE',
    registryBase: envValue('CHTYPES_V2_REGISTRY_BASE'),
  },
];

// ---------------------------------------------------------------- the shapes

interface CaseFile {
  readonly schema: 1;
  /** What generated the corpus (the runner reads none of it). */
  readonly source: { readonly generator_commit: string; readonly go_sum_sha256: string };
  readonly cases: readonly ConformanceCase[];
}

/** A place a case's redirects lead: the server origin and the path its log records there. */
interface RedirectTarget {
  readonly origin: 'primary' | 'second';
  readonly path: string;
}

type Transport = 'file' | 'http' | 'registry';

interface ConformanceCase {
  readonly id: string;
  readonly tree: string;
  readonly transports: readonly Transport[];
  readonly http_script: string | null;
  readonly setup: {
    readonly cache: string;
    readonly system_dirs: readonly string[];
    readonly lock: string | null;
    readonly before_index_rename_hook: string | null;
    /** Installed builds this runner holds (`hold`, the call a registry makes before a load) before the call: another process using them. */
    readonly held: readonly string[];
  };
  readonly request: {
    readonly spelling: string;
    readonly platform: PlatformKey;
    readonly offline: boolean;
    readonly frozen: boolean;
    readonly lock_write: boolean;
    readonly update: boolean;
    readonly allow_unsigned: boolean;
    readonly trust: 'release' | 'test';
    readonly bases: readonly string[];
    /** The dev channel's alias step under this fixture fingerprint (guide §3); null runs the v1 contract as it is. */
    readonly own_fingerprint: string | null;
    /** A `prune-` case's prune. */
    readonly prune: { readonly line: string | null; readonly keep: number; readonly dry_run: boolean } | null;
    /** Build-level revocation (guide §10): the per-call override and strict mode, and, when set, the registry-open driver's number of opens. */
    readonly allow_revoked?: boolean;
    readonly require_revocation_check?: boolean;
    readonly opens?: number | null;
  };
  readonly env: Readonly<Record<string, string>>;
  readonly expect: {
    readonly ok: boolean;
    readonly version: string | null;
    readonly build: string | null;
    readonly manifest: string | null;
    readonly library_sha256: string | null;
    /**
     * The signer the build a call returns must report: a key id, or null for none. Present in every case whose call
     * returns a build, and in no other (expectFitsKind): a missing member is never read as null.
     */
    readonly signed_by?: string | null;
    /** The signer the build's record on disk must name, where that is not `signed_by`. */
    readonly record_signed_by?: string | null;
    readonly code: FetchV1ErrorCode | null;
    readonly sleeps: readonly number[];
    readonly warnings: readonly string[];
    readonly requests: {
      readonly max: number | null;
      readonly none_matching: readonly string[];
      readonly auth_on_second_origin: boolean;
      /** On http, each must appear in the server log: the redirect was followed. */
      readonly redirects_followed: readonly RedirectTarget[];
    };
    readonly lock_after: string | null;
    /** A `list-tags-` case's listing, in order. */
    readonly tags: readonly string[] | null;
    /** Installed manifests whose cache directory must be byte for byte the same after the call. */
    readonly records_intact: readonly string[];
    /** Text a failed call's error must contain exactly (a retired repository's sanitized message, guide §2). */
    readonly message_contains: string | null;
    /** Text a failed call's error must not contain anywhere. */
    readonly message_excludes: readonly string[];
    /** A `resolve-build-` case's answer, in platform order. */
    readonly resolutions: readonly ResolutionExpect[] | null;
    /** A `prune-` case's report and what it leaves behind. */
    readonly prune: PruneExpect | null;
    /** Caps the case's warnings in all. */
    readonly warnings_max?: number | null;
    /** Entries that must hold a stored revocation afterwards: the manifest, and the bundle digest the record's bytes hash to. */
    readonly stored_revocations?: readonly { readonly manifest: string; readonly bundle: string }[];
  };
}

interface ResolutionExpect {
  readonly platform: string;
  readonly version: string;
  readonly build: string;
  readonly manifest: string;
}

interface PruneExpect {
  readonly removed: readonly string[];
  readonly in_use: readonly string[];
  /** Layout-relative paths the prune removes: each, and everything under it. */
  readonly gone: readonly string[];
  /** index.json's manifest digests after the prune, in order (`[]` for no file). */
  readonly index_after: readonly string[];
}

// ------------------------------------------------------------ the known keys

/** How the runner reads a key's value: a value it uses as it is, a free map, an object of known keys, or a list of them. */
type KeySpec = 'value' | 'map' | { readonly object: KeySet } | { readonly list: KeySet };
type KeySet = Readonly<Record<string, KeySpec>>;
/** Every key of `T`, each once, and no other key: a set below cannot drift from the shape it reads. */
type KeysOf<T> = { readonly [K in keyof Required<T>]: KeySpec };

type Expect = ConformanceCase['expect'];

const CASE_KEYS = {
  id: 'value',
  tree: 'value',
  transports: 'value',
  http_script: 'value',
  setup: {
    object: { cache: 'value', system_dirs: 'value', lock: 'value', before_index_rename_hook: 'value', held: 'value' } satisfies KeysOf<ConformanceCase['setup']>,
  },
  request: {
    object: {
      spelling: 'value',
      platform: 'value',
      offline: 'value',
      frozen: 'value',
      lock_write: 'value',
      update: 'value',
      allow_unsigned: 'value',
      trust: 'value',
      bases: 'value',
      own_fingerprint: 'value',
      prune: { object: { line: 'value', keep: 'value', dry_run: 'value' } satisfies KeysOf<NonNullable<ConformanceCase['request']['prune']>> },
      allow_revoked: 'value',
      require_revocation_check: 'value',
      opens: 'value',
    } satisfies KeysOf<ConformanceCase['request']>,
  },
  env: 'map',
  expect: {
    object: {
      ok: 'value',
      version: 'value',
      build: 'value',
      manifest: 'value',
      library_sha256: 'value',
      signed_by: 'value',
      record_signed_by: 'value',
      code: 'value',
      sleeps: 'value',
      warnings: 'value',
      requests: {
        object: {
          max: 'value',
          none_matching: 'value',
          auth_on_second_origin: 'value',
          redirects_followed: { list: { origin: 'value', path: 'value' } satisfies KeysOf<RedirectTarget> },
        } satisfies KeysOf<Expect['requests']>,
      },
      lock_after: 'value',
      tags: 'value',
      records_intact: 'value',
      message_contains: 'value',
      message_excludes: 'value',
      resolutions: { list: { platform: 'value', version: 'value', build: 'value', manifest: 'value' } satisfies KeysOf<ResolutionExpect> },
      prune: { object: { removed: 'value', in_use: 'value', gone: 'value', index_after: 'value' } satisfies KeysOf<PruneExpect> },
      warnings_max: 'value',
      stored_revocations: { list: { manifest: 'value', bundle: 'value' } satisfies KeysOf<NonNullable<Expect['stored_revocations']>[number]> },
    } satisfies KeysOf<Expect>,
  },
} satisfies KeysOf<ConformanceCase>;

const CASE_FILE_KEYS = {
  schema: 'value',
  source: { object: { generator_commit: 'value', go_sum_sha256: 'value' } satisfies KeysOf<CaseFile['source']> },
  cases: { list: CASE_KEYS },
} satisfies KeysOf<CaseFile>;

/** The keys under `value` that `keys` does not name, as dotted paths below `at`, walking every object and list the runner reads. */
function unknownKeys(value: unknown, keys: KeySet, at: string): string[] {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return [];
  const out: string[] = [];
  for (const [key, inner] of Object.entries(value)) {
    const where = at === '' ? key : `${at}.${key}`;
    if (!Object.hasOwn(keys, key)) {
      out.push(where);
      continue;
    }
    const spec = keys[key]!;
    if (spec === 'value' || spec === 'map') continue;
    if ('object' in spec) out.push(...unknownKeys(inner, spec.object, where));
    else if (Array.isArray(inner)) {
      for (const [i, item] of inner.entries()) out.push(...unknownKeys(item, spec.list, `${where}[${i}]`));
    }
  }
  return out;
}

/**
 * Every key of a cases.json document this runner does not implement, at any depth, each named (a case's by the
 * case's id). A corpus with one is refused before any case runs: a key no runner reads is a rule no runner judges.
 */
function corpusKeyProblems(doc: unknown): string[] {
  const out = unknownKeys(doc, { ...CASE_FILE_KEYS, cases: 'value' }, '').map((k) => `cases.json: unknown field ${k}`);
  const cases = doc !== null && typeof doc === 'object' ? (doc as { cases?: unknown }).cases : undefined;
  if (Array.isArray(cases)) {
    for (const [i, c] of (cases as unknown[]).entries()) {
      const id = c !== null && typeof c === 'object' && typeof (c as { id?: unknown }).id === 'string' ? (c as { id: string }).id : `#${i}`;
      for (const k of unknownKeys(c, CASE_KEYS, '')) out.push(`cases.json: case ${id}: unknown field ${k}`);
    }
  }
  return out;
}

interface ReportResult {
  readonly id: string;
  readonly transport: Transport;
  readonly verdict: 'pass' | 'fail';
  readonly detail: string;
}

interface RequestLogEntry {
  readonly method: string;
  readonly path: string;
  readonly origin: string;
  readonly headers: Record<string, string>;
}

/**
 * The leg's name, exactly as `v1.yml`'s matrix and `parity.py`'s `TOOLCHAINS`
 * spell it: `node22.21.0` (the pinned floor, full version) and `node24` (the
 * moving major) — a bare `process.version` would read `node24.21.0` and parity
 * would call the report missing.
 */
function toolchainId(): string {
  // The job's own matrix value, when it exports one (lane NW), is authoritative.
  const fromEnv = process.env['CHTYPES_V1_TOOLCHAIN'];
  if (fromEnv !== undefined && fromEnv !== '') return fromEnv;
  const full = process.version.replace(/^v/, '');
  const major = full.split('.')[0];
  return major === '22' ? `node${full}` : `node${major}`;
}

function recordingClock(sleeps: number[]): Clock {
  return {
    now: () => Date.now(),
    sleep: async (seconds: number) => {
      sleeps.push(seconds);
    },
  };
}

// ----------------------------------------------------------- the http server

type ServerProcess = ChildProcessByStdio<null, Readable, Readable>;

/** The scripted HTTP server and its two ports, or why it is not running. */
type FixtureServer = { readonly proc: ServerProcess; readonly port: number; readonly port2: number } | { readonly down: string };

/**
 * The repository's scripted fixture server. It is found from this file, never
 * from the corpus, so a corpus anywhere (a planted copy included) is served by
 * the repository's own server.
 */
const SERVER_SCRIPT = path.resolve(import.meta.dirname, '../../../scripts/fetch-v1/server.py');

/**
 * Starts the fixture server script for the corpus at `conformanceDir`. A
 * script that is not found, or does not start, is a server that is down with
 * the reason: the run then fails every `http` pair by name, it never leaves
 * one out.
 */
async function startServer(conformanceDir: string, scriptPath: string = SERVER_SCRIPT): Promise<FixtureServer> {
  if (!existsSync(scriptPath)) return { down: `${scriptPath} is not a file` };
  return new Promise((resolve) => {
    let proc: ServerProcess;
    try {
      proc = spawn('python3', [scriptPath, '--fixtures', conformanceDir, '--port', '0'], { stdio: ['ignore', 'pipe', 'pipe'] });
    } catch (err) {
      resolve({ down: `python3 ${scriptPath} could not be started: ${err instanceof Error ? err.message : String(err)}` });
      return;
    }
    const patience = setTimeout(() => {
      proc.kill();
      resolve({ down: `${scriptPath} printed no LISTENING line within 60 s` });
    }, 60_000);
    const settle = (server: FixtureServer) => {
      clearTimeout(patience);
      resolve(server);
    };
    let buf = '';
    const onData = (chunk: Buffer) => {
      buf += chunk.toString('utf8');
      const m = /LISTENING (\d+) (\d+)/.exec(buf);
      if (m?.[1] !== undefined && m[2] !== undefined) {
        proc.stdout.off('data', onData);
        settle({ proc, port: Number.parseInt(m[1], 10), port2: Number.parseInt(m[2], 10) });
      }
    };
    proc.stdout.on('data', onData);
    proc.once('error', (err) => settle({ down: `python3 ${scriptPath} could not be started: ${err.message}` }));
    proc.once('exit', (code) => settle({ down: `${scriptPath} exited (code ${code}) before it was listening` }));
  });
}

/** Where the fixture server serves one case's request log. */
function serverLogUrl(port: number, caseId: string): string {
  return `http://127.0.0.1:${port}/_log/s-${caseId}`;
}

/** An error's message, with the cause a network error carries. */
function describeError(err: unknown): string {
  if (!(err instanceof Error)) return String(err);
  const cause = (err as { cause?: unknown }).cause;
  return cause instanceof Error ? `${err.message}: ${cause.message}` : err.message;
}

function isLogEntry(e: unknown): e is RequestLogEntry {
  if (e === null || typeof e !== 'object') return false;
  const r = e as Record<string, unknown>;
  return typeof r['method'] === 'string' && typeof r['path'] === 'string' && typeof r['origin'] === 'string' && r['headers'] !== null && typeof r['headers'] === 'object';
}

/**
 * One case's request log, or why it could not be read: a status other than
 * 200, a body that is not a JSON array of entries, or no connection. A log
 * that cannot be read is never an empty one.
 */
async function readServerLog(url: string): Promise<{ readonly entries: readonly RequestLogEntry[] } | { readonly error: string }> {
  let res: Response;
  try {
    res = await fetch(url);
  } catch (err) {
    return { error: describeError(err) };
  }
  if (res.status !== 200) {
    await res.body?.cancel();
    return { error: `HTTP ${res.status}` };
  }
  let doc: unknown;
  try {
    doc = JSON.parse(await res.text());
  } catch (err) {
    return { error: `the body is not JSON: ${describeError(err)}` };
  }
  if (!Array.isArray(doc)) return { error: 'the body is not a JSON array' };
  const bad = doc.findIndex((e) => !isLogEntry(e));
  if (bad !== -1) return { error: `entry ${bad} is not an object with a method, a path, an origin and headers` };
  return { entries: doc as RequestLogEntry[] };
}

/**
 * `{base}`/`{base2}` expansion for one case/transport (plan §3.2, guide
 * §10's "{base} per transport"; `{base2}`, http transport only, decided
 * lane 0B 2026-10-02: the same `s-<case-id>/chtypes/v1` suffix as `{base}`,
 * rooted at `server.py`'s SECOND origin — the second port on its own
 * `LISTENING <port> <port2>` line — for a case needing two genuinely
 * independent bases over the same case id, such as a mirror-failover case).
 */
function expandBase(template: string, transport: Transport, env: PairEnv, caseId: string, tree: string): string {
  if (template.includes('{base2}')) {
    if (transport !== 'http') {
      throw new Error(`chtypes: {base2} is an http-transport-only template, got transport ${transport}`);
    }
    return template.replace('{base2}', `http://127.0.0.1:${env.server?.port2}/s-${caseId}/chtypes/v1`);
  }
  if (!template.includes('{base}')) return template;
  const base =
    transport === 'file'
      ? `file://${path.resolve(env.dir, 'trees', tree, 'v2', 'chtypes', 'v1')}`
      : transport === 'http'
        ? `http://127.0.0.1:${env.server?.port}/s-${caseId}/chtypes/v1`
        : (env.registryBase ?? (() => { throw new Error(`chtypes: registry transport requested with no ${env.registryVar} set`); })());
  return template.replace('{base}', base);
}

// --------------------------------------------------------------- lock compare

/** Structural equality for a lock, ignoring `platforms`' array order (the schema does not require one). */
function locksEqual(a: LockFile, b: LockFile): boolean {
  if (a.schema !== b.schema || a.abi !== b.abi) return false;
  if ([...a.platforms].sort().join(',') !== [...b.platforms].sort().join(',')) return false;
  return deepEqual(a.requests, b.requests);
}

function deepEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (typeof a !== 'object' || typeof b !== 'object' || a === null || b === null) return false;
  const ak = Object.keys(a as Record<string, unknown>).sort();
  const bk = Object.keys(b as Record<string, unknown>).sort();
  if (ak.join(',') !== bk.join(',')) return false;
  return ak.every((k) => deepEqual((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]));
}

// ------------------------------------------------------------------ the suite

/** The transports a run leaves out, each with its reason. */
type NotRun = Readonly<Record<string, string>>;

/**
 * `file` and `http` always run. `registry` is opt-in: it runs only where the
 * run's own variable (CHTYPES_V1_REGISTRY_BASE for fetch-v1,
 * CHTYPES_V2_REGISTRY_BASE for fetch-v2) names a live repository root (the
 * v1-network and staging jobs set them); everywhere else its pairs are left
 * out, by name.
 */
function notRunFromEnv(run: Run): NotRun {
  return run.registryBase === undefined ? { registry: `${run.registryVar} is unset` } : {};
}

/** One (case id, transport) pair. */
interface Pair {
  readonly id: string;
  readonly transport: string;
}

const pairKey = (p: Pair): string => JSON.stringify([p.id, p.transport]);
const namePairs = (pairs: readonly Pair[]): string => pairs.map((p) => `${p.id} [${p.transport}]`).join(', ');

/**
 * Every pair a run must produce one row for, in corpus order: each transport
 * each case lists, less the transports left out. A corpus that names a pair
 * twice is refused.
 */
function expectedPairs(cases: readonly ConformanceCase[], notRun: NotRun): Pair[] {
  const pairs: Pair[] = [];
  const seen = new Set<string>();
  for (const c of cases) {
    for (const transport of c.transports) {
      const pair = { id: c.id, transport };
      if (seen.has(pairKey(pair))) throw new Error(`cases.json names ${c.id} [${transport}] more than once`);
      seen.add(pairKey(pair));
      if (notRun[transport] === undefined) pairs.push(pair);
    }
  }
  return pairs;
}

/**
 * The rows a run produced against the pairs it had to produce: the pairs with
 * no row, the rows for no expected pair, and the pairs with more than one row.
 * All three are empty when the rows are exactly the expected pairs, each once.
 */
function checkRows(expected: readonly Pair[], rows: readonly Pair[]): { missing: Pair[]; extra: Pair[]; duplicated: Pair[] } {
  const counts = new Map<string, { pair: Pair; n: number }>();
  for (const r of rows) {
    const seen = counts.get(pairKey(r));
    if (seen === undefined) counts.set(pairKey(r), { pair: { id: r.id, transport: r.transport }, n: 1 });
    else seen.n += 1;
  }
  const wanted = new Set(expected.map(pairKey));
  return {
    missing: expected.filter((p) => !counts.has(pairKey(p))),
    extra: [...counts.values()].filter((c) => !wanted.has(pairKey(c.pair))).map((c) => c.pair),
    duplicated: [...counts.values()].filter((c) => c.n > 1).map((c) => c.pair),
  };
}

/** A run's own verdict: thrown by a run that fails, and by nothing else. */
class RunFailed extends Error {}

/**
 * The binding calls a pair makes, and the runner's own steps around them that a
 * plant test replaces; `OWN_CALLS` is the runner's own. A plant replaces one at
 * the runner's boundary, never inside the binding.
 */
interface Calls {
  readonly ensure: typeof ensure;
  readonly resolveInstalled: typeof resolveInstalled;
  readonly checkInstalled: typeof checkInstalled;
  /** Runs just before the call, while the client log records. */
  readonly beforeCall: (pair: { readonly c: ConformanceCase; readonly transport: Transport; readonly bases: readonly string[]; readonly env: PairEnv }) => Promise<void>;
  /** Adds one request the binding made to the client log. */
  readonly recordRequest: (log: string[], method: string, url: string) => void;
  /** Where one case's server request log is read. */
  readonly serverLogUrl: (port: number, caseId: string) => string;
}

const OWN_CALLS: Calls = {
  ensure,
  resolveInstalled,
  checkInstalled,
  beforeCall: async () => {},
  recordRequest: (log, method, url) => {
    log.push(`${method} ${url}`);
  },
  serverLogUrl,
};

/** What one pair runs against: its corpus, the contract's subroot, the fixture server, the registry, and the calls. */
interface PairEnv {
  readonly dir: string;
  readonly subroot: string;
  readonly server: { readonly port: number; readonly port2: number } | undefined;
  readonly registryVar: string;
  readonly registryBase: string | undefined;
  readonly calls: Calls;
}

/** The points a plant test replaces; absent is the runner's own. */
interface Seams {
  /** Runs one pair and returns its detail, empty for a pass. */
  readonly runOne?: typeof runOne;
  /** Whether a row the run produced is kept. */
  readonly keepRow?: (row: ReportResult) => boolean;
  /** The fixture server's script. */
  readonly serverScript?: string;
  /** The calls each pair makes. */
  readonly calls?: Partial<Calls>;
}

/**
 * What a run holds open and has so far. `closeRun` ends it exactly once,
 * whoever calls first: the run itself when it ends, or the suite's `afterAll`
 * when the test timed out under it.
 */
interface Live {
  server?: ServerProcess;
  restoreChannel?: (() => void) | undefined;
  report?: { readonly path: string; readonly casesSha256: string; readonly expected: readonly Pair[]; readonly rows: readonly ReportResult[] };
  closed?: boolean;
  /** The pair under way, in its case's environment. */
  pair?: Promise<string>;
}

async function closeRun(live: Live): Promise<void> {
  if (live.closed === true) return;
  live.closed = true;
  live.server?.kill();
  // A run closed from outside (its test timed out) may have a pair under way:
  // it settles, and its environment is put back, before the next test starts.
  await live.pair?.catch(() => undefined);
  live.restoreChannel?.();
  const r = live.report;
  if (r === undefined) return;
  // A pair with no row is written as a FAIL row, so a report can never be
  // shorter than the run it stands for and read as a pass.
  const noResult = checkRows(r.expected, r.rows).missing.map((p) => ({
    id: p.id,
    transport: p.transport,
    verdict: 'fail',
    detail: 'no result: the run produced no row for this pair',
  }));
  const report = { schema: 1, binding: 'ts', toolchain: toolchainId(), cases_sha256: r.casesSha256, results: [...r.rows, ...noResult] };
  await mkdir(path.dirname(r.path), { recursive: true });
  await writeFile(r.path, JSON.stringify(report, null, 2));
}

/**
 * Runs every pair of one corpus that `notRun` does not leave out, writes the
 * report, and throws `RunFailed` unless the run passed.
 */
async function runCorpus(run: Run, notRun: NotRun, live: Live = {}, seams: Seams = {}): Promise<void> {
  const dir = run.dir;
  if (dir === undefined || dir === '') throw new RunFailed(`the ${run.label} conformance run was given no corpus`);
  const rows: ReportResult[] = [];
  let expected: Pair[];
  let caseCount: number;
  try {
    // The v1 cases are the v1 fetch contract's specification; the 2.0.0-dev
    // binding's dev channel narrows it, and its own rules are tested apart.
    // The production-v2 corpus runs under the production generation-2 channel.
    live.restoreChannel = run.select?.();
    console.log(`fetch contract: ${channelName()} (corpus ${run.label})`);
    if (channelName() !== run.channel) throw new Error(`the ${run.label} conformance cases must run under the ${run.channel} contract, not ${channelName()}`);
    const raw = await readFile(path.join(dir, 'cases.json'));
    const casesSha256 = createHash('sha256').update(raw).digest('hex');
    const doc: unknown = JSON.parse(raw.toString('utf8'));
    // A key this runner does not implement refuses the corpus before any case
    // runs: no row, and no report that could read as a judged run.
    const keyProblems = corpusKeyProblems(doc);
    if (keyProblems.length > 0) {
      console.log(`${run.label} conformance verdict: FAIL (the corpus was refused: ${keyProblems.length} unknown field(s))`);
      throw new RunFailed(keyProblems.join('\n'));
    }
    const caseFile = doc as CaseFile;
    caseCount = caseFile.cases.length;

    // Which pairs this run must produce a row for is settled before any runs:
    // the corpus, less the transports left out, each named here with its reason.
    expected = expectedPairs(caseFile.cases, notRun);
    if (run.report !== undefined && run.report !== '') live.report = { path: run.report, casesSha256, expected, rows };
    const perTransport = new Map<string, number>();
    for (const p of expected) perTransport.set(p.transport, (perTransport.get(p.transport) ?? 0) + 1);
    const counted = [...perTransport].sort(([a], [b]) => (a < b ? -1 : 1)).map(([t, n]) => `${t} ${n}`);
    console.log(`${run.label} conformance selection: ${expected.length} pair(s) to run (${counted.join(', ') || 'none'})`);
    for (const transport of Object.keys(notRun).sort()) {
      const leftOut = caseFile.cases.filter((c) => (c.transports as readonly string[]).includes(transport)).map((c) => c.id);
      console.log(`${run.label} conformance selection: ${transport} not run (${notRun[transport]}): ${leftOut.length} pair(s): ${leftOut.join(', ')}`);
    }

    // The fixture server is needed exactly when an http pair is expected.
    let server: { readonly port: number; readonly port2: number } | undefined;
    let serverDown = '';
    if (perTransport.has('http')) {
      const started = await startServer(dir, seams.serverScript);
      if ('down' in started) serverDown = started.down;
      else {
        server = started;
        live.server = started.proc;
      }
    }

    const exec = seams.runOne ?? runOne;
    const pairEnv: PairEnv = {
      dir,
      subroot: run.subroot,
      server: server === undefined ? undefined : { port: server.port, port2: server.port2 },
      registryVar: run.registryVar,
      registryBase: run.registryBase,
      calls: { ...OWN_CALLS, ...seams.calls },
    };
    // A run closed from outside (its test timed out) stops at the next pair:
    // the pairs it did not reach have no row, and are named below as missing.
    const closedEarly = (): boolean => live.closed === true;
    for (const c of caseFile.cases) {
      if (closedEarly()) break;
      for (const transport of c.transports) {
        if (notRun[transport] !== undefined) continue; // named in the selection above, and not an expected pair
        if (closedEarly()) break;
        live.pair = inCaseEnv(c.env, async () =>
          transport === 'http' && server === undefined
            ? `the fixture server is not running: ${serverDown}`
            : exec(c, transport, pairEnv).catch(
                (err: unknown) => `runner threw: ${err instanceof Error ? err.stack ?? err.message : String(err)}`,
              ),
        );
        const detail = await live.pair;
        const row: ReportResult = { id: c.id, transport, verdict: detail === '' ? 'pass' : 'fail', detail };
        if (seams.keepRow?.(row) ?? true) rows.push(row);
      }
    }
  } finally {
    await closeRun(live);
  }

  // The rows against the pairs: a run that lost a row, or grew one, fails.
  const { missing, extra, duplicated } = checkRows(expected, rows);
  // A census that cannot be empty: a run that executed nothing is a failure.
  console.log(`${run.label} conformance: ${rows.length} result(s) over ${caseCount} case(s)`);
  const failures = rows.filter((r) => r.verdict !== 'pass');
  const problems: string[] = [];
  if (rows.length === 0) problems.push('the conformance run executed zero cases');
  if (failures.length > 0) problems.push(failures.map((f) => `${f.id}/${f.transport}: ${f.detail}`).join('\n'));
  if (missing.length + extra.length + duplicated.length > 0) {
    const lines = [`the rows are not the ${expected.length} expected pair(s), each once:`];
    if (missing.length > 0) lines.push(`  missing: ${namePairs(missing)}`);
    if (extra.length > 0) lines.push(`  extra: ${namePairs(extra)}`);
    if (duplicated.length > 0) lines.push(`  duplicated: ${namePairs(duplicated)}`);
    problems.push(lines.join('\n'));
  }
  // The run's verdict, in one line that says what the exit code says.
  const counts = `${expected.length} expected pair(s), ${rows.length} row(s)`;
  if (problems.length > 0) {
    console.log(`${run.label} conformance verdict: FAIL (${counts}: ${failures.length} failed, ${missing.length} missing, ${extra.length} extra, ${duplicated.length} duplicated)`);
    throw new RunFailed(problems.join('\n'));
  }
  console.log(`${run.label} conformance verdict: pass (${counts})`);
}

/** The namespace of every variable the fetch layer and its callers read. */
const CASE_ENV_PREFIX = 'CHTYPES_';

/**
 * One pair's process environment: what its case names, and nothing else of the
 * CHTYPES_ namespace. Every such variable the process holds is unset, so a run
 * does not depend on the shell it was started from, and then the case's `env`
 * map is set. The function returned puts the environment back exactly as it
 * was. The runner translates no variable into an option: the binding reads
 * them (`withEnvironment`).
 *
 * `process.env` is one per worker. The tests of a worker run one at a time
 * (nothing here is `concurrent`), and a test file has a worker of its own, so
 * no other test runs inside a pair. A test that timed out leaves its run going:
 * `closeRun` waits for that run's pair before the next test starts.
 */
function applyCaseEnv(env: Readonly<Record<string, string>>): () => void {
  const held = (): string[] => Object.keys(process.env).filter((name) => name.startsWith(CASE_ENV_PREFIX));
  const before = new Map<string, string | undefined>();
  for (const name of [...held(), ...Object.keys(env)]) before.set(name, process.env[name]);
  for (const name of before.keys()) delete process.env[name];
  Object.assign(process.env, env);
  return () => {
    for (const name of [...held(), ...before.keys()]) delete process.env[name];
    for (const [name, value] of before) if (value !== undefined) process.env[name] = value;
  };
}

/** Runs one pair in its case's environment, which is put back when the pair settles, however it does. */
async function inCaseEnv<T>(env: Readonly<Record<string, string>>, pair: () => Promise<T>): Promise<T> {
  const restore = applyCaseEnv(env);
  try {
    return await pair();
  } finally {
    restore();
  }
}

for (const run of RUNS) {
  describe.skipIf(run.dir === undefined || run.dir === '')(`${run.label} conformance`, () => {
    const live: Live = {};

    // The run closes itself when it ends. This is for a test that timed out
    // under it: the server is stopped and the report written all the same.
    afterAll(async () => {
      await closeRun(live);
    });

    it(`every case in cases.json passes on every transport it lists (file, http, and registry when ${run.registryVar} is set)`, async () => {
      await runCorpus(run, notRunFromEnv(run), live);
    }, 300_000);
  });
}

// ------------------------------------------------------------------ one case

/** What a case calls, by its id and request; the order is the dispatch's own. */
type CallKind = 'open' | 'resolve-build' | 'prune' | 'goldens' | 'fixtures' | 'list-tags' | 'resolve-installed' | 'ensure';

function callKind(c: ConformanceCase): CallKind {
  // Before any other prefix, and before anything reads request.spelling
  // (a prune- case's is the empty string).
  if (c.request.opens !== null && c.request.opens !== undefined) return 'open';
  if (c.id.startsWith('resolve-build-')) return 'resolve-build';
  if (c.id.startsWith('prune-')) return 'prune';
  if (c.id.startsWith('goldens-')) return 'goldens';
  if (c.id.startsWith('fixtures-')) return 'fixtures';
  if (c.id.startsWith('list-tags-')) return 'list-tags';
  if (c.id.startsWith('resolve-installed-')) return 'resolve-installed';
  return 'ensure';
}

/** The calls that return a build, and with it a version. */
const RETURNS_A_BUILD: ReadonlySet<CallKind> = new Set<CallKind>(['open', 'resolve-installed', 'ensure']);

/**
 * `expect.version`, `expect.build` or a signer on a call that returns no build is a corpus error: nothing could judge
 * it. So is a case whose call returns a build and that does not say who signed it.
 */
function expectFitsKind(c: ConformanceCase, kind: CallKind): string {
  if (RETURNS_A_BUILD.has(kind) && c.expect.ok) {
    return c.expect.signed_by === undefined ? 'expect.signed_by is missing on a case whose call returns a build' : '';
  }
  for (const field of ['signed_by', 'record_signed_by'] as const) {
    if (c.expect[field] !== undefined) return `expect.${field} is set on a case whose call returns no build`;
  }
  if (RETURNS_A_BUILD.has(kind)) return '';
  if (c.expect.version !== null) return `expect.version is set on a ${kind} call, which returns no version`;
  if (c.expect.build !== null) return `expect.build is set on a ${kind} call, which returns no build`;
  return '';
}

/**
 * Makes every directory and file under `root`, and `root` itself, read-only (0555, 0444) or writable again (0755,
 * 0644). A symbolic link is left alone, and so is what it points to.
 */
async function setTreeWritable(root: string, writable: boolean): Promise<void> {
  const dirMode = writable ? 0o755 : 0o555;
  const fileMode = writable ? 0o644 : 0o444;
  for (const e of await readdir(root, { recursive: true, withFileTypes: true })) {
    const p = path.join(e.parentPath, e.name);
    if (e.isDirectory()) await chmod(p, dirMode);
    else if (e.isFile()) await chmod(p, fileMode);
  }
  await chmod(root, dirMode);
}

/**
 * `installed.json` (guide §10, "Cache fixtures and installed.json"): installs
 * exactly the digests a layout's own installed.json names, offline, from the
 * layout's local blobs, before the timed part of the case. Only a missing
 * installed.json means there is nothing to install. Any other failure (the file
 * unreadable or not a list of digests, a digest that does not verify or
 * install) is the returned detail, naming the file; '' when all installed.
 */
async function preInstall(layoutDir: string, what: string, requestPlatform: PlatformKey, trustedKeys: readonly TrustedKey[]): Promise<string> {
  const installedPath = path.join(layoutDir, 'installed.json');
  const failed = (why: string): string => `pre-installing ${what} from ${installedPath}: ${why}`;
  let raw: string;
  try {
    raw = await readFile(installedPath, 'utf8');
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === 'ENOENT') return '';
    return failed(describeError(err));
  }
  let doc: unknown;
  try {
    doc = JSON.parse(raw);
  } catch (err) {
    return failed(describeError(err));
  }
  const installed = doc !== null && typeof doc === 'object' ? (doc as { installed?: unknown }).installed : undefined;
  if (!Array.isArray(installed) || !installed.every((d) => typeof d === 'string')) return failed('"installed" is not a list of digests');
  try {
    // Each digest for the platform its own index.json entry names, as Go's
    // pre-install reads it (a prune layout holds builds of two platforms);
    // the request's when the entry names none.
    const indexEntries = await readIndexEntries(layoutDir);
    for (const digest of installed as string[]) {
      const named = indexEntries.find((e) => e.digest === digest)?.platform;
      const key = named === undefined ? '' : `${named.os}-${named.architecture}`;
      const platform = isPlatformKey(key) ? key : requestPlatform;
      const record = await verifyAndInstallFromLocalBlobs(layoutDir, layoutDir, digest, platform, trustedKeys);
      if (record === undefined) return failed(`${digest} was not installed: its manifest blob or a signature that verifies is missing`);
    }
  } catch (err) {
    return failed(describeError(err));
  }
  return '';
}

/** One `none_matching` entry, parsed: the pattern as the corpus writes it, and whether a logged request line matches it. */
interface RequestPattern {
  readonly source: string;
  readonly matches: (line: string) => boolean;
}

/** The literal a pattern names: matched as written, every character itself. */
const PATTERN_LITERAL = /^[A-Za-z0-9/._:-]+$/;
/** A GET of a manifest whose reference is not a digest: a tag. */
const MANIFEST_BY_TAG = 'GET .*/manifests/(?!sha256:)';

/** The URL of a `GET <url>` line, or undefined for a line of another method. */
function getUrl(line: string): string | undefined {
  return line.startsWith('GET ') ? line.slice('GET '.length) : undefined;
}

/**
 * A request pattern, in one of the four forms the corpus uses (guide §10):
 * `GET .*<lit>` (some GET whose URL contains lit), `GET .*<lit>$` (ends with
 * it), `GET .*\/manifests/(?!sha256:)` (some GET of a manifest by tag), and
 * `<lit>` (some line contains it). Anything else is undefined: unparseable.
 */
function parseRequestPattern(source: string): RequestPattern | undefined {
  if (source === MANIFEST_BY_TAG) {
    return {
      source,
      matches: (line) => {
        const url = getUrl(line);
        if (url === undefined) return false;
        for (let i = url.indexOf('/manifests/'); i !== -1; i = url.indexOf('/manifests/', i + 1)) {
          if (!url.startsWith('sha256:', i + '/manifests/'.length)) return true;
        }
        return false;
      },
    };
  }
  if (source.startsWith('GET .*')) {
    const rest = source.slice('GET .*'.length);
    const anchored = rest.endsWith('$');
    const lit = anchored ? rest.slice(0, -1) : rest;
    if (!PATTERN_LITERAL.test(lit)) return undefined;
    return { source, matches: (line) => (anchored ? getUrl(line)?.endsWith(lit) : getUrl(line)?.includes(lit)) === true };
  }
  if (PATTERN_LITERAL.test(source)) return { source, matches: (line) => line.includes(source) };
  return undefined;
}

/** Every pattern of a case, parsed, or the detail naming the first that does not parse. */
function parseRequestPatterns(sources: readonly string[]): RequestPattern[] | string {
  const out: RequestPattern[] = [];
  for (const source of sources) {
    const parsed = parseRequestPattern(source);
    if (parsed === undefined) return `unparseable request pattern ${JSON.stringify(source)}`;
    out.push(parsed);
  }
  return out;
}

/** `requests.max` and `requests.none_matching` against one log's request lines. */
function judgeRequests(label: string, lines: readonly string[], max: number | null, patterns: readonly RequestPattern[]): string {
  if (max !== null && lines.length > max) return `${label}: ${lines.length} requests were made, expected at most ${max}`;
  for (const p of patterns) {
    const hit = lines.find((line) => p.matches(line));
    if (hit !== undefined) return `${label}: request ${JSON.stringify(hit)} matched the forbidden pattern ${JSON.stringify(p.source)}`;
  }
  return '';
}

async function runOne(c: ConformanceCase, transport: Transport, env: PairEnv): Promise<string> {
  // Every case starts as a new process would: no kept revocation outcome (the
  // cases reuse manifests across cache directories, which one process never
  // sees in use).
  resetRevocationMemoForTests();
  // The corpus's own errors, before anything is set up or requested.
  const kind = callKind(c);
  const misfit = expectFitsKind(c, kind);
  if (misfit !== '') return misfit;
  const patterns = parseRequestPatterns(c.expect.requests.none_matching);
  if (typeof patterns === 'string') return patterns;
  if (transport === 'http' && env.server === undefined) return 'http transport with no fixture server';
  const work = await mkdtemp(path.join(tmpdir(), 'ocifetch-v1-case-'));
  // The system directories made read-only for the call: write comes back before they are removed.
  const readOnly: string[] = [];
  try {
    const cacheDir = path.join(work, 'cache');
    await mkdir(cacheDir, { recursive: true });
    // An explicit cache directory is used through the contract's subroot, so
    // that is where a seeded layout lives (none for the v1 contract).
    const layoutDir = env.subroot === '' ? cacheDir : path.join(cacheDir, env.subroot);
    await mkdir(layoutDir, { recursive: true });
    if (c.setup.cache !== 'empty') {
      await cp(path.join(env.dir, 'layouts', c.setup.cache), layoutDir, { recursive: true });
    }

    // The call is handed the fixture key for `test`, and no key for `release`: it
    // then resolves its own trust list, from the case's environment or the
    // default. A pre-install is not a call, so there it is handed the default.
    const trustedKeys: readonly TrustedKey[] | undefined =
      c.request.trust === 'test' ? [{ keyid: TEST_KEYS[0]!.keyid, ed25519Hex: TEST_KEYS[0]!.ed25519Hex }] : undefined;
    const preInstallKeys = trustedKeys ?? RELEASE_KEYS.map((k) => ({ keyid: k.keyid, ed25519Hex: k.ed25519Hex }));

    const cacheInstalled = await preInstall(layoutDir, 'the cache', c.request.platform, preInstallKeys);
    if (cacheInstalled !== '') return cacheInstalled;

    // Each system directory is a scratch copy of its layout, pre-installed from
    // its own installed.json under the same rule as the cache, then read-only
    // for the call, as a system directory is: the repository's own fixture
    // directories are never handed to the binding.
    const systemDirRoots: string[] = [];
    for (const name of c.setup.system_dirs) {
      const sysDir = path.join(work, 'system', name);
      await mkdir(sysDir, { recursive: true });
      await cp(path.join(env.dir, 'layouts', name), sysDir, { recursive: true });
      const installed = await preInstall(sysDir, `system dir ${name}`, c.request.platform, preInstallKeys);
      if (installed !== '') return installed;
      readOnly.push(sysDir);
      await setTreeWritable(sysDir, false);
      systemDirRoots.push(sysDir);
    }

    const lockPath = path.join(work, 'chtypes.lock');
    if (c.setup.lock !== null) {
      await cp(path.join(env.dir, 'locks', 'inputs', `${c.setup.lock}.json`), lockPath);
    }

    const beforeIndexRename = c.setup.before_index_rename_hook === null ? undefined : indexRenameHook(c.setup.before_index_rename_hook, layoutDir);

    const sleeps: number[] = [];
    const bases = c.request.bases.map((b) => expandBase(b, transport, env, c.id, c.tree));

    // The case's env map is in the process environment for this pair
    // (applyCaseEnv), and withEnvironment is the layer that reads it: it is
    // given what the case's request names, and fills the rest from the
    // variables. The fixture trust, the clock and the hook are the harness's own.
    const baseOptions = withEnvironment({
      bases,
      platform: c.request.platform,
      offline: c.request.offline,
      frozen: c.request.frozen,
      ...(c.request.allow_unsigned ? { allowUnsigned: true } : {}),
      clock: recordingClock(sleeps),
      cacheDir,
      systemDirs: systemDirRoots,
      lockPath,
      ...(trustedKeys !== undefined ? { trustedKeys } : {}),
      ...(c.request.allow_revoked === true ? { allowRevoked: true } : {}),
      ...(c.request.require_revocation_check === true ? { requireRevocationCheck: true } : {}),
      ...(beforeIndexRename !== undefined ? { beforeIndexRename } : {}),
    });

    // records_intact: each named install's directory, as the pre-install left
    // it, compared after the call.
    const intactBefore = new Map<string, string>();
    for (const d of c.expect.records_intact) {
      const snap = await snapshotInstall(layoutDir, d);
      if (snap === '{}') return `records_intact: ${d} is not installed before the call`;
      intactBefore.set(d, snap);
    }

    // held: each named build held by this process, as a process using it
    // holds it, through the very call the registry makes before a load.
    for (const d of c.setup.held ?? []) {
      const state = hold(path.join(layoutDir, 'unpacked', 'sha256', d.replace(/^sha256:/, '')));
      if (state !== 'held') return `held: holding ${d} = ${state}, want held`;
    }
    // A prune- case compares every file of the layout before and after.
    const filesBefore = kind === 'prune' ? await layoutFiles(layoutDir) : [];

    // The dev channel's alias step (guide §3), under the case's fixture
    // fingerprint; a null one leaves the v1 contract as it is.
    const restoreAlias = c.request.own_fingerprint === null ? undefined : useOwnFingerprintForTests(c.request.own_fingerprint);
    // The client log: every request the binding makes during the call, as
    // `METHOD <absolute URL>`, on every transport (a file base's reads are
    // GETs of file URLs). The observer watches the channel the call runs
    // under, so it sees this call's requests and no other test's.
    const clientLog: string[] = [];
    const observerErrors: unknown[] = [];
    const channel = activeChannel();
    onRequestForTests(channel, {
      request: (method, url) => env.calls.recordRequest(clientLog, method, url),
      error: (err) => observerErrors.push(err),
    });
    let resultDetail: string;
    try {
      await env.calls.beforeCall({ c, transport, bases, env });
      switch (kind) {
        case 'open':
          resultDetail = await runOpens(c, baseOptions, env.calls);
          break;
        case 'resolve-build':
          resultDetail = await runResolveBuilds(c, baseOptions);
          break;
        case 'prune':
          resultDetail = await runPrune(c, baseOptions, layoutDir, filesBefore);
          break;
        case 'goldens':
        case 'fixtures':
          resultDetail = await runGenericFetch(c, bases, baseOptions);
          break;
        case 'list-tags':
          resultDetail = await runListTags(c, baseOptions);
          break;
        default:
          resultDetail = await runEnsure(c, baseOptions, lockPath, env.dir, env.calls);
      }
    } finally {
      onRequestForTests(channel, undefined);
      restoreAlias?.();
    }
    // An observer's error is handed over on a microtask of its own: every one
    // the call queued has arrived once the queue has drained.
    await new Promise((resolve) => setImmediate(resolve));
    if (resultDetail !== '') return resultDetail;
    if (observerErrors.length > 0) return `client log: the request observer threw: ${observerErrors.map(describeError).join('; ')}`;
    for (const stored of c.expect.stored_revocations ?? []) {
      const file = path.join(layoutDir, 'unpacked', 'sha256', stored.manifest.replace(/^sha256:/, ''), 'revocation.json');
      const bytes = await readFile(file).catch(() => undefined);
      const got = bytes === undefined ? '' : `sha256:${createHash('sha256').update(bytes).digest('hex')}`;
      if (got !== stored.bundle) return `stored_revocations: ${file} holds ${got === '' ? 'nothing' : got}, want ${stored.bundle}`;
    }
    for (const [d, before] of intactBefore) {
      if ((await snapshotInstall(layoutDir, d)) !== before) return `records_intact: the install of ${d} changed`;
    }

    if (c.expect.sleeps.length > 0 || sleeps.length > 0) {
      if (sleeps.join(',') !== c.expect.sleeps.join(',')) {
        return `sleeps [${sleeps.join(',')}] != expected [${c.expect.sleeps.join(',')}]`;
      }
    }

    // The requests, on every transport, from the binding's own account; on
    // http, again from the server's.
    const clientDetail = judgeRequests('client log', clientLog, c.expect.requests.max, patterns);
    if (clientDetail !== '') return clientDetail;
    if (transport === 'http' && env.server !== undefined) {
      const logDetail = await checkServerLog(env.calls.serverLogUrl(env.server.port, c.id), c, patterns);
      if (logDetail !== '') return logDetail;
    }

    return '';
  } finally {
    for (const dir of readOnly) await setTreeWritable(dir, true).catch(() => {});
    await rm(work, { recursive: true, force: true }).catch(() => {});
  }
}

/**
 * `expect.warnings` and `expect.warnings_max` against the warnings of every
 * call in the case that returned, on every outcome: a call that threw returned
 * none.
 */
function warningsDetail(c: ConformanceCase, warnings: readonly string[]): string {
  for (const w of c.expect.warnings) {
    if (!warnings.some((have) => have.includes(w))) return `expected a warning containing ${JSON.stringify(w)}, got [${warnings.join(' | ')}]`;
  }
  if (c.expect.warnings_max !== null && c.expect.warnings_max !== undefined && warnings.length > c.expect.warnings_max) {
    return `${warnings.length} warnings, want at most ${c.expect.warnings_max}: [${warnings.join(' | ')}]`;
  }
  return '';
}

/** `expect.library_sha256` against the sha256 of the file at the library path the call returned, read now. */
async function librarySha256Detail(c: ConformanceCase, libraryPath: string): Promise<string> {
  if (c.expect.library_sha256 === null) return '';
  let bytes: Buffer;
  try {
    bytes = await readFile(libraryPath);
  } catch (err) {
    return `library_sha256: reading ${libraryPath}: ${describeError(err)}`;
  }
  const got = createHash('sha256').update(bytes).digest('hex');
  return got === c.expect.library_sha256 ? '' : `library_sha256 ${got} != expected ${c.expect.library_sha256}`;
}

/** A signer as the corpus writes it, null for none. */
const signerText = (signer: string | null): string => (signer === null ? 'null' : signer);

/**
 * The signer a `Resolved` names, as the corpus writes it. No signer is the empty string there and nothing else, so any
 * other value is shown as what it is.
 */
const returnedSignerText = (signer: unknown): string => {
  if (signer === '') return 'null';
  return typeof signer === 'string' ? signer : `${String(signer)} (not a string)`;
};

/**
 * The build a call returned against `expect.signed_by`, and the record of that build on disk, verified.json in the
 * directory the call returned, against `expect.record_signed_by`, which is `signed_by` where the case does not say
 * otherwise.
 */
async function signerDetail(c: ConformanceCase, resolved: Pick<Awaited<ReturnType<typeof ensure>>, 'signedBy' | 'libraryPath'>): Promise<string> {
  const want = signerText(c.expect.signed_by ?? null);
  const got = returnedSignerText(resolved.signedBy);
  if (got !== want) return `the returned build's signed_by = ${got}, want ${want}`;
  const file = path.join(path.dirname(resolved.libraryPath), CACHE_VERIFIED_RECORD);
  let record: unknown;
  try {
    record = JSON.parse(await readFile(file, 'utf8'));
  } catch (err) {
    return `the record's signed_by: ${file}: ${describeError(err)}`;
  }
  if (record === null || typeof record !== 'object' || !Object.hasOwn(record, 'signed_by')) return `the record's signed_by: ${file} has no such member`;
  const onDisk = (record as { signed_by: string | null }).signed_by;
  const wantOnDisk = c.expect.record_signed_by === undefined ? c.expect.signed_by ?? null : c.expect.record_signed_by;
  return onDisk === wantOnDisk ? '' : `the record's signed_by = ${signerText(onDisk)}, want ${signerText(wantOnDisk)} (${file})`;
}

/** A failed call against an expected failure: its code, its message, and the warnings of the calls that returned. */
function failureDetail(c: ConformanceCase, err: unknown, warnings: readonly string[]): string {
  if (c.expect.ok) return `unexpected throw: ${err instanceof Error ? err.message : String(err)}`;
  const code = (err as { code?: string }).code;
  if (c.expect.code !== null && code !== c.expect.code) {
    return `code ${code} != expected ${c.expect.code} (${err instanceof Error ? err.message : String(err)})`;
  }
  return messageDetail(c, err) || warningsDetail(c, warnings);
}

type EnsureOptions = Parameters<typeof ensure>[1];

async function runEnsure(c: ConformanceCase, baseOptions: EnsureOptions, lockPath: string, conformanceDir: string, calls: Calls): Promise<string> {
  try {
    let resolved: Awaited<ReturnType<typeof ensure>>;
    if (c.id.startsWith('resolve-installed-')) {
      // The cache-only seam entry (guide §10): a miss is reported as
      // CHTYPES_ARTIFACT_MISSING, the code --offline gives.
      const found = await calls.resolveInstalled(c.request.spelling, c.request.platform as PlatformKey, baseOptions);
      if (found === undefined) throw new ArtifactMissingError(`chtypes: no installed artifact satisfies ${c.request.spelling}`);
      resolved = found;
    } else {
      resolved = await calls.ensure(c.request.spelling, {
        ...baseOptions,
        lockWrite: c.request.lock_write,
        update: c.request.update,
      });
    }
    if (!c.expect.ok) return `expected failure (code ${c.expect.code}), got ok with version ${resolved.version}`;
    if (c.expect.version !== null && resolved.version !== c.expect.version) {
      return `version ${resolved.version} != expected ${c.expect.version}`;
    }
    if (c.expect.build !== null && resolved.build !== c.expect.build) {
      return `build ${resolved.build} != expected ${c.expect.build}`;
    }
    if (c.expect.manifest !== null && resolved.digests.manifest !== c.expect.manifest) {
      return `manifest ${resolved.digests.manifest} != expected ${c.expect.manifest}`;
    }
    const library = (await librarySha256Detail(c, resolved.libraryPath)) || (await signerDetail(c, resolved));
    if (library !== '') return library;
    const warned = warningsDetail(c, resolved.warnings);
    if (warned !== '') return warned;
    if (c.expect.lock_after !== null) {
      const expectedRaw = await readFile(path.join(conformanceDir, 'locks', 'expected', `${c.expect.lock_after}.json`), 'utf8');
      const expected = JSON.parse(expectedRaw) as LockFile;
      const actual = await readLock(lockPath);
      if (actual === undefined) return `expected a lock to be written at ${lockPath}, found none`;
      if (!locksEqual(actual, expected)) {
        return `lock_after mismatch:\n  got: ${JSON.stringify(actual)}\n  want: ${JSON.stringify(expected)}`;
      }
    }
    return '';
  } catch (err) {
    // A call that threw returned no warnings.
    return failureDetail(c, err, []);
  }
}

/**
 * A case with `request.opens` (guide §10, "The registry-open driver"): the two
 * calls a registry makes before it loads a build, `resolveInstalled` then
 * `checkInstalled`, that many times in one process, nothing loaded. The last open
 * is judged; the warnings of every call that returned are counted, and a
 * `checkInstalled` that refused the build returned none (a binding that cannot
 * return warnings beside its error cannot be judged on them). A miss is
 * `CHTYPES_ARTIFACT_MISSING`, and a `resolveInstalled` that throws is that
 * open's failure.
 */
async function runOpens(c: ConformanceCase, baseOptions: EnsureOptions, calls: Calls): Promise<string> {
  const warnings: string[] = [];
  let last: Awaited<ReturnType<typeof resolveInstalled>>;
  let failure: unknown;
  for (let i = 0; i < (c.request.opens ?? 0); i++) {
    last = undefined;
    failure = undefined;
    let found: Awaited<ReturnType<typeof resolveInstalled>>;
    try {
      found = await calls.resolveInstalled(c.request.spelling, c.request.platform as PlatformKey, baseOptions);
    } catch (err) {
      failure = err;
      continue;
    }
    if (found === undefined) {
      failure = new ArtifactMissingError(`chtypes: no installed artifact satisfies ${c.request.spelling}`);
      continue;
    }
    warnings.push(...found.warnings);
    const checked = await calls.checkInstalled(found, baseOptions);
    if (checked.error !== undefined) failure = checked.error;
    else {
      warnings.push(...checked.warnings);
      last = found;
    }
  }
  if (failure !== undefined) {
    if (c.expect.ok) return `unexpected throw: ${failure instanceof Error ? failure.message : String(failure)}`;
    const code = (failure as { code?: string }).code;
    if (c.expect.code !== null && code !== c.expect.code) {
      return `code ${code} != expected ${c.expect.code} (${failure instanceof Error ? failure.message : String(failure)})`;
    }
    const detail = messageDetail(c, failure);
    if (detail !== '') return detail;
  } else {
    if (!c.expect.ok) return `expected failure (code ${c.expect.code}), got ok`;
    if (last !== undefined) {
      if (c.expect.version !== null && last.version !== c.expect.version) return `version ${last.version} != expected ${c.expect.version}`;
      if (c.expect.build !== null && last.build !== c.expect.build) return `build ${last.build} != expected ${c.expect.build}`;
      if (c.expect.manifest !== null && last.digests.manifest !== c.expect.manifest) return `manifest ${last.digests.manifest} != expected ${c.expect.manifest}`;
      const library = (await librarySha256Detail(c, last.libraryPath)) || (await signerDetail(c, last));
      if (library !== '') return library;
    }
  }
  return warningsDetail(c, warnings);
}

/** A `resolve-build-` case (guide §10): what the spelling resolves to on every platform, never a layer. */
async function runResolveBuilds(c: ConformanceCase, baseOptions: EnsureOptions): Promise<string> {
  try {
    const { resolutions, warnings } = await resolveBuilds(c.request.spelling, baseOptions);
    if (!c.expect.ok) return `expected failure (code ${c.expect.code}), got ok with ${resolutions.length} resolution(s)`;
    const want = c.expect.resolutions;
    if (want !== null && want !== undefined) {
      const got = resolutions.map((r) => ({ platform: r.platform, version: r.version, build: r.build, manifest: r.manifest }));
      if (got.length !== want.length || !got.every((g, i) => deepEqual(g, want[i]))) {
        return `resolved ${JSON.stringify(got)}, want ${JSON.stringify(want)}`;
      }
    }
    return warningsDetail(c, warnings);
  } catch (err) {
    return failureDetail(c, err, []);
  }
}

/** A `prune-` case (guide §10): the prune's report, then the layout it left. */
async function runPrune(c: ConformanceCase, baseOptions: EnsureOptions, layoutDir: string, filesBefore: readonly string[]): Promise<string> {
  const request = c.request.prune;
  if (request === null || request === undefined) return 'a prune- case with no request.prune';
  try {
    const pruned = await prune(baseOptions ?? {}, { line: request.line ?? '', keep: request.keep, dryRun: request.dry_run });
    if (!c.expect.ok) return `expected failure (code ${c.expect.code}), got ok with ${pruned.length} build(s) reported`;
    if (c.expect.prune !== null && c.expect.prune !== undefined) {
      const pruneDetail = await checkPrune(c.expect.prune, pruned, layoutDir, filesBefore);
      if (pruneDetail !== '') return pruneDetail;
    }
    // A prune returns no warnings.
    return warningsDetail(c, []);
  } catch (err) {
    return failureDetail(c, err, []);
  }
}

/**
 * A prune's report against `expected`, then the layout it left: every path in
 * `expected.gone` is gone, every other file the layout held before the call is
 * still there, and index.json lists exactly `expected.index_after`.
 */
async function checkPrune(expected: PruneExpect, got: readonly Superseded[], layoutDir: string, before: readonly string[]): Promise<string> {
  const removed = got.filter((s) => !s.inUse).map((s) => s.manifest);
  const inUse = got.filter((s) => s.inUse).map((s) => s.manifest);
  if (removed.join(' ') !== expected.removed.join(' ')) return `prune reported removed [${removed.join(', ')}], want [${expected.removed.join(', ')}]`;
  if (inUse.join(' ') !== expected.in_use.join(' ')) return `prune reported in use [${inUse.join(', ')}], want [${expected.in_use.join(', ')}]`;
  const underGone = (rel: string): boolean => expected.gone.some((g) => rel === g || rel.startsWith(`${g}/`));
  const want = before.filter((rel) => !underGone(rel));
  const after = await layoutFiles(layoutDir);
  if (after.join('\n') !== want.join('\n')) return `the layout after the prune holds [${after.join(', ')}], want [${want.join(', ')}]`;
  for (const g of expected.gone) {
    const present = await lstat(path.join(layoutDir, ...g.split('/'))).then(
      () => true,
      () => false,
    );
    if (present) return `${g} is still there after the prune`;
  }
  let index: string[] = [];
  const raw = await readFile(path.join(layoutDir, 'index.json'), 'utf8').catch(() => undefined);
  if (raw !== undefined) {
    let doc: { manifests?: readonly { digest?: unknown }[] };
    try {
      doc = JSON.parse(raw) as { manifests?: readonly { digest?: unknown }[] };
    } catch (err) {
      return `index.json after the prune: ${err instanceof Error ? err.message : String(err)}`;
    }
    index = (doc.manifests ?? []).map((m) => String(m.digest));
  }
  if (index.join(' ') !== expected.index_after.join(' ')) return `index.json lists [${index.join(', ')}] after the prune, want [${expected.index_after.join(', ')}]`;
  return '';
}

/** Every file under `dir`, as `/`-separated relative paths, sorted. index.json, whose bytes a prune rewrites, is one of them; its entries are compared on their own. */
async function layoutFiles(dir: string): Promise<string[]> {
  try {
    return (await readdir(dir, { recursive: true, withFileTypes: true }))
      .filter((e) => !e.isDirectory())
      .map((e) => path.relative(dir, path.join(e.parentPath, e.name)).split(path.sep).join('/'))
      .sort();
  } catch {
    return [];
  }
}

/** A `list-tags-` case (guide §10): what `chtypes list` names as published, from the registry's tags/list. */
async function runListTags(c: ConformanceCase, baseOptions: EnsureOptions): Promise<string> {
  try {
    const listed = await listTags(baseOptions);
    if (!c.expect.ok) return `expected failure (code ${c.expect.code}), got the listing [${listed.join(', ')}]`;
    if (c.expect.tags !== null && listed.join(' ') !== c.expect.tags.join(' ')) {
      return `listed [${listed.join(', ')}] != expected [${c.expect.tags.join(', ')}]`;
    }
    // A listing returns no warnings.
    return warningsDetail(c, []);
  } catch (err) {
    return failureDetail(c, err, []);
  }
}

async function runGenericFetch(c: ConformanceCase, bases: readonly string[], baseOptions: EnsureOptions): Promise<string> {
  const isGoldens = c.id.startsWith('goldens-');
  // A goldens document is read from one repository: a case that names more bases fails, so that none is left out unseen.
  if (isGoldens && bases.length > 1) return `a goldens case names ${bases.length} bases, and only one would be asked`;
  const repository = isGoldens ? bases[0]! : bases.map((base) => `${base}${FIXTURES_REPO_SUFFIX}`);
  const predicateType = isGoldens ? PREDICATE_TYPE_GOLDENS : PREDICATE_TYPE_FIXTURES;
  try {
    // A goldens case's `request.spelling` is the SUBJECT (a platform
    // manifest): `fetchSigned` itself discovers its goldens referrers,
    // verifies each and returns the highest revision (guide §9). A fixtures
    // case names the object's digest directly.
    const ref = c.request.spelling;
    const result = await fetchSigned(repository, ref, predicateType, baseOptions);
    if (!c.expect.ok) return `expected failure (code ${c.expect.code}), got ok`;
    if (c.expect.manifest !== null && result.digests.manifest !== c.expect.manifest) {
      return `manifest ${result.digests.manifest} != expected ${c.expect.manifest}`;
    }
    if (c.expect.library_sha256 !== null) {
      const bytes = await readFile(result.path);
      const sha256 = createHash('sha256').update(bytes).digest('hex');
      if (sha256 !== c.expect.library_sha256) return `fetched content sha256 ${sha256} != expected ${c.expect.library_sha256}`;
    }
    return warningsDetail(c, result.warnings);
  } catch (err) {
    // A call that threw returned no warnings.
    return failureDetail(c, err, []);
  }
}

/** `expect.message_contains`/`message_excludes` against a failed call's error text (a retired repository's sanitized message, guide §2). */
function messageDetail(c: ConformanceCase, err: unknown): string {
  const text = err instanceof Error ? err.message : String(err);
  if (c.expect.message_contains !== null && !text.includes(c.expect.message_contains)) {
    return `the error ${JSON.stringify(text)} does not contain ${JSON.stringify(c.expect.message_contains)}`;
  }
  for (const bad of c.expect.message_excludes) {
    if (text.includes(bad)) return `the error ${JSON.stringify(text)} contains ${JSON.stringify(bad)}`;
  }
  return '';
}

// --------------------------------------------------------------- records_intact

/** Every file under `<cache>/unpacked/sha256/<hex>/`, by relative path, as its sha256, as one JSON string: what `expect.records_intact` compares before and after a call. */
async function snapshotInstall(cacheDir: string, manifestDigest: string): Promise<string> {
  const root = path.join(cacheDir, 'unpacked', 'sha256', manifestDigest.replace(/^sha256:/, ''));
  const files: Record<string, string> = {};
  let names: string[] = [];
  try {
    names = (await readdir(root, { recursive: true, withFileTypes: true }))
      .filter((e) => e.isFile())
      .map((e) => path.relative(root, path.join(e.parentPath, e.name)))
      .sort();
  } catch {
    // Not installed: an empty snapshot.
  }
  for (const name of names) files[name] = createHash('sha256').update(await readFile(path.join(root, name))).digest('hex');
  return JSON.stringify(files);
}

// --------------------------------------------------------------- the request log

/** A logged path without its query: a redirect target is judged by origin and path alone. */
function withoutQuery(p: string): string {
  const q = p.indexOf('?');
  return q === -1 ? p : p.slice(0, q);
}

/**
 * The http case's server log, read from `logUrl`: the request count and
 * patterns again, from the server's side; every redirect the case must follow,
 * as a request logged on that origin for that path; and whether a request to
 * the second origin carried an `Authorization` header, matched by name in any
 * case.
 */
async function checkServerLog(logUrl: string, c: ConformanceCase, patterns: readonly RequestPattern[]): Promise<string> {
  const read = await readServerLog(logUrl);
  if ('error' in read) return `reading the request log: ${read.error}`;
  const log = read.entries;
  const judged = judgeRequests(
    'server log',
    log.map((e) => `${e.method} ${e.path}`),
    c.expect.requests.max,
    patterns,
  );
  if (judged !== '') return judged;
  for (const want of c.expect.requests.redirects_followed) {
    if (!log.some((e) => e.origin === want.origin && withoutQuery(e.path) === withoutQuery(want.path))) {
      return `redirect not followed: no request logged on the ${want.origin} origin for ${want.path}`;
    }
  }
  const secondOriginAuthed = log.some((e) => e.origin === 'second' && Object.keys(e.headers).some((name) => name.toLowerCase() === 'authorization'));
  if (c.expect.requests.auth_on_second_origin !== secondOriginAuthed) {
    return `server log: auth_on_second_origin: expected ${c.expect.requests.auth_on_second_origin}, got ${secondOriginAuthed}`;
  }
  return '';
}

// ------------------------------------------------------------------- hooks

/**
 * `before_index_rename_hook` (plan §3.2): a test-setup instruction naming a
 * race scenario this runner itself simulates — never a fixture file. Each
 * named hook writes a competing `index.json` directly (bypassing this
 * binding's own writer) between this call and the real atomic rename, so
 * `layout.ts`'s optimistic-concurrency re-read-and-reapply loop has
 * something real to survive (`index-race-reapply`, guide §1).
 */
function indexRenameHook(name: string, cacheDir: string): () => Promise<void> {
  if (name === 'index-race-reapply') {
    let fired = false;
    return async () => {
      if (fired) return; // the retry loop calls this again on its second pass; race once.
      fired = true;
      const competing = {
        schemaVersion: 2,
        mediaType: 'application/vnd.oci.image.index.v1+json',
        manifests: [
          {
            mediaType: 'application/vnd.oci.image.manifest.v1+json',
            digest: `sha256:${'0'.repeat(64)}`,
            size: 1,
            artifactType: 'application/vnd.wavehouse.chtypes.artifact.v1',
            platform: { os: 'linux', architecture: 'arm64' },
            annotations: { 'org.opencontainers.image.ref.name': '0.0.0.0' },
          },
        ],
      };
      await writeFile(path.join(cacheDir, 'index.json'), JSON.stringify(competing));
    };
  }
  return async () => {};
}

// ------------------------------------------------------------------ the plants

/**
 * The runner's own guards, planted. Each test below runs the runner itself
 * (`runCorpus`, the function the suites above run) over the repository's own
 * fetch-v1 corpus with one thing planted, and passes only when the run fails by
 * its own named verdict. A plant that did not happen fails the test, and so
 * does a run that merely threw: neither is a caught plant. They need no
 * variable set and no network: the corpus is found by path, and only a
 * transport that needs no server is run. Each runs the corpus's first
 * PLANT_CASES cases, enough for a pair before the planted one and several
 * after it, and for the two cases about an unsigned build: the corpus's whole
 * `file` selection can take this runner minutes on a busy machine.
 *
 * The corpus lives outside this package, so a bare copy of `ts/` does not have
 * it: then the plants are skipped by name (and say so on stderr). Where
 * CHTYPES_REQUIRE_FIXTURES is "1" (the repository's main CI) an absent corpus
 * fails instead.
 */
const REPO_CORPUS = path.resolve(import.meta.dirname, '../../../tests/fixtures/fetch-v1');
/** The repository's two corpora: fetch-v1, and the same cases for generation 2. */
const REPO_CORPORA = { 'fetch-v1': REPO_CORPUS, 'fetch-v2': path.resolve(import.meta.dirname, '../../../tests/fixtures/fetch-v2') } as const;
type CorpusName = keyof typeof REPO_CORPORA;
const corpusPresent = existsSync(path.join(REPO_CORPUS, 'cases.json'));

/** The run a planted corpus is judged under: its corpus's own, as the suites above run it, with no registry. */
function plantRunFor(corpus: CorpusName, dir: string, report: string): Run {
  return corpus === 'fetch-v1'
    ? { label: 'v1', dir, report, channel: 'v1', subroot: '', select: undefined, registryVar: 'CHTYPES_V1_REGISTRY_BASE', registryBase: undefined }
    : { label: 'production-v2', dir, report, channel: 'v2', subroot: 'v2', select: useProdV2ForTests, registryVar: 'CHTYPES_V2_REGISTRY_BASE', registryBase: undefined };
}
if (!corpusPresent) {
  console.error(`SKIP: the fetch-v1 corpus is absent (${REPO_CORPUS}); the conformance runner's plants did not run`);
}
const NOT_SELECTED = 'not selected by this test';
const PLANT_CASES = 26;

/**
 * The corpus's first `PLANT_CASES` cases, as a corpus of their own somewhere
 * else: that many cases in `cases.json`, and every other entry of the
 * repository's corpus linked beside it.
 */
async function shortCorpus(parent: string): Promise<string> {
  const dir = path.join(parent, 'elsewhere', 'fixtures', 'fetch-v1');
  await mkdir(dir, { recursive: true });
  const doc = JSON.parse(await readFile(path.join(REPO_CORPUS, 'cases.json'), 'utf8')) as CaseFile;
  await writeFile(path.join(dir, 'cases.json'), JSON.stringify({ ...doc, cases: doc.cases.slice(0, PLANT_CASES) }));
  for (const entry of await readdir(REPO_CORPUS)) {
    if (entry !== 'cases.json') await symlink(path.join(REPO_CORPUS, entry), path.join(dir, entry));
  }
  return dir;
}

it.runIf(!corpusPresent && process.env['CHTYPES_REQUIRE_FIXTURES'] === '1')('the fetch-v1 corpus is present', () => {
  throw new Error(`CHTYPES_REQUIRE_FIXTURES=1 and the fetch-v1 corpus is absent: ${REPO_CORPUS}`);
});

/** What one planted run did. */
interface Planted {
  /** The run's own verdict, when it failed. */
  readonly failure: RunFailed | undefined;
  /** Anything else the run threw: it aborted. */
  readonly aborted: unknown;
  /** The rows of the report the run wrote. */
  readonly rows: readonly ReportResult[];
  readonly expected: readonly Pair[];
  /** What the run printed. */
  readonly output: string;
  /** The row count on the run's summary line. */
  readonly produced: number;
}

async function plantedRun(seams: Seams, notRun: NotRun, before?: (dir: string) => Promise<void>): Promise<Planted> {
  const work = await mkdtemp(path.join(tmpdir(), 'ocifetch-v1-plant-'));
  const dir = await shortCorpus(work);
  await before?.(dir);
  const lines: string[] = [];
  const log = vi.spyOn(console, 'log').mockImplementation((...args: unknown[]) => {
    lines.push(args.map(String).join(' '));
  });
  try {
    const report = path.join(work, 'report.json');
    let failure: RunFailed | undefined;
    let aborted: unknown;
    try {
      await runCorpus(plantRunFor('fetch-v1', dir, report), notRun, {}, seams);
    } catch (err) {
      if (err instanceof RunFailed) failure = err;
      else aborted = err ?? new Error('the run threw nothing it can be named by');
    }
    const cases = (JSON.parse(await readFile(path.join(dir, 'cases.json'), 'utf8')) as CaseFile).cases;
    const written = await readFile(report, 'utf8').catch(() => undefined);
    const output = lines.join('\n');
    const summary = /^v1 conformance: (\d+) result\(s\) over \d+ case\(s\)$/m.exec(output);
    return {
      failure,
      aborted,
      rows: written === undefined ? [] : (JSON.parse(written) as { results: ReportResult[] }).results,
      expected: expectedPairs(cases, notRun),
      output,
      produced: summary?.[1] === undefined ? -1 : Number.parseInt(summary[1], 10),
    };
  } finally {
    log.mockRestore();
    await rm(work, { recursive: true, force: true }).catch(() => {});
  }
}

describe.skipIf(!corpusPresent)('the conformance runner, planted', () => {
  it('a pair that throws reads FAIL: the run fails, the row names what was thrown, and the pairs after it still run', async () => {
    const message = 'planted by the conformance runner plant';
    let calls = 0;
    let thrown = false;
    const run = await plantedRun(
      {
        runOne: async (...args) => {
          calls += 1;
          if (calls === 2) {
            // not the first pair: one before it has passed
            thrown = true;
            throw new TypeError(message);
          }
          return runOne(...args);
        },
      },
      { http: NOT_SELECTED, registry: NOT_SELECTED },
    );

    expect(thrown, `the plant did not happen: ${calls} pair(s) ran, never a second`).toBe(true);
    expect(run.aborted, 'NOT CAUGHT: the run aborted on the planted throw and recorded no row').toBeUndefined();
    expect(run.failure, 'NOT CAUGHT: the run passed with the planted throw in it').toBeInstanceOf(RunFailed);
    const planted = run.rows.flatMap((r, i) => (r.detail.includes(message) ? [i] : []));
    expect(planted.length, 'the rows that name the planted throw').toBe(1);
    const at = planted[0]!;
    const row = run.rows[at]!;
    expect(row.verdict).toBe('fail');
    expect(row.detail).toContain('TypeError');
    // The run went on: every expected pair has its row, and each pair after the
    // planted one passed, as it does with nothing planted.
    expect(run.rows.map((r) => ({ id: r.id, transport: r.transport }))).toEqual(run.expected);
    const after = run.rows.slice(at + 1);
    expect(after.length, 'the pairs that ran after the planted one').toBeGreaterThan(10);
    expect(after.filter((r) => r.verdict !== 'pass')).toEqual([]);
    expect(run.failure?.message).toBe(`${row.id}/${row.transport}: ${row.detail}`);
    expect(run.output).toContain('v1 conformance verdict: FAIL');
    expect(run.produced).toBe(run.expected.length);
  }, 120_000);

  it('a run that loses a row fails, names the pair with no row, and leaves no shorter report that reads as a pass', async () => {
    const dropped: Pair[] = [];
    let kept = 0;
    const run = await plantedRun(
      {
        keepRow: (row) => {
          if (kept === 1 && dropped.length === 0) {
            // the second row the run produces
            dropped.push({ id: row.id, transport: row.transport });
            return false;
          }
          kept += 1;
          return true;
        },
      },
      { http: NOT_SELECTED, registry: NOT_SELECTED },
    );

    expect(dropped.length, 'the plant did not happen: no row was dropped').toBe(1);
    expect(run.aborted, 'the run aborted, so the plant cannot be judged').toBeUndefined();
    expect(run.produced, 'the plant did not happen: the run did not produce one row fewer').toBe(run.expected.length - 1);
    expect(run.failure, 'NOT CAUGHT: a run that lost a row passed').toBeInstanceOf(RunFailed);
    expect(run.failure?.message, 'NOT CAUGHT: the run failed without naming the missing pair').toContain(`missing: ${namePairs(dropped)}`);
    // The report holds the pair as a FAIL row, so it is no shorter than the run.
    const ofPair = run.rows.filter((r) => r.id === dropped[0]!.id && r.transport === dropped[0]!.transport);
    expect(ofPair.map((r) => r.verdict)).toEqual(['fail']);
    expect(ofPair[0]!.detail).toMatch(/^no result/);
    expect(run.rows.length).toBe(run.expected.length);
    expect(run.output).toContain('v1 conformance verdict: FAIL');
    expect(run.output).toContain(' 1 missing,');
  }, 120_000);

  it('a fixture server that cannot be found fails every http pair by name, and leaves none out', async () => {
    let down = false;
    const missing = path.join(tmpdir(), 'ocifetch-conformance-no-server', 'server.py');
    const run = await plantedRun({ serverScript: missing }, { registry: NOT_SELECTED }, async (dir) => {
      const server = await startServer(dir, missing);
      if ('down' in server) down = true;
      else server.proc.kill();
    });

    const httpRows = run.rows.filter((r) => r.transport === 'http');
    expect(down, 'the plant did not happen: the fixture server started for this corpus').toBe(true);
    expect(run.expected.filter((p) => p.transport === 'http').length, 'the plant did not happen: the http pairs expected').toBeGreaterThan(10);
    expect(run.aborted, 'the run aborted, so the plant cannot be judged').toBeUndefined();
    expect(run.failure, 'NOT CAUGHT: a run with no fixture server passed').toBeInstanceOf(RunFailed);
    expect(run.rows.map((r) => ({ id: r.id, transport: r.transport })), 'a pair was left out').toEqual(run.expected);
    expect(run.produced).toBe(run.expected.length);
    expect(httpRows.filter((r) => r.verdict !== 'fail' || !r.detail.startsWith('the fixture server is not running: ')), 'http rows that do not fail by naming the server').toEqual([]);
    expect(run.rows.filter((r) => r.transport === 'file' && r.verdict !== 'pass')).toEqual([]);
    expect(run.output).toContain('v1 conformance verdict: FAIL');
  }, 120_000);

  // With two stray variables in the process environment, and one case given a
  // variable of its own: no pair sees a stray one, only that case's pair sees
  // its variable, the strays are back when the run ends, and no verdict moves.
  it("a pair runs in its case's environment and in nothing else of that namespace", async () => {
    const stray: Readonly<Record<string, string>> = { CHTYPES_ALLOW_UNSIGNED: '1', CHTYPES_TRUSTED_KEYS: '0'.repeat(64) };
    const ownName = 'CHTYPES_DOWNLOAD_TOKEN';
    const ownValue = 'set for one pair';
    const names = [...Object.keys(stray), ownName];
    const outer = new Map(names.map((name) => [name, process.env[name]] as const));
    const saw: { id: string; transport: string; strays: string[]; own: string | undefined }[] = [];
    let ownCase = '';
    let after: Record<string, string | undefined> = {};
    let run: Planted;
    try {
      Object.assign(process.env, stray);
      delete process.env[ownName];
      run = await plantedRun(
        {
          runOne: async (...args) => {
            const strays = Object.keys(stray).flatMap((name) => (process.env[name] === undefined ? [] : [`${name}=${process.env[name]}`]));
            saw.push({ id: args[0].id, transport: args[1], strays, own: process.env[ownName] });
            return runOne(...args);
          },
        },
        { http: NOT_SELECTED, registry: NOT_SELECTED },
        async (dir) => {
          // The corpus's second case is given a variable of its own.
          const file = path.join(dir, 'cases.json');
          const doc = JSON.parse(await readFile(file, 'utf8')) as { cases: { id: string; env: Record<string, string> }[] };
          const second = doc.cases[1]!;
          ownCase = second.id;
          second.env = { [ownName]: ownValue };
          await writeFile(file, JSON.stringify(doc));
        },
      );
      after = Object.fromEntries(names.map((name) => [name, process.env[name]]));
    } finally {
      for (const [name, value] of outer) {
        if (value === undefined) delete process.env[name];
        else process.env[name] = value;
      }
    }

    // The plant happened: the strays were in the process environment around the
    // run, and the run reached pairs before and after the case with a variable.
    expect(after, 'the run did not put the environment back').toEqual({ ...stray, [ownName]: undefined });
    expect(run.aborted, 'the run aborted, so the plant cannot be judged').toBeUndefined();
    expect(saw.map((s) => ({ id: s.id, transport: s.transport })), 'the plant did not happen: the pairs that ran').toEqual(run.expected);
    expect(saw.length, 'the plant did not happen: the pairs that ran').toBeGreaterThanOrEqual(20);
    expect(saw.filter((s) => s.strays.length > 0), 'NOT HELD: pairs that ran with a stray variable in their environment').toEqual([]);
    expect(saw.filter((s) => s.id === ownCase).map((s) => s.own), `NOT HELD: ${ownCase} did not run, once, with the case's own ${ownName}`).toEqual([ownValue]);
    expect(saw.filter((s) => s.id !== ownCase && s.own !== undefined), `NOT HELD: pairs that ran with ${ownName}, which belongs to ${ownCase}`).toEqual([]);
    // No verdict moved: every pair has its row, and every row passes.
    expect(run.failure?.message, 'NOT HELD: the run failed with the stray variables set').toBeUndefined();
    expect(run.rows.map((r) => ({ id: r.id, transport: r.transport, verdict: r.verdict }))).toEqual(run.expected.map((pair) => ({ ...pair, verdict: 'pass' })));
  }, 120_000);
});

// ------------------------------------------------------------ one-pair plants

/** One case of a repository corpus, run alone on one transport, and what a plant changes about it. */
interface PairPlant {
  readonly corpus: CorpusName;
  readonly id: string;
  readonly transport: Transport;
  /** Edits the planted copy of the case. */
  readonly edit?: (c: any) => void;
  /** Layouts the plant adds, each a copy of one of the corpus's own: new name, then the layout it copies. */
  readonly layouts?: Readonly<Record<string, string>>;
  /** Files the plant writes into its copy of the corpus, by corpus-relative path: a string as it is, anything else as JSON. */
  readonly files?: Readonly<Record<string, unknown>>;
  /** The calls the plant replaces, at the runner's boundary. */
  readonly calls?: Partial<Calls>;
}

/** What one single-pair run did. */
interface PairRun {
  readonly failure: RunFailed | undefined;
  readonly aborted: unknown;
  readonly rows: readonly ReportResult[];
  readonly output: string;
}

/**
 * Runs `p`'s case alone, on its one transport, in a copy of its corpus
 * (`layouts/` and `http/` copied, so a plant can add to them; everything else
 * linked), planted or not. The run is the runner itself, under the corpus's
 * own contract, with the fixture server when the transport is http.
 */
async function runPair(p: PairPlant, planted: boolean): Promise<PairRun> {
  const work = await mkdtemp(path.join(tmpdir(), 'ocifetch-v1-pair-'));
  const lines: string[] = [];
  const log = vi.spyOn(console, 'log').mockImplementation((...args: unknown[]) => {
    lines.push(args.map(String).join(' '));
  });
  try {
    const src = REPO_CORPORA[p.corpus];
    const dir = path.join(work, 'corpus');
    await mkdir(dir);
    for (const entry of await readdir(src)) {
      if (entry === 'cases.json') continue;
      if (entry === 'layouts' || entry === 'http') await cp(path.join(src, entry), path.join(dir, entry), { recursive: true });
      else await symlink(path.join(src, entry), path.join(dir, entry));
    }
    const doc = JSON.parse(await readFile(path.join(src, 'cases.json'), 'utf8')) as { cases: { id: string }[] };
    const one = doc.cases.find((c) => c.id === p.id);
    if (one === undefined) throw new Error(`the ${p.corpus} corpus has no case ${p.id}`);
    if (planted) {
      p.edit?.(one);
      for (const [name, from] of Object.entries(p.layouts ?? {})) {
        await cp(path.join(src, 'layouts', from), path.join(dir, 'layouts', name), { recursive: true });
      }
      for (const [rel, content] of Object.entries(p.files ?? {})) {
        await mkdir(path.dirname(path.join(dir, rel)), { recursive: true });
        await writeFile(path.join(dir, rel), typeof content === 'string' ? content : JSON.stringify(content));
      }
    }
    await writeFile(path.join(dir, 'cases.json'), JSON.stringify({ ...doc, cases: [one] }));
    const notRun: NotRun = Object.fromEntries(
      (['file', 'http', 'registry'] as const).filter((t) => t !== p.transport).map((t) => [t, NOT_SELECTED]),
    );
    const report = path.join(work, 'report.json');
    let failure: RunFailed | undefined;
    let aborted: unknown;
    try {
      await runCorpus(plantRunFor(p.corpus, dir, report), notRun, {}, planted && p.calls !== undefined ? { calls: p.calls } : {});
    } catch (err) {
      if (err instanceof RunFailed) failure = err;
      else aborted = err ?? new Error('the run threw nothing it can be named by');
    }
    const written = await readFile(report, 'utf8').catch(() => undefined);
    return { failure, aborted, rows: written === undefined ? [] : (JSON.parse(written) as { results: ReportResult[] }).results, output: lines.join('\n') };
  } finally {
    log.mockRestore();
    await rm(work, { recursive: true, force: true }).catch(() => {});
  }
}

/**
 * The plant flips the verdict: the pair unplanted passes, and planted it
 * fails, its one row's detail containing `want` (`where: 'run'`: the corpus is
 * refused before any row, and the run's failure contains it). Returns the
 * planted row's detail, or the run's failure.
 */
async function expectCaught(name: string, p: PairPlant, want: string, where: 'row' | 'run' = 'row'): Promise<string> {
  const control = await runPair(p, false);
  expect(control.aborted, `the unplanted ${p.id} [${p.transport}] aborted`).toBeUndefined();
  expect(control.failure?.message, `the unplanted ${p.id} [${p.transport}] does not pass, so the plant cannot be judged`).toBeUndefined();
  expect(control.rows.map((r) => `${r.id} [${r.transport}] ${r.verdict}`)).toEqual([`${p.id} [${p.transport}] pass`]);
  const planted = await runPair(p, true);
  expect(planted.aborted, `the planted ${p.id} [${p.transport}] aborted, so the plant cannot be judged`).toBeUndefined();
  expect(planted.failure, `NOT CAUGHT: ${name}: the planted run passed`).toBeInstanceOf(RunFailed);
  let decisive: string;
  if (where === 'row') {
    expect(planted.rows.map((r) => `${r.id} [${r.transport}] ${r.verdict}`)).toEqual([`${p.id} [${p.transport}] fail`]);
    decisive = planted.rows[0]!.detail;
  } else {
    expect(planted.rows, 'a refused corpus wrote rows').toEqual([]);
    decisive = planted.failure?.message ?? '';
  }
  expect(decisive, `NOT CAUGHT BY NAME: ${name}`).toContain(want);
  process.stderr.write(`plant ${name}: ${p.id} [${p.transport}] unplanted pass; planted FAIL: ${decisive.split('\n')[0]}\n`);
  return decisive;
}

/** A node:http server on a loopback port that answers every request with `status`, until closed. */
async function stubServer(status: number): Promise<{ readonly port: number; readonly close: () => Promise<void> }> {
  const server = http.createServer((req, res) => {
    req.resume();
    res.writeHead(status, { 'content-type': 'text/plain' });
    res.end('planted');
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  return {
    port: (server.address() as AddressInfo).port,
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}

const sha256Hex = (bytes: Buffer): string => createHash('sha256').update(bytes).digest('hex');

describe.skipIf(!corpusPresent)('the conformance runner, planted, one pair at a time', () => {
  it('P1: a redirect the binding does not follow fails by name, though every other check passes', async () => {
    const script = JSON.parse(await readFile(path.join(REPO_CORPUS, 'http', 'redirect-cross-origin-drops-auth.json'), 'utf8')) as { routes: { responses: unknown[] }[] };
    script.routes[0]!.responses = [{ from_tree: true }];
    await expectCaught(
      'P1',
      { corpus: 'fetch-v1', id: 'redirect-cross-origin-drops-auth', transport: 'http', files: { 'http/redirect-cross-origin-drops-auth.json': script } },
      'redirect not followed: no request logged on the second origin for /v2/s-redirect-cross-origin-drops-auth/chtypes/v1/manifests/26.12',
    );
  }, 120_000);

  it('P2: a library file changed after the call returned fails, naming the hash of the bytes on disk', async () => {
    let tampered = '';
    const detail = await expectCaught(
      'P2',
      {
        corpus: 'fetch-v1',
        id: 'line-ok',
        transport: 'file',
        calls: {
          ensure: async (request, options) => {
            const res = await ensure(request, options);
            await chmod(res.libraryPath, 0o644);
            await appendFile(res.libraryPath, Buffer.from([0x0a]));
            tampered = sha256Hex(await readFile(res.libraryPath));
            return res;
          },
        },
      },
      'library_sha256 ',
    );
    expect(tampered, 'the plant did not happen: the library was not changed').not.toBe('');
    expect(detail).toContain(`library_sha256 ${tampered} != expected`);
  }, 120_000);

  it('P3: a request made through the file transport counts against requests.max', async () => {
    let read = 0;
    await expectCaught(
      'P3',
      {
        corpus: 'fetch-v1',
        id: 'spelling-refused',
        transport: 'file',
        calls: {
          beforeCall: async ({ bases }) => {
            await readFileUrl(`${bases[0]}/tags/list`, 1 << 20);
            read += 1;
          },
        },
      },
      'client log: 1 requests were made, expected at most 0',
    );
    expect(read, 'the plant did not happen').toBe(1);
  }, 120_000);

  it('P4a: a key the runner does not implement, in expect, refuses the corpus before any row', async () => {
    await expectCaught(
      'P4a',
      { corpus: 'fetch-v1', id: 'line-ok', transport: 'file', edit: (c) => { c.expect.planted_unknown = true; } },
      'cases.json: case line-ok: unknown field expect.planted_unknown',
      'run',
    );
  }, 120_000);

  it('P4b: a key the runner does not implement, in expect.requests, refuses the corpus before any row', async () => {
    await expectCaught(
      'P4b',
      { corpus: 'fetch-v1', id: 'line-ok', transport: 'file', edit: (c) => { c.expect.requests.planted_unknown = true; } },
      'cases.json: case line-ok: unknown field expect.requests.planted_unknown',
      'run',
    );
  }, 120_000);

  it('P5a: an Authorization header to the second origin is seen whatever the case of its name', async () => {
    let sent = 0;
    await expectCaught(
      'P5a',
      {
        corpus: 'fetch-v1',
        id: 'redirect-cross-origin-drops-auth',
        transport: 'http',
        calls: {
          beforeCall: async ({ env }) => {
            await new Promise<void>((resolve, reject) => {
              const req = http.request(
                {
                  host: '127.0.0.1',
                  port: env.server!.port2,
                  path: '/v2/s-redirect-cross-origin-drops-auth/chtypes/v1/manifests/26.12',
                  method: 'GET',
                  headers: { Authorization: 'Bearer planted', 'User-Agent': USER_AGENT },
                },
                (res) => {
                  res.resume();
                  res.once('end', resolve);
                  res.once('error', reject);
                },
              );
              req.once('error', reject);
              req.end();
            });
            sent += 1;
          },
        },
      },
      'auth_on_second_origin: expected false, got true',
    );
    expect(sent, 'the plant did not happen').toBe(1);
  }, 120_000);

  it('P5b: a request log that cannot be read fails the pair, never reads as empty', async () => {
    const stub = await stubServer(500);
    try {
      await expectCaught(
        'P5b',
        { corpus: 'fetch-v1', id: 'line-ok', transport: 'http', calls: { serverLogUrl: () => `http://127.0.0.1:${stub.port}/_log/planted` } },
        'reading the request log: HTTP 500',
      );
    } finally {
      await stub.close();
    }
  }, 120_000);

  it('P6a: an installed.json that cannot be read fails the pair, naming it', async () => {
    const detail = await expectCaught(
      'P6a',
      {
        corpus: 'fetch-v1',
        id: 'spelling-refused',
        transport: 'file',
        edit: (c) => { c.setup.cache = 'planted-bad'; },
        files: { 'layouts/planted-bad/installed.json': '{' },
      },
      'installed.json',
    );
    expect(detail.startsWith('pre-installing '), detail).toBe(true);
  }, 120_000);

  it('P6b: a system directory is read-only to the call', async () => {
    let tried = 0;
    await expectCaught(
      'P6b',
      {
        corpus: 'fetch-v1',
        id: 'system-dir-readonly',
        transport: 'file',
        calls: {
          ensure: async (request, options) => {
            const dir = options?.systemDirs?.[0];
            if (dir === undefined) throw new Error('the plant found no system directory');
            tried += 1;
            await writeFile(path.join(dir, 'planted'), 'planted');
            return ensure(request, options);
          },
        },
      },
      'EACCES',
    );
    expect(tried, 'the plant did not happen').toBe(1);
  }, 120_000);

  it("P6b': a system directory's installed.json that cannot be read fails the pair, naming it", async () => {
    const detail = await expectCaught(
      "P6b'",
      {
        corpus: 'fetch-v1',
        id: 'resolve-installed-root-order-system-newer',
        transport: 'file',
        edit: (c) => { c.setup.system_dirs = ['planted-bad-system']; },
        layouts: { 'planted-bad-system': 'root-order-older' },
        files: { 'layouts/planted-bad-system/installed.json': '{' },
      },
      'installed.json',
    );
    expect(detail.startsWith('pre-installing system dir planted-bad-system from '), detail).toBe(true);
  }, 120_000);

  it('P6c: a request pattern outside the four forms fails the pair before the call, on the file transport too', async () => {
    await expectCaught(
      'P6c',
      { corpus: 'fetch-v1', id: 'spelling-refused', transport: 'file', edit: (c) => { c.expect.requests.none_matching = ['GET .*/manifests/(26']; } },
      'unparseable request pattern "GET .*/manifests/(26"',
    );
  }, 120_000);

  // P8a: a warning the case expects is judged on an expected failure as on a
  // success, for every kind of call: the registry-open driver (as before),
  // and now a failed ensure, a failed resolveBuilds and a listing.
  it.each([
    ['fetch-v2', 'open-warm-revoked'],
    ['fetch-v1', 'spelling-refused'],
    ['fetch-v1', 'resolve-build-offline-miss'],
    ['fetch-v1', 'list-tags-empty-repository'],
  ] as const)('P8a: an expected warning that no call returned fails %s %s', async (corpus, id) => {
    await expectCaught(
      `P8a ${id}`,
      { corpus, id, transport: 'file', edit: (c) => { c.expect.warnings = ['planted-warning']; } },
      'expected a warning containing "planted-warning", got [',
    );
  }, 120_000);

  // A signed fetch's warnings are counted: with the case's cap at zero, the
  // real warning of an allow-unsigned fixtures or goldens fetch fails the row.
  it.each([['goldens-allow-unsigned'], ['fixtures-allow-unsigned']] as const)(
    'P8e: a signed fetch warning is counted against warnings_max: %s',
    async (id) => {
      await expectCaught(
        `P8e ${id}`,
        {
          corpus: 'fetch-v1',
          id,
          transport: 'file',
          edit: (c) => {
            c.expect.warnings = [];
            c.expect.warnings_max = 0;
          },
        },
        '1 warnings, want at most 0: [',
      );
    },
    120_000,
  );

  it("P8b: a check_installed that refuses the build returns no warnings that count, while that open's resolve_installed's still do", async () => {
    let refused = 0;
    await expectCaught(
      'P8b',
      {
        corpus: 'fetch-v2',
        id: 'open-revoked-record',
        transport: 'file',
        edit: (c) => { c.expect.warnings = ['planted-warning']; },
        calls: {
          checkInstalled: async (res, options) => {
            const real = await checkInstalled(res, options);
            if (real.error !== undefined) refused += 1;
            return { warnings: [...real.warnings, 'planted-warning'], error: real.error };
          },
        },
      },
      'expected a warning containing "planted-warning", got [',
    );
    expect(refused, 'the plant did not happen: no check refused the build').toBeGreaterThan(0);

    // The same failing open, its resolve_installed given the warning instead:
    // that call returned, so its warning counts and the pair passes.
    let resolvedWith = 0;
    refused = 0;
    const counted = await runPair(
      {
        corpus: 'fetch-v2',
        id: 'open-revoked-record',
        transport: 'file',
        edit: (c) => { c.expect.warnings = ['planted-warning']; },
        calls: {
          resolveInstalled: async (...args) => {
            const found = await resolveInstalled(...args);
            if (found === undefined) return found;
            resolvedWith += 1;
            return { ...found, warnings: [...found.warnings, 'planted-warning'] };
          },
          checkInstalled: async (res, options) => {
            const real = await checkInstalled(res, options);
            if (real.error !== undefined) refused += 1;
            return real;
          },
        },
      },
      true,
    );
    expect(resolvedWith, 'the plant did not happen: resolve_installed found nothing').toBeGreaterThan(0);
    expect(refused, 'the plant did not happen: no check refused the build').toBeGreaterThan(0);
    expect(counted.aborted).toBeUndefined();
    expect(counted.rows.map((r) => `${r.verdict} ${r.detail}`), "NOT COUNTED: the failing open's resolve_installed warning").toEqual(['pass ']);
  }, 120_000);

  it("P8f: a resolve_installed that throws is that open's failure, judged as any other", async () => {
    let thrown = 0;
    const judged = await runPair(
      {
        corpus: 'fetch-v2',
        id: 'open-revoked-record',
        transport: 'file',
        edit: (c) => {
          c.expect.code = 'CHTYPES_ARTIFACT_MISSING';
          c.expect.message_contains = 'planted-failure';
        },
        calls: {
          resolveInstalled: async () => {
            thrown += 1;
            throw new ArtifactMissingError('chtypes: planted-failure');
          },
        },
      },
      true,
    );
    expect(thrown, 'the plant did not happen: resolve_installed was never called').toBeGreaterThan(0);
    expect(judged.aborted).toBeUndefined();
    expect(judged.rows.map((r) => `${r.verdict} ${r.detail}`)).toEqual(['pass ']);
  }, 120_000);

  it('P8c: expect.version on a listing is a corpus error', async () => {
    await expectCaught(
      'P8c',
      { corpus: 'fetch-v1', id: 'list-tags-empty-repository', transport: 'file', edit: (c) => { c.expect.version = '26.8'; } },
      'expect.version is set on a list-tags call, which returns no version',
    );
  }, 120_000);

  it('P8d: expect.build on a listing is a corpus error', async () => {
    await expectCaught(
      'P8d',
      { corpus: 'fetch-v1', id: 'list-tags-empty-repository', transport: 'file', edit: (c) => { c.expect.build = '20261001.183455'; } },
      'expect.build is set on a list-tags call, which returns no build',
    );
  }, 120_000);

  // A key id no key has.
  const PLANTED_SIGNER = '0'.repeat(16);
  const FIXTURE_SIGNER = TEST_KEYS[0]!.keyid;

  it('P9a: a case whose call returns a build and that does not say who signed it fails by name, for each call that returns one', async () => {
    for (const [corpus, id] of [
      ['fetch-v1', 'line-ok'],
      ['fetch-v1', 'no-bundle-allow-unsigned'],
      ['fetch-v1', 'resolve-installed-cache-record-canonical'],
      ['fetch-v2', 'open-warm-offline-zero'],
    ] as const) {
      await expectCaught(
        'P9a',
        { corpus, id, transport: 'file', edit: (c) => { delete c.expect.signed_by; } },
        'expect.signed_by is missing on a case whose call returns a build',
      );
    }
  }, 120_000);

  it('P9b: a signer on a case whose call returns no build is a corpus error', async () => {
    for (const [id, field] of [['no-bundle', 'signed_by'], ['list-tags-empty-repository', 'record_signed_by']] as const) {
      await expectCaught(
        'P9b',
        { corpus: 'fetch-v1', id, transport: 'file', edit: (c) => { c.expect[field] = null; } },
        `expect.${field} is set on a case whose call returns no build`,
      );
    }
  }, 120_000);

  it('P9c: the signer a call returns with a build is judged, and null and a key id are never taken for each other', async () => {
    for (const [corpus, id, signer, got] of [
      ['fetch-v1', 'line-ok', PLANTED_SIGNER, FIXTURE_SIGNER],
      ['fetch-v1', 'line-ok', null, FIXTURE_SIGNER],
      ['fetch-v1', 'resolve-installed-cache-record-canonical', null, FIXTURE_SIGNER],
      ['fetch-v2', 'open-warm-offline-zero', null, FIXTURE_SIGNER],
      ['fetch-v1', 'no-bundle-allow-unsigned', FIXTURE_SIGNER, null],
    ] as const) {
      await expectCaught(
        'P9c',
        { corpus, id, transport: 'file', edit: (c) => { c.expect.signed_by = signer; } },
        `the returned build's signed_by = ${String(got)}, want ${String(signer)}`,
      );
    }
  }, 120_000);

  it('P9d: the record on disk is judged beside what the call returned', async () => {
    for (const [id, signer, got] of [
      ['line-ok', PLANTED_SIGNER, FIXTURE_SIGNER],
      ['line-ok', null, FIXTURE_SIGNER],
      ['no-bundle-allow-unsigned', PLANTED_SIGNER, null],
    ] as const) {
      await expectCaught(
        'P9d',
        { corpus: 'fetch-v1', id, transport: 'file', edit: (c) => { c.expect.record_signed_by = signer; } },
        `the record's signed_by = ${String(got)}, want ${String(signer)}`,
      );
    }
  }, 120_000);

  it('P9e: a returned signer of null or undefined is not the empty string a build without one names', async () => {
    for (const signer of [null, undefined]) {
      const returned: string[] = [];
      const planted = await runPair(
        {
          corpus: 'fetch-v1',
          id: 'no-bundle-allow-unsigned',
          transport: 'file',
          calls: {
            ensure: async (...args) => {
              const resolved = await ensure(...args);
              returned.push(resolved.signedBy);
              return { ...resolved, signedBy: signer as unknown as string };
            },
          },
        },
        true,
      );
      expect(returned, 'the plant did not happen: the call returned no unsigned build').toEqual(['']);
      expect(planted.aborted).toBeUndefined();
      expect(planted.rows.map((r) => `${r.verdict} ${r.detail}`), 'NOT CAUGHT').toEqual([
        `fail the returned build's signed_by = ${String(signer)} (not a string), want null`,
      ]);
    }
  }, 120_000);

  it("a request observer that throws leaves the call's outcome as it was, and the pair fails naming the error", async () => {
    let thrown = 0;
    const detail = await expectCaught(
      'throwing observer',
      {
        corpus: 'fetch-v1',
        id: 'line-ok',
        transport: 'file',
        calls: {
          recordRequest: () => {
            thrown += 1;
            throw new Error('planted observer failure');
          },
        },
      },
      'client log: the request observer threw: planted observer failure',
    );
    expect(thrown, 'the plant did not happen').toBeGreaterThan(0);
    // Nothing but the observer's error: the call returned, and every check of
    // its outcome before the client log passed, exactly as unplanted.
    expect(detail).toBe(`client log: the request observer threw: ${Array(thrown).fill('planted observer failure').join('; ')}`);
  }, 120_000);
});

// --------------------------------------------------------------- the observer

describe('the request observer (onRequestForTests)', () => {
  /** Runs `call` with an observer on the active channel that records each request and then throws; returns the outcome, the requests and the errors handed back. */
  async function withThrowingObserver<T>(call: () => Promise<T>): Promise<{ outcome: { value: T } | { error: unknown }; seen: string[]; errors: unknown[] }> {
    const seen: string[] = [];
    const errors: unknown[] = [];
    const channel = activeChannel();
    onRequestForTests(channel, {
      request: (method, url) => {
        seen.push(`${method} ${url}`);
        throw new Error(`planted: ${method} ${url}`);
      },
      error: (err) => errors.push(err),
    });
    let outcome: { value: T } | { error: unknown };
    try {
      outcome = { value: await call() };
    } catch (err) {
      outcome = { error: err };
    } finally {
      onRequestForTests(channel, undefined);
    }
    await new Promise((resolve) => setImmediate(resolve));
    return { outcome, seen, errors };
  }

  const clock: Clock = { now: () => Date.now(), sleep: async () => {} };
  const plain = (o: { value: { status: number; url: string; body: Buffer } } | { error: unknown }) =>
    'value' in o ? { status: o.value.status, url: o.value.url, body: o.value.body.toString('utf8') } : { error: `${(o.error as Error).name}: ${(o.error as Error).message}` };

  it('a file read and a redirected http request return exactly as without it, and every error it threw is handed back', async () => {
    const work = await mkdtemp(path.join(tmpdir(), 'ocifetch-observer-'));
    const server = http.createServer((req, res) => {
      req.resume();
      if (req.url === '/hop') {
        res.writeHead(302, { location: '/land' });
        res.end();
      } else {
        res.writeHead(200, { 'content-type': 'text/plain' });
        res.end('landed');
      }
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    try {
      await writeFile(path.join(work, 'object'), 'file bytes');
      const fileUrl = pathToFileURL(path.join(work, 'object')).href;
      const missingUrl = pathToFileURL(path.join(work, 'missing')).href;
      const hop = `http://127.0.0.1:${(server.address() as AddressInfo).port}/hop`;
      const land = hop.replace(/\/hop$/, '/land');
      const calls: [string, () => Promise<{ status: number; url: string; body: Buffer }>, string[]][] = [
        ['a file read', () => readFileUrl(fileUrl, 1 << 20), [`GET ${fileUrl}`]],
        ['a missing file', () => readFileUrl(missingUrl, 1 << 20), [`GET ${missingUrl}`]],
        ['a redirected request', () => requestBuffered(hop, { maxBytes: 1 << 20, clock }), [`GET ${hop}`, `GET ${land}`]],
        ['a refused connection', () => requestBuffered('http://127.0.0.1:1/refused', { maxBytes: 1 << 20, clock, single: true }), ['GET http://127.0.0.1:1/refused']],
      ];
      for (const [what, call, want] of calls) {
        const without = plain(await call().then((value) => ({ value }), (error: unknown) => ({ error })));
        const observed = await withThrowingObserver(call);
        expect(plain(observed.outcome), `${what}: the outcome changed under a throwing observer`).toEqual(without);
        expect(observed.seen, `${what}: the requests observed`).toEqual(want);
        expect(observed.errors.map((e) => (e as Error).message), `${what}: the errors handed back`).toEqual(want.map((line) => `planted: ${line}`));
      }
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
      await rm(work, { recursive: true, force: true });
    }
  });

  it('watches the channel it is registered for and no other, and ignores what it returns', async () => {
    const work = await mkdtemp(path.join(tmpdir(), 'ocifetch-observer-'));
    try {
      await writeFile(path.join(work, 'object'), 'file bytes');
      const url = pathToFileURL(path.join(work, 'object')).href;
      const seen: string[] = [];
      const other = { ...activeChannel() };
      onRequestForTests(other, { request: (m, u) => seen.push(`other ${m} ${u}`), error: () => {} });
      const own = activeChannel();
      // What the observer returns (here push's new length) is discarded.
      onRequestForTests(own, { request: (m, u) => seen.push(`own ${m} ${u}`), error: () => {} });
      try {
        const res = await readFileUrl(url, 1 << 20);
        expect(res.body.toString('utf8')).toBe('file bytes');
      } finally {
        onRequestForTests(own, undefined);
        onRequestForTests(other, undefined);
      }
      await readFileUrl(url, 1 << 20);
      expect(seen).toEqual([`own GET ${url}`]);
    } finally {
      await rm(work, { recursive: true, force: true });
    }
  });
});

// -------------------------------------------------------------- the known keys

describe('the known keys', () => {
  it('the repository corpora carry no key this runner does not implement', async () => {
    for (const [name, dir] of Object.entries(REPO_CORPORA)) {
      const file = path.join(dir, 'cases.json');
      if (!existsSync(file)) continue;
      expect(corpusKeyProblems(JSON.parse(await readFile(file, 'utf8'))), name).toEqual([]);
    }
  });

  it('names an unknown key at every level the runner reads, and leaves env free', () => {
    const c = {
      id: 'k',
      env: { ANYTHING: '1' },
      setup: { planted_setup: 1 },
      request: { prune: { planted_prune: 1 } },
      expect: {
        requests: { redirects_followed: [{ origin: 'second', path: '/v2/s-k/x', planted_target: 1 }] },
        resolutions: [{ planted_resolution: 1 }],
        prune: { planted_prune_expect: 1 },
        stored_revocations: [{}, { planted_stored: 1 }],
      },
      planted_case: 1,
    };
    expect(corpusKeyProblems({ schema: 1, source: { planted_source: 1 }, cases: [c, { planted_no_id: 1 }], planted_top: 1 })).toEqual([
      'cases.json: unknown field source.planted_source',
      'cases.json: unknown field planted_top',
      'cases.json: case k: unknown field setup.planted_setup',
      'cases.json: case k: unknown field request.prune.planted_prune',
      'cases.json: case k: unknown field expect.requests.redirects_followed[0].planted_target',
      'cases.json: case k: unknown field expect.resolutions[0].planted_resolution',
      'cases.json: case k: unknown field expect.prune.planted_prune_expect',
      'cases.json: case k: unknown field expect.stored_revocations[1].planted_stored',
      'cases.json: case k: unknown field planted_case',
      'cases.json: case #1: unknown field planted_no_id',
    ]);
  });
});

describe('the request patterns', () => {
  const parsed = (p: string) => {
    const r = parseRequestPatterns([p]);
    if (typeof r === 'string') throw new Error(r);
    return r[0]!;
  };

  it('parses each of the four forms and matches as the corpus means it', () => {
    expect(parsed('GET .*/blobs/sha256:ab').matches('GET http://h/v2/s-x/blobs/sha256:abcd')).toBe(true);
    expect(parsed('GET .*/blobs/sha256:ab').matches('HEAD http://h/v2/s-x/blobs/sha256:abcd')).toBe(false);
    expect(parsed('GET .*/manifests/26.8$').matches('GET file:///t/v2/chtypes/v1/manifests/26.8')).toBe(true);
    expect(parsed('GET .*/manifests/26.8$').matches('GET file:///t/v2/chtypes/v1/manifests/26.8.1')).toBe(false);
    // The dot is itself: 26x8 is not 26.8.
    expect(parsed('GET .*/manifests/26.8$').matches('GET http://h/manifests/26x8')).toBe(false);
    expect(parsed('GET .*/manifests/(?!sha256:)').matches('GET http://h/v2/x/manifests/26.8')).toBe(true);
    expect(parsed('GET .*/manifests/(?!sha256:)').matches('GET http://h/v2/x/manifests/sha256:ab')).toBe(false);
    expect(parsed('never-contacted').matches('HEAD http://never-contacted.test/v2/x')).toBe(true);
    expect(parsed('--fp-').matches('GET http://h/manifests/26.8')).toBe(false);
  });

  it('refuses anything else, naming it', () => {
    for (const p of ['GET .*/manifests/(26', 'GET .*$', '', 'GET /v2/x', 'a b', 'GET .*/x?y']) {
      expect(parseRequestPatterns(['--fp-', p])).toBe(`unparseable request pattern ${JSON.stringify(p)}`);
    }
  });
});

describe('the conformance row check', () => {
  const expected: Pair[] = [
    { id: 'a', transport: 'file' },
    { id: 'a', transport: 'http' },
    { id: 'b', transport: 'file' },
  ];

  it('names a missing pair, a row for no pair and a pair with two rows, and nothing when the rows are exactly the pairs', () => {
    expect(checkRows(expected, expected)).toEqual({ missing: [], extra: [], duplicated: [] });
    expect(checkRows(expected, [expected[0]!, expected[2]!])).toEqual({ missing: [expected[1]], extra: [], duplicated: [] });
    expect(checkRows(expected, [...expected, { id: 'c', transport: 'file' }])).toEqual({ missing: [], extra: [{ id: 'c', transport: 'file' }], duplicated: [] });
    expect(checkRows(expected, [...expected, expected[2]!])).toEqual({ missing: [], extra: [], duplicated: [expected[2]] });
    expect(checkRows(expected, [])).toEqual({ missing: expected, extra: [], duplicated: [] });
  });

  it('refuses a corpus that names a pair twice', () => {
    const twice = [{ id: 'a', transports: ['file', 'file'] }] as unknown as readonly ConformanceCase[];
    expect(() => expectedPairs(twice, {})).toThrow('more than once');
  });
});
