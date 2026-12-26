/** The fixtures' own test keys, as entries of a trust list. */

import { readFileSync } from 'node:fs';
import path from 'node:path';
import type { SignatureAlgorithmName } from '../../src/ocifetch/constants.gen.js';
import { keyIdOfRawKey } from '../../src/ocifetch/ed25519.js';
import type { TrustedKey } from '../../src/ocifetch/types.js';
import { TEST_KEYS } from './fixture-keys.gen.js';

/** An Ed25519 key as the generated key lists spell it (`fixture-keys.gen.ts`, `RELEASE_KEYS`). */
export function ed25519Entry(key: { readonly keyid: string; readonly ed25519Hex: string }): TrustedKey {
  return { keyid: key.keyid, algorithm: 'Ed25519', publicKeyHex: key.ed25519Hex };
}

/** A trust list for a call that a test is not about: one key, which has signed nothing the test reads. */
export const ANY_KEY: readonly TrustedKey[] = [ed25519Entry(TEST_KEYS[0])];

/** The key `name` (`test-key`, `other-key`) of the corpus in `dir`, of `algorithm`: the one the contract the corpus is read under verifies. */
export function corpusKey(dir: string, name: string, algorithm: SignatureAlgorithmName): TrustedKey {
  const publicKeyHex = readFileSync(path.join(dir, name, 'public.hex'), 'utf8').trim();
  return { keyid: keyIdOfRawKey(publicKeyHex), algorithm, publicKeyHex };
}
