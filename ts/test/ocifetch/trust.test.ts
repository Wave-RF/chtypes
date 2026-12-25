/**
 * Which installed entry may answer a call (`docs/guides/fetch-v1.md`): one
 * signed by a key in the call's own trust list, or any entry when the call
 * allows unsigned artifacts. Every case installs, publishes and signs for
 * itself (`../support/trust-fixtures.ts`), and reads the library's bytes off
 * the disk as well as the record beside them.
 */

import { existsSync } from 'node:fs';
import { mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MEDIA_TYPE_BUNDLE, PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_GOLDENS, TEXT_HINT_ALLOW_UNSIGNED, TEXT_PINNED_BUNDLE_NOT_VERIFIED, TEXT_WARNING_UNSIGNED } from '../../src/ocifetch/constants.gen.js';
import { checkInstalled, ensure, fetchSigned, listInstalled, resolveInstalled, verifyInstalled } from '../../src/ocifetch/ensure.js';
import { unsignedHint } from '../../src/ocifetch/channel.js';
import { FetchV1Error } from '../../src/ocifetch/errors.js';
import { isNotFound } from '../../src/ocifetch/http.js';
import { emptyLock, readLock, withPin, writeLock } from '../../src/ocifetch/lock.js';
import { fetchBlobBytesByDigest } from '../../src/ocifetch/oci.js';
import { prune } from '../../src/ocifetch/prune.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { captureIgnoredForTests, resetRevocationMemoForTests, useDevChannelForTests, useOwnFingerprintForTests, useProdV2ForTests } from '../support/active.js';
import { ADVISORY, entryAt, entryDir, FakeRegistry, install, newBuild, newObject, newSigner, noWait, PLATFORM, preseed, recordOf, revocationOf, signatureOf, type TestBuild, type TestSigner, writeEntry } from '../support/trust-fixtures.js';

const A = TEXT_WARNING_UNSIGNED;
const trusted = newSigner();
const unknown = newSigner();

const NOT_SIGNED = 'an entry installed without a signature was not used';
const UNKNOWN_SIGNER = 'an entry whose signer this call does not trust was not used';
const BOTH = 'an entry installed without a signature and an entry whose signer this call does not trust were not used';
const refusal = (kinds: string, request = '26.8', platform: string = PLATFORM): { code: string; message: string } => ({
  code: 'CHTYPES_ARTIFACT_UNTRUSTED',
  message: `chtypes: ${kinds}, and no other installed artifact satisfies ${request} for ${platform}`,
});

/** The two kinds of entry a call without the opt-in never uses. */
const UNTRUSTED = [
  { kind: 'no signer', signedBy: undefined, text: NOT_SIGNED },
  { kind: 'a signer the call does not trust', signedBy: unknown, text: UNKNOWN_SIGNER },
] as const;

let tmp: string;
let cache: string;
let registry: FakeRegistry;
let restore: () => void;

beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  tmp = await mkdtemp(path.join(os.tmpdir(), 'trust-'));
  // The layout itself: the production channel puts its own directory under an explicit cache.
  cache = path.join(tmp, 'cache', 'v2');
  registry = await FakeRegistry.start();
});

