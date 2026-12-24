/**
 * An installed entry, judged by the trust policy of the call that wants it
 * (`docs/guides/fetch-v1.md`).
 *
 * For one call and one installed record there are two cases. The record is
 * trusted when the signer it names is in that call's own trust list.
 * Otherwise it is untrusted: a record that names no signer and one that names
 * a signer the call does not trust are the same case. A trusted entry is
 * served. An untrusted one is served only to a call that allows unsigned
 * artifacts, and every rule that compares two builds asks whether one is at
 * least as trusted as the other.
 */

import { ArtifactUntrustedError } from './errors.js';
import type { TrustedKey } from './types.js';

/** The signer a record names: a key id, or `null`, `undefined` or `''` for none. */
export type Signer = string | null | undefined;

/** One call's trust policy over installed entries: its resolved trust list, and whether it allows unsigned artifacts. */
export class EntryPolicy {
  readonly #trusted: ReadonlySet<string>;
  readonly allowUnsigned: boolean;

  constructor(trustedKeys: readonly TrustedKey[], allowUnsigned: boolean) {
    this.#trusted = new Set(trustedKeys.map((k) => k.keyid));
    this.allowUnsigned = allowUnsigned;
  }

  /** Whether `signer` names a key in this call's trust list. */
  trusts(signer: Signer): boolean {
    return signer !== null && signer !== undefined && signer !== '' && this.#trusted.has(signer);
  }

  /** Whether an installed entry signed by `signer` may answer this call: trusted, or untrusted and the call allows unsigned artifacts. */
  serves(signer: Signer): boolean {
    return this.trusts(signer) || this.allowUnsigned;
  }

  /**
   * Whether a build signed by `signer` is at least as trusted as one signed by
   * `than`: the first is trusted, or the second is not. The newer-build rule,
   * `prune` and the install step all ask this one question.
   */
  atLeastAsTrusted(signer: Signer, than: Signer): boolean {
    return this.trusts(signer) || !this.trusts(than);
  }
}

/** Which kinds of untrusted entry a lookup passed over while it looked for its answer. */
export class PassedOver {
  #unsigned = false;
  #unknownSigner = false;

  note(signer: Signer): void {
    if (signer === null || signer === undefined || signer === '') this.#unsigned = true;
    else this.#unknownSigner = true;
  }

  any(): boolean {
    return this.#unsigned || this.#unknownSigner;
  }

  #detail(): string {
    if (this.#unsigned && this.#unknownSigner) {
      return 'an entry installed without a signature and an entry whose signer this call does not trust were not used';
    }
    return this.#unsigned ? 'an entry installed without a signature was not used' : 'an entry whose signer this call does not trust was not used';
  }

  /** The `CHTYPES_ARTIFACT_UNTRUSTED` a call answers with when every installed entry that satisfies it was passed over. */
  error(request: string, platform: string): ArtifactUntrustedError {
    return new ArtifactUntrustedError(`chtypes: ${this.#detail()}, and no other installed artifact satisfies ${request} for ${platform}`);
  }
}

/** The refusal of the one entry signed by `signer`, when nothing else is looked at. */
export function passedOverError(signer: Signer, request: string, platform: string): ArtifactUntrustedError {
  const over = new PassedOver();
  over.note(signer);
  return over.error(request, platform);
}
