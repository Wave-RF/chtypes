/**
 * How a signature lookup asks the configured bases (`docs/guides/fetch-v1.md`
 * §4): in order, until one gives a usable answer, whichever of them served the
 * build and whether or not the call allows unsigned artifacts.
 */

import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { DEV_CHANNEL } from '../../src/ocifetch/channel.js';
import { BUNDLE_MAX_BYTES, FIXTURES_REPO_SUFFIX, MANIFEST_MAX_BYTES, MEDIA_TYPE_BUNDLE, MEDIA_TYPE_MANIFEST, PREDICATE_TYPE_ARTIFACT, PREDICATE_TYPE_FIXTURES, PREDICATE_TYPE_GOLDENS, TEXT_WARNING_UNSIGNED } from '../../src/ocifetch/constants.gen.js';
import { ensure, fetchSigned } from '../../src/ocifetch/ensure.js';
import { FetchV1Error } from '../../src/ocifetch/errors.js';
import { emptyLock, readLock, withPin, writeLock } from '../../src/ocifetch/lock.js';
import { readListing } from '../../src/ocifetch/referrers.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { captureIgnoredForTests, resetRevocationMemoForTests, useDevChannelForTests, useProdV2ForTests } from '../support/active.js';
import { bundleOf, entryDir, FakeRegistry, install, newBuild, newObject, newSigner, noWait, PLATFORM, signatureOf } from '../support/trust-fixtures.js';
import { answerRequests, recordingClock, type Reply } from '../support/wire.js';

const trusted = newSigner();
const unknown = newSigner();
const BUILD = newBuild('26.8.1.1', '20260801.000001');
const ARM = newBuild('26.8.1.1', '20260801.000001', { platform: 'linux-arm64' });
const LISTING = `referrers/${BUILD.manifest.digest}`;
const TAG = `manifests/sha256-${BUILD.manifest.digest.slice('sha256:'.length)}`;
const LAYER = `blobs/${BUILD.layer.digest}`;
const SIGNED = signatureOf(BUILD, trusted); // signing is deterministic, so every registry lists these two objects

let tmp: string;
let lockPath: string;
/** The base that serves the build. */
let first: FakeRegistry;
/** A later base: nothing but what each test puts there. */
let second: FakeRegistry;
let restore: () => void;

beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  tmp = await mkdtemp(path.join(os.tmpdir(), 'trust-bases-'));
  lockPath = path.join(tmp, 'chtypes.lock');
  first = await FakeRegistry.start();
  second = await FakeRegistry.start();
  first.publish('26.8', BUILD);
});

afterEach(async () => {
  restore();
  await first.stop();
  await second.stop();
  await rm(tmp, { recursive: true, force: true });
});

const options = (extra: FetchV1Options = {}): FetchV1Options => ({
  bases: [first.base, second.base],
  cacheDir: path.join(tmp, 'cache'),
  systemDirs: [],
  trustedKeys: [trusted.key],
  platform: PLATFORM,
  clock: noWait,
  lockPath,
  ...extra,
});

async function code(call: Promise<unknown>): Promise<string> {
  try {
    await call;
  } catch (err) {
    if (err instanceof FetchV1Error) return err.code;
    throw err;
  }
  throw new Error('the call did not fail');
}

/** A call's signer and warnings. */
const outcome = async (call: Promise<{ signedBy: string; warnings: readonly string[] }>): Promise<object> => {
  const { signedBy, warnings } = await call;
  return { signedBy, warnings };
};
const SIGNED_OUTCOME = { signedBy: trusted.key.keyid, warnings: [] };
/** The same after `first` gave no listing: nobody knows whether it lists a revocation, so the status was not checked. */
const skippedOutcome = (): object => ({
  signedBy: trusted.key.keyid,
  warnings: [
    expect.stringContaining(
      `revocation status not checked for manifest ${BUILD.manifest.digest} (bases: ${first.base}, ${second.base}): ${first.base} gave no listing, and ${second.base}, asked after it, shows no valid revocation; try again, take ${first.base} out of the list, or put ${second.base} first: `,
    ),
  ],
});

