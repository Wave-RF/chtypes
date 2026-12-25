/**
 * Checked names (`docs/guides/fetch-v1.md` §3): the shared table
 * (`tests/fixtures/checked-names/cases.json`) on the one function of each kind,
 * and the ways in that no shared case reaches. The registry is this file's own,
 * on loopback.
 */

import { existsSync, readFileSync } from 'node:fs';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { runCli } from '../../src/cli.js';
import { withEnvironment } from '../../src/env.js';
import { isPlatformName, isRepositoryName, isTag, readAddress, SpellingRefusedError } from '../../src/ocifetch/checked.js';
import { PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_GOLDENS } from '../../src/ocifetch/constants.gen.js';
import { ensure, fetchSigned, listTags, resolveInstalled } from '../../src/ocifetch/ensure.js';
import { FetchV1Error } from '../../src/ocifetch/errors.js';
import { isDigest } from '../../src/ocifetch/printed.js';
import { nextHop, parseHttpAddress, realmAddress } from '../../src/ocifetch/redirect.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import type { FetchV1Options, PlatformKey } from '../../src/ocifetch/types.js';
import { resetRevocationMemoForTests, useProdV2ForTests } from '../support/active.js';
import { FakeRegistry, newBuild, newObject, newSigner, noWait, PLATFORM, preseed } from '../support/trust-fixtures.js';

interface Row {
  readonly id: string;
  readonly text: string;
  readonly repeat?: number;
  readonly allowed: boolean;
  readonly unreachable?: boolean;
}

it('checked names table', () => {
  const table = JSON.parse(readFileSync(new URL('../../../tests/fixtures/checked-names/cases.json', import.meta.url), 'utf8')) as Record<string, readonly Row[]>;
  const checks: Readonly<Record<string, (text: string) => boolean>> = {
    tags: isTag,
    digests: isDigest,
    platforms: isPlatformName,
    repositories: isRepositoryName,
    addresses: (text) => typeof readAddress(text) !== 'string',
  };
  expect(Object.keys(table).filter((key) => Array.isArray(table[key])).sort()).toEqual(Object.keys(checks).sort());
  let read = 0;
  const wrong: string[] = [];
  for (const [list, check] of Object.entries(checks)) {
    const rows = table[list]!;
    expect(rows.length, list).toBeGreaterThan(0);
    for (const row of rows) {
      const { id, text: once, repeat = 1, allowed, unreachable = false, ...more } = row;
      expect(more, `${list}/${id}`).toEqual({});
      const text = once.repeat(repeat);
      read += 1;
      if (check(text) !== allowed) wrong.push(`${list}/${id}`);
      const address = list === 'addresses' ? readAddress(text) : undefined;
      if (typeof address === 'object' && address.portUsable === unreachable) wrong.push(`${list}/${id} portUsable`);
    }
  }
  expect(wrong, wrong.join(' ')).toEqual([]);
  console.log(`checked-names: ${read} rows read`);
});

const trusted = newSigner();
const BUILD = newBuild('26.8.1.1', '20260801.000001');
let tmp: string;
let registry: FakeRegistry;
let restore: () => void;

beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  for (const name of ['HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy', 'ALL_PROXY', 'all_proxy', 'NO_PROXY', 'no_proxy']) vi.stubEnv(name, undefined);
  tmp = await mkdtemp(path.join(os.tmpdir(), 'checked-'));
  registry = await FakeRegistry.start();
  registry.publish('26.8', BUILD);
  registry.sign(BUILD, trusted);
});
afterEach(async () => {
  restore();
  vi.unstubAllEnvs();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

const cacheDir = (): string => path.join(tmp, 'cache');
const options = (extra: FetchV1Options = {}): FetchV1Options => ({ bases: [registry.base], cacheDir: cacheDir(), systemDirs: [], trustedKeys: [trusted.key], platform: PLATFORM, clock: noWait, ...extra });
const failure = (call: Promise<unknown>): Promise<unknown> =>
  call.then(
    () => new Error('it did not fail'),
    (err: unknown) => err,
  );
/** Nothing was asked and nothing was made. */
function untouched(): void {
  expect(registry.requests).toEqual([]);
  expect(existsSync(cacheDir())).toBe(false);
}

// Node 22's `URL` refuses such a label and Node 24's takes it. Where it is
// refused the address is malformed, and where it is taken it is a name like another.
describe.each(['xn--a.test', 'xn--99999999.test', 'xn--a-ecp.test', 'xn--zzzzzzzz.test', 'xn--xn--4ca.test'])('an xn-- label that stands for no name: %s', (host) => {
  const base = `https://${host}/r`;
  const taken = URL.canParse(base);
  const from = parseHttpAddress('https://a.test/x');
  if (typeof from === 'string') throw new Error(from);

  it(`${taken ? 'does not resolve' : 'makes a base malformed'}, and no error of the URL parser leaves a call`, async () => {
    for (const call of [
      () => ensure('26.8', options({ bases: [base] })),
      () => resolveBuilds('26.8', options({ bases: [base] })),
      () => listTags(options({ bases: [base] })),
      () => fetchSigned(base, BUILD.manifest.digest, PREDICATE_TYPE_FIXTURES, options()),
    ]) {
      const err = await failure(call());
      expect(err).toBeInstanceOf(FetchV1Error);
      expect(err).toMatchObject(taken ? { code: 'CHTYPES_SOURCE_UNREACHABLE' } : { code: 'CHTYPES_SOURCE_INCOMPATIBLE', message: 'chtypes: the base (not shown) is malformed' });
    }
    expect(registry.requests).toEqual([]);
  });

  it.skipIf(taken)('makes a base malformed offline and beside a good one too', async () => {
    for (const call of [
      () => ensure('26.8', options({ bases: [base], offline: true })),
      () => ensure('26.8', options({ bases: [registry.base, base] })),
      () => resolveInstalled('26.8', PLATFORM, options({ bases: [base] })),
    ]) {
      expect(await failure(call())).toMatchObject({ code: 'CHTYPES_SOURCE_INCOMPATIBLE', message: 'chtypes: the base (not shown) is malformed' });
    }
    untouched();
  });

  it(`is ${taken ? 'a name' : 'none'} for a redirect's target and a realm`, () => {
    const expected = taken ? expect.objectContaining({ host, written: host }) : 'it is not a URL this package reads';
    expect(nextHop(from, [`https://${host}/x`])).toEqual(expected);
    expect(realmAddress(from, `https://${host}/token`)).toEqual(expected);
  });
});

describe('a host longer than any name service takes', () => {
  it.each([254, 1000, 60_000])('is well formed and does not resolve, and the next base is asked: %i characters', async (length) => {
    const host = 'a.'.repeat(length / 2 - 1).concat('bc');
    expect(host).toHaveLength(length);
    const alone = await failure(ensure('26.8', options({ bases: [`http://${host}/r`] })));
    expect(alone).toBeInstanceOf(FetchV1Error);
    expect(alone).toMatchObject({ code: 'CHTYPES_SOURCE_UNREACHABLE' });
    expect((await ensure('26.8', options({ bases: [`http://${host}/r`, registry.base] }))).version).toBe(BUILD.version);
  });
});

describe('a base whose port cannot be used', () => {
  it.each(['0', '', '65536', '99999', '000080', '80a', '+80'])('is passed over at once for the next one: %j', async (port) => {
    // The real clock: a wait of the retry table would be 4 s at least.
    const { clock: _none, ...real } = options({ bases: [`http://127.0.0.1:${port}/r`, registry.base] });
    const began = performance.now();
    expect((await ensure('26.8', real)).version).toBe(BUILD.version);
    const took = performance.now() - began;
    console.log(`bad port ${JSON.stringify(port)}, then a good address: ${took.toFixed(0)} ms`);
    expect(took).toBeLessThan(2000);
  });

  it('is a source that cannot be reached when it is the only one, asked once, and is not shown', async () => {
    const { clock: _none, ...real } = options({ bases: ['http://zz-host.test:zz-word/zz-path'] });
    const began = performance.now();
    for (const call of [() => ensure('26.8', real), () => resolveBuilds('26.8', real), () => listTags(real)]) {
      const err = (await failure(call())) as FetchV1Error;
      expect(err.code).toBe('CHTYPES_SOURCE_UNREACHABLE');
      expect(err.message).toContain('http://(unreadable host)');
      expect(err.message).not.toContain('zz-');
    }
    expect(performance.now() - began).toBeLessThan(2000);
  });

  it('is no answer, so a host beside it that does not resolve yet is still waited for', async () => {
    const sleeps: number[] = [];
    let now = 0;
    const clock = {
      now: () => now,
      sleep: async (s: number) => {
        now += s * 1000;
        sleeps.push(s);
      },
    };
    const err = await failure(listTags(options({ bases: ['http://127.0.0.1:0/r', `http://${'a'.repeat(63)}.${'b.'.repeat(120)}test/r`], clock })));
    expect(err).toMatchObject({ code: 'CHTYPES_SOURCE_UNREACHABLE' });
    expect(sleeps.length).toBeGreaterThan(0);
  });
});

describe('what the caller asked for', () => {
  const TAGS = ['', '26.8\n', ' 26.8', '../26.8', '26.8/x', '26.8?x', `sha256:${'a'.repeat(64)}`, 'v26.8', '26.8-lts'];
  const PLATFORMS = ['', 'linux', 'linux-amd64\n', '../linux-amd64', 'Linux-amd64', 'linux-amd64-', 'linux-riscv64'];

  it('is refused before the bases, the lock and the cache are looked at', async () => {
    const more = { bases: ['https://a..test/r'], lockPath: path.join(tmp, 'none.lock') };
    for (const tag of TAGS) {
      for (const extra of [{}, { offline: true }, { frozen: true }, { update: true }]) expect(await failure(ensure(tag, options({ ...more, ...extra }))), tag).toBeInstanceOf(SpellingRefusedError);
      expect(await failure(resolveInstalled(tag, PLATFORM, options(more))), tag).toBeInstanceOf(SpellingRefusedError);
      expect(await failure(resolveBuilds(tag, options(more))), tag).toBeInstanceOf(SpellingRefusedError);
    }
    for (const name of PLATFORMS) {
      const platform = name as PlatformKey;
      for (const extra of [{}, { offline: true }, { frozen: true }]) expect(await failure(ensure('26.8', options({ ...more, ...extra, platform }))), name).toBeInstanceOf(SpellingRefusedError);
      expect(await failure(resolveInstalled('26.8', platform, options(more))), name).toBeInstanceOf(SpellingRefusedError);
    }
    untouched();
  });

  it('shows a name that is no line of text by its length and hash alone', async () => {
    const err = (await failure(ensure('26.8\u001b[31m\u202e', options()))) as Error;
    expect(err.message).toMatch(/^chtypes: \([0-9]+ bytes, sha256 [0-9a-f]{16}\) is not a version/);
  });

  it('is refused in CHTYPES_TARGET as an asked platform is, with nothing asked or made', async () => {
    vi.stubEnv('CHTYPES_ARTIFACTS_URL', registry.base);
    vi.stubEnv('CHTYPES_CACHE', cacheDir());
    for (const name of PLATFORMS.filter((n) => n !== '')) {
      vi.stubEnv('CHTYPES_TARGET', name);
      expect(() => withEnvironment({}), name).toThrow(expect.objectContaining({ name: 'UsageError' }));
      expect((await cli('fetch', '26.8')).code, name).toBe(2);
    }
    untouched();
  });
});

describe('a signed fetch', () => {
  it.each(['26.8', '', 'sha256:abc', 'a'.repeat(64), `sha256:${'A'.repeat(64)}`, `sha256:${'a'.repeat(64)}\n`, `sha512:${'a'.repeat(128)}`])('takes a digest and no other reference: %j', async (ref) => {
    for (const type of [PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_GOLDENS]) expect(await failure(fetchSigned(registry.base, ref, type, options()))).toBeInstanceOf(SpellingRefusedError);
    untouched();
  });

  it.each(['https://a.test', 'https://a.test/R', 'https://a.test/a/../r', 'https://a.test/r?x', 'https://a..test/r', 'file://', 'file:///srv/%2e%2e/r', '/r'])('refuses a repository that is no registry address: %j', async (repository) => {
    for (const type of [PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_GOLDENS]) {
      expect(await failure(fetchSigned(repository, BUILD.manifest.digest, type, options()))).toMatchObject({ code: 'CHTYPES_SOURCE_INCOMPATIBLE' });
    }
    expect(await failure(fetchSigned([registry.base, repository], BUILD.manifest.digest, PREDICATE_TYPE_FIXTURES, options()))).toMatchObject({ code: 'CHTYPES_SOURCE_INCOMPATIBLE' });
    untouched();
  });

  it('asks a repository by the address that was checked, a "/" at its end and capitals in its scheme left out', async () => {
    const object = newObject('an object');
    registry.serve(object);
    registry.signObject(object, trusted);
    const got = await fetchSigned(`${registry.base.replace('http', 'HTTP')}///`, object.manifest.digest, PREDICATE_TYPE_FIXTURES, options());
    expect((await readFile(got.path)).toString()).toBe('an object');
  });
});

describe('a lock that is refused', () => {
  it.each([{ frozen: true }, { update: true }, { lockWrite: true }])('is read before anything is asked or made: %j', async (extra) => {
    const lockPath = path.join(tmp, 'chtypes.lock');
    const pin = { version: BUILD.version, build: BUILD.build, manifest: BUILD.manifest.digest, layer: BUILD.layer.digest, bundle: 'a'.repeat(64) };
    await writeFile(lockPath, JSON.stringify({ schema: 3, abi: 2, platforms: [PLATFORM], requests: { '26.3': { [PLATFORM]: pin } } }));
    const err = (await failure(ensure('26.8', options({ ...extra, lockPath })))) as FetchV1Error;
    expect(err.code).toBe('CHTYPES_ARTIFACT_PINNED');
    expect(err.message).toContain(`26.3/${PLATFORM}`);
    untouched();
  });
});

it('an entry of index.json whose digest is none is absent, and the others are read', async () => {
  const root = path.join(cacheDir(), 'v2');
  await preseed(root, BUILD, trusted);
  const index = path.join(root, 'index.json');
  const doc = JSON.parse(await readFile(index, 'utf8')) as { manifests: unknown[] };
  const bad = [null, 'x', {}, { digest: 7 }, { digest: '../../x', platform: { os: 'linux', architecture: 'amd64' } }, { digest: `sha256:${'A'.repeat(64)}`, platform: null }];
  await writeFile(index, JSON.stringify({ ...doc, manifests: [...bad, ...doc.manifests] }));
  expect((await resolveInstalled('26.8', PLATFORM, options()))?.version).toBe(BUILD.version);
  await writeFile(index, JSON.stringify({ ...doc, manifests: bad }));
  await rm(path.join(root, 'unpacked'), { recursive: true });
  expect(await failure(ensure('26.8', options({ offline: true })))).toMatchObject({ code: 'CHTYPES_ARTIFACT_MISSING' });
  // A fetch writes its own entry beside them.
  expect((await ensure('26.8', options())).version).toBe(BUILD.version);
});

/** What the command `argv` did. */
async function cli(...argv: string[]): Promise<{ readonly code: number; readonly out: string; readonly err: string }> {
  let out = '';
  let err = '';
  const code = await runCli(argv, {
    stdout: (t) => {
      out += t;
    },
    stderr: (t) => {
      err += t;
    },
  });
  return { code, out, err };
}

describe('on the command line', () => {
  beforeEach(() => {
    vi.stubEnv('CHTYPES_ARTIFACTS_URL', registry.base);
    vi.stubEnv('CHTYPES_CACHE', cacheDir());
    vi.stubEnv('CHTYPES_TARGET', PLATFORM);
    vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', '');
  });

  it('every version is checked before the first is fetched', async () => {
    for (const bad of ['../x', '26.8-lts', '']) expect((await cli('fetch', '26.8', bad)).code, bad).toBe(2);
    untouched();
  });

  it.each([['fetch', '26.8'], ['fetch', '--all'], ['fetch', '--offline', '26.8'], ['fetch', '--frozen', '26.8'], ['resolve', '26.8'], ['resolve', '--json', '26.8'], ['list'], ['list', '--offline'], ['verify'], ['prune']])(
    'a download token with a line break is refused and never printed: %s %s %s',
    async (...argv) => {
      for (const token of ['zz-one\nzz-two', 'zz-one\r\nzz-two', 'zz-one\n']) {
        vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', token);
        const got = await cli(...argv.filter((a) => a !== undefined));
        expect(got.code).not.toBe(0);
        expect(got.out).toBe('');
        expect(got.err).toContain('chtypes: CHTYPES_DOWNLOAD_TOKEN holds a line break or another character that is not allowed [CHTYPES_SOURCE_INCOMPATIBLE]\n');
        expect(got.err).not.toMatch(/zz-/);
      }
      untouched();
    },
  );
});
