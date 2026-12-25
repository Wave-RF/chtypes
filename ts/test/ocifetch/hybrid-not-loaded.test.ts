/**
 * A process in which no call has yet checked that it can verify the channel's
 * algorithm (`src/ocifetch/trust.ts`). A signature read then is an error, never
 * an answer, and a trust list nobody checked cannot be read. Whichever call is
 * the first of a process loads the check itself: of the package, of the command or
 * of a second registry. Each test has its own copy of the modules, as a new
 * process has. Worker threads, which have their own too, are in
 * `revocation-check.test.ts`.
 */

import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PREDICATE_TYPE_FIXTURES } from '../../src/ocifetch/constants.gen.js';
import type { FetchV1Options, Resolved } from '../../src/ocifetch/types.js';
import { bundleOf, entryDir, FakeRegistry, HOST, install, newBuild, newObject, newSigner, noWait } from '../support/trust-fixtures.js';

const HYBRID = 'MLDSA65-Ed25519-SHA512';
const signer = newSigner(HYBRID);
const other = newSigner(HYBRID);
const BUILD = newBuild('26.8.1.1', '20260801.000001', { platform: HOST });
const OBJECT = newObject('a fixtures document');
const NOT_CHECKED = `chtypes: cannot verify ${HYBRID} signatures, which this channel requires: its known answer has not been checked; reinstall @wavehouse/chtypes with the exact @noble/post-quantum version it names`;

/** The modules as a new process has them, on a channel that verifies both halves. */
async function fresh() {
  vi.resetModules();
  const active = await import('../support/active.js');
  undo.push(active.useProdV2TrustingForTests([signer.key]), active.captureIgnoredForTests(() => {}));
  return {
    trust: await import('../../src/ocifetch/trust.js'),
    dsse: await import('../../src/ocifetch/dsse.js'),
    calls: await import('../../src/ocifetch/ensure.js'),
    errors: await import('../../src/ocifetch/errors.js'),
    resolve: await import('../../src/ocifetch/resolve.js'),
    prune: await import('../../src/ocifetch/prune.js'),
    cli: await import('../../src/cli.js'),
    index: await import('../../src/index.js'),
  };
}
type Fresh = Awaited<ReturnType<typeof fresh>>;

let tmp: string;
let cache: string;
let registry: FakeRegistry;
let undo: (() => void)[];

beforeEach(async () => {
  undo = [];
  tmp = await mkdtemp(path.join(os.tmpdir(), 'hybrid-not-loaded-'));
  cache = path.join(tmp, 'cache', 'v2');
  registry = await FakeRegistry.start();
  for (const k of ['CHTYPES_ALLOW_UNSIGNED', 'CHTYPES_TRUSTED_KEYS', 'CHTYPES_CACHE_STRICT', 'CHTYPES_OFFLINE', 'CHTYPES_DOWNLOAD_TOKEN', 'CHTYPES_TARGET']) vi.stubEnv(k, '');
  vi.stubEnv('CHTYPES_ARTIFACTS_URL', registry.base);
  vi.stubEnv('CHTYPES_CACHE', path.join(tmp, 'cache'));
});