/** A listing with nothing wrong but its size. */
const OVER_CAP = `{"schemaVersion":2,"manifests":[]}${' '.repeat(MANIFEST_MAX_BYTES)}`;

/** What two bases that do not answer fail with: the first failure that is not temporary, else the last. */
const UNANSWERED = [
  [403, 503, 'CHTYPES_SOURCE_FORBIDDEN'],
  [503, 403, 'CHTYPES_SOURCE_FORBIDDEN'],
  [401, 403, 'CHTYPES_SOURCE_UNAUTHORIZED'],
  [403, 401, 'CHTYPES_SOURCE_FORBIDDEN'],
  [503, 503, 'CHTYPES_SOURCE_UNREACHABLE'],
] as const;

/** Every answer to a listing request that does not name a signature: one that is no listing leaves the base `skipped`. */
const NO_SIGNATURE = [
  { name: 'a listing of nothing', skipped: false, answer: () => {} },
  { name: 'a listing of goldens alone', skipped: false, answer: () => void first.goldens(BUILD, '{}', []) },
  { name: 'a 404', skipped: false, answer: () => first.answer(LISTING, 404) },
  { name: 'a 401', skipped: true, answer: () => first.answer(LISTING, 401) },
  { name: 'a 403', skipped: true, answer: () => first.answer(LISTING, 403) },
  { name: 'a 503', skipped: true, answer: () => first.answer(LISTING, 503) },
  { name: 'a status no table names', skipped: true, answer: () => first.answer(LISTING, 418) },
  { name: 'a body that is not JSON', skipped: true, answer: () => first.answer(LISTING, 200, 'no') },
  { name: 'a body that is not a listing', skipped: true, answer: () => first.answer(LISTING, 200, '[]') },
  { name: 'a body over the cap', skipped: true, answer: () => first.answer(LISTING, 200, OVER_CAP) },
];

