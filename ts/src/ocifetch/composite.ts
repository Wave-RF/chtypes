/**
 * Verification of the composite signature MLDSA65-Ed25519-SHA512 (RFC 10073,
 * id-MLDSA65-Ed25519-SHA512). ML-DSA-65 comes from `@noble/post-quantum`, because
 * Node 22 has none, and Ed25519 and SHA-512 from `node:crypto`. What this module
 * adds is only the combining: split the key and the signature, frame the message,
 * and require both parts.
 *
 * `trust.ts` loads it for the first call whose channel verifies this algorithm.
 */

import { createHash } from 'node:crypto';
import { ml_dsa65 } from '@noble/post-quantum/ml-dsa.js';
import {
  MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX,
  MLDSA65_ED25519_SHA512_KNOWN_ANSWER_MESSAGE_HEX,
  MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX,
  MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX,
  MLDSA65_ED25519_SHA512_LABEL,
  MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES,
  MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES,
  MLDSA65_ED25519_SHA512_PREFIX,
  MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES,
  MLDSA65_ED25519_SHA512_SIGNATURE_BYTES,
  SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512,
} from './constants.gen.js';
import { checkEd25519, isSmallOrderKey } from './ed25519.js';
import { algorithmUnavailable } from './texts.js';

/** This installation cannot verify composite signatures at all: a configuration error, never "this signature does not verify". */
export class CompositeUnavailableError extends Error {
  override readonly name = 'CompositeUnavailableError';
  /** What the installation lacks, as `algorithm_unavailable` names it. */
  readonly missing: string;
  constructor(missing: string, options?: ErrorOptions) {
    super(algorithmUnavailable(SIGNATURE_ALGORITHM_MLDSA65_ED25519_SHA512, missing), options);
    this.missing = missing;
  }
}

type Verify = (publicKey: Buffer, message: Buffer, signature: Buffer) => boolean;

/** Remembers a check that passed. A failure is not remembered, so every call reports it. */
export class CompositeCheck {
  private passed = false;

  require(verify: Verify): void {
    if (this.passed) return;
    const publicKey = Buffer.from(MLDSA65_ED25519_SHA512_KNOWN_ANSWER_PUBLIC_KEY_HEX, 'hex');
    const message = Buffer.from(MLDSA65_ED25519_SHA512_KNOWN_ANSWER_MESSAGE_HEX, 'hex');
    const signature = Buffer.from(MLDSA65_ED25519_SHA512_KNOWN_ANSWER_SIGNATURE_HEX, 'hex');
    const highS = Buffer.from(MLDSA65_ED25519_SHA512_KNOWN_ANSWER_HIGH_S_HEX, 'hex');
    // One bit of the ML-DSA half, then the Ed25519 half with the group's order
    // added to its S, which RFC 8032 refuses.
    const oneBit = Buffer.from(signature);
    oneBit[0]! ^= 1;
    const changed = [oneBit, Buffer.concat([signature.subarray(0, -highS.length), highS])];
    let ok: boolean;
    let changedOk: boolean;
    try {
      ok = verify(publicKey, message, signature);
      changedOk = ok && changed.some((s) => verify(publicKey, message, s));
    } catch (err) {
      throw new CompositeUnavailableError(`its known answer cannot be checked (${String(err)})`, { cause: err });
    }
    if (!ok) throw new CompositeUnavailableError('its known answer does not verify');
    if (changedOk) throw new CompositeUnavailableError('a changed copy of its known answer verifies');
    this.passed = true;
  }
}

const checked = new CompositeCheck();

/**
 * The capability check: the code that verifies artifacts must accept the known
 * answer in the constants and refuse two changed copies of it. A caller runs it
 * before any request.
 */
export function requireComposite(): void {
  checked.require(verifyParts);
}

/** Whether `signature` is a composite signature of `message` by `publicKey`. A key or signature of the wrong length, and a key whose Ed25519 half has small order, do not verify. A check that itself fails throws. */
export function verifyComposite(publicKey: Buffer, message: Buffer, signature: Buffer): boolean {
  requireComposite();
  return verifyParts(publicKey, message, signature);
}

function verifyParts(publicKey: Buffer, message: Buffer, signature: Buffer): boolean {
  if (publicKey.length !== MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES || isSmallOrderKey(publicKey)) return false;
  if (signature.length !== MLDSA65_ED25519_SHA512_SIGNATURE_BYTES) return false;
  const mldsaKey = publicKey.subarray(0, MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES);
  const edKey = publicKey.subarray(MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES);
  const mldsaSignature = signature.subarray(0, MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES);
  const edSignature = signature.subarray(MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES);
  const framed = compositeMessage(message);
  const label = Buffer.from(MLDSA65_ED25519_SHA512_LABEL, 'ascii');
  return verifyMlDsa65(mldsaKey, framed, mldsaSignature, label) && checkEd25519(edKey, framed, edSignature);
}

/**
 * RFC 10073's M', what both parts sign: Prefix || Label || len(ctx) || ctx ||
 * SHA-512(message), with the empty context every channel uses.
 */
function compositeMessage(message: Buffer): Buffer {
  return Buffer.concat([
    Buffer.from(MLDSA65_ED25519_SHA512_PREFIX, 'ascii'),
    Buffer.from(MLDSA65_ED25519_SHA512_LABEL, 'ascii'),
    Buffer.from([0]),
    createHash('sha512').update(message).digest(),
  ]);
}

/** One ML-DSA-65 verification. The library throws on a key of the wrong length, so the length is checked first. */
export function verifyMlDsa65(publicKey: Buffer, message: Buffer, signature: Buffer, context: Buffer): boolean {
  if (publicKey.length !== MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES) return false;
  return ml_dsa65.verify(signature, message, publicKey, { context });
}
