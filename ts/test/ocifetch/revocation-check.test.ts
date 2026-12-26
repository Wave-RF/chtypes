/**
 * The revocation check of a build (`docs/guides/fetch-v1.md`, "Build-level
 * revocation"), where one open is not enough to see it: what a process keeps,
 * what opens at once share, what each of them says, in one thread and in
 * several, and which answer counts when a base gives none.
 */

import { existsSync, rmSync } from 'node:fs';
import { mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer as createHttpServer } from 'node:http';
import { type AddressInfo, createServer, type Server, type Socket } from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { inspect } from 'node:util';
import { Worker } from 'node:worker_threads';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MEDIA_TYPE_BUNDLE, MEDIA_TYPE_MANIFEST, TEXT_WARNING_UNSIGNED } from '../../src/ocifetch/constants.gen.js';
import { checkInstalled, ensure, resolveInstalled } from '../../src/ocifetch/ensure.js';
import { FetchV1Error } from '../../src/ocifetch/errors.js';
import { hostPlatformKey } from '../../src/ocifetch/index.js';
import { encodeRecord } from '../../src/ocifetch/layout.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import type { FetchV1Options, PlatformKey } from '../../src/ocifetch/types.js';
import { Registry } from '../../src/registry.js';
import { resetRevocationMemoForTests, setRevocationCheckDeadlineForTests, setRevocationCheckRetryForTests, useProdV2ForTests } from '../support/active.js';
import { entryDir, FakeRegistry, install, newBuild, newSigner, noWait, recordOf, revocationOf } from '../support/trust-fixtures.js';

/** What the next reads of a listing do before they read it. */
const listing = vi.hoisted(() => ({ before: undefined as (() => Promise<void>) | undefined }));
/** What happens before a read of one entry's record: a call reads it to look the build up, and again at the check. */
const record = vi.hoisted(() => ({ before: undefined as ((dir: string) => Promise<void>) | undefined }));
vi.mock('../../src/ocifetch/layout.js', async (original) => {
  const real = await original<typeof import('../../src/ocifetch/layout.js')>();
  return {
    ...real,
    readVerifiedRecord: async (dir: string) => {
      await record.before?.(dir);
      return real.readVerifiedRecord(dir);
    },
  };
});
/** What another process does just before this one holds an entry. */
const holding = vi.hoisted(() => ({ before: undefined as ((dir: string) => void) | undefined }));
vi.mock('../../src/ocifetch/hold.js', async (original) => {
  const real = await original<typeof import('../../src/ocifetch/hold.js')>();
  return {
    ...real,
    hold: (dir: string) => {
      holding.before?.(dir);
      return real.hold(dir);
    },
  };
});
/** The same as for a listing, for a revocation's bundle. */
const bundle = vi.hoisted(() => ({ before: undefined as (() => void) | undefined }));
vi.mock('../../src/ocifetch/oci.js', async (original) => {
  const real = await original<typeof import('../../src/ocifetch/oci.js')>();
  return {
    ...real,
    fetchBundleByDigest: async (...args: Parameters<typeof real.fetchBundleByDigest>) => {
      bundle.before?.();
      return real.fetchBundleByDigest(...args);
    },
  };
});
vi.mock('../../src/ocifetch/referrers.js', async (original) => {
  const real = await original<typeof import('../../src/ocifetch/referrers.js')>();
  return {
    ...real,
    readListing: async (...args: Parameters<typeof real.readListing>) => {
      await listing.before?.();
      return real.readListing(...args);
    },
  };
});

const HOST = hostPlatformKey(process.platform, process.arch) as PlatformKey;
const trusted = newSigner();
const another = newSigner();
const unknown = newSigner();
const BUILD = newBuild('26.8.1.1', '20260801.000001', { platform: HOST });
/** An older build, so that no lookup prefers it. */
const OTHER = newBuild('26.8.1.1', '20260731.000001', { platform: HOST });
const LISTING = `referrers/${BUILD.manifest.digest}`;
const NOT_CHECKED = `chtypes: revocation status not checked for manifest ${BUILD.manifest.digest} (bases: `;

let tmp: string;
let cache: string;
let dir: string;
let first: FakeRegistry;
let second: FakeRegistry;
let restore: () => void;

beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  tmp = await mkdtemp(path.join(os.tmpdir(), 'revocation-check-'));
  cache = path.join(tmp, 'v2');
  first = await FakeRegistry.start();
  second = await FakeRegistry.start();
  for (const registry of [first, second]) registry.publish('26.8', BUILD);
  dir = await install(cache, BUILD, { signedBy: trusted });
});

afterEach(async () => {
  listing.before = undefined;
  bundle.before = undefined;
  record.before = undefined;
  holding.before = undefined;
  setRevocationCheckDeadlineForTests(undefined);
  setRevocationCheckRetryForTests(undefined);
  resetRevocationMemoForTests();
  vi.restoreAllMocks();
  restore();
  await first.stop();
  await second.stop();
  await rm(tmp, { recursive: true, force: true });
});

