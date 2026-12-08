/**
 * The cache-entry rule (`docs/guides/fetch-v1.md` §1): an installed entry is
 * served to a call only if that call's own trust list holds the signer its
 * record names, or the call allows unsigned artifacts, with the unsigned
 * warning every time.
 *
 * Each test installs from the shared fetch fixtures through the fixture
 * server (`scripts/fetch-v1/server.py`), once under the v1 contract and once
 * under the production generation-2 channel. Without the corpus (a copy of
 * this package alone) every test here is skipped, and says so in its name.
 */

import { type ChildProcessByStdio, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { cp, mkdir, mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import type { Readable } from 'node:stream';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { channelName, useFetchV1ForTests, useProdV2ForTests } from '../../src/ocifetch/channel.js';
import { CACHE_VERIFIED_RECORD, WARNING_UNSIGNED } from '../../src/ocifetch/constants.gen.js';
import { keyIdOfRawKey } from '../../src/ocifetch/dsse.js';
import { checkInstalled, ensure, resolveInstalled } from '../../src/ocifetch/ensure.js';
import { entryNotUsed } from '../../src/ocifetch/entrypolicy.js';
import { ArtifactUntrustedError } from '../../src/ocifetch/errors.js';
import { readVerifiedRecord } from '../../src/ocifetch/layout.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import { resetRevocationMemoForTests } from '../../src/ocifetch/revocation.js';
import type { FetchV1Options, PlatformKey, Resolved, TrustedKey } from '../../src/ocifetch/types.js';

const REPO_ROOT = path.resolve(import.meta.dirname, '../../..');
const SERVER = path.join(REPO_ROOT, 'scripts/fetch-v1/server.py');

// The shared cases whose trees these tests install from: one build signed by
// the fixtures' test key, one signed by their other key, one with no signature.
const SIGNED = { caseId: 'line-ok', spelling: '26.8' } as const;
const OTHER = { caseId: 'untrusted-key', spelling: 't-untrusted-key' } as const;
const UNSIGNED = { caseId: 'no-bundle-allow-unsigned', spelling: 't-no-bundle-allow-unsigned' } as const;
const PLATFORM: PlatformKey = 'linux-arm64';

const NO_SIGNATURE = 'an entry installed without a signature was not used';
const NOT_TRUSTED = 'an entry whose signer this call does not trust was not used';

const RUNS = [
  { name: 'v1', corpus: 'fetch-v1', select: useFetchV1ForTests },
  { name: 'v2', corpus: 'fetch-v2', select: useProdV2ForTests },
] as const;

type ServerProcess = ChildProcessByStdio<null, Readable, Readable>;
type RecordDoc = { signed_by: string | null; build: string; library_sha256: string; library_bytes: number; predicate: Record<string, unknown>; digests: Record<string, string | null> };

const sha256 = (data: Buffer | string): string => createHash('sha256').update(data).digest('hex');
const fileSha = async (file: string): Promise<string> => sha256(await readFile(file));

/** Every file under `entry`, by relative path, as its sha256. */
async function entryFiles(entry: string): Promise<Record<string, string>> {
  const out: Record<string, string> = {};
  const walk = async (dir: string): Promise<void> => {
    for (const item of await readdir(dir, { withFileTypes: true })) {
      const p = path.join(dir, item.name);
      if (item.isDirectory()) await walk(p);
      else out[path.relative(entry, p)] = await fileSha(p);
    }
  };
  await walk(entry);
  expect(Object.keys(out).length, `the entry ${entry} holds no file`).toBeGreaterThan(0);
  return out;
}

/** Changes the record of the entry at `entry` in place. */
async function rewriteRecord(entry: string, change: (doc: RecordDoc) => void): Promise<void> {
  const file = path.join(entry, CACHE_VERIFIED_RECORD);
  const doc = JSON.parse(await readFile(file, 'utf8')) as RecordDoc;
  change(doc);
  await writeFile(file, JSON.stringify(doc));
  expect(await readVerifiedRecord(entry), 'the rewritten record is not readable').toBeDefined();
}

async function recordSigner(entry: string): Promise<string | null> {
  const record = await readVerifiedRecord(entry);
  if (record === undefined) throw new Error(`no readable record in ${entry}`);
  return record.signedBy;
}

/** Fails unless `call` rejects with `CHTYPES_ARTIFACT_UNTRUSTED`; with `detail` it must also be a passed-over entry's, naming that kind. */
async function wantUntrusted(what: string, call: () => Promise<unknown>, detail = ''): Promise<void> {
  let caught: unknown;
  try {
    await call();
  } catch (err) {
    caught = err;
  }
  expect(caught, what).toBeInstanceOf(ArtifactUntrustedError);
  if (detail !== '') {
    expect(entryNotUsed(caught), `${what}: want the entry reported as not used`).toBe(true);
    expect((caught as Error).message, what).toContain(detail);
  }
}

function oneUnsignedWarning(what: string, warnings: readonly string[]): void {
  expect(warnings.filter((w) => w === WARNING_UNSIGNED).length, `${what}: ${JSON.stringify(warnings)}`).toBe(1);
}

/** Fails unless `res` is a serve under the unsigned allowance: no signer named, and the unsigned warning exactly once. */
function wantUnsignedServe(what: string, res: Resolved | undefined): Resolved {
  if (res === undefined) throw new Error(`${what}: want the entry served`);
  oneUnsignedWarning(what, res.warnings);
  expect(res.signedBy, what).toBe('');
  return res;
}

for (const run of RUNS) {
  const fixtures = path.join(REPO_ROOT, 'tests/fixtures', run.corpus);
  const missing = !existsSync(path.join(fixtures, 'cases.json')) || !existsSync(SERVER);
  const title = `the cache-entry rule (${run.name})${missing ? ` — SKIPPED: the shared fetch fixtures (${fixtures}) or ${SERVER} are not beside this package` : ''}`;

  describe.skipIf(missing)(title, () => {
    let proc: ServerProcess | undefined;
    let port = 0;
    let work = '';
    let restore: (() => void) | undefined;
    let dirs = 0;
    let testKeys: readonly TrustedKey[] = [];
    let otherKeys: readonly TrustedKey[] = [];

    const keysOf = async (dir: string): Promise<readonly TrustedKey[]> => {
      const hex = (await readFile(path.join(fixtures, dir, 'public.hex'), 'utf8')).trim();
      return [{ keyid: keyIdOfRawKey(hex), ed25519Hex: hex }];
    };

    beforeAll(async () => {
      restore = run.select();
      expect(channelName()).toBe(run.name);
      work = await mkdtemp(path.join(tmpdir(), 'entry-policy-'));
      testKeys = await keysOf('test-key');
      otherKeys = await keysOf('other-key');
      const started = spawn('python3', [SERVER, '--fixtures', fixtures, '--port', '0'], { stdio: ['ignore', 'pipe', 'pipe'] });
      proc = started;
      port = await new Promise<number>((resolve, reject) => {
        let buf = '';
        started.stdout.on('data', (chunk: Buffer) => {
          buf += chunk.toString('utf8');
          const m = /LISTENING (\d+) (\d+)/.exec(buf);
          if (m?.[1] !== undefined) resolve(Number.parseInt(m[1], 10));
        });
        started.once('error', reject);
        started.once('exit', () => reject(new Error('the fixture server exited before it listened')));
      });
    }, 60_000);

    afterAll(async () => {
      restore?.();
      proc?.kill();
      if (work !== '') await rm(work, { recursive: true, force: true });
    });

    const newCache = async (): Promise<string> => {
      dirs += 1;
      const d = path.join(work, `cache-${dirs}`);
      await mkdir(d);
      return d;
    };
    /** A call against `caseId`'s tree that trusts the test key alone. */
    const options = (cache: string, caseId: string, over: FetchV1Options = {}): FetchV1Options => ({
      platform: PLATFORM,
      bases: [`http://127.0.0.1:${port}/s-${caseId}/chtypes/v1`],
      cacheDir: cache,
      systemDirs: [],
      trustedKeys: testKeys,
      clock: { now: () => Date.now(), sleep: async () => {} },
      ...over,
    });
    const doEnsure = (spelling: string, o: FetchV1Options): Promise<Resolved> => {
      resetRevocationMemoForTests();
      return ensure(spelling, o);
    };
    const doResolveInstalled = (spelling: string, o: FetchV1Options): Promise<Resolved | undefined> => {
      resetRevocationMemoForTests();
      return resolveInstalled(spelling, PLATFORM, o);
    };
    /** `checkInstalled`, its refusal thrown. */
    const doCheckInstalled = async (res: Resolved, o: FetchV1Options): Promise<readonly string[]> => {
      resetRevocationMemoForTests();
      const checked = await checkInstalled(res, o);
      if (checked.error !== undefined) throw checked.error;
      return checked.warnings;
    };

    it('an entry with no signer is refused unless the call allows unsigned artifacts, and then carries the warning every time', async () => {
      const cache = await newCache();
      const strict = options(cache, UNSIGNED.caseId);
      const allowing = { ...strict, allowUnsigned: true };

      const installed = wantUnsignedServe('the unsigned install', await doEnsure(UNSIGNED.spelling, allowing));
      expect(await recordSigner(installed.dir)).toBeNull();
      const version = installed.version;
      const before = await entryFiles(installed.dir);

      await wantUntrusted('online, unsigned not allowed', () => doEnsure(UNSIGNED.spelling, strict));
      await wantUntrusted('offline, unsigned not allowed', () => doEnsure(version, { ...strict, offline: true }), NO_SIGNATURE);
      await wantUntrusted('resolveInstalled, unsigned not allowed', () => doResolveInstalled(version, strict), NO_SIGNATURE);
      await wantUntrusted('checkInstalled, unsigned not allowed', () => doCheckInstalled(installed, strict), NO_SIGNATURE);
      await wantUntrusted('resolve offline, unsigned not allowed', () => resolveBuilds(version, { ...strict, offline: true }), NO_SIGNATURE);
      expect(await entryFiles(installed.dir), 'the refused entry changed on disk').toEqual(before);

      // Served under the allowance, with the warning on every serve.
      for (const i of [1, 2]) {
        const online = wantUnsignedServe(`online serve ${i}`, await doEnsure(UNSIGNED.spelling, allowing));
        expect({ alreadyInstalled: online.alreadyInstalled, dir: online.dir }).toEqual({ alreadyInstalled: true, dir: installed.dir });
        wantUnsignedServe(`offline serve ${i}`, await doEnsure(version, { ...allowing, offline: true }));
        const served = wantUnsignedServe(`resolveInstalled serve ${i}`, await doResolveInstalled(version, allowing));
        oneUnsignedWarning(`checkInstalled serve ${i}`, await doCheckInstalled(served, allowing));
        oneUnsignedWarning(`resolve offline serve ${i}`, (await resolveBuilds(version, { ...allowing, offline: true })).warnings);
      }
      expect(await entryFiles(installed.dir), 'the entry served under the allowance changed on disk').toEqual(before);
    });

    it('an entry whose signer the call does not trust is the same case, and is served to a call that trusts that signer', async () => {
      const cache = await newCache();
      const trustsTest = options(cache, OTHER.caseId);
      const trustsOther = { ...trustsTest, trustedKeys: otherKeys };
      const otherId = otherKeys[0]!.keyid;

      const installed = await doEnsure(OTHER.spelling, trustsOther);
      expect({ signedBy: installed.signedBy, warnings: installed.warnings }).toEqual({ signedBy: otherId, warnings: [] });
      const version = installed.version;
      const before = await entryFiles(installed.dir);

      await wantUntrusted('online, signer not trusted', () => doEnsure(OTHER.spelling, trustsTest));
      await wantUntrusted('offline, signer not trusted', () => doEnsure(version, { ...trustsTest, offline: true }), NOT_TRUSTED);
      await wantUntrusted('resolveInstalled, signer not trusted', () => doResolveInstalled(version, trustsTest), NOT_TRUSTED);
      await wantUntrusted('checkInstalled, signer not trusted', () => doCheckInstalled(installed, trustsTest), NOT_TRUSTED);
      expect(await entryFiles(installed.dir), 'the refused entry changed on disk').toEqual(before);

      // The control: a call that trusts the recorded signer is served it.
      const calls: Record<string, () => Promise<Resolved | undefined>> = {
        online: () => doEnsure(OTHER.spelling, trustsOther),
        offline: () => doEnsure(version, { ...trustsOther, offline: true }),
        resolveInstalled: () => doResolveInstalled(version, trustsOther),
      };
      for (const [what, call] of Object.entries(calls)) {
        const served = await call();
        expect(
          { alreadyInstalled: served?.alreadyInstalled, dir: served?.dir, signedBy: served?.signedBy, warnings: served?.warnings },
          `${what}, signer trusted`,
        ).toEqual({ alreadyInstalled: true, dir: installed.dir, signedBy: otherId, warnings: [] });
      }
      expect(await doCheckInstalled(installed, trustsOther)).not.toContain(WARNING_UNSIGNED);

      // A call that allows unsigned artifacts is served it as an unsigned one.
      const allowing = { ...trustsTest, allowUnsigned: true };
      wantUnsignedServe('online, signer not trusted, unsigned allowed', await doEnsure(OTHER.spelling, allowing));
      wantUnsignedServe('resolveInstalled, signer not trusted, unsigned allowed', await doResolveInstalled(version, allowing));
      expect(await entryFiles(installed.dir), 'the entry served under the allowance changed on disk').toEqual(before);
    });

    // Online, an entry with no signer counts as not installed. When a
    // signature verifies under the call's trust list, the build is installed
    // again from a layer checked against the signed subject, so the record
    // names the signer for exactly that content. The entry planted here holds
    // other library bytes: they must never end up recorded as signed.
    it('a signer is recorded only for content checked against the signed subject in the same call', async () => {
      const cache = await newCache();
      const o = options(cache, SIGNED.caseId);
      const testId = testKeys[0]!.keyid;

      const first = await doEnsure(SIGNED.spelling, o);
      expect(first.signedBy).toBe(testId);
      const signedSha = await fileSha(first.libraryPath);
      const signedBundle = first.digests.bundle;

      // Plant: the same entry, with no signer and other library bytes.
      const planted = Buffer.from('library bytes the signed statement does not cover');
      const plantedSha = sha256(planted);
      await writeFile(first.libraryPath, planted);
      await rewriteRecord(first.dir, (doc) => {
        doc.signed_by = null;
        doc.digests['bundle'] = null;
        doc.digests['bundle_manifest'] = null;
        doc.library_sha256 = plantedSha;
        doc.library_bytes = planted.length;
      });
      expect(plantedSha).not.toBe(signedSha);
      expect(await fileSha(first.libraryPath)).toBe(plantedSha);
      expect(await recordSigner(first.dir), 'the plant did not change the entry').toBeNull();

      const res = await doEnsure(SIGNED.spelling, o);
      expect({ signedBy: res.signedBy, bundle: res.digests.bundle, warnings: res.warnings }).toEqual({ signedBy: testId, bundle: signedBundle, warnings: [] });
      const record = await readVerifiedRecord(res.dir);
      const onDisk = await fileSha(res.libraryPath);
      console.log(
        `after the call: record signed_by ${JSON.stringify(record?.signedBy)}, record library_sha256 ${record?.librarySha256}, ` +
          `library on disk ${onDisk} (signed ${signedSha}, planted ${plantedSha})`,
      );
      expect(record?.signedBy).toBe(testId);
      expect(
        { onDisk, recorded: record?.librarySha256 },
        'the record names a signer for content that is not the signed library',
      ).toEqual({ onDisk: signedSha, recorded: signedSha });

      // The entry is now one the call trusts: served offline with no warning.
      const again = await doEnsure(first.version, { ...o, offline: true });
      expect({ signedBy: again.signedBy, warnings: again.warnings, sha: await fileSha(again.libraryPath) }).toEqual({
        signedBy: testId,
        warnings: [],
        sha: signedSha,
      });
    });

    it('the newer-installed substitution keeps only an entry the call is served', async () => {
      const cache = await newCache();
      const o = options(cache, SIGNED.caseId);
      const first = await doEnsure(SIGNED.spelling, o);

      // A newer build of the same line, installed without a signature.
      const newer = sha256('a newer build of the line, installed without a signature');
      const newerDir = path.join(path.dirname(first.dir), newer);
      await cp(first.dir, newerDir, { recursive: true });
      await rewriteRecord(newerDir, (doc) => {
        doc.signed_by = null;
        doc.digests['manifest'] = `sha256:${newer}`;
        doc.digests['bundle'] = null;
        doc.digests['bundle_manifest'] = null;
        doc.build = '99990101.000000';
        doc.predicate = { ...doc.predicate, build: '99990101.000000' };
      });

      const strict = await doEnsure(SIGNED.spelling, o);
      expect({ dir: strict.dir, warnings: strict.warnings }).toEqual({ dir: first.dir, warnings: [] });
      const allowed = await doEnsure(SIGNED.spelling, { ...o, allowUnsigned: true });
      expect(allowed.dir).toBe(newerDir);
      oneUnsignedWarning('the newer build kept under the allowance', allowed.warnings);
    });

    // A lock pins a signed bundle, so the unsigned allowance never applies: offline the entry is still refused, and
    // online a pinned bundle that does not verify under the call's trust list is CHTYPES_ARTIFACT_UNTRUSTED.
    it('a frozen install is served under the policy: refused offline, installed again online', async () => {
      const cache = await newCache();
      const lockPath = path.join(await newCache(), 'chtypes.lock');
      const o = options(cache, SIGNED.caseId, { lockPath });
      const testId = testKeys[0]!.keyid;
      const otherId = otherKeys[0]!.keyid;

      const first = await doEnsure(SIGNED.spelling, { ...o, lockWrite: true });
      const signedSha = await fileSha(first.libraryPath);
      const frozen = { ...o, frozen: true };

      // Online, a call that trusts only the other key: the pinned bundle does not verify, and allowing unsigned
      // artifacts does not help, whether the pinned entry is installed or the cache is empty.
      const signed = await entryFiles(first.dir);
      const otherAllowing = { ...frozen, trustedKeys: otherKeys, allowUnsigned: true };
      await wantUntrusted('frozen online, the pinned bundle not verifying, unsigned allowed', () => doEnsure(SIGNED.spelling, otherAllowing));
      expect(await entryFiles(first.dir), 'the pinned entry changed on disk').toEqual(signed);
      const empty = await newCache();
      await wantUntrusted('frozen online into an empty cache, the pinned bundle not verifying, unsigned allowed', () =>
        doEnsure(SIGNED.spelling, { ...otherAllowing, cacheDir: empty }),
      );

      // The pinned entry, as a call that trusted another key left it.
      await rewriteRecord(first.dir, (doc) => {
        doc.signed_by = otherId;
      });
      const before = await entryFiles(first.dir);

      await wantUntrusted('frozen and offline, signer not trusted', () => doEnsure(SIGNED.spelling, { ...frozen, offline: true }), NOT_TRUSTED);
      expect(await entryFiles(first.dir), 'the refused entry changed on disk').toEqual(before);
      await wantUntrusted('frozen and offline, unsigned allowed', () => doEnsure(SIGNED.spelling, { ...frozen, offline: true, allowUnsigned: true }), NOT_TRUSTED);
      expect(await entryFiles(first.dir), 'the refused entry changed on disk').toEqual(before);

      const res = await doEnsure(SIGNED.spelling, frozen);
      expect({ signedBy: res.signedBy, alreadyInstalled: res.alreadyInstalled }).toEqual({ signedBy: testId, alreadyInstalled: false });
      expect(await recordSigner(res.dir)).toBe(testId);
      expect(await fileSha(res.libraryPath)).toBe(signedSha);
    });

    it("a system directory's records are under the same rule, and are never written to", async () => {
      const seed = await newCache();
      const installed = await doEnsure(UNSIGNED.spelling, options(seed, UNSIGNED.caseId, { allowUnsigned: true }));
      const system = path.resolve(installed.dir, '../../..');
      const before = await entryFiles(installed.dir);
      const o = options(await newCache(), UNSIGNED.caseId, { systemDirs: [system] });

      await wantUntrusted('resolveInstalled over a system directory', () => doResolveInstalled(installed.version, o), NO_SIGNATURE);
      await wantUntrusted('offline over a system directory', () => doEnsure(installed.version, { ...o, offline: true }), NO_SIGNATURE);
      wantUnsignedServe(
        'resolveInstalled over a system directory, unsigned allowed',
        await doResolveInstalled(installed.version, { ...o, allowUnsigned: true }),
      );
      expect(await entryFiles(installed.dir), "the system directory's entry changed on disk").toEqual(before);
    });
  });
}
