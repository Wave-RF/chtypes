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
 * `file` and `http` always, `registry` only where `CHTYPES_V1_REGISTRY_BASE`
 * names a registry. A pair that throws is that pair's FAIL row and the run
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
import { cp, lstat, mkdir, mkdtemp, readdir, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import type { Readable } from 'node:stream';
import { afterAll, describe, expect, it, vi } from 'vitest';
import { withEnvironment } from '../../src/env.js';
import { checkInstalled, ensure, fetchSigned, listTags, resolveInstalled } from '../../src/ocifetch/ensure.js';
import { FIXTURES_REPO_SUFFIX, PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_GOLDENS, RELEASE_KEYS } from '../../src/ocifetch/constants.gen.js';
import { TEST_KEYS } from '../support/fixture-keys.gen.js';
import { ArtifactMissingError, type FetchV1ErrorCode } from '../../src/ocifetch/errors.js';
import { hold } from '../../src/ocifetch/hold.js';
import { readIndexEntries } from '../../src/ocifetch/layout.js';
import { verifyAndInstallFromLocalBlobs } from '../../src/ocifetch/localverify.js';
import { readLock, type LockFile } from '../../src/ocifetch/lock.js';
import { prune, type Superseded } from '../../src/ocifetch/prune.js';
import { resetRevocationMemoForTests } from '../../src/ocifetch/revocation.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import { type Clock, isPlatformKey, type PlatformKey } from '../../src/ocifetch/types.js';
import { channelName, useOwnFingerprintForTests, useFetchV1ForTests, useProdV2ForTests } from '../../src/ocifetch/channel.js';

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
}

const RUNS: readonly Run[] = [
  {
    label: 'v1',
    dir: process.env['CHTYPES_V1_CONFORMANCE'],
    report: process.env['CHTYPES_V1_REPORT'],
    channel: 'v1',
    subroot: '',
    select: undefined,
  },
  {
    label: 'production-v2',
    dir: process.env['CHTYPES_V2_CONFORMANCE'],
    report: process.env['CHTYPES_V2_REPORT'],
    channel: 'v2',
    subroot: 'v2',
    select: useProdV2ForTests,
  },
];
const REGISTRY_BASE = process.env['CHTYPES_V1_REGISTRY_BASE'] === '' ? undefined : process.env['CHTYPES_V1_REGISTRY_BASE'];

// ---------------------------------------------------------------- the shapes