const options = (extra: FetchV1Options = {}): FetchV1Options => ({
  bases: [first.base],
  cacheDir: tmp,
  systemDirs: [],
  trustedKeys: [trusted.key],
  platform: HOST,
  clock: noWait,
  ...extra,
});

/** How a call ended: the code it was refused with, or `used`, and its warnings. */
interface Outcome {
  readonly ended: string;
  readonly warnings: readonly string[];
  readonly error?: FetchV1Error | undefined;
}
const USED: Outcome = { ended: 'used', warnings: [] };
const REVOKED = 'CHTYPES_ARTIFACT_REVOKED';
const MISSING = 'CHTYPES_ARTIFACT_MISSING';

/** The lookup and the check of an open, with `between` run between them. */
async function open(extra: FetchV1Options = {}, between?: () => Promise<unknown>): Promise<Outcome> {
  const found = await resolveInstalled('26.8', HOST, options(extra));
  await between?.();
  const { warnings, error } = await checkInstalled(found!, options(extra));
  return error === undefined ? { ended: 'used', warnings } : { ended: error.code, warnings, error };
}

async function fetched(extra: FetchV1Options = {}): Promise<Outcome> {
  try {
    return { ended: 'used', warnings: (await ensure('26.8', options(extra))).warnings };
  } catch (error) {
    if (!(error instanceof FetchV1Error)) throw error;
    return { ended: error.code, warnings: [], error };
  }
}

/** Forgets the stored revocation, so that only the process can still know of it. */
const unstore = (): Promise<void> => rm(path.join(dir, 'revocation.json'), { force: true });

/** Leaves `first` silent on the listing until the function it returns is called. */
function stall(registry = first): () => void {
  let go = (): void => {};
  const wait = new Promise<void>((resolve) => {
    go = resolve;
  });
  registry.before(LISTING, () => wait);
  return go;
}

/** A listing with one entry of the signature's type and this digest. */
const signatureEntry = (digest: string | undefined): string =>
  JSON.stringify({ schemaVersion: 2, manifests: [{ mediaType: MEDIA_TYPE_MANIFEST, digest, size: 9, artifactType: MEDIA_TYPE_BUNDLE }] });

