/**
 * The step that puts an unpacked build in place (`commitStaging`), when an
 * entry of the same build is there already or arrives meanwhile: an entry is
 * kept only when it is at least as trusted as the build being installed. Every
 * case reads the library's bytes off the disk, not only the record.
 */

import { existsSync, readdirSync, renameSync, rmSync } from 'node:fs';
import { chmod, mkdir, mkdtemp, readdir, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TEXT_WARNING_UNSIGNED } from '../../src/ocifetch/constants.gen.js';
import { ensure, resolveInstalled } from '../../src/ocifetch/ensure.js';
import { EntryPolicy, type Signer } from '../../src/ocifetch/entrypolicy.js';
import { installUntilUsable } from '../../src/ocifetch/installstep.js';
import { commitSeam, commitStaging, freshStagingDir, readVerifiedRecord, type VerifiedRecord } from '../../src/ocifetch/layout.js';
import { emptyLock, withPin, writeLock } from '../../src/ocifetch/lock.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { resetRevocationMemoForTests, useProdV2ForTests } from '../support/active.js';
import { entryAt, entryDir, FakeRegistry, type InstallOptions, install, newBuild, newSigner, noWait, PLATFORM, preseed, revocationOf, signatureOf, type TestSigner, writeEntry } from '../support/trust-fixtures.js';

const A = TEXT_WARNING_UNSIGNED;
const asRoot = typeof process.geteuid === 'function' && process.geteuid() === 0;
const trusted = newSigner();
const unknown = newSigner();
const policy = new EntryPolicy([trusted.key], false);

const BUILD = newBuild('26.8.1.1', '20260801.000001');

let tmp: string;
let cache: string;
let finalDir: string;

beforeEach(async () => {
  tmp = await mkdtemp(path.join(os.tmpdir(), 'trust-install-'));
  cache = path.join(tmp, 'cache', 'v2');
  finalDir = entryDir(cache, BUILD);
});

afterEach(async () => {
  vi.restoreAllMocks();
  commitSeam.beforeMoveAside = undefined;
  commitSeam.beforePutBack = undefined;
  commitSeam.afterCommit = undefined;
  await rm(tmp, { recursive: true, force: true });
});

/** What stands in an entry's way or beside it: the names in the directory that holds every entry. */
const beside = async (): Promise<string[]> => readdir(path.dirname(finalDir));
const bytes = (text: string, options: InstallOptions = {}): InstallOptions => ({ ...options, library: Buffer.from(text) });

/** Puts another installer's entry where `finalDir` is, in place of whatever was there. */
async function replaceWith(options: InstallOptions): Promise<void> {
  await rm(finalDir, { recursive: true, force: true });
  await install(cache, BUILD, options);
}

