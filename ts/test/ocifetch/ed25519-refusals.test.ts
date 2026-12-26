/**
 * Every way `verifyEd25519` can end without an answer from the library is
 * "does not verify", never true. Node takes any 32 bytes as a key and answers
 * false for one that is no point, so the two that throw need a stand-in.
 */

import type * as NodeCrypto from 'node:crypto';
import { describe, expect, it, vi } from 'vitest';
import { verifyEd25519 } from '../../src/ocifetch/ed25519.js';

const crypto = vi.hoisted(() => ({ refuseKey: false, throwOnVerify: false }));
vi.mock('node:crypto', async (original) => {
  const real = await original<typeof NodeCrypto>();
  return {
    ...real,
    createPublicKey: (...args: Parameters<typeof real.createPublicKey>) => {
      if (crypto.refuseKey) throw new Error('not a key');
      return real.createPublicKey(...args);
    },
    verify: () => {
      if (crypto.throwOnVerify) throw new Error('cannot verify');
      return true;
    },
  };
});

describe('verifyEd25519', () => {
  const verify = (keyHex: string): boolean => verifyEd25519(keyHex, Buffer.from('message'), Buffer.alloc(64));
  const key = '11'.repeat(32);

  it.each([
    ['a key one byte short', '11'.repeat(31), {}],
    ['a key one byte long', '11'.repeat(33), {}],
    ['a key the library refuses', key, { refuseKey: true }],
    ['a verification that throws', key, { throwOnVerify: true }],
  ])('answers false for %s', (_, keyHex, broken) => {
    expect(verify(key)).toBe(true);
    Object.assign(crypto, { refuseKey: false, throwOnVerify: false }, broken);
    try {
      expect(verify(keyHex)).toBe(false);
    } finally {
      Object.assign(crypto, { refuseKey: false, throwOnVerify: false });
    }
  });
});