describe('a 101 from a base', () => {
  let base: string;
  let server: Server;
  let sockets: number;
  beforeEach(async () => {
    sockets = 0;
    server = createServer((s) => {
      sockets++;
      s.on('error', () => {});
      s.on('close', () => sockets--);
      s.once('data', () => s.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\nConnection: Upgrade\r\n\r\n'));
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}/r`;
    first.sign(BUILD, trusted);
  });
  afterEach(async () => {
    await vi.waitFor(() => expect(sockets).toBe(0));
    await new Promise((resolve) => server.close(resolve));
  });

  it('is a status no call expects: a fetch and a resolve go on to the next base', async () => {
    await rm(dir, { recursive: true });
    for (const call of [ensure, resolveBuilds]) {
      const failed = await call('26.8', options({ bases: [base] })).catch((e: unknown) => e as FetchV1Error);
      expect(failed).toMatchObject({ code: 'CHTYPES_SOURCE_UNREACHABLE', message: expect.stringMatching(/unexpected status 101$/) });
    }
    expect(await resolveBuilds('26.8', options({ bases: [base, first.base] }))).toBeTruthy();
    expect((await fetched({ bases: [base, first.base] })).ended).toBe('used');
  });

  it('leaves the check of an installed build unread, well within its deadline', async () => {
    const { ended, warnings } = await open({ bases: [base] });
    expect([ended, warnings.length]).toEqual(['used', 1]);
    expect(warnings[0]).toMatch(/(status|returned) 101/);
    expect(warnings[0]).not.toContain('deadline');
    expect((await open({ bases: [base], requireRevocationCheck: true })).ended).toBe('CHTYPES_SOURCE_UNREACHABLE');
  });
});

describe('a listing whose signature entries cannot be read as ones', () => {
  for (const [name, digest] of [
    ['a digest of another algorithm', `sha512:${'a'.repeat(128)}`],
    ['a short digest', 'sha256:abc'],
    ['no digest', undefined],
  ] as const) {
    it(`is an answer that names no signature (${name}): the next base decides`, async () => {
      first.answer(LISTING, 200, signatureEntry(digest));
      second.sign(BUILD, trusted);
      const both = { bases: [first.base, second.base] };
      expect(await open({ ...both, requireRevocationCheck: true })).toEqual(USED);
      await rm(dir, { recursive: true });
      for (const requireRevocationCheck of [false, true]) {
        await rm(dir, { recursive: true, force: true });
        expect(await fetched({ ...both, requireRevocationCheck })).toEqual(USED);
      }
      // Alone it leaves the status unread, and no request failed.
      resetRevocationMemoForTests();
      expect(await open()).toEqual({ ended: 'used', warnings: [`${NOT_CHECKED}${first.base}): the listing names no signature`] });
    });
  }
});

describe('a base that refuses the connection, before one that answers', () => {
  it('leaves the status unread for a fetch and for an open, which name both', async () => {
    const gone = await FakeRegistry.start();
    const dead = gone.base;
    await gone.stop();
    second.sign(BUILD, trusted);
    const both = { bases: [dead, second.base] };
    const want = `${NOT_CHECKED}${dead}, ${second.base}): ${dead} gave no listing, and ${second.base}, asked after it, shows no valid revocation; try again, take ${dead} out of the list, or put ${second.base} first: `;
    for (const call of [open, fetched]) {
      for (let i = 0; i < 2; i++) {
        const { ended, warnings } = await call(both);
        expect([ended, warnings.length]).toEqual(['used', 1]);
        expect(warnings[0]!.slice(0, want.length)).toBe(want);
      }
      const strict = await call({ ...both, requireRevocationCheck: true });
      expect(strict.ended).toBe('CHTYPES_SOURCE_UNREACHABLE');
      expect(strict.error!.message).toContain(want);
      await rm(dir, { recursive: true, force: true });
      if (call === open) continue;
      expect(existsSync(dir)).toBe(false);
    }
    second.revoke(BUILD, trusted);
    expect((await fetched(both)).ended).toBe(REVOKED);
  });
});

describe('the record of an installed build', () => {
  const file = (): string => path.join(dir, 'verified.json');
  const lost: readonly (readonly [string, () => Promise<unknown>])[] = [
    ['is gone', () => rm(file())],
    ['cannot be read', () => writeFile(file(), '{')],
    ['is of another manifest', () => writeFile(file(), encodeRecord(recordOf(OTHER, { signedBy: trusted })))],
  ];

  for (const [name, lose] of lost) {
    it(`that ${name} at the check is a missing build, before the kept answer and while late bases are not asked`, async () => {
      first.sign(BUILD, trusted);
      expect(await open()).toEqual(USED);
      const asked = first.requests.length;
      expect((await open({}, lose)).ended).toBe(MISSING);
      expect(first.requests).toHaveLength(asked);

      resetRevocationMemoForTests();
      await install(cache, BUILD, { signedBy: trusted });
      setRevocationCheckDeadlineForTests(0.2);
      const go = stall();
      expect((await open()).warnings).toHaveLength(1);
      const late = first.requests.length;
      for (const requireRevocationCheck of [false, true]) {
        await install(cache, BUILD, { signedBy: trusted });
        const got = await open({ requireRevocationCheck }, lose);
        expect([got.ended, got.warnings]).toEqual([MISSING, []]);
      }
      expect(first.requests).toHaveLength(late);
      go();
    });

    const TAG = 'manifests/26.8';
    /** Runs `steps[n]` before the n-th read of the entry's record, and counts the reads. */
    const atReads = (steps: Readonly<Record<number, () => Promise<unknown>>>): (() => number) => {
      let reads = 0;
      record.before = async (at) => {
        if (at === dir) await steps[++reads]?.();
      };
      return () => reads;
    };
    const reinstall = (): Promise<unknown> => install(cache, BUILD, { signedBy: trusted });
    /** What a fetch asks for, by kind, since `from`. */
    const askedSince = (from: number): readonly number[] => [TAG, LISTING, `blobs/${BUILD.layer.digest}`].map((n) => first.requests.slice(from).filter((r) => r === n).length);

    it(`that ${name} at a fetch's check is installed again, with every check`, async () => {
      const { referrer } = first.sign(BUILD, trusted);
      expect(await fetched()).toEqual(USED);
      let from = first.requests.length;
      atReads({ 2: lose });
      const got = await ensure('26.8', options());
      expect([got.alreadyInstalled, got.warnings, got.dir]).toEqual([false, [], dir]);
      expect(got.digests.bundle).toBeTruthy();
      expect(first.requests.slice(from)).toContain(`manifests/${referrer.digest}`);
      expect(askedSince(from)).toEqual([2, 1, 1]);
      record.before = undefined;
      expect(await open()).toEqual(USED);

      // Revoked since: refused from the listing, before the layer.
      first.revoke(BUILD, trusted);
      from = first.requests.length;
      atReads({ 2: lose });
      expect((await fetched()).ended).toBe(REVOKED);
      expect(askedSince(from)).toEqual([2, 1, 0]);
    });

    it(`that ${name} at a fetch's check vouches for nothing`, async () => {
      atReads({ 2: lose });
      const from = first.requests.length;
      expect((await fetched()).ended).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
      expect(askedSince(from)).toEqual([2, 1, 0]);
    });

    it(`that ${name} at the checks of a fetch, twice, is a missing build`, async () => {
      first.sign(BUILD, trusted);
      const reads = atReads({ 2: lose, 3: reinstall, 4: lose });
      const from = first.requests.length;
      expect((await fetched()).ended).toBe(MISSING);
      expect([reads(), ...askedSince(from)]).toEqual([4, 2, 0, 0]);
    });

    it(`that ${name} at the check of a fetch offline is a missing build, with a lock or without one`, async () => {
      first.sign(BUILD, trusted);
      const lock = { lockPath: path.join(tmp, 'chtypes.lock') };
      await rm(dir, { recursive: true });
      expect((await fetched({ ...lock, lockWrite: true })).ended).toBe('used');
      const from = first.requests.length;
      // The first read is the lookup's.
      atReads({ 2: lose });
      expect((await fetched({ ...lock, frozen: true, offline: true })).ended).toBe(MISSING);
      await reinstall();
      atReads({ 2: lose });
      expect((await fetched({ offline: true })).ended).toBe(MISSING);
      expect(first.requests).toHaveLength(from);
    });

    it(`that ${name} while a fetch asks is a missing build when it was lost before too`, async () => {
      await install(cache, BUILD);
      first.sign(BUILD, unknown);
      const unsigned = { allowUnsigned: true };
      expect((await fetched(unsigned)).ended).toBe('used');
      const asked = first.requests.length;
      first.before(LISTING, async () => void (await lose()));
      const reads = atReads({ 3: () => install(cache, BUILD) });
      const got = await fetched(unsigned);
      expect([got.ended, got.warnings]).toEqual([MISSING, []]);
      expect(got.error!.message).toContain(dir);
      expect([reads(), first.requests.slice(asked).filter((r) => r === TAG).length]).toEqual([4, 2]);
    });
  }

  describe('that names an unknown signer by the check', () => {
    const replace = (): Promise<void> => writeFile(file(), encodeRecord(recordOf(BUILD, { signedBy: unknown })));
    const UNTRUSTED = 'CHTYPES_ARTIFACT_UNTRUSTED';
    /** Runs `steps[n]` before the n-th read of the entry's record that is not the scan of the cache, and counts them. */
    const atReads = (steps: Readonly<Record<number, () => Promise<unknown>>>): (() => number) => {
      let reads = 0;
      record.before = async (at) => {
        if (at === dir) await steps[++reads]?.();
      };
      return () => reads;
    };
    const UNSIGNED = { allowUnsigned: true, offline: true };

    it('is used by an open that allows unsigned artifacts with the unsigned warning, once', async () => {
      expect(await open({ offline: true }, replace)).toMatchObject({ ended: UNTRUSTED, warnings: [] });
      await install(cache, BUILD, { signedBy: trusted });
      expect(await open(UNSIGNED, replace)).toEqual({ ended: 'used', warnings: [TEXT_WARNING_UNSIGNED] });
      // The record is that from the start: the lookup says it, and the check does not repeat it.
      const found = await resolveInstalled('26.8', HOST, options(UNSIGNED));
      expect(found?.warnings).toEqual([TEXT_WARNING_UNSIGNED]);
      expect((await checkInstalled(found!, options(UNSIGNED))).warnings).toEqual([]);
    });

    it('is used by an offline fetch that allows unsigned artifacts with the same warning, and by no other', async () => {
      let reads = atReads({ 1: replace });
      expect((await fetched({ offline: true })).ended).toBe(UNTRUSTED);
      expect(reads()).toBe(1);
      await install(cache, BUILD, { signedBy: trusted });
      reads = atReads({ 1: replace });
      const got = await fetched(UNSIGNED);
      expect([got.ended, got.warnings, reads()]).toEqual(['used', [TEXT_WARNING_UNSIGNED], 1]);
    });

    it('is used by a fetch that allows unsigned artifacts with the same warning, and by no other', async () => {
      first.sign(BUILD, trusted);
      atReads({ 2: replace });
      expect((await fetched()).ended).toBe(UNTRUSTED);
      await install(cache, BUILD, { signedBy: trusted });
      atReads({ 2: replace });
      const got = await fetched({ allowUnsigned: true });
      expect([got.ended, got.warnings]).toEqual(['used', [TEXT_WARNING_UNSIGNED]]);
    });

    it('is not used by an offline fetch of a lock, which takes nothing unsigned', async () => {
      first.sign(BUILD, trusted);
      const lock = { lockPath: path.join(tmp, 'chtypes.lock') };
      await rm(dir, { recursive: true });
      expect((await fetched({ ...lock, lockWrite: true })).ended).toBe('used');
      for (const allowUnsigned of [false, true]) {
        await install(cache, BUILD, { signedBy: trusted });
        atReads({ 2: replace });
        expect((await fetched({ ...lock, frozen: true, offline: true, allowUnsigned })).ended).toBe(UNTRUSTED);
      }
    });

    it('names no signer and no bundle in the answer', async () => {
      atReads({ 1: replace });
      const got = await ensure('26.8', options(UNSIGNED));
      expect([got.signedBy, got.digests.bundle]).toEqual(['', '']);
    });
  });

  it('judges the build by the signer it names at the check, for a fetch as for an open', async () => {
    first.sign(BUILD, unknown);
    const replace = (): Promise<void> => writeFile(file(), encodeRecord(recordOf(BUILD, { signedBy: unknown })));
    expect((await open({}, replace)).ended).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
    // A call that takes any build is judged by the digests alone, so the revocation of this record counts, whatever else it says.
    await install(cache, BUILD, { signedBy: another });
    first.revoke(BUILD, trusted, { build: 'another-build' });
    const two = { trustedKeys: [trusted.key, another.key] };
    expect((await open(two)).ended).toBe('used');
    expect((await open({ ...two, allowUnsigned: true }, replace)).ended).toBe(REVOKED);
    // The same for a fetch, whose listing arrives after it read the record.
    await install(cache, BUILD);
    await unstore();
    first.before(LISTING, async () => void (await install(cache, BUILD, { signedBy: trusted })));
    expect(await fetched({ allowUnsigned: true })).toEqual({ ended: 'used', warnings: [expect.stringContaining('does not verify and is ignored')] });
  });
});