describe('commitStaging', () => {
  /** Stages an install signed by `signer` whose library reads `text`, and commits it under this file's trust list. */
  async function commit(signer: TestSigner | undefined, text: string, keeps?: (there: VerifiedRecord) => boolean): Promise<boolean> {
    const staging = await freshStagingDir(cache);
    await writeEntry(staging, BUILD, bytes(text, { signedBy: signer }));
    const incoming: Signer = signer?.key.keyid ?? null;
    const kept = await commitStaging(staging, finalDir, keeps ?? ((there) => policy.atLeastAsTrusted(there.signedBy, incoming)));
    expect(existsSync(staging)).toBe(false);
    return kept;
  }

  const table: readonly { there: TestSigner | undefined; incoming: TestSigner | undefined; kept: boolean; what: string }[] = [
    { there: trusted, incoming: trusted, kept: true, what: 'keeps a trusted entry under a trusted install' },
    { there: trusted, incoming: undefined, kept: true, what: 'keeps a trusted entry under an unsigned install' },
    { there: undefined, incoming: undefined, kept: true, what: 'keeps an unsigned entry under an unsigned install' },
    { there: unknown, incoming: undefined, kept: true, what: 'keeps an entry of an unknown signer under an unsigned install' },
    { there: undefined, incoming: trusted, kept: false, what: 'replaces an unsigned entry with a trusted install' },
    { there: unknown, incoming: trusted, kept: false, what: 'replaces an entry of an unknown signer with a trusted install' },
  ];
  for (const { there, incoming, kept, what } of table) {
    it(what, async () => {
      await install(cache, BUILD, bytes('theirs', { signedBy: there }));
      expect(await commit(incoming, 'ours')).toBe(kept);
      const want = kept ? { library: 'theirs', signedBy: there?.key.keyid ?? null } : { library: 'ours', signedBy: incoming?.key.keyid ?? null };
      expect(await entryAt(finalDir)).toEqual(want);
      expect(await beside()).toEqual([path.basename(finalDir)]);
    });
  }

  it('replaces an entry with no readable record, whoever is installing', async () => {
    for (const incoming of [undefined, trusted]) {
      await rm(finalDir, { recursive: true, force: true });
      await mkdir(finalDir, { recursive: true });
      await writeFile(path.join(finalDir, 'verified.json'), '{');
      expect(await commit(incoming, 'ours')).toBe(false);
      expect((await entryAt(finalDir)).library).toBe('ours');
    }
  });

  it('asks again after a rename that failed: a trusted entry that arrived since the first look is kept, and never moved', async () => {
    const theirs = path.join(tmp, 'theirs');
    await writeEntry(theirs, BUILD, bytes('theirs', { signedBy: trusted }));
    await install(cache, BUILD, bytes('unsigned'));
    let asked = 0;
    let moved = 0;
    commitSeam.beforeMoveAside = async () => {
      moved += 1;
    };
    const kept = await commit(trusted, 'ours', (there) => {
      asked += 1;
      const answer = policy.trusts(there.signedBy);
      if (asked === 1) {
        // Another installer replaces the unsigned entry just after it was read.
        rmSync(finalDir, { recursive: true });
        renameSync(theirs, finalDir);
      }
      return answer;
    });
    expect({ kept, asked, moved }).toEqual({ kept: true, asked: 2, moved: 0 });
    expect(await entryAt(finalDir)).toEqual({ library: 'theirs', signedBy: trusted.key.keyid });
  });

  it('asks again after the move aside: a trusted entry that arrived just before it is put back', async () => {
    await install(cache, BUILD, bytes('unsigned'));
    let moved = 0;
    commitSeam.beforeMoveAside = async () => {
      moved += 1;
      await replaceWith(bytes('theirs', { signedBy: trusted }));
    };
    expect(await commit(trusted, 'ours')).toBe(true);
    expect(moved).toBe(1);
    expect(await entryAt(finalDir)).toEqual({ library: 'theirs', signedBy: trusted.key.keyid });
    expect(await beside()).toEqual([path.basename(finalDir)]);
  });

  it('asks again after the move aside: another untrusted entry that arrived just before it is still replaced', async () => {
    await install(cache, BUILD, bytes('unsigned'));
    commitSeam.beforeMoveAside = () => replaceWith(bytes('another', { signedBy: unknown }));
    expect(await commit(trusted, 'ours')).toBe(false);
    expect(await entryAt(finalDir)).toEqual({ library: 'ours', signedBy: trusted.key.keyid });
    expect(await beside()).toEqual([path.basename(finalDir)]);
  });

  it('asks again after the move aside: an unsigned install puts back an untrusted entry that arrived where none was readable', async () => {
    await mkdir(finalDir, { recursive: true });
    await writeFile(path.join(finalDir, 'verified.json'), '{');
    commitSeam.beforeMoveAside = () => replaceWith(bytes('theirs'));
    expect(await commit(undefined, 'ours')).toBe(true);
    expect((await entryAt(finalDir)).library).toBe('theirs');
  });

  it('carries the stored revocation of the entry it replaces, byte for byte, and makes none up', async () => {
    const revocation = Buffer.from([0x7b, 0x00, 0xff, 0x0a, 0x7d]);
    await install(cache, BUILD, bytes('unsigned', { revocation }));
    expect(await commit(trusted, 'ours')).toBe(false);
    expect((await entryAt(finalDir)).library).toBe('ours');
    expect((await readFile(path.join(finalDir, 'revocation.json'))).equals(revocation)).toBe(true);

    await replaceWith(bytes('unsigned'));
    expect(await commit(trusted, 'ours')).toBe(false);
    expect(existsSync(path.join(finalDir, 'revocation.json'))).toBe(false);
  });

  it('carries the revocation of the entry it moved aside, not of the one it first looked at', async () => {
    await install(cache, BUILD, bytes('unsigned'));
    commitSeam.beforeMoveAside = () => replaceWith(bytes('another', { revocation: Buffer.from('arrived since') }));
    expect(await commit(trusted, 'ours')).toBe(false);
    expect((await readFile(path.join(finalDir, 'revocation.json'))).toString()).toBe('arrived since');
  });

  it('moves a stored revocation along unread, so one it cannot read is not lost', async () => {
    // A directory in its place is one no reader can read, whoever is asking.
    await install(cache, BUILD, bytes('unsigned'));
    await mkdir(path.join(finalDir, 'revocation.json'));
    await writeFile(path.join(finalDir, 'revocation.json', 'inside'), 'stored');
    expect(await commit(trusted, 'ours')).toBe(false);
    expect((await entryAt(finalDir)).library).toBe('ours');
    expect(await readFile(path.join(finalDir, 'revocation.json', 'inside'), 'utf8')).toBe('stored');
  });

  it('fails when the stored revocation cannot be moved, and puts the entry back with it', async () => {
    await install(cache, BUILD, bytes('unsigned', { revocation: Buffer.from('stored') }));
    const staging = await freshStagingDir(cache);
    commitSeam.beforeMoveAside = async () => {
      // A link to itself: nothing can be moved into it, whoever is asking.
      await rm(staging, { recursive: true });
      await symlink(staging, staging);
    };
    await expect(commitStaging(staging, finalDir, () => false)).rejects.toMatchObject({ code: 'ELOOP' });
    expect(await entryAt(finalDir)).toEqual({ library: 'unsigned', signedBy: null });
    expect(await readFile(path.join(finalDir, 'revocation.json'), 'utf8')).toBe('stored');
    expect(await beside()).toEqual([path.basename(finalDir)]);
  });

  it.each([
    { own: undefined, what: 'gives the stored revocation it took over to an entry that takes the place first' },
    { own: 'theirs', what: 'leaves an entry that takes the place first the stored revocation it has' },
  ])('$what', async ({ own }) => {
    const theirs = path.join(tmp, 'theirs');
    await writeEntry(theirs, BUILD, bytes('theirs', { signedBy: trusted, ...(own === undefined ? {} : { revocation: Buffer.from(own) }) }));
    await install(cache, BUILD, bytes('unsigned', { revocation: Buffer.from('stored') }));
    let asked = 0;
    const kept = await commit(trusted, 'ours', (there) => {
      asked += 1;
      // The third time it is asked of the entry moved aside: the place is free.
      if (asked === 3) renameSync(theirs, finalDir);
      return policy.trusts(there.signedBy);
    });
    expect({ kept, asked }).toEqual({ kept: true, asked: 4 });
    expect(await entryAt(finalDir)).toEqual({ library: 'theirs', signedBy: trusted.key.keyid });
    expect(await readFile(path.join(finalDir, 'revocation.json'), 'utf8')).toBe(own ?? 'stored');
  });

  it('gives the stored revocation it took over to an entry it moves aside and puts back', async () => {
    await install(cache, BUILD, bytes('unsigned', { revocation: Buffer.from('stored') }));
    let asked = 0;
    let moved = 0;
    commitSeam.beforeMoveAside = async () => {
      moved += 1;
      if (moved === 2) await replaceWith(bytes('theirs', { signedBy: trusted }));
    };
    const another = path.join(tmp, 'another');
    await writeEntry(another, BUILD, bytes('another unsigned one'));
    const kept = await commit(trusted, 'ours', (there) => {
      asked += 1;
      if (asked === 3) renameSync(another, finalDir);
      return policy.trusts(there.signedBy);
    });
    expect({ kept, moved }).toEqual({ kept: true, moved: 2 });
    expect(await entryAt(finalDir)).toEqual({ library: 'theirs', signedBy: trusted.key.keyid });
    expect(await readFile(path.join(finalDir, 'revocation.json'), 'utf8')).toBe('stored');
  });

  it('replaces a plain file where the entry belongs', async () => {
    await mkdir(path.dirname(finalDir), { recursive: true });
    await writeFile(finalDir, 'not a directory');
    expect(await commit(trusted, 'ours')).toBe(false);
    expect((await entryAt(finalDir)).library).toBe('ours');
  });
});

