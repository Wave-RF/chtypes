/**
 * What a printed public object shows (`docs/guides/fetch-v1.md` §8, "What a
 * printed object shows"): each row of `printed_objects` in the shared table, on
 * every object of this package that a call's options can reach, in every way
 * TypeScript prints one. The options object that the caller wrote is the
 * caller's own, and not among them.
 */

import { Console } from 'node:console';
import { readFileSync } from 'node:fs';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer, get, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { Writable } from 'node:stream';
import { inspect } from 'node:util';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as chtypes from '../src/index.js';
import type { FetchOptions, Resolved } from '../src/index.js';
import type { LoadedImage } from '../src/abi2/index.js';
import { hostPlatformKey } from '../src/ocifetch/index.js';
import type { PlatformKey } from '../src/ocifetch/types.js';
import { resetRevocationMemoForTests, useProdV2ForTests } from './support/active.js';
import { FakeRegistry, install, newBuild, newSigner } from './support/trust-fixtures.js';
import { answerRequests } from './support/wire.js';

// A registry's own requests wait by the retry table; here a wait is over at once.
vi.mock('../src/ocifetch/types.js', async (original) => ({
  ...(await original<object>()),
  realClock: () => ({ now: () => Date.now(), sleep: async () => {} }),
}));

interface Row {
  readonly name: string;
  readonly token?: string;
  readonly anonymous_token?: string;
  readonly base?: string;
  readonly printed?: string;
  readonly same_as?: string;
  readonly hidden: readonly string[];
}
const table = JSON.parse(readFileSync(new URL('../../tests/fixtures/redirect-rules/cases.json', import.meta.url), 'utf8')) as {
  readonly printed_objects: readonly Row[];
  readonly printing_ways: readonly { readonly name: string; readonly language: string; readonly way: string; readonly of: readonly string[] }[];
};

/** The ways of the table by their `way`, and what each prints an object as. One that is missing here fails the test. */
const WAYS: Readonly<Record<string, (x: unknown) => string>> = {
  'util.inspect(x, { depth: Infinity, showHidden: true })': (x) => inspect(x, { depth: Number.POSITIVE_INFINITY, showHidden: true }),
  'console.log(x)': (x) => {
    let out = '';
    const stream = new Writable({
      write: (chunk, _encoding, done) => {
        out += String(chunk);
        done();
      },
    });
    new Console({ stdout: stream }).log(x);
    return out;
  },
  'String(x)': String,
  'JSON.stringify(x)': (x) => String(JSON.stringify(x)),
};
const AS: Readonly<Record<string, (x: unknown) => unknown>> = { value: (x) => x, property: (x) => ({ member: x }), 'array element': (x) => [x] };
const OURS = table.printing_ways.filter((w) => w.language === 'typescript');

/** Every text that `x` is printed as. */
function printed(x: unknown): string[] {
  return OURS.flatMap(({ way, of }) =>
    of.map((as) => {
      if (WAYS[way] === undefined || AS[as] === undefined) throw new Error(`this test does not know how to print ${way} of ${as}`);
      return WAYS[way](AS[as](x));
    }),
  );
}

const HOST = hostPlatformKey(process.platform, process.arch) as PlatformKey;
const trusted = newSigner();
const BUILD = newBuild('26.8.1.1', '20260801.000001', { platform: HOST });
const REVOKED = newBuild('26.7.1.1', '20260801.000002', { platform: HOST });
const UNSIGNED = newBuild('26.6.1.1', '20260801.000003', { platform: HOST });

/** The classes a call's options reach, each of which the calls below make. */
const REACHED = [
  'ArtifactCorruptError',
  'ArtifactIncompatibleError',
  'ArtifactMissingError',
  'ArtifactPinnedError',
  'ArtifactRevokedError',
  'ArtifactUnpublishedError',
  'ArtifactUntrustedError',
  'CacheUnusableError',
  'Library',
  'Registry',
  'SourceForbiddenError',
  'SourceIncompatibleError',
  'SourceRetiredError',
  'SourceUnauthorizedError',
  'SourceUnreachableError',
  'UsageError',
];
/** The rest: base classes, and what a loaded library makes from a schema or a body, which no fetch option reaches. */
const NOT_REACHED = ['ArtifactError', 'Block', 'CallCanceledError', 'CallError', 'ChtypesError', 'ErrorCodeTable', 'Filter', 'InternalError', 'Schema', 'SchemaError', 'Server', 'UnsupportedError'];

let tmp: string;
let registry: FakeRegistry;
let restore: () => void;
let wire: ReturnType<typeof answerRequests> | undefined;
let login: Server | undefined;

beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  for (const name of ['HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'CHTYPES_ARTIFACTS_URL', 'CHTYPES_DOWNLOAD_TOKEN', 'CHTYPES_TRUSTED_KEYS', 'CHTYPES_ALLOW_UNSIGNED', 'CHTYPES_OFFLINE', 'CHTYPES_CACHE', 'CHTYPES_CACHE_STRICT', 'CHTYPES_TARGET']) vi.stubEnv(name, undefined);
  tmp = await mkdtemp(path.join(os.tmpdir(), 'printed-'));
  registry = await FakeRegistry.start();
  registry.publish('26.8', BUILD);
  registry.sign(BUILD, trusted);
  registry.publish('26.7', REVOKED);
  registry.sign(REVOKED, trusted);
  registry.revoke(REVOKED, trusted);
  registry.publish('26.6', UNSIGNED);
  registry.publish('26.5', newBuild('26.5.1.1', '1', { platform: HOST === 'linux-amd64' ? 'linux-arm64' : 'linux-amd64' }));
  registry.answer('manifests/26.4', 403);
  registry.answer('manifests/26.3', 401);
  registry.answer('manifests/26.2', 410, '{"errors":[{"message":"retired"}]}');
  registry.answer('manifests/26.1', 503);
  registry.answer('manifests/25.9', 200, '{');
});

