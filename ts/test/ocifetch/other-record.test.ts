/**
 * An entry of the cache whose record is of another build answers no lookup: not
 * by a line, an exact version or a lock's pin, online, offline or for an open.
 * The registry is this file's own, on loopback.
 */

import { mkdtemp, readFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ensure, resolveInstalled } from '../../src/ocifetch/ensure.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { resetRevocationMemoForTests, useProdV2ForTests } from '../support/active.js';
import { FakeRegistry, install, newBuild, newSigner, noWait, PLATFORM } from '../support/trust-fixtures.js';

const trusted = newSigner();
const BUILD = newBuild('26.8.1.1', '20260801.000001');
const OTHER = newBuild('26.8.2.1', '20260802.000001');
let tmp: string;
let registry: FakeRegistry;
let restore: () => void;

beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  for (const name of ['HTTP_PROXY', 'http_proxy', 'NO_PROXY', 'no_proxy']) vi.stubEnv(name, undefined);
  tmp = await mkdtemp(path.join(os.tmpdir(), 'other-record-'));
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

describe('an entry whose record is of another build', () => {
  const lockPath = (): string => path.join(tmp, 'chtypes.lock');

  /** `OTHER`'s record and library under `BUILD`'s name, and a lock that pins `BUILD`. */
  beforeEach(async () => {
    registry.publish(BUILD.version, BUILD);
    await ensure('26.8', options({ lockWrite: true, lockPath: lockPath() }));
    resetRevocationMemoForTests();
    await rm(cacheDir(), { recursive: true });
    const signature = registry.sign(OTHER, trusted);
    await install(path.join(cacheDir(), 'v2'), BUILD, { signedBy: trusted, library: OTHER.library, record: { manifestDigest: OTHER.manifest.digest, layerDigest: OTHER.layer.digest, bundleDigest: signature.bundle.digest, version: OTHER.version, build: OTHER.build } });
  });

  const WAYS: readonly (readonly [string, string, FetchV1Options])[] = [
    ['its line', '26.8', {}],
    ['its exact version', BUILD.version, {}],
    ['its pin', '26.8', { frozen: true }],
  ];

  it.each(WAYS)('is replaced when it is asked for by %s', async (_what, request, extra) => {
    const got = await ensure(request, options({ ...extra, lockPath: lockPath() }));
    expect(got).toMatchObject({ version: BUILD.version, alreadyInstalled: false, digests: { manifest: BUILD.manifest.digest } });
    expect((await readFile(got.libraryPath)).toString()).toBe(BUILD.library.toString());
  });

  it.each([...WAYS, ["the record's own version", OTHER.version, {}] as const])('is not installed offline when it is asked for by %s', async (_what, request, extra) => {
    registry.requests.length = 0;
    await expect(ensure(request, options({ ...extra, offline: true, lockPath: lockPath() }))).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_MISSING' });
    if (extra.frozen !== true) expect(await resolveInstalled(request, PLATFORM, options())).toBeUndefined();
    expect(registry.requests).toEqual([]);
  });
});