describe('the listing', () => {
  for (const allowUnsigned of [false, true]) {
    for (const f of NO_SIGNATURE) {
      it(`goes on to the next base after ${f.name}${allowUnsigned ? ', unsigned artifacts allowed' : ''}`, async () => {
        f.answer();
        second.sign(BUILD, trusted);
        expect(await outcome(ensure('26.8', options({ allowUnsigned })))).toEqual(f.skipped ? skippedOutcome() : SIGNED_OUTCOME);
        // Every base's referrers API comes before any base's fallback tag.
        expect([first.count(TAG), second.count(TAG)]).toEqual([0, 0]);
        expect(await resolveBuilds('26.8', options({ allowUnsigned }))).toMatchObject({ resolutions: [{ manifest: BUILD.manifest.digest }], warnings: [] });
      });
    }
  }

  it('asks the fallback tag on every base in order, once no referrers API named a signature', async () => {
    const { mediaType, digest, size } = second.sign(BUILD, trusted).referrer;
    second.answer(LISTING, 404);
    second.answer(TAG, 200, JSON.stringify({ schemaVersion: 2, manifests: [{ mediaType, digest, size, artifactType: MEDIA_TYPE_BUNDLE }] }));
    first.answer(TAG, 403);
    expect(await outcome(ensure('26.8', options()))).toEqual(skippedOutcome());
    expect([first.count(LISTING), second.count(LISTING), first.count(TAG), second.count(TAG)]).toEqual([1, 1, 1, 1]);
  });

  it('names the bases before the one that decides as skipped, each once, and none after it', async () => {
    const sha = `sha256:${'a'.repeat(64)}`;
    const named: Reply = { status: 200, body: JSON.stringify({ schemaVersion: 2, manifests: [{ mediaType: MEDIA_TYPE_MANIFEST, digest: `sha256:${'b'.repeat(64)}`, size: 9, artifactType: MEDIA_TYPE_BUNDLE }] }) };
    const [a, b] = ['https://a.test/r', 'https://b.test/r'];
    const lookup = async (reply: (host: string, n: number) => Reply) => {
      const asked: Record<string, number> = {};
      const wire = answerRequests((sent) => {
        const { host } = new URL(sent.url);
        asked[host] = (asked[host] ?? 0) + 1;
        return reply(host, asked[host]);
      });
      try {
        const { skipped, decided, failure } = await readListing([a, b], sha, { maxBytes: 0, clock: recordingClock() });
        return { skipped, decided, failure: failure?.message };
      } finally {
        wire.restore();
      }
    };
    const unresolved: Reply = { status: 0, fails: 'ENOTFOUND' };
    // Neither host resolves at first, and then the first one answers.
    expect(await lookup((host, n) => (host === 'a.test' && n === 2 ? named : unresolved))).toEqual({ skipped: [], decided: a, failure: undefined });
    expect(await lookup((host, n) => (host === 'b.test' && n === 2 ? named : unresolved))).toEqual({ skipped: [a], decided: b, failure: expect.stringContaining('the host a.test could not be resolved') });
    // Both gave no listing from their referrers API, and the second one's tag decides.
    expect(await lookup((host, n) => (n === 1 ? { status: host === 'a.test' ? 418 : 403 } : host === 'a.test' ? { status: 418 } : named))).toEqual({ skipped: [a, b], decided: b, failure: expect.stringContaining('returned 403') });
  });

  it('is the first that names a signature, even when nothing in it verifies', async () => {
    first.sign(BUILD, unknown);
    second.sign(BUILD, trusted);
    expect(await code(ensure('26.8', options()))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
    expect(await outcome(ensure('26.8', options({ allowUnsigned: true })))).toEqual({ signedBy: '', warnings: [TEXT_WARNING_UNSIGNED] });
    expect(second.count(LISTING)).toBe(0);
  });

  it('stops at a 410', async () => {
    first.answer(LISTING, 410);
    second.sign(BUILD, trusted);
    expect(await code(ensure('26.8', options()))).toBe('CHTYPES_SOURCE_RETIRED');
    expect(second.count(LISTING)).toBe(0);
  });

  it('is unread only when no base answered, with the code a fetch gives when every base fails', async () => {
    const unsigned = options({ allowUnsigned: true });
    for (const [a, b, want] of UNANSWERED) {
      first.answer(LISTING, a);
      second.answer(LISTING, b);
      expect(await code(ensure('26.8', unsigned))).toBe(want);
    }
    first.answer(LISTING, 200, OVER_CAP);
    for (const status of [503, 403]) {
      second.answer(LISTING, status);
      expect(await code(ensure('26.8', unsigned))).toBe('CHTYPES_ARTIFACT_CORRUPT');
    }
    first.answer(LISTING, 200, 'no');
    second.answer(LISTING, 200, 'no');
    expect(await code(ensure('26.8', unsigned))).toBe('CHTYPES_SOURCE_UNREACHABLE');
    expect(first.count(LAYER)).toBe(0);
    for (const unread of ['no', OVER_CAP]) {
      for (const [status, body] of [[404], [200, '{"schemaVersion":2,"manifests":[]}']] as const) {
        first.answer(LISTING, 200, unread);
        second.answer(LISTING, status, body);
        await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
        // The build is used unsigned, and no listing says whether it is revoked.
        const unchecked = expect.stringContaining(`revocation status not checked for manifest ${BUILD.manifest.digest}`);
        expect(await outcome(ensure('26.8', unsigned))).toEqual({ signedBy: '', warnings: [TEXT_WARNING_UNSIGNED, unchecked] });
      }
    }
  });

  it('is asked of every base for each platform a lock names, and by an update', async () => {
    first.publish('26.8', BUILD, ARM);
    second.sign(BUILD, trusted);
    second.sign(ARM, trusted);
    const platforms = async (): Promise<string[]> => Object.keys((await readLock(lockPath))!.requests['26.8']!).sort();
    expect(await outcome(ensure('26.8', options({ lockWrite: true })))).toEqual(SIGNED_OUTCOME);
    expect(await platforms()).toEqual(['linux-amd64', 'linux-arm64']);
    await ensure('26.8', options({ update: true }));
    expect(await platforms()).toEqual(['linux-amd64', 'linux-arm64']);
  });
});

/** Every answer that is not the document, and none of them its bytes. */
const UNSERVED = [404, 401, 403, 503, 418];

describe('a document a listing names', () => {
  for (const status of UNSERVED) {
    for (const [what, name] of [
      ['manifest', `manifests/${SIGNED.referrer.digest}`],
      ['bundle', `blobs/${SIGNED.bundle.digest}`],
    ] as const) {
      it(`is asked of the next base after a ${status}: a signature's ${what}`, async () => {
        first.sign(BUILD, trusted);
        first.answer(name, status);
        second.sign(BUILD, trusted);
        for (const allowUnsigned of [false, true]) {
          await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
          expect(await outcome(ensure('26.8', options({ allowUnsigned })))).toEqual(SIGNED_OUTCOME);
        }
      });
    }

    it(`is asked of the next base after a ${status}: the bundle a lock pins`, async () => {
      await pin();
      first.answer(`blobs/${SIGNED.bundle.digest}`, status);
      second.sign(BUILD, trusted);
      for (const allowUnsigned of [false, true]) {
        await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
        expect((await ensure('26.8', options({ frozen: true, allowUnsigned }))).signedBy).toBe(trusted.key.keyid);
      }
    });

    it(`is asked of the next base after a ${status}: a revocation's, for a fresh build and an installed one`, async () => {
      first.sign(BUILD, trusted);
      second.revoke(BUILD, trusted);
      const { referrer, bundle } = first.revoke(BUILD, trusted);
      for (const name of [`manifests/${referrer.digest}`, `blobs/${bundle.digest}`]) {
        first.answer(name, status);
        await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
        expect(await code(ensure('26.8', options()))).toBe('CHTYPES_ARTIFACT_REVOKED');
        await install(path.join(tmp, 'cache', 'v2'), BUILD, { signedBy: trusted });
        resetRevocationMemoForTests();
        expect(await code(ensure('26.8', options()))).toBe('CHTYPES_ARTIFACT_REVOKED');
      }
    });
  }

  it("is asked of the next base: the revocation's of another platform a lock would pin, and of another request an update would", async () => {
    const other = newBuild('26.9.1.1', '20260901.000001');
    first.publish('26.8', BUILD, ARM);
    first.sign(BUILD, trusted);
    first.publish('26.9', other);
    for (const b of [ARM, other]) {
      first.sign(b, trusted);
      second.revoke(b, trusted);
      first.answer(`blobs/${first.revoke(b, trusted).bundle.digest}`, 503);
    }
    expect(await code(ensure('26.8', options({ lockWrite: true })))).toBe('CHTYPES_ARTIFACT_REVOKED');
    expect(existsSync(lockPath)).toBe(false);
    await writeLock(lockPath, withPin(emptyLock(), '26.9', PLATFORM, { version: other.version, build: other.build, manifest: other.manifest.digest, layer: other.layer.digest, bundle: signatureOf(other, trusted).bundle.digest }));
    expect(await code(ensure('26.8', options({ update: true })))).toBe('CHTYPES_ARTIFACT_REVOKED');
  });

  it('that a lock pins is refused when a trusted key signed it as a statement of another type', async () => {
    for (const [type, want] of [[PREDICATE_TYPE_ARTIFACT, undefined], [PREDICATE_TYPE_FIXTURES, 'CHTYPES_ARTIFACT_CORRUPT'], [PREDICATE_TYPE_GOLDENS, 'CHTYPES_ARTIFACT_CORRUPT']] as const) {
      const bundle = bundleOf(trusted, type, BUILD.layer.digest, BUILD.predicate);
      const digest = `sha256:${createHash('sha256').update(bundle).digest('hex')}`;
      first.answer(`blobs/${digest}`, 200, bundle.toString('utf8'));
      await pin(digest);
      const call = ensure('26.8', options({ frozen: true }));
      if (want === undefined) expect((await call).signedBy).toBe(trusted.key.keyid);
      else expect(await code(call)).toBe(want);
      await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
      expect(first.count(LAYER)).toBe(1);
    }
  });

  it('that a lock pins fails the call when no base serves it, with the code a fetch gives when every base fails', async () => {
    await pin();
    const name = `blobs/${SIGNED.bundle.digest}`;
    for (const [a, b, want] of [...UNANSWERED, [403, 404, 'CHTYPES_SOURCE_FORBIDDEN'], [404, 404, 'CHTYPES_SOURCE_UNREACHABLE']] as const) {
      first.answer(name, a);
      second.answer(name, b);
      for (const allowUnsigned of [false, true]) expect(await code(ensure('26.8', options({ frozen: true, allowUnsigned })))).toBe(want);
    }
    expect(first.count(LAYER)).toBe(0);
  });

  it('is unread when no base answered, with the code a fetch gives when every base fails; a 404 from one is an answer', async () => {
    first.sign(BUILD, trusted);
    const name = `blobs/${SIGNED.bundle.digest}`;
    const unsigned = options({ allowUnsigned: true });
    for (const [a, b, want] of UNANSWERED) {
      first.answer(name, a);
      second.answer(name, b);
      expect(await code(ensure('26.8', unsigned))).toBe(want);
    }
    for (const [a, b] of [[404, 503], [503, 404]] as const) {
      first.answer(name, a);
      second.answer(name, b);
      await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
      expect(await outcome(ensure('26.8', unsigned))).toEqual({ signedBy: '', warnings: [TEXT_WARNING_UNSIGNED] });
    }
  });

  for (const [what, name, body] of [
    ['its manifest', `manifests/${SIGNED.referrer.digest}`, 'other bytes'],
    ['its bundle', `blobs/${SIGNED.bundle.digest}`, 'other bytes'],
    ['a manifest over the cap', `manifests/${SIGNED.referrer.digest}`, OVER_CAP],
    ['a bundle over its size', `blobs/${SIGNED.bundle.digest}`, `${SIGNED.bundle.bytes.toString('utf8')} `],
  ] as const) {
    it(`is not asked of the next base after the wrong bytes, which leave the signature unread: ${what}`, async () => {
      first.sign(BUILD, trusted);
      second.sign(BUILD, trusted);
      first.answer(name, 200, body);
      expect(await code(ensure('26.8', options()))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
      expect(await code(ensure('26.8', options({ allowUnsigned: true })))).toBe('CHTYPES_ARTIFACT_CORRUPT');
      expect(await code(resolveBuilds('26.8', options({ allowUnsigned: true })))).toBe('CHTYPES_ARTIFACT_CORRUPT');
      expect([second.count(name), first.count(LAYER), existsSync(entryDir(path.join(tmp, 'cache', 'v2'), BUILD))]).toEqual([0, 0, false]);
    });
  }

  for (const status of UNSERVED) {
    it(`is CORRUPT after the wrong bytes, though an earlier base answered ${status}`, async () => {
      const name = `blobs/${SIGNED.bundle.digest}`;
      first.sign(BUILD, trusted);
      first.answer(name, status);
      for (const body of ['other bytes', `${SIGNED.bundle.bytes.toString('utf8')} `]) {
        second.answer(name, 200, body);
        expect(await code(ensure('26.8', options({ allowUnsigned: true })))).toBe('CHTYPES_ARTIFACT_CORRUPT');
      }
    });
  }

  for (const [over, what] of [
    [0, 'of the greatest size a bundle may have verifies'],
    [1, 'one byte over that size is never read, though its bytes are the ones listed'],
  ] as const) {
    it(`${what}: a listed one, and the one a lock pins`, async () => {
      const { bundle } = first.sign(BUILD, trusted, BUNDLE_MAX_BYTES + over);
      const pinned = { version: BUILD.version, build: BUILD.build, manifest: BUILD.manifest.digest, layer: BUILD.layer.digest, bundle: bundle.digest };
      await writeLock(lockPath, withPin(emptyLock(), '26.8', PLATFORM, pinned));
      for (const frozen of [false, true]) {
        for (const allowUnsigned of [false, true]) {
          await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
          const call = ensure('26.8', options({ frozen, allowUnsigned }));
          if (over === 0) expect(await outcome(call)).toEqual(SIGNED_OUTCOME);
          else expect(await code(call)).toBe(frozen || allowUnsigned ? 'CHTYPES_ARTIFACT_CORRUPT' : 'CHTYPES_ARTIFACT_UNTRUSTED');
        }
      }
    });
  }

  it('leaves another listed signature to verify after the wrong bytes', async () => {
    const wrong = first.sign(BUILD, unknown);
    first.sign(BUILD, trusted);
    first.answer(`blobs/${wrong.bundle.digest}`, 200, 'other bytes');
    expect(await outcome(ensure('26.8', options({ allowUnsigned: true })))).toEqual(SIGNED_OUTCOME);
  });

  it('with the right bytes that hold no bundle is passed over, not unread', async () => {
    first.signWithoutBundle(BUILD);
    expect(await outcome(ensure('26.8', options({ allowUnsigned: true })))).toEqual({ signedBy: '', warnings: [TEXT_WARNING_UNSIGNED] });
  });

  it('stops at a 410', async () => {
    first.sign(BUILD, trusted);
    second.sign(BUILD, trusted);
    first.answer(`blobs/${SIGNED.bundle.digest}`, 410);
    expect(await code(ensure('26.8', options()))).toBe('CHTYPES_SOURCE_RETIRED');
    expect(second.count(`blobs/${SIGNED.bundle.digest}`)).toBe(0);
  });
});

describe('the revocation listing', () => {
  for (const f of NO_SIGNATURE) {
    it(`goes on to the next base after ${f.name}, for a fresh build, an installed one, and a lock's`, async () => {
      f.answer();
      second.sign(BUILD, trusted);
      second.revoke(BUILD, trusted);
      await pin();
      for (const frozen of [false, true]) {
        for (const installed of [false, true]) {
          await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
          resetRevocationMemoForTests();
          if (installed) await install(path.join(tmp, 'cache', 'v2'), BUILD, { signedBy: trusted });
          expect(await code(ensure('26.8', options({ frozen })))).toBe('CHTYPES_ARTIFACT_REVOKED');
        }
      }
      expect(first.count(LAYER)).toBe(0);
    });
  }
});

/** A lock that pins the build and its trusted signature. */
async function pin(bundle = SIGNED.bundle.digest): Promise<void> {
  const entry = { version: BUILD.version, build: BUILD.build, manifest: BUILD.manifest.digest, layer: BUILD.layer.digest, bundle };
  await writeLock(lockPath, withPin(emptyLock(), '26.8', PLATFORM, entry));
}

describe('a signed object that is not a build', () => {
  const OBJECT = newObject('the object');
  const OBJECT_LISTING = `referrers/${OBJECT.manifest.digest}`;
  const OBJECT_TAG = `manifests/sha256-${OBJECT.manifest.digest.slice('sha256:'.length)}`;
  const repositories = (): string[] => [first, second].map((r) => r.base + FIXTURES_REPO_SUFFIX);
  const fetchObject = (repository: string | readonly string[], allowUnsigned = false) =>
    fetchSigned(repository, OBJECT.manifest.digest, PREDICATE_TYPE_FIXTURES, options({ allowUnsigned }));
  /** What a fetch that verified a signature answers. */
  const SIGNED_OBJECT = { statement: { predicateType: PREDICATE_TYPE_FIXTURES }, digests: { manifest: OBJECT.manifest.digest, layer: OBJECT.layer.digest }, warnings: [] };

  for (const allowUnsigned of [false, true]) {
    const also = allowUnsigned ? ', unsigned artifacts allowed' : '';
    for (const [name, status] of [['a listing of nothing', undefined], ['a 404', 404], ['a 403', 403], ['a 503', 503]] as const) {
      it(`is signed when only a later base lists its signature, after ${name}${also}`, async () => {
        first.serve(OBJECT);
        second.signObject(OBJECT, trusted);
        if (status !== undefined) first.answer(OBJECT_LISTING, status);
        expect(await fetchObject(repositories(), allowUnsigned)).toMatchObject(SIGNED_OBJECT);
        expect(second.count(OBJECT_LISTING)).toBe(1);
      });
    }
  }

  it('or a build is refused, or taken unsigned, with the status its listing was refused with', async () => {
    first.serve(OBJECT);
    const said = (text: string, digest: string): void => expect(text).toMatch(new RegExp(`; the signature listing at http://127[.]0[.]0[.]1:\\d+/v2/[a-z0-9/-]+/referrers/${digest} answered 403$`));
    for (const digest of [OBJECT.manifest.digest, BUILD.manifest.digest]) first.answer(`referrers/${digest}`, 403);
    // The other base answers that it has none.
    const calls: readonly (readonly [string, (o: FetchV1Options) => Promise<{ readonly warnings: readonly string[] }>])[] = [
      [OBJECT.manifest.digest, (o) => fetchSigned(repositories(), OBJECT.manifest.digest, PREDICATE_TYPE_FIXTURES, options(o))],
      [BUILD.manifest.digest, (o) => resolveBuilds('26.8', options(o))],
      [BUILD.manifest.digest, (o) => ensure('26.8', options(o))],
      // The same build, installed unsigned by then.
      [BUILD.manifest.digest, (o) => ensure('26.8', options(o))],
    ];
    for (const [digest, call] of calls) {
      said(await call({}).then(() => 'it was taken', (err: Error) => err.message), digest);
      said((await call({ allowUnsigned: true })).warnings[0]!, digest);
    }
  });

  it('is itself asked of every base', async () => {
    second.serve(OBJECT);
    second.signObject(OBJECT, trusted);
    const got = await fetchObject(repositories());
    expect(got).toMatchObject(SIGNED_OBJECT);
    expect(await readFile(got.path, 'utf8')).toBe('the object');
    for (const name of [`manifests/${OBJECT.manifest.digest}`, `blobs/${OBJECT.layer.digest}`]) expect(first.count(name)).toBeGreaterThan(0);
  });

  it('with the wrong bytes of its signature at one base is not asked of the next', async () => {
    first.serve(OBJECT);
    const { bundle } = first.signObject(OBJECT, trusted);
    second.signObject(OBJECT, trusted);
    first.answer(`blobs/${bundle.digest}`, 200, 'other bytes');
    expect(await code(fetchObject(repositories()))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
    expect(await code(fetchObject(repositories(), true))).toBe('CHTYPES_ARTIFACT_CORRUPT');
    expect(second.requests).toEqual([]);
  });

  /** A fetch that allows unsigned artifacts fails with `want` and keeps nothing; one that does not is UNTRUSTED. */
  const refused = async (want: string): Promise<void> => {
    expect(await code(fetchObject(repositories(), true))).toBe(want);
    expect(existsSync(path.join(tmp, 'cache', 'v2', 'blobs', 'sha256', OBJECT.layer.digest.slice('sha256:'.length)))).toBe(false);
    expect(await code(fetchObject(repositories()))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
  };

  for (const [what, name] of [['referrers API', OBJECT_LISTING], ['fallback tag', OBJECT_TAG]] as const) {
    it(`whose listing no base could answer is refused with that failure, unsigned artifacts allowed or not: the ${what}`, async () => {
      first.serve(OBJECT);
      for (const [a, b, want] of UNANSWERED) {
        first.answer(name, a);
        second.answer(name, b);
        await refused(want);
      }
      second.answer(name, 503);
      for (const [body, want] of [['no', 'CHTYPES_SOURCE_UNREACHABLE'], [OVER_CAP, 'CHTYPES_ARTIFACT_CORRUPT']] as const) {
        first.answer(name, 200, body);
        await refused(want);
      }
      second.answer(name, 404);
      expect(await fetchObject(repositories(), true)).toMatchObject({ statement: undefined, warnings: [TEXT_WARNING_UNSIGNED] });
    });
  }

  for (const [what, nameOf] of [
    ['manifest', (s: ReturnType<FakeRegistry['signObject']>) => `manifests/${s.referrer.digest}`],
    ['bundle', (s: ReturnType<FakeRegistry['signObject']>) => `blobs/${s.bundle.digest}`],
  ] as const) {
    it(`whose listed signature no base could serve is refused with that failure, unsigned artifacts allowed or not: its ${what}`, async () => {
      first.serve(OBJECT);
      const name = nameOf(first.signObject(OBJECT, trusted));
      for (const [a, b, want] of UNANSWERED) {
        first.answer(name, a);
        second.answer(name, b);
        await refused(want);
      }
      for (const body of ['other bytes', OVER_CAP]) {
        first.answer(name, 200, body);
        await refused('CHTYPES_ARTIFACT_CORRUPT');
      }
      first.answer(name, 503);
      second.answer(name, 404);
      expect(await fetchObject(repositories(), true)).toMatchObject({ statement: undefined, warnings: [TEXT_WARNING_UNSIGNED] });
    });
  }

  it('is signed by a signature that verifies, whatever else could not be read', async () => {
    first.serve(OBJECT);
    const unread = first.signObject(OBJECT, unknown);
    first.signObject(OBJECT, trusted);
    first.answer(`blobs/${unread.bundle.digest}`, 403);
    second.answer(`blobs/${unread.bundle.digest}`, 403);
    expect(await fetchObject(repositories(), true)).toMatchObject(SIGNED_OBJECT);
  });

  it('no base lists a signature of is refused, or goes on unsigned with one warning when that is allowed', async () => {
    first.serve(OBJECT);
    expect(await code(fetchObject(repositories()))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
    expect(await fetchObject(repositories(), true)).toMatchObject({ statement: undefined, warnings: [TEXT_WARNING_UNSIGNED] });
  });

  it('is fetched from one repository when the call names one, alone or in a list', async () => {
    first.serve(OBJECT);
    second.signObject(OBJECT, trusted);
    const [one] = repositories() as [string];
    for (const repository of [one, [one]]) expect(await code(fetchObject(repository))).toBe('CHTYPES_ARTIFACT_UNTRUSTED');
    first.signObject(OBJECT, trusted);
    for (const repository of [one, [one]]) expect(await fetchObject(repository)).toMatchObject(SIGNED_OBJECT);
    expect(second.requests).toEqual([]);
  });
});

describe('a goldens fetch', () => {
  const goldens = (repository: string | readonly string[]) => fetchSigned(repository, BUILD.manifest.digest, PREDICATE_TYPE_GOLDENS, options());

  it('of more than one repository is an error, and no request', async () => {
    for (const r of [first, second]) r.goldens(BUILD, '{"doc":1}', [{ signer: trusted }]);
    await expect(goldens([first.base, second.base])).rejects.toThrow(new RangeError('chtypes: a goldens fetch reads one repository, not 2'));
    await expect(goldens([])).rejects.toThrow(new RangeError('chtypes: a goldens fetch reads one repository, not 0'));
    expect([...first.requests, ...second.requests]).toEqual([]);
  });

  it('of one repository is the same alone or in a list', async () => {
    const document = first.goldens(BUILD, '{"doc":1}', [{ signer: trusted }]);
    for (const repository of [first.base, [first.base]]) expect(await goldens(repository)).toMatchObject({ digests: { layer: document.digest }, warnings: [] });
  });
});

describe('the development channel', () => {
  it('ignores the repositories a signed fetch names, with one warning in all', async () => {
    const signer = newSigner(DEV_CHANNEL.signatureAlgorithm);
    const own = await FakeRegistry.start();
    const { bases, keys } = DEV_CHANNEL;
    Object.assign(DEV_CHANNEL, { bases: [own.base], keys: [signer.key] });
    const restoreChannel = useDevChannelForTests();
    const warnings: string[] = [];
    const stopCapture = captureIgnoredForTests((text) => warnings.push(text));
    try {
      const object = newObject('the object');
      own.serve(object);
      own.signObject(object, signer);
      const document = own.goldens(BUILD, '{"doc":1}', [{ signer }]);
      const named = [first.base, second.base];
      const call: FetchV1Options = { cacheDir: path.join(tmp, 'cache'), systemDirs: [], platform: PLATFORM, clock: noWait };
      expect(await fetchSigned(named, object.manifest.digest, PREDICATE_TYPE_FIXTURES, call)).toMatchObject({ digests: { layer: object.layer.digest }, warnings: [] });
      expect(warnings).toEqual([expect.stringContaining("WARNING: fetchSigned's repository argument is set and IGNORED")]);
      expect(await fetchSigned(named, BUILD.manifest.digest, PREDICATE_TYPE_GOLDENS, call)).toMatchObject({ digests: { layer: document.digest }, warnings: [] });
      expect(warnings).toHaveLength(1);
      expect([...first.requests, ...second.requests]).toEqual([]);
    } finally {
      stopCapture();
      restoreChannel();
      Object.assign(DEV_CHANNEL, { bases, keys });
      await own.stop();
    }
  });
});
