/**
 * An installation that cannot verify the channel's algorithm (`src/ocifetch/trust.ts`):
 * every call ends with the caller's configuration error, before any request, and
 * a check that fails later ends the call too, wherever the signature is read:
 * it never reads as a signature that does not verify, nor as one that does. A
 * file of its own, because the mock replaces the library for every module.
 */

import type * as MlDsa from '@noble/post-quantum/ml-dsa.js';
import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { runCli } from '../../src/cli.js';
import { Registry, UsageError } from '../../src/index.js';
import { PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_GOLDENS } from '../../src/ocifetch/constants.gen.js';
import { checkInstalled, ensure, fetchSigned, resolveInstalled, verifyInstalled } from '../../src/ocifetch/ensure.js';
import { TrustConfigurationError } from '../../src/ocifetch/errors.js';
import { prune } from '../../src/ocifetch/prune.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import type { FetchV1Options, Resolved } from '../../src/ocifetch/types.js';
import { captureIgnoredForTests, resetRevocationMemoForTests, useProdV2TrustingForTests } from '../support/active.js';
import { entryDir, FakeRegistry, install, newBuild, newObject, newSigner, noWait, PLATFORM, preseed, revocationOf } from '../support/trust-fixtures.js';

type Verify = (typeof MlDsa.ml_dsa65)['verify'];
const library = vi.hoisted(() => ({ verify: undefined as Verify | undefined }));
vi.mock('@noble/post-quantum/ml-dsa.js', async (original) => {
  const { ml_dsa65 } = await original<typeof MlDsa>();
  const verify: Verify = (...args) => (library.verify ?? ml_dsa65.verify)(...args);
  return { ml_dsa65: { ...ml_dsa65, verify } };
});
const broken: Readonly<Record<string, readonly [Verify, string]>> = {
  'refuses everything': [() => false, 'its known answer does not verify'],
  'accepts everything': [() => true, 'a changed copy of its known answer verifies'],
  throws: [
    () => {
      throw new Error('not supported here');
    },
    'its known answer cannot be checked (Error: not supported here)',
  ],
};
const unavailable = (missing: string): string =>
  `chtypes: cannot verify MLDSA65-Ed25519-SHA512 signatures, which this channel requires: ${missing}; reinstall @wavehouse/chtypes with the exact @noble/post-quantum version it names`;

const signer = newSigner('MLDSA65-Ed25519-SHA512');
const BUILD = newBuild('26.8.1.1', '20260801.000001');
const ARM = newBuild('26.8.1.1', '20260801.000001', { platform: 'linux-arm64' });
const OBJECT = newObject('a fixtures document');

let tmp: string;
let cache: string;
let lockPath: string;
let registry: FakeRegistry;
let undo: (() => void)[];

beforeEach(async () => {
  undo = [useProdV2TrustingForTests([signer.key]), captureIgnoredForTests(() => {})];
  resetRevocationMemoForTests();
  tmp = await mkdtemp(path.join(os.tmpdir(), 'hybrid-unavailable-'));
  cache = path.join(tmp, 'cache', 'v2');
  lockPath = path.join(tmp, 'chtypes.lock');
  registry = await FakeRegistry.start();
  for (const k of ['CHTYPES_ALLOW_UNSIGNED', 'CHTYPES_TRUSTED_KEYS', 'CHTYPES_CACHE_STRICT', 'CHTYPES_OFFLINE', 'CHTYPES_DOWNLOAD_TOKEN']) vi.stubEnv(k, '');
  vi.stubEnv('CHTYPES_ARTIFACTS_URL', registry.base);
  vi.stubEnv('CHTYPES_CACHE', path.join(tmp, 'cache'));
});

