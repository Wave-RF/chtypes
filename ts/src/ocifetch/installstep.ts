/**
 * The install step as a call uses it (`docs/guides/fetch-v1.md` §1): put the
 * build this call holds in place, read back what is there, and go again while
 * that is not something the call may use.
 */

import type { Signer } from './entrypolicy.js';
import { cacheError, REASON_CONTENDED, REASON_UNWRITABLE } from './faults.js';
import { commitStaging, freshStagingDir, isFilesystemError, readBack, removeStaging, type VerifiedRecord } from './layout.js';

/** How many times a call puts its build in place. Each time but the first follows another process taking the entry's place, so a handful is plenty. */
const INSTALL_ROUNDS = 8;

/** What is in place after an install step. */
export interface Placed {
  /** Its record, read back from disk, or `undefined` when each entry was removed before it was read. */
  readonly onDisk: VerifiedRecord | undefined;
  /** Whether the last install found another process's entry there and kept it. */
  readonly kept: boolean;
  /** The record this call wrote. */
  readonly wrote: VerifiedRecord;
}

/**
 * Installs a build at `finalDir` until the entry read back is one whose signer
 * `serves` accepts. `stage` unpacks the layer this call holds into the fresh
 * directory it is given, writes its record there and returns it.
 *
 * Installers cannot swap two directories at once, so one of them can move away
 * an entry that landed just after it looked, and a build this call does not
 * trust can take the place before that entry is back. The layer is still here,
 * so the build goes in again with no second download. An entry removed
 * meanwhile is the same case.
 */
export async function installUntilUsable(
  root: string,
  finalDir: string,
  atLeastAsTrusted: (signer: Signer, than: Signer) => boolean,
  serves: (signer: Signer) => boolean,
  stage: (staging: string) => Promise<VerifiedRecord>,
): Promise<Placed> {
  for (let round = 1; ; round++) {
    const staging = await freshStagingDir(root);
    let wrote: VerifiedRecord;
    let kept: boolean;
    try {
      wrote = await stage(staging);
    } catch (err) {
      await removeStaging(staging);
      throw err;
    }
    try {
      kept = await commitStaging(staging, finalDir, (there) => there.manifestDigest === wrote.manifestDigest && atLeastAsTrusted(there.signedBy, wrote.signedBy));
    } catch (err) {
      if (!isFilesystemError(err)) throw err;
      // The rename onto the entry failed each time, because one stood there each time.
      if (err.code === 'ENOTEMPTY' || err.code === 'EEXIST') throw await cacheError(finalDir, REASON_CONTENDED, '', err);
      // The entry itself could not be moved aside.
      if (err.path === finalDir) throw await cacheError(finalDir, REASON_UNWRITABLE, err.code ?? '', err);
      throw err;
    }
    const onDisk = await readBack(finalDir);
    if (onDisk === undefined ? round === INSTALL_ROUNDS : serves(onDisk.signedBy)) return { onDisk, kept, wrote };
    if (round === INSTALL_ROUNDS) throw await cacheError(finalDir, REASON_CONTENDED, '');
  }
}