describe('a check that ran into its deadline', () => {
  it('while a token server was asked says so, and not that the base refused', async () => {
    setRevocationCheckDeadlineForTests(0.2);
    const silent = createServer((s) => void s.on('error', () => {}).resume());
    await new Promise<void>((resolve) => silent.listen(0, '127.0.0.1', resolve));
    const asks = createHttpServer((_req, res) => res.writeHead(401, { 'www-authenticate': `Bearer realm="http://127.0.0.1:${(silent.address() as AddressInfo).port}/t"` }).end());
    await new Promise<void>((resolve) => asks.listen(0, '127.0.0.1', resolve));
    const bases = [`http://127.0.0.1:${(asks.address() as AddressInfo).port}/r`];
    const { ended, warnings } = await open({ bases });
    expect(ended).toBe('used');
    expect(warnings[0]).toContain('the check passed its 0.2s deadline: ');
    expect(warnings[0]).toContain('the answer did not arrive in time');
    expect(warnings[0]).not.toContain('returned 401');
    expect((await open({ bases, requireRevocationCheck: true })).ended).toBe('CHTYPES_SOURCE_UNREACHABLE');
    await Promise.all([silent, asks].map((s) => new Promise((resolve) => s.close(resolve))));
  });

  it('ends in time through a proxy that never answers, and closes its connections', async () => {
    setRevocationCheckDeadlineForTests(0.2);
    const sockets = new Set<Socket>();
    let made = 0;
    const proxy = createServer((s) => {
      made += 1;
      sockets.add(s);
      s.on('error', () => {}).on('close', () => sockets.delete(s)).resume();
    });
    await new Promise<void>((resolve) => proxy.listen(0, '127.0.0.1', resolve));
    vi.stubEnv('NO_PROXY', undefined);
    vi.stubEnv('no_proxy', undefined);
    vi.stubEnv('https_proxy', undefined);
    vi.stubEnv('HTTPS_PROXY', `http://127.0.0.1:${(proxy.address() as AddressInfo).port}`);
    try {
      const began = performance.now();
      const { ended, warnings } = await open({ bases: ['https://a.test/r'] });
      expect(performance.now() - began).toBeLessThan(5000);
      expect(ended).toBe('used');
      expect(warnings[0]).toContain('the check passed its 0.2s deadline: ');
      expect(made).toBeGreaterThan(0);
      await vi.waitFor(() => expect(sockets.size).toBe(0));
    } finally {
      vi.unstubAllEnvs();
      for (const s of sockets) s.destroy();
      await new Promise((resolve) => proxy.close(resolve));
    }
  });

  it('is ended by one that ends in time, even with no answer', async () => {
    setRevocationCheckDeadlineForTests(0.2);
    const go = stall();
    expect((await open()).warnings[0]).toContain('passed its 0.2s deadline');
    expect((await open()).warnings[0]).toContain('they are not asked again');
    expect(first.count(LISTING)).toBe(1);
    go();
    setRevocationCheckDeadlineForTests(undefined);
    first.answer(LISTING, 503);
    expect((await open({ requireRevocationCheck: true })).ended).toBe('CHTYPES_SOURCE_UNREACHABLE');
    expect(first.count(LISTING)).toBe(2);
    const { warnings } = await open();
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain('returned 503');
    expect(first.count(LISTING)).toBe(3);
  });

  it('is not ended by one that failed inside this package', async () => {
    setRevocationCheckDeadlineForTests(0.2);
    const go = stall();
    await open();
    go();
    setRevocationCheckDeadlineForTests(undefined);
    listing.before = async () => {
      throw new TypeError('text');
    };
    expect((await open({ requireRevocationCheck: true })).ended).toBe('CHTYPES_SOURCE_UNREACHABLE');
    listing.before = undefined;
    expect((await open()).warnings[0]).toContain('they are not asked again');
  });

  it('is forgotten after its time, which opens in the meantime do not extend', async () => {
    setRevocationCheckDeadlineForTests(0.2);
    setRevocationCheckRetryForTests(1);
    first.sign(BUILD, trusted);
    first.revoke(BUILD, trusted);
    const go = stall();
    await open();
    go();
    setRevocationCheckDeadlineForTests(undefined);
    const until = performance.now() + 1100;
    let without = 0;
    while (performance.now() < until) {
      if ((await open()).warnings.some((w) => w.includes('not asked again'))) without++;
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    expect(without).toBeGreaterThan(0);
    expect((await open()).ended).toBe(REVOKED);
  });

  it('says nothing about the same bases in another order, or with another token', async () => {
    setRevocationCheckDeadlineForTests(0.2);
    second.sign(BUILD, trusted);
    const go = stall();
    const both = [first.base, second.base];
    expect((await open({ bases: both })).warnings).toHaveLength(1);
    expect(await open({ bases: [...both].reverse() })).toEqual(USED);
    expect(first.count(LISTING)).toBe(1);
    expect((await open({ bases: both, token: 'a-token' })).warnings[0]).toContain('passed its 0.2s deadline');
    expect(first.count(LISTING)).toBe(2);
    go();
  });
});

describe('opens at once', () => {
  const many = (n: number, extra: (i: number) => FetchV1Options = () => ({})): Promise<Outcome[]> => Promise.all(Array.from({ length: n }, (_, i) => open(extra(i))));

  /** Answers the listing after all the calls of a test are waiting for it. */
  const slowly = (): void => first.before(LISTING, () => new Promise((resolve) => setTimeout(resolve, 500)));

  it('of one build share one check, strict or not, and its answer is kept', async () => {
    first.sign(BUILD, trusted);
    const { referrer } = first.revoke(BUILD, trusted);
    const got = await many(12, (i) => ({ requireRevocationCheck: i % 2 === 1, trustedKeys: i % 3 === 0 ? [trusted.key, another.key] : [another.key, trusted.key] }));
    expect(new Set(got.map((o) => o.ended))).toEqual(new Set([REVOKED]));
    await unstore();
    expect((await open({ trustedKeys: [trusted.key, another.key] })).ended).toBe(REVOKED);
    expect([first.count(LISTING), first.count(`manifests/${referrer.digest}`)]).toEqual([1, 1]);
  });

  it('that differ in a base, a key, the token or the build have a check each', async () => {
    for (const registry of [first, second]) registry.sign(BUILD, trusted);
    const both = [first.base, second.base];
    const calls: FetchV1Options[] = [
      {},
      { bases: both },
      { bases: [...both].reverse() },
      { trustedKeys: [trusted.key, another.key] },
      { token: 'one-token' },
      { token: 'another-token' },
    ];
    const asked = (): number => first.count(LISTING) + second.count(LISTING);
    expect(await Promise.all(calls.map((c) => open(c)))).toEqual(calls.map(() => USED));
    expect(asked()).toBe(calls.length);
    // An empty token is none, and neither the override nor strict mode is a difference.
    for (const c of [...calls, { token: '' }, { allowRevoked: true }, { requireRevocationCheck: true }]) expect(await open(c)).toEqual(USED);
    expect(asked()).toBe(calls.length);
  });

  it('each warn, or are refused, when the check cannot be completed, and the next one asks again', async () => {
    first.answer(LISTING, 403);
    slowly();
    const got = await many(6, (i) => ({ requireRevocationCheck: i === 5 }));
    expect(got.map((o) => o.ended)).toEqual([...Array(5).fill('used'), 'CHTYPES_SOURCE_FORBIDDEN']);
    for (const o of got.slice(0, 5)) expect(o.warnings).toEqual([expect.stringContaining(NOT_CHECKED)]);
    expect(got[5]!.error!.message).toContain(NOT_CHECKED);
    const asked = first.count(LISTING);
    expect(asked).toBe(1);
    await open();
    expect(first.count(LISTING)).toBe(2 * asked);
  });

  it('all have the 410 of the listing as their error, in every mode, and nothing is kept', async () => {
    first.answer(LISTING, 410);
    slowly();
    const got = await many(4, (i) => ({ requireRevocationCheck: i % 2 === 0, allowRevoked: i === 1 }));
    expect(got.map((o) => o.ended)).toEqual(Array(4).fill('CHTYPES_SOURCE_RETIRED'));
    expect(first.count(LISTING)).toBe(1);
    expect((await open()).ended).toBe('CHTYPES_SOURCE_RETIRED');
    expect(first.count(LISTING)).toBe(2);
  });

  it('all wait no longer than the deadline', async () => {
    setRevocationCheckDeadlineForTests(0.3);
    const go = stall();
    const started = performance.now();
    const got = await many(8);
    expect(performance.now() - started).toBeLessThan(5000);
    for (const o of got) expect(o).toEqual({ ended: 'used', warnings: [expect.stringContaining('the check passed its 0.3s deadline')] });
    expect(first.count(LISTING)).toBe(1);
    go();
  });

  it('all go on when the check fails inside this package: nothing is kept, and the text of the failure is not shown', async () => {
    first.sign(BUILD, trusted);
    let failures = 0;
    listing.before = async () => {
      failures++;
      await new Promise((resolve) => setTimeout(resolve, 200));
      throw new TypeError('text-that-may-hold-anything');
    };
    const got = await many(6, (i) => ({ requireRevocationCheck: i === 0, token: 'the-token-value' }));
    expect(got.map((o) => o.ended)).toEqual(['CHTYPES_SOURCE_UNREACHABLE', ...Array(5).fill('used')]);
    for (const o of got.slice(1)) expect(o.warnings).toEqual([`${NOT_CHECKED}${first.base}): the check failed unexpectedly (TypeError)`]);
    expect(inspect(got, { depth: 10, showHidden: true })).not.toMatch(/text-that-may-hold-anything|the-token-value/);
    expect(failures).toBe(1);
    listing.before = undefined;
    expect(await open({ token: 'the-token-value' })).toEqual(USED);
  });

  it('go on to the next revocation when reading one fails inside this package', async () => {
    first.sign(BUILD, trusted);
    const { referrer } = first.revoke(BUILD, trusted, { summary: 'the first' });
    const failOnce = (): void => {
      bundle.before = () => {
        bundle.before = undefined;
        throw new TypeError('text-that-may-hold-anything');
      };
    };
    failOnce();
    slowly();
    expect(await many(2)).toEqual(Array(2).fill({ ended: 'used', warnings: [`${NOT_CHECKED}${first.base}): revocation ${referrer.digest} could not be read: the check failed unexpectedly (TypeError)`] }));
    first.revoke(BUILD, trusted, { summary: 'the second' });
    failOnce();
    expect((await open()).ended).toBe(REVOKED);
  });

  it('get the warning about a revocation that does not verify once, from the call that asked', async () => {
    first.sign(BUILD, trusted);
    first.revoke(BUILD, unknown);
    slowly();
    const got = await many(3);
    expect(got.map((o) => o.ended)).toEqual(Array(3).fill('used'));
    expect(got.flatMap((o) => o.warnings)).toEqual([expect.stringContaining('does not verify and is ignored')]);
    expect(await open()).toEqual(USED);
  });
});

describe('a build that no signature covers and a revocation names', () => {
  const LAYER = `blobs/${BUILD.layer.digest}`;
  beforeEach(() => rm(dir, { recursive: true }));

  it('is refused as revoked, from the one listing that was read and with no layer requested', async () => {
    first.sign(BUILD, unknown);
    first.revoke(BUILD, trusted);
    expect((await fetched()).ended).toBe(REVOKED);
    expect([first.count(LISTING), first.count(LAYER)]).toEqual([1, 0]);
    expect(existsSync(dir)).toBe(false);
  });

  it('is refused by a stored revocation as well, and a listed one is stored in the entry there is', async () => {
    first.sign(BUILD, unknown);
    await install(cache, BUILD, { revocation: revocationOf(BUILD, trusted) });
    expect((await fetched()).ended).toBe(REVOKED);
    await unstore();
    const { bundle } = first.revoke(BUILD, trusted);
    expect((await fetched()).ended).toBe(REVOKED);
    expect((await readFile(path.join(dir, 'revocation.json'))).equals(bundle.bytes)).toBe(true);
  });

  it('is refused as untrusted, with no word of a revocation, when none verifies, none can be read, or the override is given', async () => {
    first.sign(BUILD, unknown);
    const plain = (await fetched()).error!.message;
    const { bundle } = first.revoke(BUILD, unknown);
    const invalid = await fetched();
    const listed = first.revoke(BUILD, trusted);
    const allowed = await fetched({ allowRevoked: true });
    first.answer(`blobs/${listed.bundle.digest}`, 403);
    const unread = await fetched();
    expect(bundle.digest).not.toBe(listed.bundle.digest);
    for (const got of [invalid, allowed, unread]) {
      expect(got.ended).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
      expect(got.error!.message).toBe(plain);
    }
    expect(plain).not.toMatch(/revo/);
    expect(first.count(LAYER)).toBe(0);
  });
});

describe('a registry open', () => {
  const REPLACED = (keyid: string): string => `chtypes: WARNING: trusting 1 key(s) from the trusted-keys option instead of the default trust list: ${keyid}\n`;

  it('prints that the status was not checked every time, not once per process', async () => {
    first.answer(LISTING, 403);
    const printed: string[] = [];
    vi.spyOn(process.stderr, 'write').mockImplementation((text) => {
      printed.push(String(text));
      return true;
    });
    for (let opened = 1; opened <= 3; opened++) {
      const registry = await Registry.open({ fetch: { bases: [first.base], cacheDir: tmp, systemDirs: [], trustedKeys: [trusted.key.publicKeyHex] }, autofetch: false });
      // The test build's library is text, so the open ends after the check, where the library is loaded.
      await expect(registry.for('26.8')).rejects.toThrow();
      // Each open first says once that the option's list replaces the default one.
      expect(printed).toHaveLength(2 * opened);
      expect(printed.at(-2)).toBe(REPLACED(trusted.key.keyid));
      expect(printed.at(-1)).toMatch(new RegExp(`^${NOT_CHECKED.replace(/[()]/g, '\\$&')}.* returned 403.*\n$`));
    }
    expect(first.count(LISTING)).toBe(3);
  });

  it('looks again when a prune takes the build before the open holds it', async () => {
    first.sign(OTHER, trusted);
    const older = await install(cache, OTHER, { signedBy: trusted });
    const registry = await Registry.open({ fetch: { bases: [first.base], cacheDir: tmp, systemDirs: [], trustedKeys: [trusted.key.publicKeyHex] }, autofetch: false });
    const steps: string[] = [];
    record.before = async () => void steps.push('check');
    holding.before = (at) => {
      if (steps.push('hold') === 1) rmSync(at, { recursive: true });
    };
    // What it finds then goes on to the library, which is no library here.
    const err = await registry.for('26.8').then(() => new Error('it was opened'), (e: Error) => e);
    expect((err as { code?: unknown }).code).not.toBe(MISSING);
    expect(inspect(err)).toContain(older);
    expect(steps).toEqual(['hold', 'hold', 'check', 'hold']);
    expect(first.requests.some((r) => r === `referrers/${OTHER.manifest.digest}`)).toBe(true);
  });

  it('answers a record that is lost between its lookup and its check as a missing build, and does not fetch', async () => {
    first.sign(BUILD, trusted);
    for (const autofetch of [false, true]) {
      await install(cache, BUILD, { signedBy: trusted });
      const registry = await Registry.open({ fetch: { bases: [first.base], cacheDir: tmp, systemDirs: [], trustedKeys: [trusted.key.publicKeyHex] }, autofetch });
      record.before = async (at) => rm(path.join(at, 'verified.json'));
      await expect(registry.for('26.8')).rejects.toMatchObject({ code: MISSING, message: expect.stringContaining('is not installed any more') });
      record.before = undefined;
    }
    expect(first.requests).toEqual([]);
  });
});

describe('several worker threads', () => {
  const TS_ROOT = fileURLToPath(new URL('../..', import.meta.url));
  /** Runs the worker's program as the test runner runs a test: this package's sources, with the channel selectors in place. */
  const LOADER = `
    const { pathToFileURL } = require('node:url');
    (async () => {
      const { loadConfigFromFile, runnerImport } = await import(pathToFileURL(require('node:path').join(process.cwd(), 'node_modules/vite/dist/node/index.js')).href);
      const loaded = await loadConfigFromFile({ command: 'serve', mode: 'test' }, 'vitest.config.ts', process.cwd(), 'silent');
      await runnerImport('./test/support/open-worker.ts', { root: process.cwd(), logLevel: 'silent', plugins: loaded.config.plugins });
    })();
  `;

  /** What each of `n` workers, started at once, got from each of its `calls`. */
  function run(n: number, calls: readonly ('open' | 'fetch')[]): Promise<string[][]> {
    const gate = new Int32Array(new SharedArrayBuffer(4));
    const workerData = { gate, workers: n, calls, base: first.base, cacheDir: tmp, platform: HOST, trustedKey: trusted.key };
    return Promise.all(
      Array.from(
        { length: n },
        () =>
          new Promise<string[]>((resolve, reject) => {
            const worker = new Worker(LOADER, { eval: true, workerData, execArgv: [] });
            worker.once('message', resolve);
            worker.once('error', reject);
            worker.once('exit', (code) => reject(new Error(`the worker ended with ${code} and no answer`)));
          }),
      ),
    );
  }

  it('starts where the package is', () => expect(`${process.cwd()}/`).toBe(TS_ROOT));

  it('that open one build each make their own check, keep its answer, and store the revocation whole', async () => {
    first.sign(BUILD, trusted);
    expect(await run(4, ['open', 'open', 'open'])).toEqual(Array(4).fill(Array(3).fill('used')));
    expect(first.count(LISTING)).toBe(4);
    const { bundle } = first.revoke(BUILD, trusted);
    expect(await run(4, ['open', 'open'])).toEqual(Array(4).fill([REVOKED, REVOKED]));
    expect((await readFile(path.join(dir, 'revocation.json'))).equals(bundle.bytes)).toBe(true);
    expect((await readdir(dir)).sort()).toEqual(['libchtypes.so', 'revocation.json', 'verified.json']);
  }, 60_000);

  it('that fetch one build at once all get it, installed once and whole', async () => {
    first.sign(BUILD, trusted);
    await rm(dir, { recursive: true });
    expect(await run(4, ['fetch', 'open'])).toEqual(Array(4).fill(['used', 'used']));
    expect(await readFile(path.join(entryDir(cache, BUILD), 'verified.json'), 'utf8')).toContain(`"signed_by":"${trusted.key.keyid}"`);
    expect((await readFile(path.join(dir, 'libchtypes.so'))).equals(BUILD.library)).toBe(true);
  }, 60_000);
});