afterEach(async () => {
  library.verify = undefined;
  for (const f of undo.reverse()) f();
  vi.unstubAllEnvs();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

const options = (extra: FetchV1Options = {}): FetchV1Options => ({ bases: [registry.base], cacheDir: path.join(tmp, 'cache'), systemDirs: [], platform: PLATFORM, clock: noWait, ...extra });
const installed = (): Resolved => ({ version: BUILD.version, dir: entryDir(cache, BUILD), digests: { manifest: BUILD.manifest.digest } }) as Resolved;

const CALLS: Readonly<Record<string, (o: FetchV1Options) => Promise<unknown>>> = {
  'a fetch': (o) => ensure('26.8', options(o)),
  'an offline fetch': (o) => ensure('26.8', options({ ...o, offline: true })),
  'a frozen fetch': (o) => ensure('26.8', options({ ...o, frozen: true, lockPath })),
  'a resolve': (o) => resolveBuilds('26.8', options(o)),
  'the installed lookup': (o) => resolveInstalled('26.8', PLATFORM, options(o)),
  'the installed check': (o) => checkInstalled(installed(), options(o)),
  verify: (o) => verifyInstalled(options(o)),
  prune: (o) => prune(options(o), { keep: 1 }),
  'a goldens document': (o) => fetchSigned(registry.base, BUILD.manifest.digest, PREDICATE_TYPE_GOLDENS, options(o)),
  'a fixtures document': (o) => fetchSigned(registry.base, OBJECT.manifest.digest, PREDICATE_TYPE_FIXTURES, options(o)),
};

const thrown = (call: Promise<unknown>): Promise<Error> =>
  call.then(
    () => expect.unreachable('the call did not fail'),
    (err: Error) => err,
  );

// Before any test in which the check passes: one that passed is not made again in the process.
describe.each(Object.entries(broken))('a library that %s', (_what, [verify, missing]) => {
  beforeEach(async () => {
    library.verify = verify;
    await install(cache, BUILD, { signedBy: signer });
  });

  it.each(Object.entries(CALLS))('ends %s before any request, with unsigned builds allowed too', async (_call, run) => {
    for (const allowUnsigned of [false, true]) {
      const err = await thrown(run({ allowUnsigned }));
      expect(err).toBeInstanceOf(TrustConfigurationError);
      expect(err.message).toBe(unavailable(missing));
    }
    expect(registry.requests).toEqual([]);
  });

  it('is a usage error of the package, and of the command', async () => {
    const made = await Registry.open({ fetch: { bases: [registry.base], cacheDir: path.join(tmp, 'cache'), systemDirs: [] }, autofetch: true });
    const calls = [made.for('26.8'), made.fetch('26.8'), Registry.open({ fetch: { bases: [registry.base], cacheDir: path.join(tmp, 'cache') }, preload: ['26.8'] })];
    for (const err of await Promise.all(calls.map(thrown))) {
      expect(err).toBeInstanceOf(UsageError);
      expect(err.message).toBe(unavailable(missing));
    }
    for (const argv of [['fetch', '26.8'], ['fetch', '--all'], ['resolve', '26.8'], ['resolve', '--json', '26.8'], ['verify'], ['prune']]) {
      let [out, err] = ['', ''];
      const code = await runCli(argv, { stdout: (t) => (out += t), stderr: (t) => (err += t) });
      expect({ argv, code, out, err }).toEqual({ argv, code: 2, out: '', err: `${unavailable(missing)}\n` });
    }
    expect(registry.requests).toEqual([]);
  });

  it('does not matter to a call that has no key and allows unsigned builds', async () => {
    const got = await ensure('26.8', options({ trustedKeys: [], allowUnsigned: true, offline: true }));
    expect(got.signedBy).toBe('');
  });
});

/** Each place that verifies a signature, ready for one call that reads one there. */
const PLACES: Readonly<Record<string, (allowUnsigned: boolean) => Promise<() => Promise<unknown>>>> = {
  'a fetch': async (allowUnsigned) => {
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, signer);
    return () => ensure('26.8', options({ allowUnsigned }));
  },
  'a resolve': async (allowUnsigned) => {
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, signer);
    return () => resolveBuilds('26.8', options({ allowUnsigned }));
  },
  'a frozen fetch': async (allowUnsigned) => {
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, signer);
    await ensure('26.8', options({ lockWrite: true, lockPath }));
    await rm(cache, { recursive: true });
    return () => ensure('26.8', options({ frozen: true, lockPath, allowUnsigned }));
  },
  'a lock, for another platform': async (allowUnsigned) => {
    registry.publish('26.8', BUILD, ARM);
    registry.sign(BUILD, signer);
    registry.sign(ARM, signer);
    await install(cache, BUILD, { signedBy: signer });
    return () => ensure('26.8', options({ lockWrite: true, lockPath, allowUnsigned }));
  },
  'an update of a lock': async (allowUnsigned) => {
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, signer);
    await ensure('26.8', options({ lockWrite: true, lockPath }));
    return () => ensure('26.8', options({ update: true, lockPath, allowUnsigned }));
  },
  'a goldens document': async (allowUnsigned) => {
    registry.publish('26.8', BUILD);
    registry.goldens(BUILD, '{}', [{ signer }]);
    return () => fetchSigned(registry.base, BUILD.manifest.digest, PREDICATE_TYPE_GOLDENS, options({ allowUnsigned }));
  },
  'a fixtures document': async (allowUnsigned) => {
    registry.serve(OBJECT);
    registry.signObject(OBJECT, signer);
    return () => fetchSigned(registry.base, OBJECT.manifest.digest, PREDICATE_TYPE_FIXTURES, options({ allowUnsigned }));
  },
  'a build that lies in the cache with its signature': async (allowUnsigned) => {
    await preseed(cache, BUILD, signer);
    return () => resolveInstalled('26.8', PLATFORM, options({ offline: true, allowUnsigned }));
  },
  'a recall in the listing of an installed build': async (allowUnsigned) => {
    await install(cache, BUILD, { signedBy: signer });
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, signer);
    registry.revoke(BUILD, signer);
    return async () => {
      const { error } = await checkInstalled(installed(), options({ allowUnsigned }));
      if (error !== undefined) throw error;
    };
  },
  'a stored recall': async (allowUnsigned) => {
    await install(cache, BUILD, { signedBy: signer, revocation: revocationOf(BUILD, signer) });
    return () => verifyInstalled(options({ allowUnsigned }));
  },
};

describe('a check that fails after the known answer passed', () => {
  it.each(Object.entries(PLACES))('ends the call at %s, and is no verdict on the signature', async (_place, ready) => {
    for (const allowUnsigned of [false, true]) {
      library.verify = undefined;
      await rm(cache, { recursive: true, force: true });
      const run = await ready(allowUnsigned);
      await resolveInstalled('26.8', PLATFORM, options({ cacheDir: path.join(tmp, 'none') })); // the known answer has passed
      library.verify = () => {
        throw new Error('lost');
      };
      const err = await thrown(run());
      expect(err).toBeInstanceOf(TrustConfigurationError);
      expect(err.message).toBe(unavailable('its check failed'));
    }
  });
});