describe('installs of one build at once', () => {
  let signed: FakeRegistry;
  let unsigned: FakeRegistry;
  let restore: () => void;

  beforeEach(async () => {
    restore = useProdV2ForTests();
    resetRevocationMemoForTests();
    signed = await FakeRegistry.start();
    signed.publish('26.8', BUILD);
    signed.sign(BUILD, trusted);
    unsigned = await FakeRegistry.start();
    unsigned.publish('26.8', BUILD);
  });

  afterEach(async () => {
    restore();
    await signed.stop();
    await unsigned.stop();
  });

  const from = (registry: FakeRegistry, allowUnsigned: boolean): FetchV1Options => ({
    bases: [registry.base],
    cacheDir: path.join(tmp, 'cache'),
    systemDirs: [],
    trustedKeys: [trusted.key],
    platform: PLATFORM,
    clock: noWait,
    allowUnsigned,
  });
  const layer = `blobs/${BUILD.layer.digest}`;
  const ours = BUILD.library.toString('utf8');

  /** A lock at `lockPath` that pins the build and its trusted signature. */
  async function pinBuild(lockPath: string): Promise<void> {
    const pin = { version: BUILD.version, build: BUILD.build, manifest: BUILD.manifest.digest, layer: BUILD.layer.digest, bundle: signatureOf(BUILD, trusted).bundle.digest };
    await writeLock(lockPath, withPin(emptyLock(), '26.8', PLATFORM, pin));
  }

  it('never replace each other\'s entry when all are unsigned: the first one stays, and every caller gets a usable build', async () => {
    let moved = 0;
    commitSeam.beforeMoveAside = async () => {
      moved += 1;
    };
    // Every download is held until all are under way, so every install step runs against the others.
    const N = 8;
    let arrived = 0;
    let open: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      open = resolve;
    });
    unsigned.before(layer, async () => {
      arrived += 1;
      if (arrived === N) open();
      await gate;
    });
    const all = await Promise.all(Array.from({ length: N }, () => ensure('26.8', from(unsigned, true))));
    expect(arrived).toBe(N);
    expect(moved).toBe(0);
    expect(all.filter((r) => r.alreadyInstalled)).toHaveLength(0);
    for (const r of all) {
      expect({ dir: r.dir, signedBy: r.signedBy, first: r.warnings[0] }).toEqual({ dir: finalDir, signedBy: '', first: A });
      expect(r.warnings.filter((w) => w === A)).toHaveLength(1);
      expect(readdirSync(r.dir).sort()).toEqual(['libchtypes.so', 'verified.json']);
      expect((await readFile(r.libraryPath)).toString('utf8')).toBe(ours);
    }
    // This registry lists no signature to read a revocation status from, and each call says so of the build it installs, once.
    for (const r of all) {
      expect(r.warnings).toHaveLength(2);
      expect(r.warnings[1]).toContain('revocation status not checked');
    }
    expect(await beside()).toEqual([path.basename(finalDir)]);
  });

  it('each end with a usable build when signed and unsigned installs meet, a trusting one with the signed one, over an untrusted entry too', async () => {
    for (const before of [false, true]) {
      await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
      if (before) await install(cache, BUILD, bytes('other bytes', { signedBy: unknown }));
      const all = await Promise.all(Array.from({ length: 12 }, (_, i) => ensure('26.8', i % 2 === 0 ? from(signed, false) : from(unsigned, true))));
      for (const [i, r] of all.entries()) {
        // An unsigned call may have been answered before or after the signed install, and says which.
        if (i % 2 === 0) expect({ signedBy: r.signedBy, warnings: r.warnings }).toEqual({ signedBy: trusted.key.keyid, warnings: [] });
        else expect(r.warnings.filter((w) => w === A)).toHaveLength(r.signedBy === '' ? 1 : 0);
        expect((await readFile(r.libraryPath)).toString('utf8')).toBe(ours);
      }
      expect(await beside()).toEqual([path.basename(finalDir)]);
    }
  });

  it('answer from the entry on disk: a trusted one that arrived during an unsigned download is kept and served with no warning', async () => {
    unsigned.sign(BUILD, unknown);
    unsigned.before(layer, async () => {
      await install(cache, BUILD, bytes('theirs', { signedBy: trusted }));
    });
    const got = await ensure('26.8', from(unsigned, true));
    expect({ signedBy: got.signedBy, warnings: got.warnings, alreadyInstalled: got.alreadyInstalled }).toEqual({ signedBy: trusted.key.keyid, warnings: [], alreadyInstalled: false });
    expect((await readFile(got.libraryPath)).toString('utf8')).toBe('theirs');
  });

  it('replace an untrusted entry that arrived during a signed download', async () => {
    signed.before(layer, async () => {
      await install(cache, BUILD, bytes('theirs', { signedBy: unknown }));
    });
    const got = await ensure('26.8', from(signed, false));
    expect({ signedBy: got.signedBy, warnings: got.warnings, alreadyInstalled: got.alreadyInstalled }).toEqual({ signedBy: trusted.key.keyid, warnings: [], alreadyInstalled: false });
    expect(await entryAt(finalDir)).toEqual({ library: ours, signedBy: trusted.key.keyid });
  });

  describe('that keep an entry another process put there', () => {
    /** A signed copy of the build lands while this call downloads the unsigned one. */
    const landsDuring = (registry: FakeRegistry, revocation?: Buffer): void => {
      registry.before(layer, async () => {
        await install(cache, BUILD, bytes('theirs', { signedBy: trusted, ...(revocation === undefined ? {} : { revocation }) }));
      });
    };

    it('refuse it when the registry lists its revocation, as any installed build', async () => {
      // A listed signature this call does not trust leaves the candidate unsigned, and the listing readable. The
      // revocation is published while the layer is downloaded: before that, it would refuse the candidate itself.
      unsigned.sign(BUILD, unknown);
      unsigned.before(layer, async () => {
        unsigned.revoke(BUILD, trusted);
        await install(cache, BUILD, bytes('theirs', { signedBy: trusted }));
      });
      await expect(ensure('26.8', from(unsigned, true))).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_REVOKED' });
      expect(unsigned.count(layer)).toBe(1);
      expect(await entryAt(finalDir)).toEqual({ library: 'theirs', signedBy: trusted.key.keyid });
    });

    it('refuse it when its revocation is stored beside it', async () => {
      landsDuring(unsigned, revocationOf(BUILD, trusted));
      await expect(ensure('26.8', from(unsigned, true))).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_REVOKED' });
    });

    it('say once what both checks of a signed install find', async () => {
      signed.revoke(BUILD, trusted);
      landsDuring(signed);
      const got = await ensure('26.8', { ...from(signed, false), allowRevoked: true });
      expect({ signedBy: got.signedBy, alreadyInstalled: got.alreadyInstalled }).toEqual({ signedBy: trusted.key.keyid, alreadyInstalled: false });
      expect(got.warnings).toHaveLength(1);
      expect(got.warnings[0]).toContain('allowing a revoked build');
    });

    it('refuse one that replaced their own just after it was installed, pinned or not', async () => {
      const lockPath = path.join(tmp, 'chtypes.lock');
      await pinBuild(lockPath);
      for (const pinned of [false, true]) {
        await rm(finalDir, { recursive: true, force: true });
        resetRevocationMemoForTests();
        commitSeam.afterCommit = () => replaceWith(bytes('theirs', { signedBy: trusted, revocation: revocationOf(BUILD, trusted) }));
        await expect(ensure('26.8', { ...from(signed, false), ...(pinned ? { frozen: true, lockPath } : {}) })).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_REVOKED' });
      }
    });

    it('write no lock for one that is revoked', async () => {
      const lockPath = path.join(tmp, 'chtypes.lock');
      landsDuring(signed, revocationOf(BUILD, trusted));
      await expect(ensure('26.8', { ...from(signed, false), lockWrite: true, lockPath })).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_REVOKED' });
      expect(existsSync(lockPath)).toBe(false);
    });

    it('ask for no second listing when the entry is their own', async () => {
      await ensure('26.8', from(signed, false));
      expect(signed.count(`referrers/${BUILD.manifest.digest}`)).toBe(1);
    });

    it('refuse a pinned one whose revocation arrived with it', async () => {
      const lockPath = path.join(tmp, 'chtypes.lock');
      await pinBuild(lockPath);
      landsDuring(signed, revocationOf(BUILD, trusted));
      await expect(ensure('26.8', { ...from(signed, false), frozen: true, lockPath })).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_REVOKED' });
    });
  });

  it('wait for an entry another process is replacing to be read back, with no second download', async () => {
    const aside = path.join(tmp, 'aside');
    let installs = 0;
    commitSeam.afterCommit = async () => {
      installs += 1;
      if (installs > 1) return;
      renameSync(finalDir, aside);
      setTimeout(() => renameSync(aside, finalDir), 150);
    };
    const got = await ensure('26.8', from(signed, false));
    expect({ signedBy: got.signedBy, warnings: got.warnings }).toEqual({ signedBy: trusted.key.keyid, warnings: [] });
    expect(installs).toBe(1);
    expect(signed.count(layer)).toBe(1);
  });

  it('install again when the entry was removed for good before it was read back, from the layer they hold', async () => {
    commitSeam.afterCommit = async () => {
      commitSeam.afterCommit = undefined;
      rmSync(finalDir, { recursive: true });
    };
    const got = await ensure('26.8', from(signed, false));
    expect((await readFile(got.libraryPath)).toString('utf8')).toBe(ours);
    expect(signed.count(layer)).toBe(1);
  });

  it('end with the signed build when one of them moves another\'s away and an unsigned one takes its place', async () => {
    // The slow call looks at an untrusted entry; before it moves that entry, the
    // quick one replaces it, so what the slow one moves is the quick one's build.
    // An unsigned installer takes the free place before the slow one can put that
    // back, and the quick one reads its entry back at that moment.
    await install(cache, BUILD, bytes('unsigned'));
    const event = (): { readonly happened: Promise<void>; readonly now: () => void } => {
      let now = (): void => {};
      const happened = new Promise<void>((resolve) => {
        now = resolve;
      });
      return { happened, now };
    };
    const [placed, taken, wentOn] = [event(), event(), event()];
    let quick: ReturnType<typeof ensure> | undefined;
    let moves = 0;
    commitSeam.beforeMoveAside = async () => {
      moves += 1;
      if (moves === 1) {
        quick = ensure('26.8', from(signed, false));
        quick.then(wentOn.now, wentOn.now);
        await placed.happened;
      } else if (moves === 3) wentOn.now(); // the quick call has read the unsigned entry, and replaces it
    };
    commitSeam.afterCommit = async () => {
      commitSeam.afterCommit = undefined;
      placed.now();
      await taken.happened;
    };
    commitSeam.beforePutBack = async () => {
      commitSeam.beforePutBack = undefined;
      await install(cache, BUILD, bytes('unsigned'));
      taken.now();
      await wentOn.happened;
    };
    const slow = await ensure('26.8', from(signed, false));
    for (const got of [slow, await quick!]) {
      expect({ signedBy: got.signedBy, warnings: got.warnings, alreadyInstalled: got.alreadyInstalled }).toEqual({ signedBy: trusted.key.keyid, warnings: [], alreadyInstalled: false });
    }
    expect(commitSeam.beforePutBack).toBeUndefined();
    expect(signed.count(layer)).toBe(2); // one each
    expect(await entryAt(finalDir)).toEqual({ library: ours, signedBy: trusted.key.keyid });
    expect(await beside()).toEqual([path.basename(finalDir)]);
  });

  // Another process, whose trust list does not hold this call's key, replaces the entry after each of the first `times` installs.
  const contest = (times: number, signedBy: TestSigner | undefined = unknown): void => {
    let left = times;
    commitSeam.afterCommit = async () => {
      if (left-- > 0) await replaceWith(bytes('theirs', { signedBy }));
    };
  };
  const pinnedOr = async (pinned: boolean, options: FetchV1Options): Promise<FetchV1Options> => {
    if (!pinned) return options;
    const lockPath = path.join(tmp, 'chtypes.lock');
    await pinBuild(lockPath);
    return { ...options, frozen: true, lockPath };
  };
  const contended = (): object => ({
    code: 'CHTYPES_CACHE_UNUSABLE',
    path: finalDir,
    reason: 'contended',
    osError: undefined,
    message: `chtypes: ${finalDir} is unusable as a cache: contended. Other processes kept putting their own build in its place; try again, or use another cache directory (CHTYPES_CACHE).`,
  });

  it.each([
    { pinned: false, signer: undefined },
    { pinned: false, signer: unknown },
    { pinned: true, signer: undefined },
    { pinned: true, signer: unknown },
  ])('go in again, from the one layer they downloaded, while untrusted ones take their place, up to eight times (%o)', async ({ pinned, signer }) => {
    const lockPath = path.join(tmp, 'chtypes.lock');
    await pinBuild(lockPath);
    const options = { ...from(signed, false), ...(pinned ? { frozen: true, lockPath } : {}) };
    let downloads = 0;
    for (const times of [1, 7]) {
      await rm(finalDir, { recursive: true, force: true });
      contest(times, signer);
      const got = await ensure('26.8', options);
      expect({ signedBy: got.signedBy, warnings: got.warnings, alreadyInstalled: got.alreadyInstalled }).toEqual({ signedBy: trusted.key.keyid, warnings: [], alreadyInstalled: false });
      expect((await readFile(got.libraryPath)).toString('utf8')).toBe(ours);
      expect(signed.count(layer)).toBe(++downloads);
    }
    await rm(finalDir, { recursive: true });
    contest(8, signer);
    await expect(ensure('26.8', options)).rejects.toMatchObject(contended());
    expect(signed.count(layer)).toBe(++downloads);
    expect((await entryAt(finalDir)).library).toBe('theirs');
    expect(await beside()).toEqual([path.basename(finalDir)]);
  });

  it.each([
    { allowUnsigned: false, signer: undefined },
    { allowUnsigned: false, signer: unknown },
    { allowUnsigned: true, signer: undefined },
    { allowUnsigned: true, signer: unknown },
  ])('of a pre-seeded build go in again while untrusted ones take their place, up to eight times, and then the lookup goes on (%o)', async ({ allowUnsigned, signer }) => {
    const lookup = (): ReturnType<typeof resolveInstalled> => resolveInstalled('26.8', PLATFORM, from(signed, allowUnsigned));
    await preseed(cache, BUILD, trusted);
    for (const times of [1, 7]) {
      await rm(finalDir, { recursive: true, force: true });
      contest(times, signer);
      const got = await lookup();
      expect({ signedBy: got?.signedBy, warnings: got?.warnings }).toEqual({ signedBy: trusted.key.keyid, warnings: [] });
      expect(await entryAt(finalDir)).toEqual({ library: ours, signedBy: trusted.key.keyid });
    }
    await rm(finalDir, { recursive: true });
    contest(8, signer);
    if (allowUnsigned) {
      const got = await lookup();
      expect({ signedBy: got?.signedBy, warnings: got?.warnings }).toEqual({ signedBy: '', warnings: [A] });
    } else {
      await expect(lookup()).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_UNTRUSTED' });
    }
    expect((await entryAt(finalDir)).library).toBe('theirs');
    expect(signed.requests).toEqual([]);
  });

  it('say that the build was removed when it is gone each of the eight times (pinned too), not that it is contended', async () => {
    // Each look at the clock is past the wait for a record that is not there.
    let now = 0;
    vi.spyOn(performance, 'now').mockImplementation(() => (now += 3000));
    for (const pinned of [false, true]) {
      const options = await pinnedOr(pinned, from(signed, false));
      let installs = 0;
      commitSeam.afterCommit = async () => {
        installs += 1;
        await rm(finalDir, { recursive: true });
      };
      await expect(ensure('26.8', options)).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_MISSING', message: expect.stringContaining(`${finalDir} was removed`) });
      expect(installs).toBe(8);
    }
  });

  it.skipIf(asRoot).each(['an untrusted record', 'no readable record'])('say that the cache cannot be written when an entry with %s cannot be moved', async (record) => {
    await install(cache, BUILD, bytes('theirs', { signedBy: unknown }));
    if (record === 'no readable record') await writeFile(path.join(finalDir, 'verified.json'), '{');
    await chmod(finalDir, 0o555);
    try {
      await expect(ensure('26.8', from(signed, false))).rejects.toMatchObject({
        code: 'CHTYPES_CACHE_UNUSABLE',
        path: finalDir,
        reason: 'unwritable',
        osError: 'EACCES',
        message: `chtypes: ${finalDir} is unusable as a cache: unwritable (EACCES)`,
      });
    } finally {
      await chmod(finalDir, 0o755);
    }
    expect(await readFile(path.join(finalDir, 'libchtypes.so'), 'utf8')).toBe('theirs');
    expect(await beside()).toEqual([path.basename(finalDir)]);
  });

  it.skipIf(asRoot).each(['cannot be moved at first', 'is moved by another process at last'])('say that the entry is contended when others kept taking its place, though it %s', async (what) => {
    const first = what === 'cannot be moved at first';
    const root = path.join(tmp, 'cache', 'v2');
    for (let i = 1; i < 8; i++) await writeEntry(path.join(tmp, `another-${i}`), BUILD, bytes('theirs', { signedBy: unknown }));
    await install(cache, BUILD, bytes('theirs', { signedBy: unknown }));
    if (first) await chmod(finalDir, 0o555);
    let moves = 0;
    commitSeam.beforeMoveAside = async () => {
      moves += 1;
      if (first && moves === 2) await chmod(finalDir, 0o755);
      if (!first && moves === 8) await rm(finalDir, { recursive: true });
    };
    const step = installUntilUsable(
      root,
      finalDir,
      () => {
        // Asked of the entry just moved aside: the place is free, and the next one takes it.
        if (!existsSync(finalDir) && moves < 8) renameSync(path.join(tmp, `another-${moves}`), finalDir);
        return false;
      },
      (signer) => policy.serves(signer),
      (staging) => writeEntry(staging, BUILD, bytes('ours', { signedBy: trusted })).then(async () => (await readVerifiedRecord(staging))!),
    );
    await expect(step).rejects.toMatchObject(contended());
    expect(moves).toBe(8);
  });

  it('of a build whose unpacking fails on a file in the way are not contended', async () => {
    const inTheWay = Object.assign(new Error('EEXIST'), { code: 'EEXIST', errno: -17, syscall: 'mkdir' });
    const step = installUntilUsable(
      path.join(tmp, 'cache', 'v2'),
      finalDir,
      () => false,
      () => true,
      () => Promise.reject(inTheWay),
    );
    await expect(step).rejects.toBe(inTheWay);
  });

  it('say that the entry is contended when an untrusted one is there at each of the eight renames', async () => {
    const root = path.join(tmp, 'cache', 'v2');
    for (const times of [7, 8]) {
      await rm(finalDir, { recursive: true, force: true });
      for (let i = 1; i < times; i++) await writeEntry(path.join(tmp, `another-${i}`), BUILD, bytes('theirs', { signedBy: unknown }));
      await install(cache, BUILD, bytes('theirs', { signedBy: unknown }));
      let moved = 0;
      let asked = 0;
      commitSeam.beforeMoveAside = async () => {
        moved += 1;
        asked = 0;
      };
      const step = installUntilUsable(
        root,
        finalDir,
        (signer, than) => {
          asked += 1;
          // Asked of the entry just moved aside: the place is free, and the next one takes it.
          if (moved > 0 && moved < times && asked === 1) renameSync(path.join(tmp, `another-${moved}`), finalDir);
          return policy.atLeastAsTrusted(signer, than);
        },
        (signer) => policy.serves(signer),
        (staging) => writeEntry(staging, BUILD, bytes('ours', { signedBy: trusted })).then(async () => (await readVerifiedRecord(staging))!),
      );
      if (times === 7) expect((await step).onDisk?.signedBy).toBe(trusted.key.keyid);
      else await expect(step).rejects.toMatchObject(contended());
      expect(moved).toBe(times);
    }
  });

  it.each([false, true])('are not "already installed" once they downloaded a layer, though a trusted copy is there when they go in again (pinned: %s)', async (pinned) => {
    const options = await pinnedOr(pinned, from(signed, false));
    contest(1);
    commitSeam.beforeMoveAside = async () => {
      commitSeam.beforeMoveAside = undefined;
      await replaceWith(bytes('theirs', { signedBy: trusted }));
    };
    const got = await ensure('26.8', options);
    expect({ library: (await readFile(got.libraryPath)).toString('utf8'), alreadyInstalled: got.alreadyInstalled }).toEqual({ library: 'theirs', alreadyInstalled: false });
    expect(signed.count(layer)).toBe(1);
  });

  it.each([undefined, unknown])('of a build a lock pins never answer with an untrusted entry another process put in place, though the call allows unsigned artifacts (%#)', async (signer) => {
    const options = await pinnedOr(true, from(signed, true));
    let left = 1;
    commitSeam.afterCommit = async () => {
      if (left-- > 0) await replaceWith(bytes('theirs', { signedBy: signer }));
    };
    const got = await ensure('26.8', options);
    expect(left).toBe(-1); // it was replaced once, and went in again
    expect({ signedBy: got.signedBy, warnings: got.warnings, bundle: got.digests.bundle }).toEqual({
      signedBy: trusted.key.keyid,
      warnings: [],
      bundle: signatureOf(BUILD, trusted).bundle.digest,
    });
    expect((await readFile(got.libraryPath)).toString('utf8')).toBe(ours);
    expect(signed.count(layer)).toBe(1);
  });

  it('answer what is there when the call allows unsigned artifacts: with the warning, whatever it installed itself', async () => {
    const options = from(signed, true);
    contest(1);
    const got = await ensure('26.8', options);
    expect({ signedBy: got.signedBy, warnings: got.warnings, bundle: got.digests.bundle }).toEqual({ signedBy: '', warnings: [A], bundle: '' });
    expect((await readFile(got.libraryPath)).toString('utf8')).toBe('theirs');
  });
});