interface CaseFile {
  readonly schema: 1;
  readonly cases: readonly ConformanceCase[];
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
    readonly code: FetchV1ErrorCode | null;
    readonly sleeps: readonly number[];
    readonly warnings: readonly string[];
    readonly requests: { readonly max: number | null; readonly none_matching: readonly string[]; readonly auth_on_second_origin: boolean };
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
 * Starts `scripts/fetch-v1/server.py` for the corpus at `conformanceDir`. A
 * script that is not found, or does not start, is a server that is down with
 * the reason: the run then fails every `http` pair by name, it never leaves
 * one out.
 */
async function startServer(conformanceDir: string): Promise<FixtureServer> {
  const scriptPath = path.resolve(conformanceDir, '..', '..', '..', 'scripts', 'fetch-v1', 'server.py');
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

async function fetchRequestLog(port: number, caseId: string): Promise<readonly RequestLogEntry[]> {
  const res = await fetch(`http://127.0.0.1:${port}/_log/s-${caseId}`);
  if (!res.ok) return [];
  return (await res.json()) as readonly RequestLogEntry[];
}

/**
 * `{base}`/`{base2}` expansion for one case/transport (plan §3.2, guide
 * §10's "{base} per transport"; `{base2}`, http transport only, decided
 * lane 0B 2026-10-02: the same `s-<case-id>/chtypes/v1` suffix as `{base}`,
 * rooted at `server.py`'s SECOND origin — the second port on its own
 * `LISTENING <port> <port2>` line — for a case needing two genuinely
 * independent bases over the same case id, such as a mirror-failover case).
 */
function expandBase(
  template: string,
  transport: Transport,
  serverPort: number | undefined,
  serverPort2: number | undefined,
  caseId: string,
  tree: string,
  conformanceDir: string,
): string {
  if (template.includes('{base2}')) {
    if (transport !== 'http') {
      throw new Error(`chtypes: {base2} is an http-transport-only template, got transport ${transport}`);
    }
    return template.replace('{base2}', `http://127.0.0.1:${serverPort2}/s-${caseId}/chtypes/v1`);
  }
  if (!template.includes('{base}')) return template;
  const base =
    transport === 'file'
      ? `file://${path.resolve(conformanceDir, 'trees', tree, 'v2', 'chtypes', 'v1')}`
      : transport === 'http'
        ? `http://127.0.0.1:${serverPort}/s-${caseId}/chtypes/v1`
        : (REGISTRY_BASE ?? (() => { throw new Error('chtypes: registry transport requested with no CHTYPES_V1_REGISTRY_BASE set'); })());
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
 * `file` and `http` always run. `registry` is opt-in: it runs only where
 * CHTYPES_V1_REGISTRY_BASE names a live repository root (the v1-network and
 * staging jobs set it); everywhere else its pairs are left out, by name.
 */
function notRunFromEnv(): NotRun {
  return REGISTRY_BASE === undefined ? { registry: 'CHTYPES_V1_REGISTRY_BASE is unset' } : {};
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

/** The two points a plant test replaces; absent is the runner's own. */
interface Seams {
  /** Runs one pair and returns its detail, empty for a pass. */
  readonly runOne?: typeof runOne;
  /** Whether a row the run produced is kept. */
  readonly keepRow?: (row: ReportResult) => boolean;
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
    const caseFile = JSON.parse(raw.toString('utf8')) as CaseFile;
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
      const started = await startServer(dir);
      if ('down' in started) serverDown = started.down;
      else {
        server = started;
        live.server = started.proc;
      }
    }

    const exec = seams.runOne ?? runOne;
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
            : exec(c, transport, dir, run.subroot, server?.port, server?.port2).catch(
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

    it('every case in cases.json passes on every transport it lists (file, http, and registry when CHTYPES_V1_REGISTRY_BASE is set)', async () => {
      await runCorpus(run, notRunFromEnv(), live);
    }, 300_000);
  });
}

// ------------------------------------------------------------------ one case

async function runOne(
  c: ConformanceCase,
  transport: Transport,
  conformanceDir: string,
  subroot: string,
  serverPort: number | undefined,
  serverPort2: number | undefined,
): Promise<string> {
  // Every case starts as a new process would: no kept revocation outcome (the
  // cases reuse manifests across cache directories, which one process never
  // sees in use).
  resetRevocationMemoForTests();
  if (transport === 'http' && (serverPort === undefined || serverPort2 === undefined)) return 'http transport with no fixture server';
  const work = await mkdtemp(path.join(tmpdir(), 'ocifetch-v1-case-'));
  try {
    const cacheDir = path.join(work, 'cache');
    await mkdir(cacheDir, { recursive: true });
    // An explicit cache directory is used through the contract's subroot, so
    // that is where a seeded layout lives (none for the v1 contract).
    const layoutDir = subroot === '' ? cacheDir : path.join(cacheDir, subroot);
    await mkdir(layoutDir, { recursive: true });
    if (c.setup.cache !== 'empty') {
      await cp(path.join(conformanceDir, 'layouts', c.setup.cache), layoutDir, { recursive: true });
    }

    const trustedKeys =
      c.request.trust === 'test'
        ? [{ keyid: TEST_KEYS[0]!.keyid, ed25519Hex: TEST_KEYS[0]!.ed25519Hex }]
        : RELEASE_KEYS.map((k) => ({ keyid: k.keyid, ed25519Hex: k.ed25519Hex }));

    // installed.json: pre-install exactly these digests, offline, from local
    // blobs, before the timed part of the case (plan §3.2's `installed.json`
    // convention, guide §10's "Cache fixtures and installed.json").
    const installedPath = path.join(layoutDir, 'installed.json');
    try {
      const raw = JSON.parse(await readFile(installedPath, 'utf8')) as { installed: readonly string[] };
      // Each digest for the platform its own index.json entry names, as Go's
      // pre-install reads it (a prune layout holds builds of two platforms);
      // the request's when the entry names none.
      const indexEntries = await readIndexEntries(layoutDir);
      for (const digest of raw.installed) {
        const named = indexEntries.find((e) => e.digest === digest)?.platform;
        const key = named === undefined ? '' : `${named.os}-${named.architecture}`;
        const platform = isPlatformKey(key) ? key : c.request.platform;
        await verifyAndInstallFromLocalBlobs(layoutDir, layoutDir, digest, platform, trustedKeys);
      }
    } catch {
      // No installed.json for this fixture — nothing to pre-install.
    }

    const systemDirRoots: string[] = [];
    for (const name of c.setup.system_dirs) {
      const sysDir = path.join(work, 'system', name);
      await mkdir(sysDir, { recursive: true });
      await cp(path.join(conformanceDir, 'layouts', name), sysDir, { recursive: true });
      systemDirRoots.push(sysDir);
    }

    const lockPath = path.join(work, 'chtypes.lock');
    if (c.setup.lock !== null) {
      await cp(path.join(conformanceDir, 'locks', 'inputs', `${c.setup.lock}.json`), lockPath);
    }

    const beforeIndexRename = c.setup.before_index_rename_hook === null ? undefined : indexRenameHook(c.setup.before_index_rename_hook, layoutDir);

    const sleeps: number[] = [];
    const bases = c.request.bases.map((b) => expandBase(b, transport, serverPort, serverPort2, c.id, c.tree, conformanceDir));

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
      trustedKeys,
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
    const filesBefore = c.request.prune === null || c.request.prune === undefined ? [] : await layoutFiles(layoutDir);

    // The dev channel's alias step (guide §3), under the case's fixture
    // fingerprint; a null one leaves the v1 contract as it is.
    const restoreAlias = c.request.own_fingerprint === null ? undefined : useOwnFingerprintForTests(c.request.own_fingerprint);
    let resultDetail: string;
    try {
      // Before any other prefix, and before anything reads request.spelling
      // (a prune- case's is the empty string).
      if (c.request.opens !== null && c.request.opens !== undefined) {
        resultDetail = await runOpens(c, baseOptions);
      } else if (c.id.startsWith('resolve-build-')) {
        resultDetail = await runResolveBuilds(c, baseOptions);
      } else if (c.id.startsWith('prune-')) {
        resultDetail = await runPrune(c, baseOptions, layoutDir, filesBefore);
      } else if (c.id.startsWith('goldens-') || c.id.startsWith('fixtures-')) {
        resultDetail = await runGenericFetch(c, bases, baseOptions);
      } else if (c.id.startsWith('list-tags-')) {
        resultDetail = await runListTags(c, baseOptions);
      } else {
        resultDetail = await runEnsure(c, baseOptions, lockPath, conformanceDir);
      }
    } finally {
      restoreAlias?.();
    }
    if (resultDetail !== '') return resultDetail;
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

    if (transport === 'http' && serverPort !== undefined) {
      const logDetail = await checkRequestLog(serverPort, c);
      if (logDetail !== '') return logDetail;
    }

    return '';
  } finally {
    await rm(work, { recursive: true, force: true }).catch(() => {});
  }
}

type EnsureOptions = Parameters<typeof ensure>[1];

async function runEnsure(c: ConformanceCase, baseOptions: EnsureOptions, lockPath: string, conformanceDir: string): Promise<string> {
  try {
    let resolved: Awaited<ReturnType<typeof ensure>>;
    if (c.id.startsWith('resolve-installed-')) {
      // The cache-only seam entry (guide §10): a miss is reported as
      // CHTYPES_ARTIFACT_MISSING, the code --offline gives.
      const found = await resolveInstalled(c.request.spelling, c.request.platform as PlatformKey, baseOptions);
      if (found === undefined) throw new ArtifactMissingError(`chtypes: no installed artifact satisfies ${c.request.spelling}`);
      resolved = found;
    } else {
      resolved = await ensure(c.request.spelling, {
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
    if (c.expect.library_sha256 !== null && resolved.predicate.library_sha256 !== c.expect.library_sha256) {
      return `library_sha256 ${resolved.predicate.library_sha256} != expected ${c.expect.library_sha256}`;
    }
    for (const w of c.expect.warnings) {
      if (!resolved.warnings.some((have) => have.includes(w))) {
        return `expected a warning containing ${JSON.stringify(w)}, got [${resolved.warnings.join(' | ')}]`;
      }
    }
    if (c.expect.warnings_max !== null && c.expect.warnings_max !== undefined && resolved.warnings.length > c.expect.warnings_max) {
      return `${resolved.warnings.length} warnings, want at most ${c.expect.warnings_max}: [${resolved.warnings.join(' | ')}]`;
    }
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
    if (c.expect.ok) return `unexpected throw: ${err instanceof Error ? err.message : String(err)}`;
    const code = (err as { code?: string }).code;
    if (c.expect.code !== null && code !== c.expect.code) {
      return `code ${code} != expected ${c.expect.code} (${err instanceof Error ? err.message : String(err)})`;
    }
    return messageDetail(c, err);
  }
}

/**
 * A case with `request.opens` (guide §10, "The registry-open driver"): the two
 * calls a registry makes before it loads a build, `resolveInstalled` then
 * `checkInstalled`, that many times in one process, nothing loaded. The last open
 * is judged; every open's warnings are counted. A miss is
 * `CHTYPES_ARTIFACT_MISSING`.
 */
async function runOpens(c: ConformanceCase, baseOptions: EnsureOptions): Promise<string> {
  const warnings: string[] = [];
  let last: Awaited<ReturnType<typeof resolveInstalled>>;
  let failure: unknown;
  for (let i = 0; i < (c.request.opens ?? 0); i++) {
    last = undefined;
    failure = undefined;
    const found = await resolveInstalled(c.request.spelling, c.request.platform as PlatformKey, baseOptions);
    if (found === undefined) {
      failure = new ArtifactMissingError(`chtypes: no installed artifact satisfies ${c.request.spelling}`);
      continue;
    }
    warnings.push(...found.warnings);
    const checked = await checkInstalled(found, baseOptions);
    warnings.push(...checked.warnings);
    if (checked.error !== undefined) failure = checked.error;
    else last = found;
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
      if (c.expect.library_sha256 !== null && last.predicate.library_sha256 !== c.expect.library_sha256) {
        return `library_sha256 ${last.predicate.library_sha256} != expected ${c.expect.library_sha256}`;
      }
    }
  }
  for (const w of c.expect.warnings) {
    if (!warnings.some((have) => have.includes(w))) return `expected a warning containing ${JSON.stringify(w)}, got [${warnings.join(' | ')}]`;
  }
  if (c.expect.warnings_max !== null && c.expect.warnings_max !== undefined && warnings.length > c.expect.warnings_max) {
    return `${warnings.length} warnings, want at most ${c.expect.warnings_max}: [${warnings.join(' | ')}]`;
  }
  return '';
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
    for (const w of c.expect.warnings) {
      if (!warnings.some((have) => have.includes(w))) {
        return `expected a warning containing ${JSON.stringify(w)}, got [${warnings.join(' | ')}]`;
      }
    }
    return '';
  } catch (err) {
    if (c.expect.ok) return `unexpected throw: ${err instanceof Error ? err.message : String(err)}`;
    const code = (err as { code?: string }).code;
    if (c.expect.code !== null && code !== c.expect.code) {
      return `code ${code} != expected ${c.expect.code} (${err instanceof Error ? err.message : String(err)})`;
    }
    return messageDetail(c, err);
  }
}

/** A `prune-` case (guide §10): the prune's report, then the layout it left. */
async function runPrune(c: ConformanceCase, baseOptions: EnsureOptions, layoutDir: string, filesBefore: readonly string[]): Promise<string> {
  const request = c.request.prune;
  if (request === null || request === undefined) return 'a prune- case with no request.prune';
  try {
    const pruned = await prune(baseOptions ?? {}, { line: request.line ?? '', keep: request.keep, dryRun: request.dry_run });
    if (!c.expect.ok) return `expected failure (code ${c.expect.code}), got ok with ${pruned.length} build(s) reported`;
    if (c.expect.prune !== null && c.expect.prune !== undefined) return await checkPrune(c.expect.prune, pruned, layoutDir, filesBefore);
    return '';
  } catch (err) {
    if (c.expect.ok) return `unexpected throw: ${err instanceof Error ? err.message : String(err)}`;
    const code = (err as { code?: string }).code;
    if (c.expect.code !== null && code !== c.expect.code) {
      return `code ${code} != expected ${c.expect.code} (${err instanceof Error ? err.message : String(err)})`;
    }
    return messageDetail(c, err);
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
    return '';
  } catch (err) {
    if (c.expect.ok) return `unexpected throw: ${err instanceof Error ? err.message : String(err)}`;
    const code = (err as { code?: string }).code;
    if (c.expect.code !== null && code !== c.expect.code) {
      return `code ${code} != expected ${c.expect.code} (${err instanceof Error ? err.message : String(err)})`;
    }
    return messageDetail(c, err);
  }
}

async function runGenericFetch(c: ConformanceCase, bases: readonly string[], baseOptions: EnsureOptions): Promise<string> {
  const isGoldens = c.id.startsWith('goldens-');
  const repository = isGoldens ? bases[0]! : `${bases[0]}${FIXTURES_REPO_SUFFIX}`;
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
    return '';
  } catch (err) {
    if (c.expect.ok) return `unexpected throw: ${err instanceof Error ? err.message : String(err)}`;
    const code = (err as { code?: string }).code;
    if (c.expect.code !== null && code !== c.expect.code) {
      return `code ${code} != expected ${c.expect.code} (${err instanceof Error ? err.message : String(err)})`;
    }
    return messageDetail(c, err);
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

async function checkRequestLog(serverPort: number, c: ConformanceCase): Promise<string> {
  const log = await fetchRequestLog(serverPort, c.id);
  if (c.expect.requests.max !== null && log.length > c.expect.requests.max) {
    return `${log.length} requests were made, expected at most ${c.expect.requests.max}`;
  }
  for (const pattern of c.expect.requests.none_matching) {
    const re = new RegExp(pattern);
    for (const entry of log) {
      const line = `${entry.method} ${entry.path}`;
      if (re.test(line)) return `request ${JSON.stringify(line)} matched the forbidden pattern ${JSON.stringify(pattern)}`;
    }
  }
  const secondOriginAuthed = log.some((e) => e.origin === 'second' && e.headers['authorization'] !== undefined);
  if (c.expect.requests.auth_on_second_origin !== secondOriginAuthed) {
    return `auth_on_second_origin: expected ${c.expect.requests.auth_on_second_origin}, got ${secondOriginAuthed}`;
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
const corpusPresent = existsSync(path.join(REPO_CORPUS, 'cases.json'));
if (!corpusPresent) {
  console.error(`SKIP: the fetch-v1 corpus is absent (${REPO_CORPUS}); the conformance runner's plants did not run`);
}
const NOT_SELECTED = 'not selected by this test';
const PLANT_CASES = 26;

/**
 * The corpus's first `PLANT_CASES` cases, as a corpus of their own somewhere
 * else: that many cases in `cases.json`, and every other entry of the
 * repository's corpus linked beside it. The fixture server's script is found
 * from the corpus, so from here there is none to find.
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
      await runCorpus({ label: 'v1', dir, report, channel: 'v1', subroot: '', select: undefined }, notRun, {}, seams);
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

  it('a corpus the fixture server cannot be found from fails every http pair by name, and leaves none out', async () => {
    let down = false;
    const run = await plantedRun({}, { registry: NOT_SELECTED }, async (dir) => {
      const server = await startServer(dir);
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