afterEach(async () => {
  restore();
  vi.unstubAllEnvs();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

const options = (extra: FetchV1Options = {}): FetchV1Options => ({
  bases: [registry.base],
  cacheDir: path.join(tmp, 'cache'),
  systemDirs: [],
  trustedKeys: [trusted.key],
  platform: PLATFORM,
  clock: noWait,
  ...extra,
});

/** The code and message a call failed with. */
async function failure(call: Promise<unknown>): Promise<{ code: string; message: string }> {
  try {
    await call;
  } catch (err) {
    if (err instanceof FetchV1Error) return { code: err.code, message: err.message };
    throw err;
  }
  throw new Error('the call did not fail');
}

const code = async (call: Promise<unknown>): Promise<string> => (await failure(call)).code;
const text = (b: TestBuild): string => b.library.toString('utf8');
const libraryOf = async (res: { libraryPath: string } | undefined): Promise<string> => (await readFile(res!.libraryPath)).toString('utf8');
const countOfA = (warnings: readonly string[]): number => warnings.filter((w) => w === A).length;
const keptNewer = (offered: TestBuild, kept: TestBuild): string =>
  `chtypes: the registry offered ${offered.version} build ${offered.build}, older than ${kept.version} build ${kept.build} already installed within 26.8 (monotonic warning); keeping the newer install`;

/** The warning for a build whose listing names no signature, so nothing says whether it is revoked. */
const unchecked = (b: TestBuild): unknown => expect.stringContaining(`revocation status not checked for manifest ${b.manifest.digest}`);

const OLD = newBuild('26.8.1.1', '20260801.000001');
const MID = newBuild('26.8.2.1', '20260802.000001');
const NEW = newBuild('26.8.3.1', '20260803.000001');

describe('an installed entry offline', () => {
  for (const { kind, signedBy, text: why } of UNTRUSTED) {
    it(`with ${kind} is not used: the lookup and an offline fetch refuse it, with the whole text`, async () => {
      await install(cache, OLD, { signedBy });
      expect(await failure(resolveInstalled('26.8', PLATFORM, options()))).toEqual(refusal(why));
      expect(await failure(ensure('26.8', options({ offline: true })))).toEqual(refusal(why));
      expect(registry.requests).toEqual([]);
    });

    it(`with ${kind} is served to a call that allows unsigned artifacts, warned of once, and names no signer or bundle`, async () => {
      const dir = await install(cache, OLD, { signedBy });
      for (const got of [await resolveInstalled('26.8', PLATFORM, options({ allowUnsigned: true })), await ensure('26.8', options({ offline: true, allowUnsigned: true }))]) {
        expect(got?.dir).toBe(dir);
        expect(got?.warnings).toEqual([A]);
        expect(got?.signedBy).toBe('');
        expect(got?.digests).toEqual({ manifest: OLD.manifest.digest, layer: OLD.layer.digest, bundle: '' });
      }
      expect(registry.requests).toEqual([]);
    });
  }

  it('of both kinds names both', async () => {
    await install(cache, OLD);
    await install(cache, NEW, { signedBy: unknown });
    expect(await failure(resolveInstalled('26.8', PLATFORM, options()))).toEqual(refusal(BOTH));
  });

  it('signed by a trusted key is served with no warning, its signer and bundle named', async () => {
    await install(cache, OLD, { signedBy: trusted });
    const got = await resolveInstalled('26.8', PLATFORM, options());
    expect(got?.warnings).toEqual([]);
    expect(got?.signedBy).toBe(trusted.key.keyid);
    expect(got?.digests.bundle).toBe(signatureOf(OLD, trusted).bundle.digest);
    expect(got?.digests.bundleManifest).toBe(signatureOf(OLD, trusted).referrer.digest);
  });

  it('is judged by each call\'s own trust list, and no entry at all is still MISSING', async () => {
    await install(cache, OLD, { signedBy: unknown });
    expect((await resolveInstalled('26.8', PLATFORM, options({ trustedKeys: [unknown.key] })))?.signedBy).toBe(unknown.key.keyid);
    expect(await code(resolveInstalled('26.8', PLATFORM, options()))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
    expect(await resolveInstalled('26.9', PLATFORM, options())).toBeUndefined();
    expect(await code(ensure('26.9', options({ offline: true })))).toBe('CHTYPES_ARTIFACT_MISSING');
  });

  it('in a system directory follows the same rule', async () => {
    const sys = path.join(tmp, 'system');
    const dir = await install(sys, OLD);
    expect(await failure(resolveInstalled('26.8', PLATFORM, options({ systemDirs: [sys] })))).toEqual(refusal(NOT_SIGNED));
    const got = await resolveInstalled('26.8', PLATFORM, options({ systemDirs: [sys], allowUnsigned: true }));
    expect({ dir: got?.dir, warnings: got?.warnings }).toEqual({ dir, warnings: [A] });
  });

  it('is listed and verified as its record stands', async () => {
    await install(cache, OLD, { signedBy: unknown });
    const [listed] = await listInstalled(options());
    expect({ signedBy: listed?.signedBy, bundle: listed?.digests.bundle, warnings: listed?.warnings }).toEqual({
      signedBy: unknown.key.keyid,
      bundle: signatureOf(OLD, unknown).bundle.digest,
      warnings: [],
    });
    expect((await verifyInstalled(options())).map((r) => r.ok)).toEqual([true]);
  });
});

describe("an entry that holds another build's record", () => {
  // OLD is the build asked for. Its entry holds what an install of `other` writes.
  const SAME_LINE = newBuild('26.8.9.9', '20260901.000001');
  const OTHER_LINE = newBuild('26.9.1.1', '20260901.000002');
  let lockPath: string;
  let dir: string;
  beforeEach(async () => {
    lockPath = path.join(tmp, 'chtypes.lock');
    const pin = { version: OLD.version, build: OLD.build, manifest: OLD.manifest.digest, layer: OLD.layer.digest, bundle: signatureOf(OLD, trusted).bundle.digest };
    await writeLock(lockPath, withPin(withPin(emptyLock(), '26.8', PLATFORM, pin), OLD.version, PLATFORM, pin));
    dir = entryDir(cache, OLD);
    registry.publish('26.8', OLD);
    registry.publish(OLD.version, OLD);
    registry.sign(OLD, trusted);
  });

  for (const other of [SAME_LINE, OTHER_LINE]) {
    for (const besideIt of [false, true]) {
      describe(`(of ${other.version}, ${besideIt ? 'which is installed too' : 'which is not installed itself'})`, () => {
        beforeEach(async () => {
          await writeEntry(dir, other, { signedBy: trusted });
          // A build of this line that is really there answers for the line, so only the other line's is put beside it.
          if (besideIt) await install(cache, other === SAME_LINE ? OTHER_LINE : other, { signedBy: trusted });
        });

        for (const request of ['26.8', OLD.version]) {
          for (const frozen of [false, true]) {
            it(`does not answer a fetch of ${request}${frozen ? ' under --frozen' : ''}: the build is installed in its place`, async () => {
              const got = await ensure(request, options(frozen ? { frozen, lockPath } : {}));
              expect(got).toMatchObject({ version: OLD.version, dir, alreadyInstalled: false, warnings: [] });
              expect(got.digests.manifest).toBe(OLD.manifest.digest);
              expect(await entryAt(dir)).toEqual({ library: text(OLD), signedBy: trusted.key.keyid });
              expect((await checkInstalled(got, options())).error).toBeUndefined();
            });

            it(`is not installed for an offline fetch of ${request}${frozen ? ' under --frozen' : ''}`, async () => {
              expect(await code(ensure(request, options({ offline: true, ...(frozen ? { frozen, lockPath } : {}) })))).toBe('CHTYPES_ARTIFACT_MISSING');
              expect(registry.requests).toEqual([]);
            });
          }

          it(`is not found by an open of ${request}`, async () => {
            expect(await resolveInstalled(request, PLATFORM, options())).toBeUndefined();
          });
        }

        it('is not used by an open that found the build before', async () => {
          await writeEntry(dir, OLD, { signedBy: trusted });
          const found = await resolveInstalled('26.8', PLATFORM, options());
          expect(found?.version).toBe(OLD.version);
          await writeEntry(dir, other, { signedBy: trusted });
          expect((await checkInstalled(found!, options())).error?.code).toBe('CHTYPES_ARTIFACT_MISSING');
        });
      });
    }
  }

  it('does not answer for the build its record names either, nor is it kept as a newer install', async () => {
    await writeEntry(dir, SAME_LINE, { signedBy: trusted });
    expect(await resolveInstalled(SAME_LINE.version, PLATFORM, options())).toBeUndefined();
    const mid = newBuild('26.8.5.5', '20260815.000001');
    registry.publish('26.8', mid);
    registry.sign(mid, trusted);
    expect(await ensure('26.8', options())).toMatchObject({ version: mid.version, dir: entryDir(cache, mid), warnings: [] });
  });
});

describe('checkInstalled', () => {
  for (const { kind, signedBy, text: why } of UNTRUSTED) {
    it(`refuses a build with ${kind}, with no request, and lets a call that allows unsigned artifacts use it, warned of once`, async () => {
      await install(cache, OLD, { signedBy });
      const listed = (await listInstalled(options()))[0]!;
      const refused = await checkInstalled({ ...listed, request: '26.8' }, options());
      expect(refused.error?.message).toBe(refusal(why).message);
      expect(refused.error?.code).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
      expect(registry.requests).toEqual([]);
      const unsigned = options({ allowUnsigned: true, offline: true });
      // By the lookup, whose warning the check does not repeat, or, for an entry found without one, by the check.
      const found = (await resolveInstalled('26.8', PLATFORM, unsigned))!;
      expect(found.warnings).toEqual([A]);
      expect(await checkInstalled(found, unsigned)).toEqual({ warnings: [], error: undefined });
      expect(await checkInstalled(listed, unsigned)).toEqual({ warnings: [A], error: undefined });
    });
  }
});

describe('the order installed entries answer in', () => {
  it('puts a trusted entry before a newer untrusted one, opt-in off or on', async () => {
    const signed = await install(cache, OLD, { signedBy: trusted });
    await install(cache, MID, { signedBy: unknown });
    await install(cache, NEW);
    for (const allowUnsigned of [false, true]) {
      const got = await resolveInstalled('26.8', PLATFORM, options({ allowUnsigned }));
      expect({ dir: got?.dir, warnings: got?.warnings }).toEqual({ dir: signed, warnings: [] });
    }
  });

  it('puts a trusted entry of a system directory before a newer untrusted one of the cache', async () => {
    const sys = path.join(tmp, 'system');
    const signed = await install(sys, OLD, { signedBy: trusted });
    await install(cache, NEW);
    const got = await resolveInstalled('26.8', PLATFORM, options({ systemDirs: [sys], allowUnsigned: true }));
    expect({ dir: got?.dir, warnings: got?.warnings }).toEqual({ dir: signed, warnings: [] });
  });

  it('is the newest among trusted entries, and the newest among untrusted ones when those are all there is', async () => {
    await install(cache, OLD, { signedBy: trusted });
    const newest = await install(cache, MID, { signedBy: trusted });
    expect((await resolveInstalled('26.8', PLATFORM, options()))?.dir).toBe(newest);

    const other = path.join(tmp, 'other', 'v2');
    await install(other, OLD, { signedBy: unknown });
    const unsignedNewest = await install(other, NEW);
    const got = await resolveInstalled('26.8', PLATFORM, options({ cacheDir: path.join(tmp, 'other'), allowUnsigned: true }));
    expect({ dir: got?.dir, warnings: got?.warnings }).toEqual({ dir: unsignedNewest, warnings: [A] });
  });
});

describe('a pre-seeded build', () => {
  it('installs over an untrusted entry of the same build, and answers offline with the signed bytes', async () => {
    const dir = await install(cache, OLD, { library: Buffer.from('other bytes') });
    await preseed(cache, OLD, trusted);
    for (const allowUnsigned of [false, true]) {
      const got = await ensure('26.8', options({ offline: true, allowUnsigned }));
      expect({ dir: got.dir, warnings: got.warnings, signedBy: got.signedBy }).toEqual({ dir, warnings: [], signedBy: trusted.key.keyid });
      expect(await entryAt(dir)).toEqual({ library: text(OLD), signedBy: trusted.key.keyid });
    }
  });

  it('in a system directory is installed beside that directory\'s own untrusted entry', async () => {
    const sys = path.join(tmp, 'system');
    const theirs = await install(sys, OLD, { library: Buffer.from('other bytes') });
    await preseed(sys, OLD, trusted);
    const got = await ensure('26.8', options({ offline: true, systemDirs: [sys] }));
    expect(got.dir).toBe(entryDir(cache, OLD));
    expect(await libraryOf(got)).toBe(text(OLD));
    expect(await entryAt(theirs)).toEqual({ library: 'other bytes', signedBy: null });
  });

  it('counts as already installed: the call that unpacks it downloads nothing', async () => {
    await preseed(cache, OLD, trusted);
    const lockPath = path.join(tmp, 'chtypes.lock');
    const pin = { version: OLD.version, build: OLD.build, manifest: OLD.manifest.digest, layer: OLD.layer.digest, bundle: signatureOf(OLD, trusted).bundle.digest };
    await writeLock(lockPath, withPin(emptyLock(), '26.8', PLATFORM, pin));
    const lookups = [
      () => resolveInstalled('26.8', PLATFORM, options()),
      () => ensure('26.8', options({ offline: true })),
      () => ensure('26.8', options({ offline: true, frozen: true, lockPath })),
    ];
    for (const lookup of lookups.slice(0, 2)) {
      await rm(path.join(cache, 'unpacked'), { recursive: true, force: true });
      expect((await lookup())?.alreadyInstalled).toBe(true);
    }
    // Unpacked now, so a pinned lookup finds it too.
    for (const lookup of lookups) expect((await lookup())?.alreadyInstalled).toBe(true);
    expect(registry.requests).toEqual([]);
  });

  it('is answered before a newer untrusted entry', async () => {
    await install(cache, NEW);
    await preseed(cache, OLD, trusted);
    const got = await resolveInstalled('26.8', PLATFORM, options({ allowUnsigned: true }));
    expect({ version: got?.version, warnings: got?.warnings }).toEqual({ version: OLD.version, warnings: [] });
  });

  it('whose only signature is another key\'s leaves the untrusted entry as it was', async () => {
    const dir = await install(cache, OLD, { library: Buffer.from('other bytes') });
    await preseed(cache, OLD, unknown);
    expect(await failure(resolveInstalled('26.8', PLATFORM, options()))).toEqual(refusal(NOT_SIGNED));
    expect(await entryAt(dir)).toEqual({ library: 'other bytes', signedBy: null });
  });
});

describe('a fetch of a build installed untrusted', () => {
  for (const { kind, signedBy } of UNTRUSTED) {
    for (const allowUnsigned of [false, true]) {
      it(`(${kind}, unsigned artifacts ${allowUnsigned ? 'allowed' : 'not allowed'}) installs the signed bytes over it when a signature verifies`, async () => {
        registry.publish('26.8', OLD);
        registry.sign(OLD, trusted);
        const dir = await install(cache, OLD, { signedBy, library: Buffer.from('other bytes') });
        const got = await ensure('26.8', options({ allowUnsigned }));
        expect(got.warnings).toEqual([]);
        expect({ dir: got.dir, signedBy: got.signedBy, alreadyInstalled: got.alreadyInstalled }).toEqual({ dir, signedBy: trusted.key.keyid, alreadyInstalled: false });
        expect(await entryAt(dir)).toEqual({ library: text(OLD), signedBy: trusted.key.keyid });
        expect(await readdir(path.dirname(dir))).toEqual([path.basename(dir)]);
        // The next fetch finds it trusted, and downloads nothing.
        const layers = registry.count(`blobs/${OLD.layer.digest}`);
        expect((await ensure('26.8', options())).alreadyInstalled).toBe(true);
        expect(registry.count(`blobs/${OLD.layer.digest}`)).toBe(layers);
      });
    }

    it(`(${kind}) is UNTRUSTED when nothing verifies, and leaves the entry as it was`, async () => {
      registry.publish('26.8', OLD);
      registry.sign(OLD, unknown);
      const dir = await install(cache, OLD, { signedBy, library: Buffer.from('other bytes') });
      const got = await failure(ensure('26.8', options()));
      expect(got.code).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
      expect(got.message).toContain(`no referrer of ${OLD.manifest.digest} verified under a trusted key`);
      expect(await entryAt(dir)).toEqual({ library: 'other bytes', signedBy: signedBy?.key.keyid ?? null });
      expect(registry.count(`blobs/${OLD.layer.digest}`)).toBe(0);
    });

    it(`(${kind}) serves the entry with one warning when nothing verifies and unsigned artifacts are allowed, asking for no config and no layer`, async () => {
      registry.publish('26.8', OLD);
      registry.sign(OLD, unknown);
      const dir = await install(cache, OLD, { signedBy, library: Buffer.from('other bytes') });
      const got = await ensure('26.8', options({ allowUnsigned: true }));
      expect(got.warnings).toEqual([A]);
      expect({ dir: got.dir, signedBy: got.signedBy, bundle: got.digests.bundle, alreadyInstalled: got.alreadyInstalled }).toEqual({ dir, signedBy: '', bundle: '', alreadyInstalled: true });
      expect(got.digests).not.toHaveProperty('bundleManifest');
      expect(await entryAt(dir)).toEqual({ library: 'other bytes', signedBy: signedBy?.key.keyid ?? null });
      expect(registry.count(`blobs/${OLD.layer.digest}`)).toBe(0);
      expect(registry.count(`blobs/${OLD.config.digest}`)).toBe(0);
    });
  }

  it('an unsigned first install warns once, and so does every later call that uses it', async () => {
    registry.publish('26.8', OLD);
    const first = await ensure('26.8', options({ allowUnsigned: true }));
    expect(first.warnings).toEqual([A, unchecked(OLD)]);
    expect(first.signedBy).toBe('');
    expect(countOfA((await ensure('26.8', options({ allowUnsigned: true }))).warnings)).toBe(1);
    expect((await ensure('26.8', options({ allowUnsigned: true, offline: true }))).warnings).toEqual([A]);
  });
});

describe('a signature source that cannot be read', () => {
  const signatureBlob = signatureOf(OLD, trusted);
  const faults = [
    { name: 'a listing that answers 503', break: () => registry.answer(`referrers/${OLD.manifest.digest}`, 503), want: 'CHTYPES_SOURCE_UNREACHABLE' },
    { name: 'a listing that answers 403', break: () => registry.answer(`referrers/${OLD.manifest.digest}`, 403), want: 'CHTYPES_SOURCE_FORBIDDEN' },
    { name: 'a listing that is not one', break: () => registry.answer(`referrers/${OLD.manifest.digest}`, 200, '"no"'), want: 'CHTYPES_SOURCE_UNREACHABLE' },
    { name: 'a fallback tag that answers 401', break: () => registry.answer(`manifests/sha256-${OLD.manifest.digest.slice('sha256:'.length)}`, 401), want: 'CHTYPES_SOURCE_UNAUTHORIZED' },
    {
      name: 'a listed signature whose manifest answers 503',
      break: () => {
        registry.sign(OLD, trusted);
        registry.answer(`manifests/${signatureBlob.referrer.digest}`, 503);
      },
      want: 'CHTYPES_SOURCE_UNREACHABLE',
    },
    {
      name: 'a listed signature whose bundle answers 403',
      break: () => {
        registry.sign(OLD, trusted);
        registry.answer(`blobs/${signatureBlob.bundle.digest}`, 403);
      },
      want: 'CHTYPES_SOURCE_FORBIDDEN',
    },
  ];
  // Signing is deterministic (ed25519), so the registry lists the same two objects.
  for (const f of faults) {
    for (const installed of [false, true]) {
      it(`(${f.name}) fails a call that allows unsigned artifacts with its own code, ${installed ? 'an untrusted entry installed' : 'nothing installed'}`, async () => {
        registry.publish('26.8', OLD);
        f.break();
        if (installed) await install(cache, OLD);
        expect(await code(ensure('26.8', options({ allowUnsigned: true })))).toBe(f.want);
        expect(await code(resolveBuilds('26.8', options({ allowUnsigned: true })))).toBe(f.want);
        // Without the opt-in nothing verified, as ever.
        expect(await code(ensure('26.8', options()))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
      });
    }
  }

  it('is either of the two listing lookups, whatever the other answers, unless a signature still verifies', async () => {
    const tag = `manifests/sha256-${OLD.manifest.digest.slice('sha256:'.length)}`;
    const listing = (signer: TestSigner): string => {
      const { referrer } = registry.sign(OLD, signer);
      const { mediaType, digest, size } = referrer;
      return JSON.stringify({ schemaVersion: 2, manifests: [{ mediaType, digest, size, artifactType: MEDIA_TYPE_BUNDLE }] });
    };
    registry.publish('26.8', OLD);
    registry.answer(`referrers/${OLD.manifest.digest}`, 403);
    registry.answer(tag, 503);
    // Both unread: the first one's code.
    expect(await code(ensure('26.8', options({ allowUnsigned: true })))).toBe('CHTYPES_SOURCE_FORBIDDEN');
    // The tag lists only another key's signature: the API is still unread.
    registry.answer(tag, 200, listing(unknown));
    expect(await code(ensure('26.8', options({ allowUnsigned: true })))).toBe('CHTYPES_SOURCE_FORBIDDEN');
    registry.answer(tag, 200, listing(trusted));
    expect(await ensure('26.8', options({ allowUnsigned: true }))).toMatchObject({ signedBy: trusted.key.keyid, alreadyInstalled: false });
  });

  it('is not a 404: a listed signature the registry does not hold is passed over', async () => {
    registry.publish('26.8', OLD);
    registry.sign(OLD, trusted);
    registry.answer(`manifests/${signatureBlob.referrer.digest}`, 404);
    expect((await ensure('26.8', options({ allowUnsigned: true }))).warnings).toEqual([A]);
  });

  it('is not a 404 on one base and a failure on another, in either order; with no 404 it is', async () => {
    const other = await FakeRegistry.start();
    try {
      const { bundle } = registry.sign(OLD, trusted);
      registry.answer(`blobs/${bundle.digest}`, 503);
      const read = (...bases: string[]): Promise<unknown> =>
        fetchBlobBytesByDigest(bases, bundle, { clock: noWait, maxBytes: 0 }).then(
          () => 'read',
          (err: unknown) => isNotFound(err),
        );
      expect(await read(registry.base, other.base)).toBe(true);
      expect(await read(other.base, registry.base)).toBe(true);
      expect(await read(registry.base)).toBe(false);
      expect(await read(other.base)).toBe(true);
    } finally {
      await other.stop();
    }
  });

  it('is not a base that gives no listing: an unreachable base before it leaves the answer unsigned', async () => {
    registry.publish('26.8', OLD);
    const dead = 'http://127.0.0.1:9/chtypes/v2';
    expect((await ensure('26.8', options({ allowUnsigned: true, bases: [dead, registry.base] }))).warnings).toEqual([A, unchecked(OLD)]);
  });

  it('fails a lock written for another platform the same way', async () => {
    const arm = newBuild('26.8.1.1', '20260801.000001', { platform: 'linux-arm64' });
    registry.publish('26.8', OLD, arm);
    registry.sign(OLD, trusted);
    registry.answer(`referrers/${arm.manifest.digest}`, 503);
    const lockPath = path.join(tmp, 'chtypes.lock');
    expect(await code(ensure('26.8', options({ allowUnsigned: true, lockWrite: true, lockPath })))).toBe('CHTYPES_SOURCE_UNREACHABLE');
    expect(existsSync(lockPath)).toBe(false);
    // Without the opt-in that platform is left out of the lock.
    await ensure('26.8', options({ lockWrite: true, lockPath }));
    expect(Object.keys((await readLock(lockPath))!.requests['26.8']!)).toEqual([PLATFORM]);
  });

  it('fails an update of a lock the same way, and leaves the lock as it was', async () => {
    const other = newBuild('26.9.1.1', '20260901.000001');
    registry.publish('26.8', OLD);
    registry.sign(OLD, trusted);
    registry.publish('26.9', other);
    const { bundle } = registry.sign(other, trusted);
    const lockPath = path.join(tmp, 'chtypes.lock');
    const pin = { version: other.version, build: other.build, manifest: other.manifest.digest, layer: other.layer.digest, bundle: bundle.digest };
    await writeLock(lockPath, withPin(emptyLock(), '26.9', PLATFORM, pin));
    const before = await readFile(lockPath, 'utf8');
    registry.answer(`referrers/${other.manifest.digest}`, 503);
    expect(await code(ensure('26.8', options({ allowUnsigned: true, update: true, lockPath })))).toBe('CHTYPES_SOURCE_UNREACHABLE');
    expect(await readFile(lockPath, 'utf8')).toBe(before);
  });
});

describe('a newer install beside the build the registry offers', () => {
  for (const { kind, signedBy } of UNTRUSTED) {
    for (const allowUnsigned of [false, true]) {
      it(`(${kind}, unsigned artifacts ${allowUnsigned ? 'allowed' : 'not allowed'}) is never kept over a signed one, fresh or installed`, async () => {
        registry.publish('26.8', OLD);
        registry.sign(OLD, trusted);
        await install(cache, NEW, { signedBy });
        for (const alreadyInstalled of [false, true]) {
          const got = await ensure('26.8', options({ allowUnsigned }));
          expect({ version: got.version, warnings: got.warnings, alreadyInstalled: got.alreadyInstalled }).toEqual({ version: OLD.version, warnings: [], alreadyInstalled });
          expect(await libraryOf(got)).toBe(text(OLD));
        }
      });
    }
  }

  it('is kept over a signed one when it is signed too, fresh or installed', async () => {
    registry.publish('26.8', OLD);
    registry.sign(OLD, trusted);
    registry.sign(NEW, trusted);
    const newer = await install(cache, NEW, { signedBy: trusted });
    expect(await ensure('26.8', options())).toMatchObject({ dir: newer, warnings: [keptNewer(OLD, NEW)] });
    await install(cache, OLD, { signedBy: trusted });
    expect(await ensure('26.8', options())).toMatchObject({ dir: newer, warnings: [keptNewer(OLD, NEW)] });
  });

  it('is kept over an unsigned one, whose revocation is looked for first: signed, with no unsigned warning; unsigned, with it', async () => {
    registry.publish('26.8', OLD);
    registry.sign(NEW, trusted);
    const newer = await install(cache, NEW, { signedBy: trusted });
    expect(await ensure('26.8', options({ allowUnsigned: true }))).toMatchObject({ dir: newer, warnings: [unchecked(OLD), keptNewer(OLD, NEW)], signedBy: trusted.key.keyid });

    resetRevocationMemoForTests();
    await install(cache, NEW, { signedBy: unknown });
    const got = await ensure('26.8', options({ allowUnsigned: true }));
    expect(got).toMatchObject({ dir: newer, signedBy: '' });
    expect(got.warnings).toEqual([A, unchecked(OLD), keptNewer(OLD, NEW)]);
    expect(registry.count(`blobs/${OLD.layer.digest}`)).toBe(0);
  });

  it('and a newer unsigned build still installs beside an older signed one, which every lookup then prefers', async () => {
    registry.publish('26.8', NEW);
    const signed = await install(cache, OLD, { signedBy: trusted });
    const got = await ensure('26.8', options({ allowUnsigned: true }));
    expect({ version: got.version, warnings: got.warnings }).toEqual({ version: NEW.version, warnings: [A, unchecked(NEW)] });
    const looked = await resolveInstalled('26.8', PLATFORM, options({ allowUnsigned: true }));
    expect({ dir: looked?.dir, warnings: looked?.warnings }).toEqual({ dir: signed, warnings: [] });
  });

  it('is the newest trusted one of several, beside an unsigned build', async () => {
    registry.publish('26.8', OLD);
    registry.sign(MID, trusted);
    const signed = await install(cache, MID, { signedBy: trusted });
    await install(cache, NEW);
    const got = await ensure('26.8', options({ allowUnsigned: true }));
    expect({ dir: got.dir, warnings: got.warnings }).toEqual({ dir: signed, warnings: [unchecked(OLD), keptNewer(OLD, MID)] });
  });

  it('is not kept over a trusted install of the offered build, even when the registry names no signature any more', async () => {
    registry.publish('26.8', OLD);
    const signed = await install(cache, OLD, { signedBy: trusted });
    await install(cache, NEW);
    const got = await ensure('26.8', options({ allowUnsigned: true }));
    expect({ dir: got.dir, signedBy: got.signedBy, unsigned: countOfA(got.warnings) }).toEqual({ dir: signed, signedBy: trusted.key.keyid, unsigned: 0 });
    expect(got.warnings).toHaveLength(1);
    expect(got.warnings[0]).toContain(`revocation status not checked for manifest ${OLD.manifest.digest}`);
    resetRevocationMemoForTests();
    const required = await failure(ensure('26.8', options({ allowUnsigned: true, requireRevocationCheck: true })));
    expect(required.message).toContain('revocation status not checked');
  });
});

describe('prune', () => {
  const dirsLeft = async (): Promise<string[]> => (await readdir(path.join(cache, 'unpacked', 'sha256'))).filter((n) => /^[0-9a-f]{64}$/.test(n)).sort();
  const names = (...builds: TestBuild[]): string[] => builds.map((b) => path.basename(entryDir(cache, b))).sort();

  it('keeps a signed build a newer untrusted one follows', async () => {
    await install(cache, OLD, { signedBy: trusted });
    await install(cache, MID, { signedBy: unknown });
    await install(cache, NEW);
    const got = await prune(options(), { keep: 1 });
    // The older of the two untrusted builds has a newer one at least as trusted.
    expect(got.map((s) => s.version)).toEqual([MID.version]);
    expect(await dirsLeft()).toEqual(names(OLD, NEW));
  });

  it('removes an untrusted build a newer signed one follows, and counts only builds at least as trusted toward keep', async () => {
    await install(cache, OLD);
    await install(cache, MID, { signedBy: trusted });
    expect((await prune(options(), { keep: 1, dryRun: true })).map((s) => s.version)).toEqual([OLD.version]);
    await install(cache, NEW);
    // Two newer builds follow OLD, one follows MID and it is not as trusted.
    expect((await prune(options(), { keep: 2 })).map((s) => s.version)).toEqual([OLD.version]);
    expect(await dirsLeft()).toEqual(names(MID, NEW));
  });

  it('judges by this call\'s trust list', async () => {
    await install(cache, OLD, { signedBy: trusted });
    await install(cache, NEW, { signedBy: unknown });
    expect(await prune(options(), { keep: 1, dryRun: true })).toEqual([]);
    expect((await prune(options({ trustedKeys: [trusted.key, unknown.key] }), { keep: 1, dryRun: true })).map((s) => s.version)).toEqual([OLD.version]);
  });
});

describe('a stored revocation', () => {
  it('of a replaced entry stays with the build, byte for byte, and refuses it offline', async () => {
    const revocation = revocationOf(OLD, trusted);
    const dir = await install(cache, OLD, { library: Buffer.from('other bytes'), revocation });
    await preseed(cache, OLD, trusted);
    const got = await failure(ensure('26.8', options({ offline: true })));
    expect(got.code).toBe('CHTYPES_ARTIFACT_REVOKED');
    expect(got.message).toContain(ADVISORY);
    // The signed build replaced the entry, and its revocation came with it.
    expect(await entryAt(dir)).toEqual({ library: text(OLD), signedBy: trusted.key.keyid });
    expect((await readFile(path.join(dir, 'revocation.json'))).equals(revocation)).toBe(true);
  });

  it('that verifies under no trusted key is carried unchanged too', async () => {
    const revocation = revocationOf(OLD, unknown);
    const dir = await install(cache, OLD, { revocation });
    await preseed(cache, OLD, trusted);
    const got = await ensure('26.8', options({ offline: true }));
    expect(got.warnings).toHaveLength(1);
    expect(got.warnings[0]).toContain('does not verify and is ignored');
    expect((await entryAt(dir)).signedBy).toBe(trusted.key.keyid);
    expect((await readFile(path.join(dir, 'revocation.json'))).equals(revocation)).toBe(true);
  });

  for (const other of [false, true]) {
    it(`in a system directory refuses a trusted build in the cache${other ? ", whatever build that directory's own record names" : ''}`, async () => {
      const sys = path.join(tmp, 'system');
      registry.publish('26.8', OLD);
      registry.sign(OLD, trusted);
      await install(cache, OLD, { signedBy: trusted });
      const record = other ? { build: '20990101.000000', predicate: newBuild('26.8.1.1', '20990101.000000').predicate } : {};
      await install(sys, OLD, { revocation: revocationOf(OLD, trusted), record });
      const held = options({ systemDirs: [sys] });
      expect(await code(ensure('26.8', { ...held, offline: true }))).toBe('CHTYPES_ARTIFACT_REVOKED');
      expect(await code(ensure('26.8', held))).toBe('CHTYPES_ARTIFACT_REVOKED');
      const found = (await resolveInstalled('26.8', PLATFORM, held))!;
      expect((await checkInstalled(found, held)).error?.code).toBe('CHTYPES_ARTIFACT_REVOKED');
      const cached = (await verifyInstalled(held)).find((r) => r.dir === entryDir(cache, OLD));
      expect(cached?.revocation?.advisories.map((a) => a.id)).toEqual([ADVISORY]);
      // Nothing is copied out of the system directory.
      expect(existsSync(path.join(entryDir(cache, OLD), 'revocation.json'))).toBe(false);
      // The override still applies, with one warning.
      const allowed = await ensure('26.8', { ...held, offline: true, allowRevoked: true });
      expect(allowed.warnings).toHaveLength(1);
      expect(allowed.warnings[0]).toContain('allowing a revoked build');
    });
  }

  it('refuses a fresh install before its layer is requested, and a pinned one', async () => {
    const sys = path.join(tmp, 'system');
    registry.publish('26.8', OLD);
    const { bundle } = registry.sign(OLD, trusted);
    await install(sys, OLD, { revocation: revocationOf(OLD, trusted) });
    const held = options({ systemDirs: [sys] });
    expect(await code(ensure('26.8', held))).toBe('CHTYPES_ARTIFACT_REVOKED');
    const lockPath = path.join(tmp, 'chtypes.lock');
    await writeLock(
      lockPath,
      withPin(emptyLock(), '26.8', PLATFORM, { version: OLD.version, build: OLD.build, manifest: OLD.manifest.digest, layer: OLD.layer.digest, bundle: bundle.digest }),
    );
    expect(await code(ensure('26.8', { ...held, frozen: true, lockPath }))).toBe('CHTYPES_ARTIFACT_REVOKED');
    expect(registry.count(`blobs/${OLD.layer.digest}`)).toBe(0);
    expect(existsSync(entryDir(cache, OLD))).toBe(false);
  });

  it('of an untrusted entry refuses the signed build a fetch would put in its place', async () => {
    registry.publish('26.8', OLD);
    registry.sign(OLD, trusted);
    const dir = await install(cache, OLD, { revocation: revocationOf(OLD, trusted) });
    expect(await code(ensure('26.8', options()))).toBe('CHTYPES_ARTIFACT_REVOKED');
    expect((await entryAt(dir)).signedBy).toBeNull();
    const allowed = await ensure('26.8', options({ allowRevoked: true }));
    expect(allowed.warnings).toHaveLength(1);
    expect((await entryAt(dir)).signedBy).toBe(trusted.key.keyid);
    expect(await code(ensure('26.8', options({ offline: true })))).toBe('CHTYPES_ARTIFACT_REVOKED');
  });
});

describe('a build a lock pins', () => {
  let lockPath: string;
  beforeEach(async () => {
    lockPath = path.join(tmp, 'chtypes.lock');
    const pin = { version: OLD.version, build: OLD.build, manifest: OLD.manifest.digest, layer: OLD.layer.digest, bundle: signatureOf(OLD, trusted).bundle.digest };
    await writeLock(lockPath, withPin(emptyLock(), '26.8', PLATFORM, pin));
  });
  const pinned = (extra: FetchV1Options = {}): FetchV1Options => options({ frozen: true, lockPath, ...extra });

  for (const { kind, signedBy, text: why } of UNTRUSTED) {
    it(`installed with ${kind} is not used offline, and online the signed bytes replace it`, async () => {
      const dir = await install(cache, OLD, { signedBy, library: Buffer.from('other bytes') });
      for (const allowUnsigned of [false, true]) {
        expect(await failure(ensure('26.8', pinned({ offline: true, allowUnsigned })))).toEqual(refusal(why));
      }
      registry.publish('26.8', OLD);
      registry.sign(OLD, trusted);
      const got = await ensure('26.8', pinned({ allowUnsigned: true }));
      expect({ dir: got.dir, signedBy: got.signedBy, warnings: got.warnings }).toEqual({ dir, signedBy: trusted.key.keyid, warnings: [] });
      expect(await entryAt(dir)).toEqual({ library: text(OLD), signedBy: trusted.key.keyid });
    });
  }

  it('is refused when its bundle does not verify, unsigned artifacts allowed or not, an entry of it installed or not, and its layer is never requested', async () => {
    const other = signatureOf(OLD, unknown).bundle.digest;
    await writeLock(lockPath, withPin(emptyLock(), '26.8', PLATFORM, { version: OLD.version, build: OLD.build, manifest: OLD.manifest.digest, layer: OLD.layer.digest, bundle: other }));
    registry.publish('26.8', OLD);
    registry.sign(OLD, unknown);
    for (const installed of [undefined, { signedBy: unknown }, {}]) {
      if (installed !== undefined) await install(cache, OLD, installed);
      for (const allowUnsigned of [false, true]) {
        expect(await failure(ensure('26.8', pinned({ allowUnsigned })))).toEqual({
          code: 'CHTYPES_ARTIFACT_UNTRUSTED',
          message: `chtypes: ${TEXT_PINNED_BUNDLE_NOT_VERIFIED}`,
        });
      }
    }
    expect(registry.count(`blobs/${OLD.layer.digest}`)).toBe(0);
    expect(registry.count(`blobs/${OLD.config.digest}`)).toBe(0);
  });

  it('installed under another key but with the pinned bundle\'s digest is not used either', async () => {
    const bundleDigest = signatureOf(OLD, trusted).bundle.digest;
    await install(cache, OLD, { signedBy: unknown, record: { bundleDigest } });
    expect(await failure(ensure('26.8', pinned({ offline: true })))).toEqual(refusal(UNKNOWN_SIGNER));
  });

  it('is looked for in every directory: a trusted match first, then a trusted entry that disagrees with the pin, then an untrusted one, then nothing', async () => {
    const sys = path.join(tmp, 'system');
    const offline = pinned({ offline: true, systemDirs: [sys] });
    expect(await code(ensure('26.8', offline))).toBe('CHTYPES_ARTIFACT_MISSING');
    await install(cache, OLD);
    expect(await code(ensure('26.8', offline))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
    const disagrees = { bundleDigest: `sha256:${'7'.repeat(64)}` };
    await install(sys, OLD, { signedBy: trusted, record: disagrees });
    expect(await code(ensure('26.8', offline))).toBe('CHTYPES_ARTIFACT_PINNED');
    const dir = await install(sys, OLD, { signedBy: trusted });
    expect((await ensure('26.8', offline)).dir).toBe(dir);
  });
});

describe('writing a lock', () => {
  const text9 = `chtypes: --lock: no trusted signature covers the build for ${PLATFORM}, and a lock never pins an unsigned build`;
  let locking: FetchV1Options;
  let lockPath: string;
  beforeEach(() => {
    lockPath = path.join(tmp, 'chtypes.lock');
    locking = options({ allowUnsigned: true, lockWrite: true, lockPath });
  });

  it('refuses a build with no signature before its layer is requested, and writes nothing', async () => {
    registry.publish('26.8', OLD);
    expect(await failure(ensure('26.8', locking))).toEqual({ code: 'CHTYPES_ARTIFACT_UNTRUSTED', message: text9 });
    expect(registry.count(`blobs/${OLD.layer.digest}`)).toBe(0);
    expect(existsSync(lockPath)).toBe(false);
    expect(existsSync(entryDir(cache, OLD))).toBe(false);
  });

  for (const { kind, signedBy } of UNTRUSTED) {
    it(`refuses a build installed with ${kind}, and one kept as the newer install`, async () => {
      registry.publish('26.8', OLD);
      await install(cache, OLD, { signedBy });
      expect(await failure(ensure('26.8', locking))).toEqual({ code: 'CHTYPES_ARTIFACT_UNTRUSTED', message: text9 });
      await rm(entryDir(cache, OLD), { recursive: true });
      await install(cache, NEW, { signedBy });
      expect(await failure(ensure('26.8', locking))).toEqual({ code: 'CHTYPES_ARTIFACT_UNTRUSTED', message: text9 });
      expect(existsSync(lockPath)).toBe(false);
    });
  }

  it('pins a signed build, opt-in on or off', async () => {
    registry.publish('26.8', OLD);
    const { bundle } = registry.sign(OLD, trusted);
    await install(cache, NEW);
    await ensure('26.8', locking);
    expect((await readLock(lockPath))!.requests['26.8']![PLATFORM]).toMatchObject({ manifest: OLD.manifest.digest, bundle: bundle.digest });
  });
});

describe('the way round a refusal', () => {
  const HINT = ` (${TEXT_HINT_ALLOW_UNSIGNED})`;
  const nothingVerifies = `chtypes: no referrer of ${OLD.manifest.digest} verified under a trusted key`;

  it('ends the refusal of a build no signature covers, on a fetch and a resolve, before the count of signatures it could not read', async () => {
    registry.publish('26.8', OLD);
    for (const call of [() => ensure('26.8', options()), () => resolveBuilds('26.8', options())]) {
      expect((await failure(call())).message).toBe(nothingVerifies + HINT);
    }
    const { bundle } = registry.sign(OLD, unknown);
    registry.answer(`blobs/${bundle.digest}`, 503);
    for (const call of [() => ensure('26.8', options()), () => resolveBuilds('26.8', options())]) {
      expect((await failure(call())).message).toBe(`${nothingVerifies}${HINT}; unreadable referrers skipped: 1`);
    }
  });

  it('is not named to a call that writes or updates a lock, which never pins an unsigned build', async () => {
    registry.publish('26.8', OLD);
    const lockPath = path.join(tmp, 'chtypes.lock');
    const pin = { version: OLD.version, build: OLD.build, manifest: OLD.manifest.digest, layer: OLD.layer.digest, bundle: `sha256:${'9'.repeat(64)}` };
    await writeLock(lockPath, withPin(emptyLock(), '26.8', PLATFORM, pin));
    for (const lock of [{ lockWrite: true }, { update: true }]) {
      expect(await failure(ensure('26.8', options({ ...lock, lockPath })))).toEqual({ code: 'CHTYPES_ARTIFACT_UNTRUSTED', message: nothingVerifies });
    }
  });

  it('is not named to a fetch of fixtures or goldens, which no flag reaches', async () => {
    const object = newObject('a signed object');
    registry.serve(object);
    registry.goldens(OLD, '{"doc":"unsigned"}', [{ signer: unknown }]);
    for (const [ref, type] of [
      [object.manifest.digest, PREDICATE_TYPE_FIXTURES],
      [OLD.manifest.digest, PREDICATE_TYPE_GOLDENS],
    ] as const) {
      const got = await failure(fetchSigned(registry.base, ref, type, options()));
      expect(got.code).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
      expect(got.message).not.toContain('allow-unsigned');
    }
  });

  it('is not named on the dev channel, which allows nothing unsigned', () => {
    expect(unsignedHint({})).toBe(HINT);
    const back = useDevChannelForTests();
    try {
      expect(unsignedHint({})).toBe('');
    } finally {
      back();
    }
  });
});

describe('an offline resolve', () => {
  const arm = newBuild('26.8.1.1', '20260801.000001', { platform: 'linux-arm64' });

  it('leaves out a platform with only untrusted entries, and names the first when none answers', async () => {
    await install(cache, OLD);
    await install(cache, arm, { signedBy: unknown });
    expect(await failure(resolveBuilds('26.8', options({ offline: true })))).toEqual(refusal(NOT_SIGNED));
    await install(cache, arm, { signedBy: trusted });
    const got = await resolveBuilds('26.8', options({ offline: true }));
    expect(got).toEqual({ resolutions: [{ platform: 'linux-arm64', version: arm.version, build: arm.build, manifest: arm.manifest.digest }], warnings: [] });
  });

  it('warns once for each platform it answers from an untrusted entry', async () => {
    await install(cache, OLD);
    await install(cache, arm, { signedBy: unknown });
    const got = await resolveBuilds('26.8', options({ offline: true, allowUnsigned: true }));
    expect(got.resolutions.map((r) => r.platform)).toEqual(['linux-amd64', 'linux-arm64']);
    expect(got.warnings).toEqual([A, A]);
  });
});

describe('an online resolve', () => {
  it('warns once for each platform it answers with no verified signature', async () => {
    const arm = newBuild('26.8.1.1', '20260801.000001', { platform: 'linux-arm64' });
    registry.publish('26.8', OLD, arm);
    const got = await resolveBuilds('26.8', options({ allowUnsigned: true }));
    expect(got.resolutions.map((r) => r.platform)).toEqual(['linux-amd64', 'linux-arm64']);
    expect(got.warnings).toEqual([A, A]);
  });
});

describe('a goldens document', () => {
  const goldens = (allowUnsigned: boolean) => fetchSigned(registry.base, OLD.manifest.digest, PREDICATE_TYPE_GOLDENS, options({ allowUnsigned }));

  for (const allowUnsigned of [false, true]) {
    for (const first of ['the mismatched one first', 'the mismatched one last']) {
      it(`whose verified signature covers something else fails the call, ${first}, unsigned artifacts ${allowUnsigned ? 'allowed' : 'not allowed'}`, async () => {
        const mismatched = (): unknown => registry.goldens(OLD, '{"doc":"mismatched"}', [{ signer: trusted, other: true }]);
        const unsigned = (): unknown => registry.goldens(OLD, '{"doc":"unsigned"}', [{ signer: unknown }]);
        for (const add of first.endsWith('first') ? [mismatched, unsigned] : [unsigned, mismatched]) add();
        expect(await code(goldens(allowUnsigned))).toBe('CHTYPES_ARTIFACT_CORRUPT');
      });
    }

    it(`with a verified signature of its own wins over it, unsigned artifacts ${allowUnsigned ? 'allowed' : 'not allowed'}`, async () => {
      registry.goldens(OLD, '{"doc":"mismatched"}', [{ signer: trusted, other: true }]);
      registry.goldens(OLD, '{"doc":"unsigned"}', []);
      const signed = registry.goldens(OLD, '{"doc":"signed"}', [{ signer: trusted, other: true }, { signer: trusted }]);
      const got = await goldens(allowUnsigned);
      expect({ layer: got.digests.layer, warnings: got.warnings }).toEqual({ layer: signed.digest, warnings: [] });
    });
  }

  it('that is the only one mismatched is never chosen as an unsigned one', async () => {
    registry.goldens(OLD, '{"doc":"mismatched"}', [{ signer: trusted, other: true }]);
    expect(await code(goldens(true))).toBe('CHTYPES_ARTIFACT_CORRUPT');
  });

  it('with no signature that verifies is still chosen when unsigned artifacts are allowed', async () => {
    const only = registry.goldens(OLD, '{"doc":"unsigned"}', [{ signer: unknown }]);
    expect(await goldens(true)).toMatchObject({ digests: { layer: only.digest }, warnings: [TEXT_WARNING_UNSIGNED] });
    expect(await code(goldens(false))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
  });
});

describe('the config blob of an unsigned build', () => {
  const CAP = 4194304;

  it('whose descriptor names more than the cap is refused before any request for it', async () => {
    const b = newBuild('26.8.1.1', '20260801.000001', { configDescriptor: { size: CAP + 1 } });
    registry.publish('26.8', b);
    expect(await failure(ensure('26.8', options({ allowUnsigned: true })))).toEqual({
      code: 'CHTYPES_ARTIFACT_CORRUPT',
      message: `chtypes: config blob ${b.config.digest}'s descriptor names ${CAP + 1} bytes, over the ${CAP}-byte cap`,
    });
    expect(registry.count(`blobs/${b.config.digest}`)).toBe(0);
  });

  it('whose descriptor names exactly the cap is requested', async () => {
    const b = newBuild('26.8.1.1', '20260801.000001', { configDescriptor: { size: CAP } });
    registry.publish('26.8', b);
    expect((await failure(ensure('26.8', options({ allowUnsigned: true })))).message).not.toContain('over the');
    expect(registry.count(`blobs/${b.config.digest}`)).toBeGreaterThan(0);
  });

  it('whose descriptor names no size is read under the cap', async () => {
    const small = newBuild('26.8.1.1', '20260801.000001', { configDescriptor: { size: undefined } });
    registry.publish('26.8', small);
    expect((await ensure('26.8', options({ allowUnsigned: true }))).version).toBe(small.version);

    const big = newBuild('26.9.1.1', '20260901.000001', { predicate: { padding: 'x'.repeat(CAP) }, configDescriptor: { size: undefined } });
    registry.publish('26.9', big);
    const got = await failure(ensure('26.9', options({ allowUnsigned: true })));
    expect(got.code).toBe('CHTYPES_ARTIFACT_CORRUPT');
    expect(got.message).toContain(`${CAP}-byte limit`);
  });
});

describe('the development channel', () => {
  it('refuses an untrusted entry with the unsigned option and variable set', async () => {
    restore();
    restore = useDevChannelForTests();
    const stopCapture = captureIgnoredForTests(() => {});
    vi.stubEnv('CHTYPES_ALLOW_UNSIGNED', '1');
    try {
      const own = (await import('../../src/abi2/decls.gen.js')).ABI_FINGERPRINT;
      const b = newBuild('26.8.1.1', '20260801.000001', { predicate: { abi_fingerprint: own } });
      await install(path.join(tmp, 'cache', 'v2-dev'), b);
      const dev: FetchV1Options = { cacheDir: path.join(tmp, 'cache'), systemDirs: [], platform: PLATFORM, allowUnsigned: true };
      expect(await failure(resolveInstalled('26.8', PLATFORM, dev))).toEqual(refusal(NOT_SIGNED));
      expect(await failure(ensure('26.8', { ...dev, offline: true }))).toEqual(refusal(NOT_SIGNED));
    } finally {
      stopCapture();
    }
  });
});

describe('a registry that has no build of this SDK\'s fingerprint', () => {
  const ownHex = 'a'.repeat(64);
  const own = newBuild('26.8.2.1', '20260802.000001', { predicate: { abi_fingerprint: `sha256:${ownHex}` } });

  it('names the cached build of it only when this call may use that build', async () => {
    restore();
    restore = useProdV2ForTests();
    const undo = useOwnFingerprintForTests(ownHex);
    try {
      registry.publish('26.8', OLD);
      registry.sign(OLD, trusted);
      await install(cache, own);
      const without = await failure(ensure('26.8', options()));
      expect(without.code).toBe('CHTYPES_ARTIFACT_UNPUBLISHED');
      expect(without.message).not.toContain(own.build);
      await install(cache, own, { signedBy: trusted });
      expect((await failure(ensure('26.8', options()))).message).toContain(own.build);
    } finally {
      undo();
    }
  });
});

describe('an entry another writer left', () => {
  it('with a null signer and a bundle is untrusted, and is replaced by a signed install', async () => {
    registry.publish('26.8', OLD);
    registry.sign(OLD, trusted);
    const record = { signedBy: null, bundleDigest: recordOf(OLD, { signedBy: trusted }).bundleDigest };
    const dir = await install(cache, OLD, { record });
    await writeFile(path.join(dir, 'left-behind'), 'by another writer');
    expect(await failure(ensure('26.8', options({ offline: true })))).toEqual(refusal(NOT_SIGNED));
    expect((await ensure('26.8', options())).signedBy).toBe(trusted.key.keyid);
    expect((await readdir(dir)).sort()).toEqual(['libchtypes.so', 'verified.json']);
  });
});
