/**
 * A whole call that ends, by its caller's cancel or by its deadline, during any
 * request for a signature or a revocation: it ends as that, never as untrusted,
 * never on unsigned, never as a status that was not checked, and never with a
 * platform left out of a lock. `signature-ended.test.ts` holds the trust step
 * alone. The registry is this file's own, on loopback.
 */

import { existsSync } from 'node:fs';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PREDICATE_TYPE_GOLDENS } from '../../src/ocifetch/constants.gen.js';
import { ensure, fetchSigned } from '../../src/ocifetch/ensure.js';
import { SourceUnreachableError } from '../../src/ocifetch/errors.js';
import { transportClassOf } from '../../src/ocifetch/http.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { resetRevocationMemoForTests, useProdV2ForTests } from '../support/active.js';
import { FakeRegistry, newBuild, newSigner, noWait, PLATFORM } from '../support/trust-fixtures.js';

const trusted = newSigner();
const unknown = newSigner();
const HERE = newBuild('26.8.1.1', '20260801.000001');
const THERE = newBuild('26.8.1.1', '20260801.000001', { platform: 'linux-arm64' });
const listing = (digest: string): string => `referrers/${digest}`;
const fallback = (digest: string): string => `manifests/${digest.replace(':', '-')}`;

let tmp: string;
let registry: FakeRegistry;
let restore: () => void;
beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  for (const name of ['HTTP_PROXY', 'http_proxy', 'NO_PROXY', 'no_proxy']) vi.stubEnv(name, undefined);
  tmp = await mkdtemp(path.join(os.tmpdir(), 'call-ended-'));
  registry = await FakeRegistry.start();
  registry.publish('26.8', HERE, THERE);
});
afterEach(async () => {
  restore();
  vi.unstubAllEnvs();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

const lockPath = (): string => path.join(tmp, 'chtypes.lock');
const options = (extra: FetchV1Options): FetchV1Options => ({
  bases: [registry.base],
  cacheDir: path.join(tmp, 'cache'),
  systemDirs: [],
  trustedKeys: [trusted.key],
  platform: PLATFORM,
  clock: noWait,
  lockPath: lockPath(),
  ...extra,
});

/** One call, and the requests of it that look for a signature or a revocation. */
interface Place {
  readonly what: string;
  /** Publishes what the call finds, and makes what it needs; the names of the requests, in the order they are made. */
  readonly arrange: () => Promise<readonly string[]>;
  readonly requests: readonly string[];
  readonly call: (o: FetchV1Options) => Promise<unknown>;
}
const fetched = (extra: FetchV1Options) => (o: FetchV1Options) => ensure('26.8', { ...o, ...extra });
const warm = async (): Promise<void> => {
  await ensure('26.8', options({ lockWrite: true }));
  resetRevocationMemoForTests();
};
const LISTED = ['the listing', 'the fallback tag'];
const REVOKED = ["the revocation's manifest", "the revocation's bundle"];
const SIGNED = ["the signature's manifest", "the signature's bundle"];

/** A signed platform `b` whose revocation is under a key nobody trusts, so that the call goes on past it. */
const signedPlatform = (b: typeof HERE): readonly string[] => {
  const s = registry.sign(b, trusted);
  const r = registry.revoke(b, unknown);
  return [listing(b.manifest.digest), fallback(b.manifest.digest), `manifests/${s.referrer.digest}`, `blobs/${s.bundle.digest}`, `manifests/${r.referrer.digest}`, `blobs/${r.bundle.digest}`];
};

const PLACES: readonly Place[] = [
  { what: 'an install', arrange: async () => signedPlatform(HERE), requests: [...LISTED, ...SIGNED, ...REVOKED], call: fetched({}) },
  ...[false, true].map((allowUnsigned) => ({
    what: `the revocations of an unsigned build, unsigned artifacts ${allowUnsigned ? 'allowed' : 'not allowed'}`,
    arrange: async () => {
      const s = registry.sign(HERE, unknown);
      const r = registry.revoke(HERE, unknown);
      return [listing(HERE.manifest.digest), fallback(HERE.manifest.digest), `manifests/${s.referrer.digest}`, `blobs/${s.bundle.digest}`, `manifests/${r.referrer.digest}`, `blobs/${r.bundle.digest}`];
    },
    requests: [...LISTED, ...SIGNED, ...REVOKED],
    call: fetched({ allowUnsigned }),
  })),
  ...[false, true].map((allowUnsigned) => ({
    what: `a goldens document, unsigned artifacts ${allowUnsigned ? 'allowed' : 'not allowed'}`,
    arrange: async () => {
      const document = registry.goldens(HERE, '{"doc":1}', [{ signer: trusted }]);
      // What a call asks, in its order.
      await fetchSigned(registry.base, HERE.manifest.digest, PREDICATE_TYPE_GOLDENS, options({}));
      const [first, manifest, blob, signatures, signature, bundle] = registry.requests as [string, string, string, string, string, string];
      expect(blob).toBe(`blobs/${document.digest}`);
      const subject = signatures.replace('referrers/', '');
      return [first, fallback(HERE.manifest.digest), manifest, blob, signatures, fallback(subject), signature, bundle];
    },
    requests: ['the listing of documents', 'its fallback tag', "the document's manifest", 'the document', "the listing of the document's signatures", 'its own fallback tag', ...SIGNED],
    call: (o: FetchV1Options) => fetchSigned(registry.base, HERE.manifest.digest, PREDICATE_TYPE_GOLDENS, { ...o, allowUnsigned }),
  })),
  ...[true, false].map((installed) => ({
    what: `a pin ${installed ? 'whose build is installed' : 'that is fetched'}`,
    arrange: async () => {
      const [api, tag, , , ...revocation] = signedPlatform(HERE);
      await warm();
      if (!installed) await rm(path.join(tmp, 'cache'), { recursive: true });
      return [api!, tag!, ...revocation];
    },
    requests: [...LISTED, ...REVOKED],
    call: fetched({ frozen: true }),
  })),
  ...[{ lockWrite: true }, { update: true }].map((mode) => ({
    what: `another platform of a lock, ${'update' in mode ? 'on an update' : 'when it is written'}`,
    arrange: async () => {
      signedPlatform(HERE);
      const names = signedPlatform(THERE);
      if ('update' in mode) await warm();
      return names;
    },
    requests: [...LISTED, ...SIGNED, ...REVOKED],
    call: fetched(mode),
  })),
];

const ROWS = PLACES.flatMap((place) => place.requests.map((request, i) => ({ ...place, request, i })));

describe.each(['cancel', 'deadline'])('a call that ends by its %s', (how) => {
  it.each(ROWS)('in $what, at $request', async ({ request, i, arrange, call }) => {
    const names = await arrange();
    const name = names[i]!;
    // The fallback tag is asked for when the listing names nothing.
    if (request.includes('fallback')) registry.answer(names[i - 1]!, 404);
    const before = existsSync(lockPath()) ? await readFile(lockPath(), 'utf8') : undefined;
    registry.requests.length = 0;
    const caller = new AbortController();
    let waits = 0;
    registry.before(name, () => {
      waits += 1;
      if (how === 'cancel') caller.abort();
      else setTimeout(() => caller.abort(new DOMException('the deadline passed', 'TimeoutError')), 20);
      return new Promise(() => {});
    });
    const err = (await call(options({ signal: caller.signal })).then(
      () => new Error('it did not fail'),
      (e: unknown) => e,
    )) as Error;
    expect(err).toBeInstanceOf(SourceUnreachableError);
    expect(transportClassOf(err)).toBe('read-timeout');
    expect(err.message).toContain(name);
    expect(err.message).not.toMatch(/unsigned|verified|not checked/);
    // Nothing is asked after it, and no lock is written without it.
    expect(waits).toBe(1);
    expect(registry.requests.at(-1)).toBe(name);
    expect(existsSync(lockPath()) ? await readFile(lockPath(), 'utf8') : undefined).toBe(before);
  });
});
