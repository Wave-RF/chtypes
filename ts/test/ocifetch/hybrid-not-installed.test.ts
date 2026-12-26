/**
 * An installation without the ML-DSA library: the package loads, a channel that
 * verifies Ed25519 never asks for it, and a call on one that verifies both
 * halves ends with the caller's configuration error.
 */

import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX } from '../../src/ocifetch/constants.gen.js';
import { keyIdOfRawKey } from '../../src/ocifetch/ed25519.js';
import { ensure, resolveInstalled } from '../../src/ocifetch/ensure.js';
import { TrustConfigurationError } from '../../src/ocifetch/errors.js';
import type { FetchV1Options, TrustedKey } from '../../src/ocifetch/types.js';
import { useProdV2TrustingForTests } from '../support/active.js';
import { ANY_KEY } from '../support/keys.js';

vi.mock('@noble/post-quantum/ml-dsa.js', () => {
  throw new Error('there is no such package');
});

const hex = MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX;
const HYBRID_KEY: TrustedKey = { keyid: keyIdOfRawKey(hex), algorithm: 'MLDSA65-Ed25519-SHA512', publicKeyHex: hex };

let tmp: string;
let restore: () => void = () => {};
beforeEach(async () => {
  tmp = await mkdtemp(path.join(os.tmpdir(), 'hybrid-not-installed-'));
});
afterEach(async () => {
  restore();
  await rm(tmp, { recursive: true, force: true });
});
const options = (): FetchV1Options => ({ bases: [`file://${tmp}/none`], cacheDir: path.join(tmp, 'cache'), systemDirs: [], platform: 'linux-amd64' });

it('is a configuration error of every call on a channel that needs the library', async () => {
  restore = useProdV2TrustingForTests([HYBRID_KEY]);
  for (const call of [() => ensure('26.8', options()), () => resolveInstalled('26.8', 'linux-amd64', options())]) {
    const err = await call().catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TrustConfigurationError);
    expect((err as Error).message).toBe(
      'chtypes: cannot verify MLDSA65-Ed25519-SHA512 signatures, which this channel requires: its verifier cannot be loaded; reinstall @wavehouse/chtypes with the exact @noble/post-quantum version it names',
    );
  }
});

it('is never looked for by a call on a channel that verifies Ed25519', async () => {
  restore = useProdV2TrustingForTests(ANY_KEY);
  expect(await resolveInstalled('26.8', 'linux-amd64', options())).toBeUndefined();
});