afterEach(async () => {
  for (const f of undo.reverse()) f();
  vi.unstubAllEnvs();
  vi.resetModules();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

const options = (): FetchV1Options => ({ bases: [registry.base], cacheDir: path.join(tmp, 'cache'), systemDirs: [], platform: HOST, clock: noWait });
const thrown = (f: () => unknown): Error => {
  try {
    f();
  } catch (err) {
    return err as Error;
  }
  return expect.unreachable('it gave an answer');
};

describe('before any call has checked the algorithm', () => {
  const message = Buffer.from('a message');
  const good = signer.sign(message);
  const changed = Buffer.from(good);
  changed[0]! ^= 1;
  const ed25519 = newSigner('Ed25519');
  it.each([
    ['a good signature', signer.key, good],
    ['a changed one', signer.key, changed],
    ['one by another key', other.key, good],
    ['one of another length', signer.key, good.subarray(1)],
    ['an empty one', signer.key, Buffer.alloc(0)],
    ['one under a key of the other algorithm', ed25519.key, ed25519.sign(message)],
  ])('%s is an error, and an answer once it has', async (what, key, signature) => {
    const { trust, errors } = await fresh();
    const err = thrown(() => trust.verifySignature(key, message, signature));
    expect(err).toBeInstanceOf(errors.TrustConfigurationError);
    expect(err.message).toBe(NOT_CHECKED);
    await trust.requireAlgorithm(HYBRID);
    expect(trust.verifySignature(key, message, signature)).toBe(what === 'a good signature');
  });

  it('a bundle is an error too', async () => {
    const { dsse, errors } = await fresh();
    const bundle = bundleOf(signer, PREDICATE_TYPE_FIXTURES, OBJECT.manifest.digest, {});
    const err = thrown(() => dsse.verifyBundleSignature(bundle, [signer.key]));
    expect(err).toBeInstanceOf(errors.TrustConfigurationError);
    expect(err.message).toBe(NOT_CHECKED);
  });

  it('the trust list of options no call has checked cannot be read, a structured clone of checked ones included', async () => {
    const { trust } = await fresh();
    const { clock: _clock, ...plain } = options();
    const checked = await trust.prepareTrust(plain);
    expect(trust.trustOf(checked)).toEqual([signer.key]);
    for (const o of [plain, structuredClone(checked)]) {
      const err = thrown(() => trust.trustOf(o));
      expect(err).toBeInstanceOf(TypeError);
      expect(err.message).toBe('chtypes: internal: a trust list was read before it was checked');
    }
  });
});

describe('the first call of a process loads the check', () => {
  const installed = (): Resolved => ({ version: BUILD.version, dir: entryDir(cache, BUILD), digests: { manifest: BUILD.manifest.digest } }) as Resolved;
  const run = async (m: Fresh, ...argv: string[]): Promise<number> => m.cli.runCli(argv, { stdout: () => {}, stderr: () => {} });
  const FIRST: Readonly<Record<string, (m: Fresh) => Promise<unknown>>> = {
    'a fetch': async (m) => expect((await m.calls.ensure('26.8', options())).signedBy).toBe(signer.key.keyid),
    'a resolve': async (m) => expect((await m.resolve.resolveBuilds('26.8', options())).warnings).toEqual([]),
    'the installed lookup': async (m) => expect((await m.calls.resolveInstalled('26.8', HOST, options()))?.version).toBe(BUILD.version),
    'the installed check': async (m) => expect((await m.calls.checkInstalled(installed(), options())).error).toBeUndefined(),
    'verify, of the package': async (m) => expect(await m.calls.verifyInstalled(options())).toHaveLength(1),
    prune: async (m) => expect(await m.prune.prune(options(), { keep: 1 })).toBeDefined(),
    'a fixtures document': async (m) => expect((await m.calls.fetchSigned(registry.base, OBJECT.manifest.digest, PREDICATE_TYPE_FIXTURES, options())).warnings).toEqual([]),
    'the command fetch': async (m) => expect(await run(m, 'fetch', '26.8')).toBe(0),
    'the command resolve': async (m) => expect(await run(m, 'resolve', '26.8')).toBe(0),
    'the command verify': async (m) => expect(await run(m, 'verify')).toBe(0),
    'a fetch of a registry, and of a second one': async (m) => {
      const fetch = { bases: [registry.base], cacheDir: path.join(tmp, 'cache'), systemDirs: [] };
      const [one, two] = await Promise.all([m.index.Registry.open({ fetch, autofetch: true }), m.index.Registry.open({ fetch, autofetch: true })]);
      const got = await Promise.all([one.fetch('26.8'), two.fetch('26.8')]);
      expect(got.map((r) => r.version)).toEqual([BUILD.version, BUILD.version]);
    },
  };
  it.each(Object.entries(FIRST))('%s', async (_call, first) => {
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, signer);
    registry.serve(OBJECT);
    registry.signObject(OBJECT, signer);
    await install(cache, BUILD, { signedBy: signer });
    await first(await fresh());
  });
});
