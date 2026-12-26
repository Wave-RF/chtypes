/**
 * Opens over installed entries the registry's trust list does not cover: which
 * build is loaded, what an open that may not fetch answers, and what is printed
 * on stderr. Every open loads the stub for real, so a wrong entry chosen here is
 * a wrong library loaded.
 *
 * Every case needs `$CHTYPES_ABI2_STUBS`; without it each of them SKIPS LOUDLY
 * by name.
 */

import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Predicate } from '../../src/abi2/loader.js';
import { type Library, Registry } from '../../src/index.js';
import { hostPlatformKey } from '../../src/ocifetch/index.js';
import { TEXT_WARNING_UNSIGNED } from '../../src/ocifetch/constants.gen.js';
import type { PlatformKey } from '../../src/ocifetch/types.js';
import { resetSetupForTests } from '../../src/setup.js';
import { resetRevocationMemoForTests, useProdV2TrustingForTests } from '../support/active.js';
import { ADVISORY, entryAt, entryDir, FakeRegistry, install, newBuild, newSigner, type TestBuild } from '../support/trust-fixtures.js';

const STUBS_DIR = process.env.CHTYPES_ABI2_STUBS;
const stubsAvailable = typeof STUBS_DIR === 'string' && STUBS_DIR.length > 0;

const A = TEXT_WARNING_UNSIGNED;
const trusted = newSigner();
const unknown = newSigner();
const NOT_A_LIBRARY = Buffer.from('these bytes are not a loadable library\n');

