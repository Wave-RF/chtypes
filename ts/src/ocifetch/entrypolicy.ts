/**
 * An installed entry and the trust policy of the call that wants it
 * (`docs/guides/fetch-v1.md` §1, "The cache").
 *
 * An entry is served to a call only if that call's own trust list holds the
 * signer its record names, or the call allows unsigned artifacts, which
 * carries the unsigned warning every time. A record that names no signer and
 * a record that names a signer the call does not trust are one case.
 */

import { WARNING_UNSIGNED } from './constants.gen.js';
import { ArtifactUntrustedError } from './errors.js';
import type { Resolved, TrustedKey } from './types.js';

/**
 * How a call's trust policy stands toward one installed entry: `trusted` when
 * the record names a signer in the call's trust list; otherwise `unverified`
 * when the call allows unsigned artifacts, and `refused` when it does not.
 */
export type EntryStanding = 'trusted' | 'unverified' | 'refused';

/** One call's trust policy over installed entries. */
export class EntryPolicy {
  private readonly trustedKeyIds: ReadonlySet<string>;
  readonly allowUnsigned: boolean;

  constructor(trustedKeys: readonly TrustedKey[], allowUnsigned: boolean) {
    this.trustedKeyIds = new Set(trustedKeys.map((k) => k.keyid));
    this.allowUnsigned = allowUnsigned;
  }

  /** Judges an entry whose record names `signedBy` (`null`, `undefined` or `''` for no signer). */
  standing(signedBy: string | null | undefined): EntryStanding {
    if (signedBy !== null && signedBy !== undefined && signedBy !== '' && this.trustedKeyIds.has(signedBy)) return 'trusted';
    return this.allowUnsigned ? 'unverified' : 'refused';
  }

  serves(signedBy: string | null | undefined): boolean {
    return this.standing(signedBy) !== 'refused';
  }

  /**
   * Applies the policy to `res`, a result made from an installed entry's
   * record. A trusted entry's result is returned as it is. An entry served
   * only because the call allows unsigned artifacts names no signer and
   * carries the unsigned warning, once. A refused entry gives `undefined`.
   */
  admit(res: Resolved): Resolved | undefined {
    const standing = this.standing(res.signedBy);
    if (standing === 'trusted') return res;
    if (standing === 'unverified') return { ...res, signedBy: '', warnings: withUnsignedWarning(res.warnings) };
    return undefined;
  }

  /** `admit` for an entry the caller has already found the policy serves. */
  admitted(res: Resolved): Resolved {
    const out = this.admit(res);
    if (out === undefined) {
      throw new ArtifactUntrustedError(`chtypes: the installed entry for manifest ${res.digests.manifest} is not one this call's trust policy serves`);
    }
    return out;
  }
}

/** `warnings` with the unsigned warning in it exactly once. */
export function withUnsignedWarning(warnings: readonly string[]): readonly string[] {
  return warnings.includes(WARNING_UNSIGNED) ? warnings : [...warnings, WARNING_UNSIGNED];
}

const notUsed = new WeakSet<object>();

function notUsedError(message: string): ArtifactUntrustedError {
  const err = new ArtifactUntrustedError(message);
  notUsed.add(err);
  return err;
}

/** Which kinds of installed entry a call's policy refused while the call looked for its answer. */
export class PassedOver {
  /** An entry whose record names no signer. */
  unsigned = false;
  /** An entry whose record names a signer the call does not trust. */
  untrusted = false;

  note(signedBy: string | null | undefined): void {
    if (signedBy === null || signedBy === undefined || signedBy === '') this.unsigned = true;
    else this.untrusted = true;
  }

  any(): boolean {
    return this.unsigned || this.untrusted;
  }

  /** Says which kind of entry was not used. */
  detail(): string {
    if (this.unsigned && this.untrusted) {
      return 'an entry installed without a signature and an entry whose signer this call does not trust were not used';
    }
    if (this.unsigned) return 'an entry installed without a signature was not used';
    return 'an entry whose signer this call does not trust was not used';
  }

  /** The `CHTYPES_ARTIFACT_UNTRUSTED` a call answers with when the only installed entries that satisfy it are ones its policy refused. */
  error(request: string, platform: string): ArtifactUntrustedError {
    return notUsedError(`chtypes: ${this.detail()}, and no other installed artifact satisfies ${request} for ${platform}`);
  }
}

/** `checkInstalled`'s refusal of the one entry at `where`. */
export function refusedEntryError(signedBy: string | null | undefined, where: string): ArtifactUntrustedError {
  const over = new PassedOver();
  over.note(signedBy);
  return notUsedError(`chtypes: ${over.detail()}: ${where}`);
}

/**
 * Whether `err` is the `CHTYPES_ARTIFACT_UNTRUSTED` of a cache-only lookup
 * that passed over an installed entry: one installed without a signature, or
 * one whose signer the call does not trust. A fetch may still answer such a
 * request.
 */
export function entryNotUsed(err: unknown): boolean {
  return typeof err === 'object' && err !== null && notUsed.has(err);
}
