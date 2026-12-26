/**
 * A call that is over while it looks for a signature, by its caller's cancel or
 * by its deadline, ends as that. Nobody has answered then whether the build is
 * signed, so it is never the refusal of an unsigned one, whether or not the call
 * allows those. The server is this file's own, on loopback.
 */

import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MEDIA_TYPE_BUNDLE, MEDIA_TYPE_INDEX } from '../../src/ocifetch/constants.gen.js';
import { prepareCall, requestOptionsFor, verifyManifestTrust } from '../../src/ocifetch/ensure.js';
import { SourceUnreachableError } from '../../src/ocifetch/errors.js';
import { transportClassOf } from '../../src/ocifetch/http.js';
import { parseManifest } from '../../src/ocifetch/oci.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { useProdV2ForTests } from '../support/active.js';
import { newBuild, newSigner, noWait, PLATFORM, signatureOf } from '../support/trust-fixtures.js';

const trusted = newSigner();
const BUILD = newBuild('26.8.1.1', '20260801.000001');
const { bundle, referrer } = signatureOf(BUILD, trusted);

/** The three requests that look for a signature, and the listing's fallback, which is asked when the API names none. */
const API = `/referrers/${BUILD.manifest.digest}`;
const TAG = `/manifests/${BUILD.manifest.digest.replace(':', '-')}`;
const REQUESTS = [
  ['the listing', API],
  ["the listing's fallback tag", TAG],
  ["the signature's manifest", `/manifests/${referrer.digest}`],
  ["the signature's bundle", `/blobs/${bundle.digest}`],
] as const;

/** Where the time goes: in the request itself, in the token exchange its answer asks for, or in the request after that. */
const PLACES = ['the request', 'its token exchange', 'the request with the token'] as const;

let server: Server;
let base: string;
let restore: () => void;
/** The path that is never answered, and where; and what to do then. */
let stall: { readonly path: string; readonly place: (typeof PLACES)[number]; readonly reached: () => void } | undefined;
let asked: string[];

beforeEach(async () => {
  restore = useProdV2ForTests();
  for (const name of ['HTTP_PROXY', 'http_proxy', 'NO_PROXY', 'no_proxy']) vi.stubEnv(name, undefined);
  stall = undefined;
  asked = [];
  server = createServer((req, res) => {
    const path = (req.url ?? '').replace('/v2/r', '');
    asked.push(path);
    if (path === '/token') {
      if (stall?.place === 'its token exchange') return stall.reached();
      return void res.end('{"token":"t"}');
    }
    if (path === stall?.path) {
      if (stall.place === 'the request' || req.headers.authorization !== undefined) return stall.reached();
      res.writeHead(401, { 'www-authenticate': `Bearer realm="${base.replace(/r$/, 'token')}"` });
      return void res.end();
    }
    const listing = { schemaVersion: 2, mediaType: MEDIA_TYPE_INDEX, manifests: [{ mediaType: referrer.mediaType, digest: referrer.digest, size: referrer.size, artifactType: MEDIA_TYPE_BUNDLE }] };
    const served = path === API && stall?.path !== TAG ? JSON.stringify(listing) : path === `/manifests/${referrer.digest}` ? referrer.bytes : path === `/blobs/${bundle.digest}` ? bundle.bytes : undefined;
    res.statusCode = served === undefined ? 404 : 200;
    res.end(served);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  base = `http://127.0.0.1:${(server.address() as AddressInfo).port}/r`;
});

afterEach(async () => {
  restore();
  vi.unstubAllEnvs();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
});

/** The trust step of a fetch from two bases, the second of which has everything too. */
async function trust(signal: AbortSignal | undefined, extra: FetchV1Options = {}): ReturnType<typeof verifyManifestTrust> {
  const bases = [base, base];
  const options = await prepareCall({ bases, trustedKeys: [trusted.key], platform: PLATFORM, clock: noWait, ...extra });
  const manifest = parseManifest(BUILD.manifest.digest, BUILD.manifest.bytes);
  const request = { ...requestOptionsFor(options, bases), ...(signal === undefined ? {} : { signal }) };
  return verifyManifestTrust(bases, base, manifest, false, PLATFORM, '26.8', options, request);
}

it('the signature is found when every request is answered', async () => {
  expect((await trust(undefined)).signedBy).toBe(trusted.key.keyid);
});

describe.each(REQUESTS)('a call that ends at %s', (_what, path) => {
  describe.each(PLACES)('while it waits for %s', (place) => {
    for (const allowUnsigned of [false, true]) {
      it.each(['cancel', 'deadline'])(`ends as its %s, unsigned artifacts ${allowUnsigned ? 'allowed' : 'not allowed'}`, async (how) => {
        const caller = new AbortController();
        let waits = 0;
        stall = {
          path,
          place,
          reached: () => {
            waits += 1;
            if (how === 'cancel') caller.abort();
          },
        };
        const err = (await trust(how === 'cancel' ? caller.signal : AbortSignal.timeout(150), { allowUnsigned }).then(
          () => new Error('it did not fail'),
          (e: unknown) => e,
        )) as Error;
        expect(err).toBeInstanceOf(SourceUnreachableError);
        expect(transportClassOf(err)).toBe('read-timeout');
        expect(err.message).toContain(path);
        expect(err.message).not.toMatch(/unsigned|verified/);
        // Nothing is asked after it, of either base.
        expect(waits).toBe(1);
        expect(asked.at(-1)).toBe(place === 'its token exchange' ? '/token' : path);
      });
    }
  });
});
