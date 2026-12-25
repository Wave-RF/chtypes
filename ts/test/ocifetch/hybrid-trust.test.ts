/**
 * One channel, one signature algorithm (`src/ocifetch/trust.ts`): every place
 * that verifies a signature or reads who signed an installed build, under a
 * channel of each algorithm, with the signature it takes and with each it must
 * not. Keys are generated for the run, and the registry is served from this
 * process.
 */

import { sign as ed25519Sign } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Registry, UsageError } from '../../src/index.js';
import {
  ENV_TRUSTED_KEYS_NAME,
  PREDICATE_TYPE_FIXTURES,
  PREDICATE_TYPE_GOLDENS,
  type SignatureAlgorithmName,
  TEXT_TRUST_NO_DEFAULT,
  TEXT_WARNING_VARIABLE_NOT_READ,
} from '../../src/ocifetch/constants.gen.js';
import { checkInstalled, ensure, entryPolicy, fetchSigned, listInstalled, listTags, resolveInstalled, revocationContext, verifyInstalled } from '../../src/ocifetch/ensure.js';
import { FetchV1Error, TrustConfigurationError } from '../../src/ocifetch/errors.js';
import { prune } from '../../src/ocifetch/prune.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import { prepareTrust, trustListOf } from '../../src/ocifetch/trust.js';
import type { FetchV1Options, Resolved, TrustedKey } from '../../src/ocifetch/types.js';
import { captureIgnoredForTests, resetRevocationMemoForTests, useDevChannelForTests, useFetchV1ForTests, useProdV2ForTests, useSignatureAlgorithmForTests } from '../support/active.js';
import {
  type CompositeHalves,
  compositePublicKey,
  entryDir,
  FakeRegistry,
  HOST,
  install,
  newBuild,
  newComposite,
  newObject,
  newSigner,
  noWait,
  PLATFORM,
  preseed,
  revocationOf,
  signComposite,
  type TestSigner,
} from '../support/trust-fixtures.js';

const HYBRID = 'MLDSA65-Ed25519-SHA512';
const ED25519 = 'Ed25519';
const ALGORITHMS: readonly SignatureAlgorithmName[] = [ED25519, HYBRID];
const MLDSA_SIGNATURE = 3309;

const halves = newComposite();
const others = newComposite();
const edHex = compositePublicKey(halves).subarray(-32).toString('hex');
/** The trusted key of each algorithm; the Ed25519 one is the other's Ed25519 half. */
const KEYS: Record<SignatureAlgorithmName, TrustedKey> = {
  Ed25519: entryOf(ED25519, edHex),
  'MLDSA65-Ed25519-SHA512': entryOf(HYBRID, compositePublicKey(halves).toString('hex')),
};

/** One trust-list entry, made by the reader of the option under a channel of `algorithm`. */
function entryOf(algorithm: SignatureAlgorithmName, hex: string): TrustedKey {
  const undo = [useProdV2ForTests(), useSignatureAlgorithmForTests(algorithm)];
  try {
    return trustListOf([hex], 'a test')[0]!;
  } finally {
    for (const f of undo.reverse()) f();
  }
}

const edAlone = (message: Buffer): Buffer => ed25519Sign(null, message, halves.ed25519.privateKey);
const both = (message: Buffer): Buffer => signComposite(halves, message);
/** The halves `ml` and `ed` made of `message`, each a valid signature by its own key over the composite framing. */
const mixed = (ml: CompositeHalves, ed: CompositeHalves, message: Buffer): Buffer =>
  Buffer.concat([signComposite(ml, message).subarray(0, MLDSA_SIGNATURE), signComposite(ed, message).subarray(MLDSA_SIGNATURE)]);

const GOOD: Record<SignatureAlgorithmName, (message: Buffer) => Buffer> = { Ed25519: edAlone, 'MLDSA65-Ed25519-SHA512': both };