describe.skipIf(!stubsAvailable)('an open over installed entries its trust list does not cover, on the stub', () => {
  const platform = hostPlatformKey(process.platform, process.arch) as PlatformKey;
  const libraryName = process.platform === 'darwin' ? 'libchtypes.dylib' : 'libchtypes.so';
  let BUILD: TestBuild;
  let work: string;
  let seq = 0;
  let cacheDir: string;
  let cache: string;
  let registry: FakeRegistry;
  let restore: () => void;
  let printed: string[];

  beforeAll(() => {
    resetSetupForTests();
    work = mkdtempSync(path.join(tmpdir(), 'ts-registry-trust-'));
    const stubs = JSON.parse(readFileSync(path.join(STUBS_DIR as string, 'stubs.json'), 'utf8')) as {
      variants: Record<string, { predicate: Predicate }>;
    };
    const predicate = stubs.variants.ok!.predicate as unknown as Record<string, unknown>;
    BUILD = newBuild(String(predicate['clickhouse_version']), String(predicate['build']), {
      platform,
      libraryName,
      library: readFileSync(path.join(STUBS_DIR as string, 'ok.so')),
      predicate,
    });
  });

  afterAll(() => {
    rmSync(work, { recursive: true, force: true });
  });

  beforeEach(async () => {
    restore = useProdV2TrustingForTests([trusted.key]);
    resetRevocationMemoForTests();
    cacheDir = path.join(work, `cache-${seq++}`);
    cache = path.join(cacheDir, 'v2');
    registry = await FakeRegistry.start();
    printed = [];
    vi.spyOn(process.stderr, 'write').mockImplementation((text) => {
      printed.push(String(text));
      return true;
    });
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    restore();
    await registry.stop();
  });

  interface Opening {
    readonly autofetch?: boolean;
    readonly allowUnsigned?: boolean;
    readonly offline?: boolean;
    readonly allowRevoked?: boolean;
    readonly systemDirs?: readonly string[];
  }
  const open = ({ autofetch = false, ...fetch }: Opening = {}): Promise<Registry> =>
    Registry.open({ fetch: { bases: [registry.base], cacheDir, systemDirs: [], trustedKeys: [trusted.key.publicKeyHex], ...fetch }, autofetch });
  const refused = (promise: Promise<Library>): Promise<{ code: unknown; message: string }> =>
    promise.then(
      () => {
        throw new Error('the open did not fail');
      },
      (err: Error & { code?: unknown }) => ({ code: err.code, message: err.message }),
    );
  const notUsed = (why: string): { code: string; message: string } => ({
    code: 'CHTYPES_ARTIFACT_UNTRUSTED',
    message: `chtypes: ${why}, and no other installed artifact satisfies 26.8 for ${platform}`,
  });
  const onDisk = async (): Promise<{ stub: boolean; signedBy: string | null }> => ({
    stub: readFileSync(path.join(entryDir(cache, BUILD), libraryName)).equals(BUILD.library),
    signedBy: (await entryAt(entryDir(cache, BUILD))).signedBy,
  });

  for (const { kind, signedBy, why } of [
    { kind: 'no signer', signedBy: undefined, why: 'an entry installed without a signature was not used' },
    { kind: 'a signer it does not trust', signedBy: unknown, why: 'an entry whose signer this call does not trust was not used' },
  ]) {
    it(`refuses an entry with ${kind} when it may not fetch, and prints nothing`, async () => {
      await install(cache, BUILD, { signedBy });
      expect(await refused((await open()).for('26.8'))).toEqual(notUsed(why));
      expect(await refused((await open({ autofetch: true, offline: true })).for('26.8'))).toEqual(notUsed(why));
      expect(registry.requests).toEqual([]);
      expect(printed).toEqual([]);
    });

    it(`fetches past an entry with ${kind} when it may, and loads the signed library`, async () => {
      registry.publish('26.8', BUILD);
      registry.sign(BUILD, trusted);
      await install(cache, BUILD, { signedBy, library: NOT_A_LIBRARY });
      const library = await (await open({ autofetch: true })).for('26.8');
      expect(library.version).toBe(BUILD.version);
      expect(await onDisk()).toEqual({ stub: true, signedBy: trusted.key.keyid });
      expect(printed).toEqual([]);
    });

    it(`loads an entry with ${kind} when unsigned artifacts are allowed, asking the registry for no build and printing the warning once`, async () => {
      registry.publish('26.8', BUILD);
      registry.sign(BUILD, trusted);
      await install(cache, BUILD, { signedBy });
      const opened = await open({ autofetch: true, allowUnsigned: true });
      const library = await opened.for('26.8');
      expect(library.version).toBe(BUILD.version);
      expect(printed.filter((l) => l === `${A}\n`)).toHaveLength(1);
      expect(registry.count('manifests/26.8')).toBe(0);
      const before = [...printed];
      expect(await opened.for('26.8')).toBe(library);
      expect(await Promise.all([opened.for('26.8'), opened.for('26.8')])).toEqual([library, library]);
      expect(printed).toEqual(before);
    });
  }

  it('is refused when it may fetch and no signature of the published build verifies', async () => {
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, unknown);
    await install(cache, BUILD);
    const got = await refused((await open({ autofetch: true })).for('26.8'));
    expect(got.code).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
    expect(got.message).toContain(`no referrer of ${BUILD.manifest.digest} verified under a trusted key`);
    expect(await onDisk()).toEqual({ stub: true, signedBy: null });
  });

  it('prints the warning once for a build it fetches unsigned, and nothing when the same open is asked again', async () => {
    registry.publish('26.8', BUILD);
    const opened = await open({ autofetch: true, allowUnsigned: true });
    const library = await opened.for('26.8');
    // The second line is the revocation check's: no listing names a signature for the build.
    const lines = [`${A}\n`, expect.stringMatching(/^chtypes: revocation status not checked for manifest sha256:[0-9a-f]{64} .*the listing names no signature\n$/)];
    expect(printed).toEqual(lines);
    expect(await opened.for('26.8')).toBe(library);
    expect(printed).toEqual(lines);
  });

  it('prints what the lookup says of a directory it cannot read, once', async () => {
    await install(cache, BUILD, { signedBy: trusted });
    const broken = path.join(cacheDir, 'not-a-directory');
    writeFileSync(broken, '');
    const opened = await open({ offline: true, systemDirs: [broken] });
    await opened.for('26.8');
    await opened.for('26.8');
    expect(printed).toHaveLength(1);
    expect(printed[0]).toContain(broken);
  });

  it('prints what else a fetch and a lookup have to say, once for each load', async () => {
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, trusted);
    registry.revoke(BUILD, trusted);
    const opened = await open({ autofetch: true, allowRevoked: true });
    await opened.for('26.8');
    await opened.for('26.8');
    expect(printed).toHaveLength(1);
    expect(printed[0]).toContain(ADVISORY);
    resetRevocationMemoForTests();
    await (await open({ allowRevoked: true })).for('26.8');
    expect(printed).toHaveLength(2);
    expect(printed[1]).toContain(ADVISORY);
  });
});
