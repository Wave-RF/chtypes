/**
 * Ed25519 over raw keys, and a raw key's id. `node:crypto`'s `verify(null, …)`
 * is Ed25519 (no digest algorithm to name).
 */

import { createHash, createPublicKey, verify as cryptoVerify } from 'node:crypto';
import { ED25519_PUBLIC_KEY_BYTES, ED25519_REFUSED_PUBLIC_KEYS_HEX } from './constants.gen.js';

/** A key's id: `sha256-first16hex`, the first 16 hex characters of sha256 over the raw public key (`spec/fetch-v1/constants.json`, `trust.keyid_algorithm`). */
export function keyIdOfRawKey(publicKeyHex: string): string {
  return createHash('sha256').update(Buffer.from(publicKeyHex, 'hex')).digest('hex').slice(0, 16);
}

/**
 * Whether the Ed25519 key that ends a raw public key, a whole Ed25519 key or a
 * composite one, names a point of small order. Anyone can sign for such a key,
 * so no trust list may hold one.
 */
export function isSmallOrderKey(publicKey: Buffer): boolean {
  const hex = publicKey.subarray(-ED25519_PUBLIC_KEY_BYTES).toString('hex');
  return (ED25519_REFUSED_PUBLIC_KEYS_HEX as readonly string[]).includes(hex);
}

/** Verifies one Ed25519 signature over `message` against a raw public key. What `node:crypto` cannot check it throws. */
export function checkEd25519(publicKey: Buffer, message: Buffer, signature: Buffer): boolean {
  const key = createPublicKey({ key: { kty: 'OKP', crv: 'Ed25519', x: publicKey.toString('base64url') }, format: 'jwk' });
  return cryptoVerify(null, message, key, signature);
}

/** Verifies one Ed25519 signature over `message` against a raw public key given as hex. One that cannot be checked does not verify. */
export function verifyEd25519(publicKeyHex: string, message: Buffer, signature: Buffer): boolean {
  const publicKey = Buffer.from(publicKeyHex, 'hex');
  if (publicKey.length !== ED25519_PUBLIC_KEY_BYTES) return false;
  try {
    return checkEd25519(publicKey, message, signature);
  } catch {
    return false;
  }
}