/** What must never count under a channel of each algorithm, though the bundle names the trusted key. */
const BAD: Record<SignatureAlgorithmName, Readonly<Record<string, (message: Buffer) => Buffer>>> = {
  'MLDSA65-Ed25519-SHA512': {
    'the Ed25519 half of another key': (m) => mixed(halves, others, m),
    'the ML-DSA half of another key': (m) => mixed(others, halves, m),
    'an Ed25519 signature alone': edAlone,
    'the Ed25519 half alone': (m) => both(m).subarray(MLDSA_SIGNATURE),
    'the ML-DSA half alone': (m) => both(m).subarray(0, MLDSA_SIGNATURE),
    'the halves swapped': (m) => Buffer.concat([both(m).subarray(MLDSA_SIGNATURE), both(m).subarray(0, MLDSA_SIGNATURE)]),
    'a byte more': (m) => Buffer.concat([both(m), Buffer.from([0])]),
    'a byte less': (m) => both(m).subarray(0, -1),
    'nothing for the Ed25519 half': (m) => Buffer.concat([both(m).subarray(0, MLDSA_SIGNATURE), Buffer.alloc(64)]),
    'nothing for the ML-DSA half': (m) => Buffer.concat([Buffer.alloc(MLDSA_SIGNATURE), both(m).subarray(MLDSA_SIGNATURE)]),
  },
  Ed25519: {
    'a signature of both halves': both,
    'its Ed25519 half alone': (m) => both(m).subarray(MLDSA_SIGNATURE),
    'a byte more': (m) => Buffer.concat([edAlone(m), Buffer.from([0])]),
    'a byte less': (m) => edAlone(m).subarray(0, -1),
    'another key': (m) => ed25519Sign(null, m, others.ed25519.privateKey),
  },
};

let tmp: string;
let cache: string;
let lockPath: string;
let registry: FakeRegistry;
let undo: (() => void)[];
let printed: string[];

beforeEach(async () => {
  printed = [];
  undo = [useProdV2ForTests(), captureIgnoredForTests((text) => printed.push(text))];
  resetRevocationMemoForTests();
  tmp = await mkdtemp(path.join(os.tmpdir(), 'hybrid-trust-'));
  cache = path.join(tmp, 'cache', 'v2');
  lockPath = path.join(tmp, 'chtypes.lock');
  registry = await FakeRegistry.start();
  for (const k of ['CHTYPES_ARTIFACTS_URL', 'CHTYPES_ALLOW_UNSIGNED', 'CHTYPES_CACHE', 'CHTYPES_CACHE_STRICT', 'CHTYPES_OFFLINE', ENV_TRUSTED_KEYS_NAME]) vi.stubEnv(k, '');
});