afterEach(async () => {
  wire?.restore();
  wire = undefined;
  restore();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  await registry.stop();
  const server = login;
  login = undefined;
  if (server !== undefined) {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
  await rm(tmp, { recursive: true, force: true });
});

/** A login server in front of `registry`, which gives `token` to anybody who asks and wants it for everything else. */
async function behindLogin(token: string): Promise<{ readonly base: string; readonly used: () => number }> {
  let used = 0;
  const server = createServer((req, res) => {
    if (req.url === '/token') return void res.end(JSON.stringify({ token }));
    if (req.headers.authorization !== `Bearer ${token}`) {
      return void res.writeHead(401, { 'www-authenticate': `Bearer realm="http://${req.headers.host}/token"` }).end();
    }
    used += 1;
    get(new URL(req.url ?? '', registry.base), (answer) => {
      res.writeHead(answer.statusCode ?? 500);
      answer.pipe(res);
    });
  });
  login = server;
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  return { base: `http://127.0.0.1:${(server.address() as AddressInfo).port}/chtypes/v2`, used: () => used };
}

/** Every public object that calls with `options` make, a caught error's cause and what is written on stderr included. */
async function objects(options: FetchOptions): Promise<unknown[]> {
  const out: unknown[] = [];
  const stderr = vi.spyOn(process.stderr, 'write').mockImplementation((text) => out.push(String(text)) > 0);
  const note = async (call: () => unknown): Promise<unknown> => {
    try {
      const made = call();
      out.push(made); // a promise, before it is settled
      const got = await made;
      out.push(got);
      return got;
    } catch (err) {
      for (let e: unknown = err; e !== undefined; e = (e as Error).cause) out.push(e, (e as Error).stack);
      return undefined;
    }
  };
  const all: FetchOptions = { trustedKeys: [trusted.key.publicKeyHex], cacheDir: path.join(tmp, 'cache'), systemDirs: [], ...options };
  try {
    await note(() => chtypes.cacheRoot(all));
    await note(() => chtypes.searchDirs(all));
    const opened = (await note(() => chtypes.Registry.open({ fetch: all, autofetch: true }))) as chtypes.Registry | undefined;
    for (const request of ['26.8', '26.7', '26.6', '26.5', '26.4', '26.3', '26.2', '26.1', '25.9', 'v1']) {
      const got = (await note(() => opened?.fetch(request))) as Resolved | undefined;
      if (got !== undefined) out.push(got.warnings, got.source, new chtypes.Library({} as LoadedImage, got));
    }
    await note(() => opened?.for('26.8')); // what is installed is no library
    await note(() => opened?.installed());
    await note(() => opened?.libraries());
    out.push(opened);
    for (const more of [{ offline: true, cacheDir: path.join(tmp, 'empty') }, { frozen: true, lockPath: path.join(tmp, 'none.lock') }, { allowUnsigned: true }, { strictCache: true, cacheDir: path.join(tmp, 'file') }]) {
      const other = (await note(() => chtypes.Registry.open({ fetch: { ...all, ...more } }))) as chtypes.Registry | undefined;
      await note(() => other?.fetch('26.6'));
      await note(() => other?.installed());
    }
    await note(() => chtypes.Registry.open({ fetch: all, preload: ['26.8'] }));
  } finally {
    stderr.mockRestore();
  }
  return out;
}

const classesOf = (made: readonly unknown[]): string[] => [...new Set(made.filter((x) => x !== null && typeof x === 'object').map((x) => (x as object).constructor.name))];
const isClass = (x: unknown): boolean => typeof x === 'function' && /^class\b/.test(Function.prototype.toString.call(x));

/** The texts of `made`, with what differs from run to run taken out. */
const texts = (made: readonly unknown[], base: string): string[] => made.flatMap(printed).map((t) => t.replaceAll(new URL(base).host, 'HOST').replaceAll(tmp, 'TMP'));

function expectHidden(all: readonly string[], row: Row): void {
  expect(all.length).toBeGreaterThan(100);
  for (const hidden of row.hidden) for (const text of all) if (text.includes(hidden)) throw new Error(`${row.name}: ${hidden} is in ${text.slice(0, 2000)}`);
}

describe('a printed public object', () => {
  it('is printed in each way the table has for this language', () => {
    expect(OURS.map((w) => w.way).sort()).toEqual(Object.keys(WAYS).sort());
    for (const { of } of OURS) expect([...of].sort()).toEqual(Object.keys(AS).sort());
  });

  it('is of a class named here, every exported one', () => {
    const exported = Object.entries(chtypes).filter(([, x]) => isClass(x)).map(([name]) => name);
    expect(exported.sort()).toEqual([...REACHED, ...NOT_REACHED].sort());
  });

  const row = (name: string): Row => table.printed_objects.find((r) => r.name === name)!;
  const tokens = table.printed_objects.filter((r) => r.token !== undefined);
  /** What a call with this row's token prints, given as `how` says. */
  async function withToken(r: Row, how: string): Promise<string[]> {
    await writeFile(path.join(tmp, 'file'), '');
    if (how === 'variable') vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', r.token);
    const made = await objects({ bases: [registry.base], ...(how === 'option' ? { token: r.token } : {}) });
    const classes = classesOf(made);
    for (const name of REACHED.filter((n) => n !== 'SourceIncompatibleError')) expect(classes, 'the calls make one of each').toContain(name);
    return texts(made, registry.base);
  }

  describe.each(['option', 'variable'])('shows no download token given as the %s', (how) => {
    it.each(tokens)('$name', async (r) => {
      const each: string[][] = [];
      for (const one of r.same_as === undefined ? [r] : [r, row(r.same_as)]) {
        each.push(await withToken(one, how));
        await rm(tmp, { recursive: true });
        tmp = await mkdtemp(path.join(os.tmpdir(), 'printed-'));
        resetRevocationMemoForTests();
      }
      expectHidden(each[0]!, r);
      if (each.length === 2) expect(each[0]).toEqual(each[1]);
    });
  });

  it.each(table.printed_objects.filter((r) => r.anonymous_token !== undefined))('shows no token of a login server: $name', async (r) => {
    await writeFile(path.join(tmp, 'file'), '');
    const { base, used } = await behindLogin(r.anonymous_token!);
    const made = await objects({ bases: [base] });
    expect(used()).toBeGreaterThan(0);
    expect(classesOf(made)).toContain('Library');
    expectHidden(texts(made, base), r);
  });

  describe.each(['option', 'variable'])('shows of a base given as the %s its scheme, host and path, or nothing', (how) => {
    const given = (base: string): FetchOptions => {
      if (how === 'variable') vi.stubEnv('CHTYPES_ARTIFACTS_URL', base);
      return how === 'option' ? { bases: [base] } : {};
    };

    it.each(table.printed_objects.filter((r) => r.base !== undefined))('$name', async (r) => {
      await writeFile(path.join(tmp, 'file'), '');
      wire = answerRequests(() => ({ status: 403 }));
      const refused = await objects(given(r.base!));
      wire.restore();
      expectHidden(texts(refused, r.base!.startsWith('https:') ? r.base! : registry.base), r);
      const said = refused.filter((x) => x instanceof chtypes.ArtifactError);
      expect(said).not.toEqual([]);
      // One with a query or a fragment is malformed, and nothing of it is shown.
      const shown = /^https:\/\/[^@]*[?#]/.test(r.base!) ? '(not shown)' : r.printed;
      for (const e of said) {
        expect(e).toBeInstanceOf(chtypes.SourceIncompatibleError);
        expect(e.message).toContain(`the base ${shown} `);
      }
      expect(wire.sent).toEqual([]);
    });
  });
});

it('an installed build and its listing name the cache, not the base', async () => {
  await install(path.join(tmp, 'cache', 'v2'), BUILD, { signedBy: trusted });
  const made = await chtypes.Registry.open({ fetch: { cacheDir: path.join(tmp, 'cache'), systemDirs: [], trustedKeys: [trusted.key.publicKeyHex], bases: [registry.base] } });
  expect((await made.installed()).map((r) => r.source)).toEqual(['cache']);
});