afterEach(async () => {
  for (const f of undo.reverse()) f();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

const over = (algorithm: SignatureAlgorithmName): void => void undo.push(useSignatureAlgorithmForTests(algorithm));

const options = (extra: FetchV1Options = {}): FetchV1Options => ({ bases: [registry.base], cacheDir: path.join(tmp, 'cache'), systemDirs: [], platform: PLATFORM, clock: noWait, ...extra });

const BUILD = newBuild('26.8.1.1', '20260801.000001');
const ARM = newBuild('26.8.1.1', '20260801.000001', { platform: 'linux-arm64' });
const LAST = newBuild('26.8.2.1', '20260802.000001');
const OBJECT = newObject('a fixtures document');
const UNTRUSTED = 'CHTYPES_ARTIFACT_UNTRUSTED';
const REVOKED = 'CHTYPES_ARTIFACT_REVOKED';
const FOUND = 'found';

/** `FOUND`, or the code the call failed with. A failure without a code is thrown. */
async function outcome(call: Promise<unknown>): Promise<string> {
  try {
    return (await call) === undefined ? 'nothing' : FOUND;
  } catch (err) {
    if (err instanceof FetchV1Error) return err.code;
    throw err;
  }
}

/**
 * Every place that verifies a signature: what a call answers when `signer`
 * signed what the place reads. `taken` is the answer to a signature that
 * counts, `refused` to one that does not. `good` signs what the call needs
 * besides.
 */
const PLACES: readonly {
  readonly place: string;
  readonly taken: string;
  readonly refused: string;
  readonly run: (signer: TestSigner, good: TestSigner, trust: FetchV1Options) => Promise<string>;
}[] = [
  {
    place: 'a fetch',
    taken: FOUND,
    refused: UNTRUSTED,
    run: async (signer, _good, trust) => {
      registry.publish('26.8', BUILD);
      registry.sign(BUILD, signer);
      return outcome(ensure('26.8', options(trust)));
    },
  },
  {
    place: 'a resolve',
    taken: FOUND,
    refused: UNTRUSTED,
    run: async (signer, _good, trust) => {
      registry.publish('26.8', BUILD);
      registry.sign(BUILD, signer);
      return outcome(resolveBuilds('26.8', options(trust)));
    },
  },
  {
    place: 'a frozen fetch, of the bundle its lock pins',
    taken: FOUND,
    refused: UNTRUSTED,
    run: async (signer, good, trust) => {
      registry.publish('26.8', BUILD);
      registry.sign(BUILD, good);
      await ensure('26.8', options({ ...trust, lockWrite: true, lockPath }));
      await rm(path.join(tmp, 'cache'), { recursive: true });
      const { bundle } = registry.sign(BUILD, signer);
      const lock = JSON.parse(await readFile(lockPath, 'utf8')) as unknown;
      await writeFile(lockPath, JSON.stringify(lock).replace(/("bundle":")[^"]+"/g, `$1${bundle.digest}"`));
      return outcome(ensure('26.8', options({ ...trust, frozen: true, lockPath })));
    },
  },
  {
    place: 'a lock, for a platform the call does not install',
    taken: 'pinned',
    refused: 'not pinned',
    run: async (signer, good, trust) => {
      registry.publish('26.8', BUILD, ARM);
      registry.sign(BUILD, good);
      registry.sign(ARM, signer);
      await ensure('26.8', options({ ...trust, lockWrite: true, lockPath }));
      return (await readFile(lockPath, 'utf8')).includes(ARM.manifest.digest) ? 'pinned' : 'not pinned';
    },
  },
  {
    place: 'an update of a lock',
    taken: 'pinned',
    refused: 'not pinned',
    run: async (signer, good, trust) => {
      registry.publish('26.8', BUILD);
      registry.sign(BUILD, good);
      await ensure('26.8', options({ ...trust, lockWrite: true, lockPath }));
      registry.publish('26.8', LAST);
      registry.sign(LAST, signer);
      await outcome(ensure('26.8', options({ ...trust, update: true, lockPath })));
      return (await readFile(lockPath, 'utf8')).includes(LAST.manifest.digest) ? 'pinned' : 'not pinned';
    },
  },
  {
    place: 'a fixtures document',
    taken: FOUND,
    refused: UNTRUSTED,
    run: async (signer, _good, trust) => {
      registry.serve(OBJECT);
      registry.signObject(OBJECT, signer);
      return outcome(fetchSigned(registry.base, OBJECT.manifest.digest, PREDICATE_TYPE_FIXTURES, options(trust)));
    },
  },
  {
    place: 'a goldens document',
    taken: FOUND,
    refused: UNTRUSTED,
    run: async (signer, _good, trust) => {
      registry.publish('26.8', BUILD);
      registry.goldens(BUILD, '{}', [{ signer }]);
      return outcome(fetchSigned(registry.base, BUILD.manifest.digest, PREDICATE_TYPE_GOLDENS, options(trust)));
    },
  },
  {
    place: 'a build that lies in the cache with its signature, offline',
    taken: FOUND,
    refused: 'nothing',
    run: async (signer, _good, trust) => {
      await preseed(cache, BUILD, signer);
      return outcome(resolveInstalled('26.8', PLATFORM, options({ ...trust, offline: true })));
    },
  },
  {
    place: 'a recall in the listing of a fetch',
    taken: REVOKED,
    refused: FOUND,
    run: async (signer, good, trust) => {
      registry.publish('26.8', BUILD);
      registry.sign(BUILD, good);
      registry.revoke(BUILD, signer);
      return outcome(ensure('26.8', options(trust)));
    },
  },
  {
    place: 'a recall in the listing, of an installed build',
    taken: REVOKED,
    refused: FOUND,
    run: async (signer, good, trust) => {
      await install(cache, BUILD, { signedBy: good });
      registry.publish('26.8', BUILD);
      registry.sign(BUILD, good);
      registry.revoke(BUILD, signer);
      return checked(await resolveInstalled('26.8', PLATFORM, options(trust)), trust);
    },
  },
  {
    place: 'a recall stored beside an installed build, offline',
    taken: REVOKED,
    refused: FOUND,
    run: async (signer, good, trust) => {
      await install(cache, BUILD, { signedBy: good, revocation: revocationOf(BUILD, signer) });
      return checked(await resolveInstalled('26.8', PLATFORM, options({ ...trust, offline: true })), { ...trust, offline: true });
    },
  },
  {
    place: 'a recall stored beside an installed build, in verify',
    taken: 'recalled',
    refused: 'verified',
    run: async (signer, good, trust) => {
      await install(cache, BUILD, { signedBy: good, revocation: revocationOf(BUILD, signer) });
      const [found] = await verifyInstalled(options(trust));
      return found?.revocation === undefined ? 'verified' : 'recalled';
    },
  },
];

async function checked(found: Resolved | undefined, trust: FetchV1Options): Promise<string> {
  const { error } = await checkInstalled(found!, options(trust));
  return error === undefined ? FOUND : (error as FetchV1Error).code;
}

describe.each(ALGORITHMS)('on a channel that verifies %s', (algorithm) => {
  const trusted: TestSigner = { key: KEYS[algorithm], sign: GOOD[algorithm] };
  const trust: FetchV1Options = { trustedKeys: [trusted.key] };

  beforeEach(() => over(algorithm));

  for (const { place, taken, refused, run } of PLACES) {
    describe(place, () => {
      it('takes a signature of the algorithm by a trusted key', async () => {
        expect(await run(trusted, trusted, trust)).toBe(taken);
      });

      it.each(Object.entries(BAD[algorithm]))('does not take %s', async (_what, sign) => {
        expect(await run({ key: trusted.key, sign }, trusted, trust)).toBe(refused);
      });
    });
  }

  it.each(PLACES)('$place does not take one half by each of two trusted keys', async ({ taken, refused, run }) => {
    const second: TestSigner = { key: entryOf(HYBRID, compositePublicKey(others).toString('hex')), sign: (m) => signComposite(others, m) };
    const list = algorithm === HYBRID ? [trusted.key, second.key] : [trusted.key, entryOf(ED25519, compositePublicKey(others).subarray(-32).toString('hex'))];
    if (algorithm === HYBRID) expect(await run(second, trusted, { trustedKeys: list }), 'each key alone counts').toBe(taken);
    for (const sign of [(m: Buffer) => mixed(halves, others, m), (m: Buffer) => mixed(others, halves, m)]) {
      for (const left of [path.join(tmp, 'cache'), lockPath]) await rm(left, { recursive: true, force: true });
      resetRevocationMemoForTests();
      await registry.stop();
      registry = await FakeRegistry.start();
      expect(await run({ key: trusted.key, sign }, trusted, { trustedKeys: list })).toBe(refused);
    }
  });

  it('an installed build signed under the other algorithm is not used, though one half of its key is trusted', async () => {
    const other = ALGORITHMS.find((a) => a !== algorithm)!;
    await install(cache, BUILD, { signedBy: { key: KEYS[other], sign: GOOD[other] } });
    expect(await outcome(resolveInstalled('26.8', PLATFORM, options({ ...trust, offline: true })))).toBe(UNTRUSTED);
    expect(await outcome(ensure('26.8', options({ ...trust, offline: true })))).toBe(UNTRUSTED);
    // Nor does a newer one so signed supersede, in a prune, a build this call trusts.
    await install(cache, BUILD, { signedBy: trusted });
    await install(cache, LAST, { signedBy: { key: KEYS[other], sign: GOOD[other] } });
    expect(await prune(options(trust), { keep: 1 })).toEqual([]);
    expect([existsSync(entryDir(cache, BUILD)), existsSync(entryDir(cache, LAST))]).toEqual([true, true]);
  });
});

/** Every call that judges a signature or an installed record, on a cache and a registry that have what it asks for. */
const CALLS: Readonly<Record<string, (o: FetchV1Options) => Promise<unknown>>> = {
  'a fetch': (o) => ensure('26.8', options(o)),
  'an offline fetch': (o) => ensure('26.8', options({ ...o, offline: true })),
  'a fetch that writes a lock': (o) => ensure('26.8', options({ ...o, lockWrite: true, lockPath })),
  'an update of a lock': (o) => ensure('26.8', options({ ...o, update: true, lockPath })),
  'a frozen fetch': (o) => ensure('26.8', options({ ...o, frozen: true, lockPath })),
  'a resolve': (o) => resolveBuilds('26.8', options(o)),
  'an offline resolve': (o) => resolveBuilds('26.8', options({ ...o, offline: true })),
  'the installed lookup': (o) => resolveInstalled('26.8', PLATFORM, options(o)),
  'the installed check': (o) => checkInstalled({ version: BUILD.version, dir: entryDir(cache, BUILD), digests: { manifest: BUILD.manifest.digest } } as Resolved, options(o)),
  verify: (o) => verifyInstalled(options(o)),
  prune: (o) => prune(options(o), { keep: 1 }),
  'a goldens document': (o) => fetchSigned(registry.base, BUILD.manifest.digest, PREDICATE_TYPE_GOLDENS, options(o)),
  'a fixtures document': (o) => fetchSigned(registry.base, OBJECT.manifest.digest, PREDICATE_TYPE_FIXTURES, options(o)),
};

/** The error of `call`, which must be one of the caller's configuration. */
async function configurationError(call: Promise<unknown>): Promise<string> {
  const err = await call.then(
    () => undefined,
    (e: unknown) => e,
  );
  expect(err).toBeInstanceOf(TrustConfigurationError);
  return (err as Error).message;
}

describe('a trust list a call cannot use', () => {
  const signer: TestSigner = { key: KEYS[HYBRID], sign: both };
  beforeEach(async () => {
    over(HYBRID);
    await install(cache, BUILD, { signedBy: signer });
    await install(cache, LAST, { signedBy: signer });
    registry.publish('26.8', LAST);
    registry.sign(LAST, signer);
  });

  const hybrid = KEYS[HYBRID];
  const small = `${hybrid.publicKeyHex.slice(0, -64)}01${'0'.repeat(62)}`;
  const option = 'chtypes: the trusted-keys option: entry';
  const lists: Readonly<Record<string, readonly [readonly TrustedKey[] | undefined, string]>> = {
    'none, where the channel has no default': [undefined, TEXT_TRUST_NO_DEFAULT],
    'a key of the other algorithm': [[hybrid, KEYS[ED25519]], `${option} 2 is of algorithm Ed25519; this channel requires ${HYBRID}`],
    'a key of another length': [[{ ...hybrid, publicKeyHex: edHex }], `${option} 1 is 32 bytes; an ${HYBRID} public key is 1984`],
    'a key of small order': [[{ ...hybrid, publicKeyHex: small }], `${option} 1 holds an Ed25519 public key of small order: anyone can sign for it`],
    'a key under the id of another': [[{ ...hybrid, keyid: '0'.repeat(16) }], `${option} 1 has a keyid that is not the id of its key`],
  };

  for (const [call, run] of Object.entries(CALLS)) {
    it.each(Object.entries(lists))(`ends ${call} before any request: %s`, async (_what, [trustedKeys, text]) => {
      expect(await configurationError(run(trustedKeys === undefined ? {} : { trustedKeys }))).toBe(text);
      expect(registry.requests).toEqual([]);
      expect(printed).toEqual([]);
      // Nothing was deleted or written either.
      expect([existsSync(entryDir(cache, BUILD)), existsSync(entryDir(cache, LAST)), existsSync(lockPath)]).toEqual([true, true, false]);
    });
  }

  it('is not what the calls that judge no signature ask for', async () => {
    registry.answer('tags/list', 200, JSON.stringify({ name: 'x', tags: ['26.8'] }));
    expect(await listTags(options())).toContain('26.8');
    expect(await listInstalled(options())).toHaveLength(2);
  });

  it('is not asked for by a call that allows unsigned builds, which then uses the installed build as one', async () => {
    const got = await ensure('26.8', options({ allowUnsigned: true, offline: true }));
    expect(got.signedBy).toBe('');
    expect(printed).toEqual([]);
  });

  it('is never read unchecked: the places that use it refuse options no check has seen', () => {
    for (const use of [entryPolicy, revocationContext]) expect(() => use(options({ trustedKeys: [hybrid] }))).toThrow('a trust list was read before it was checked');
  });

  it('checks a copy of checked options again when its list is another', async () => {
    const checkedOnce = await prepareTrust(options({ trustedKeys: [hybrid] }));
    expect(await prepareTrust(checkedOnce)).toBe(checkedOnce);
    await expect(prepareTrust({ ...checkedOnce, trustedKeys: [KEYS[ED25519]] })).rejects.toThrow('entry 1 is of algorithm Ed25519');
    const { trustedKeys: _, ...without } = checkedOnce;
    await expect(prepareTrust(without)).rejects.toThrow(TEXT_TRUST_NO_DEFAULT);
  });
});

describe('the entries of the trusted-keys option', () => {
  const key = KEYS[HYBRID];
  const read = (entries: readonly string[]): string | readonly TrustedKey[] => {
    try {
      return trustListOf(entries, 'the list');
    } catch (err) {
      expect(err).toBeInstanceOf(TrustConfigurationError);
      return (err as Error).message;
    }
  };
  beforeEach(() => over(HYBRID));

  it('are keys of the channel, with the tag of their algorithm or without, in either case', () => {
    expect(read([key.publicKeyHex, `${HYBRID}:${key.publicKeyHex}`, key.publicKeyHex.toUpperCase()])).toEqual([key, key, key]);
  });

  it.each([
    ['another algorithm, before its hex is read', `${ED25519}:zz`, `is of algorithm Ed25519; this channel requires ${HYBRID}`],
    ['an unknown algorithm', `mldsa65-ed25519-sha512:${key.publicKeyHex}`, 'names an algorithm that is not one of Ed25519, MLDSA65-Ed25519-SHA512'],
    ['an empty tag', `:${key.publicKeyHex}`, 'names an algorithm that is not one of Ed25519, MLDSA65-Ed25519-SHA512'],
    ['a second tag', `${HYBRID}:${HYBRID}:${key.publicKeyHex}`, 'is not hex'],
    ['a space before it', ` ${key.publicKeyHex}`, 'is not hex'],
    ['a line break after it', `${key.publicKeyHex}\n`, 'is not hex'],
    ['an odd number of digits', key.publicKeyHex.slice(1), 'is not hex'],
    ['nothing', '', `is 0 bytes; an ${HYBRID} public key is 1984`],
    ['an Ed25519 key without a tag', edHex, `is 32 bytes; an ${HYBRID} public key is 1984`],
  ])('refuses %s by its place, and never shows it', (_what, entry, why) => {
    const got = read([key.publicKeyHex, entry]);
    expect(got).toBe(`chtypes: the list: entry 2 ${why}`);
  });

  it('reach a caller of the package as a usage error with the same words, and not the entry', async () => {
    const entry = `${'ab'.repeat(20)}zz`;
    const refused = (trustedKeys: string[]): Promise<Error> =>
      Registry.open({ fetch: { trustedKeys, bases: [registry.base], cacheDir: tmp }, autofetch: true }).then(
        () => expect.unreachable(),
        (err: Error) => err,
      );
    const err = await refused([entry]);
    expect(err).toBeInstanceOf(UsageError);
    expect(err.message).toBe('chtypes: the trusted-keys option: entry 1 is not hex');
    expect(JSON.stringify([err, err.stack, err.cause])).not.toContain('abab');
    // With no list at all, the open itself says so, and before any request.
    const registryOf = await Registry.open({ fetch: { bases: [registry.base], cacheDir: tmp, systemDirs: [] }, autofetch: true });
    for (const call of [registryOf.for('26.8'), registryOf.fetch('26.8')]) {
      const none = await call.then(
        () => expect.unreachable(),
        (e: Error) => e,
      );
      expect(none).toBeInstanceOf(UsageError);
      expect(none.message).toBe(TEXT_TRUST_NO_DEFAULT);
    }
    expect(registry.requests).toEqual([]);
  });
});

describe('what a call says of its trust', () => {
  const signer = newSigner(ED25519);
  const REPLACED = `chtypes: WARNING: trusting 1 key(s) from the trusted-keys option instead of the default trust list: ${signer.key.keyid}\n`;
  const NOT_READ = `${TEXT_WARNING_VARIABLE_NOT_READ.replace('{name}', ENV_TRUSTED_KEYS_NAME)}\n`;

  beforeEach(() => {
    over(ED25519);
    registry.publish('26.8', BUILD);
    registry.sign(BUILD, signer);
  });

  it('a registry open that looks up, checks and fetches says once which keys it trusts; a second open says it again', async () => {
    const own = newBuild('26.8.1.1', '20260801.000001', { platform: HOST });
    registry.publish('26.8', own);
    registry.sign(own, signer);
    const made = await Registry.open({ fetch: { trustedKeys: [signer.key.publicKeyHex], bases: [registry.base], cacheDir: tmp, systemDirs: [] }, autofetch: true });
    expect(printed).toEqual([]); // nothing has been judged yet
    // The build's library is text: an open ends where it is loaded, after everything the fetch layer says.
    for (let opened = 1; opened <= 2; opened++) {
      await expect(made.for('26.8')).rejects.toThrow();
      expect(printed).toEqual(Array(opened).fill(REPLACED));
    }
    await made.fetch('26.8');
    expect(printed).toEqual(Array(3).fill(REPLACED));
    // An open with a preload is one operation too.
    await expect(Registry.open({ fetch: { trustedKeys: [signer.key.publicKeyHex], bases: [registry.base], cacheDir: tmp, systemDirs: [] }, preload: ['26.8'] })).rejects.toThrow();
    expect(printed).toEqual(Array(4).fill(REPLACED));
  });

  it('is not in the warnings of the result', async () => {
    const got = await ensure('26.8', options({ trustedKeys: [signer.key] }));
    expect(printed).toEqual([REPLACED]);
    expect(got.warnings.join('\n')).not.toContain('trusting');
  });

  it('is nothing when the list holds the keys of the default one, in any order and number', async () => {
    const same = trustListOf([], 'none');
    await prepareTrust(options({ trustedKeys: same }));
    expect(printed).toEqual([]);
  });

  it('is nothing on the v1 contract, which reads its list from the environment', async () => {
    undo.push(useFetchV1ForTests());
    await prepareTrust(options({ trustedKeys: [signer.key] }));
    expect(printed).toEqual([]);
  });

  it('names the variable that this channel does not read once in the process, whatever it holds, and does not use it', async () => {
    for (const value of [signer.key.publicKeyHex, ' ', 'zz']) {
      vi.stubEnv(ENV_TRUSTED_KEYS_NAME, value);
      expect(await configurationError(ensure('26.8', options()))).toBe(TEXT_TRUST_NO_DEFAULT);
    }
    expect(printed).toEqual([NOT_READ]);
    expect(registry.requests).toEqual([]);
  });

  it('leaves the dev channel as it is: the option is ignored there, whatever it holds', async () => {
    undo.push(useDevChannelForTests());
    const got = await prepareTrust(options({ trustedKeys: [KEYS[HYBRID]] }));
    expect(printed.filter((l) => l.includes('trusting'))).toEqual([]);
    expect(entryPolicy(got).trusts('824345f9bcf8e5bf')).toBe(true);
    expect(entryPolicy(got).trusts(KEYS[HYBRID].keyid)).toBe(false);
  });
});
