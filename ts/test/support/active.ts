/**
 * The test suite's channel selectors. `vitest.config.ts` resolves every import
 * of `src/ocifetch/active.ts` to this module, so under vitest every caller of
 * `activeChannel()` in `src/` reaches the one below. Nothing in `src/` imports
 * this file and the package is `dist/`, built from `src/` alone, so none of it
 * is in the package: there the contract is always the version's own channel.
 * `test/support/seams-setup.ts` fails the run before any test when the swap did
 * not take, and every selector here refuses to run when it would have no
 * effect.
 *
 * Each selector returns the function that restores the previous selection, as
 * before. The installed-build revocation check's deadline, its in-process memo
 * and the ignored-settings warnings are read from the active channel
 * (`revocationCheckSeconds`, `revocationMemoKey`, `warn`), so a test changes
 * them by changing what `activeChannel()` returns, here, and code in `src/`
 * cannot change them at all.
 */

import * as channelModule from '../../src/ocifetch/channel.js';
import { type Channel, DEV_CHANNEL, PROD_V2_CHANNEL } from '../../src/ocifetch/channel.js';
import type { TrustedKey } from '../../src/ocifetch/types.js';
import { ABI_GENERATION, DEFAULT_BASES, RELEASE_KEYS, SCHEMA_VERSION, SIGNATURE_ALGORITHMS, SYSTEM_CACHE_DIRS } from '../../src/ocifetch/constants.gen.js';

/** Present only in this module: the setup file reads it through `src/ocifetch/active.js` to prove the swap took. */
export const SEAMS = true;

// The selection, and what a test laid over it. This module and
// src/ocifetch/channel.ts import each other, so nothing here reads a value of
// channel.ts while the modules load, only when a function is called.
let current: Channel | undefined;
let deadlineSeconds: number | undefined;
let retrySeconds: number | undefined;
let memoKey: object | undefined;
let sink: ((text: string) => void) | undefined;
let fetchV1: Channel | undefined;
/** The channel `activeChannel` last composed, and what it was composed from. */
let composed:
  | { readonly base: Channel; readonly deadlineSeconds: number | undefined; readonly retrySeconds: number | undefined; readonly memoKey: object | undefined; readonly sink: ((text: string) => void) | undefined; readonly channel: Channel }
  | undefined;

/**
 * The contract this test process fetches under: the dev channel, whatever the version, unless a test selected another. The same
 * selection answers the same object, so what is keyed by the channel (`onRequestForTests`) stays keyed to it until
 * a selector changes it.
 */
export function activeChannel(): Channel {
  const base = current ?? DEV_CHANNEL;
  if (deadlineSeconds === undefined && retrySeconds === undefined && memoKey === undefined && sink === undefined) return base;
  const c = composed;
  if (c !== undefined && c.base === base && c.deadlineSeconds === deadlineSeconds && c.retrySeconds === retrySeconds && c.memoKey === memoKey && c.sink === sink) return c.channel;
  const channel: Channel = {
    ...base,
    revocationCheckSeconds: deadlineSeconds ?? base.revocationCheckSeconds,
    ...(retrySeconds === undefined ? {} : { revocationRetrySeconds: retrySeconds }),
    revocationMemoKey: memoKey ?? base.revocationMemoKey,
    warn: sink ?? base.warn,
  };
  composed = { base, deadlineSeconds, retrySeconds, memoKey, sink, channel };
  return channel;
}

/**
 * Refuses to select anything when `src/` does not read this module: run
 * outside vitest, or with the resolver plugin missing, a selector would change
 * nothing and every test after it would run on the dev channel.
 */
function inEffect(what: string): void {
  if (channelModule.activeChannel !== activeChannel) {
    throw new Error(
      `chtypes test seams: ${what} would have no effect: src/ocifetch/active.ts was not replaced by test/support/active.ts ` +
        '(run the suite with vitest and ts/vitest.config.ts)',
    );
  }
}

function use(what: string, c: Channel): () => void {
  inEffect(what);
  const prev = current;
  current = c;
  return () => {
    current = prev;
  };
}

/** The v1 contract the fetch-v1 conformance cases specify, from the generated constants, with the dev channel's deadline, memo key and warnings. Built on first use (see above). */
function fetchV1Channel(): Channel {
  fetchV1 ??= {
    ...DEV_CHANNEL,
    name: 'v1',
    abi: ABI_GENERATION,
    recordSchema: SCHEMA_VERSION,
    rootLeaf: 'v1',
    subroot: '',
    systemDirs: SYSTEM_CACHE_DIRS,
    bases: DEFAULT_BASES,
    signatureAlgorithm: 'Ed25519',
    keys: RELEASE_KEYS.map((k) => ({ keyid: k.keyid, algorithm: 'Ed25519', publicKeyHex: k.ed25519Hex })),
    overridable: true,
    trustVariable: true,
    pinnable: true,
    ownFingerprint: '',
    revocation: false,
  };
  return fetchV1;
}

/**
 * Makes this test process speak the v1 fetch contract (`docs/guides/fetch-v1.md`):
 * overrides, locks, schema-1 records and abi-1 predicates. The fetch-v1
 * conformance cases and the v1-protocol tests run under it; every case names
 * its own fixture registry and the test key. Returns the function that
 * restores the previous contract.
 */
export function useFetchV1ForTests(): () => void {
  return use('useFetchV1ForTests', fetchV1Channel());
}

/**
 * Makes this test process speak the production generation-2 channel: the v1
 * contract with abi 2, schema-2 records and the `v2` subroot. Returns the
 * restore function.
 */
export function useProdV2ForTests(): () => void {
  return use('useProdV2ForTests', PROD_V2_CHANNEL);
}

/**
 * The production generation-2 channel with `keys` as its default trust list, all
 * of one algorithm, which is then the channel's: for a test that gives its calls
 * no list of their own. Returns the restore function.
 */
export function useProdV2TrustingForTests(keys: readonly TrustedKey[]): () => void {
  return use('useProdV2TrustingForTests', { ...PROD_V2_CHANNEL, signatureAlgorithm: keys[0]!.algorithm, keys });
}

/**
 * Makes this test process's dev channel honor the base, trust and unsigned
 * overrides, so a test can reach a fixture registry signed with the test key;
 * everything else stays the dev channel's (abi 2, schema-2 records, the
 * v2-dev cache, no pinning). Returns the restore function.
 */
export function allowOverridesForTests(): () => void {
  return use('allowOverridesForTests', { ...DEV_CHANNEL, overridable: true, trustVariable: true });
}

/**
 * Makes this test process's selected contract speak `fingerprint` (64
 * lowercase hex) as the dev channel speaks its own: a version request
 * resolves that fingerprint's alias tag first, and the cache lookups see only
 * records signed with it. The fetch-v1 conformance cases that carry
 * `request.own_fingerprint` run under it, against fixtures that name a fixture
 * fingerprint. Everything else stays the selected contract's. Returns the
 * restore function; throws on a fingerprint that is not 64 lowercase hex.
 */
export function useOwnFingerprintForTests(fingerprint: string): () => void {
  if (!/^[0-9a-f]{64}$/.test(fingerprint)) {
    throw new Error(`chtypes: useOwnFingerprintForTests: ${JSON.stringify(fingerprint)} is not 64 lowercase hex`);
  }
  return use('useOwnFingerprintForTests', { ...(current ?? DEV_CHANNEL), ownFingerprint: fingerprint });
}

/**
 * Makes this test process's selected contract verify signatures of `algorithm`,
 * as a channel of that algorithm does. Everything else stays the selected
 * contract's. Returns the restore function; throws on an algorithm no channel
 * can have.
 */
export function useSignatureAlgorithmForTests(algorithm: string): () => void {
  const known = SIGNATURE_ALGORITHMS.find((a) => a.name === algorithm);
  if (known === undefined) throw new Error(`chtypes: useSignatureAlgorithmForTests: no channel verifies ${JSON.stringify(algorithm)}`);
  return use('useSignatureAlgorithmForTests', { ...(current ?? DEV_CHANNEL), signatureAlgorithm: known.name });
}

/** Makes this test process speak the dev channel exactly as every other process of a development version does (undoing any selector above). Returns the restore function. */
export function useDevChannelForTests(): () => void {
  return use('useDevChannelForTests', DEV_CHANNEL);
}

/**
 * Sends the ignored-settings warnings to `to` and starts with none given, so a
 * test sees exactly its own. The settings warned about are kept per
 * destination (`channel.ts`), and each call installs a destination of its
 * own. Returns the function that restores the previous destination, with the
 * warnings it had already given.
 */
export function captureIgnoredForTests(to: (text: string) => void): () => void {
  inEffect('captureIgnoredForTests');
  const prev = sink;
  sink = (text) => to(text);
  return () => {
    sink = prev;
  };
}

/**
 * Forgets every kept installed-build revocation outcome, as a new process
 * would: from here on the active channel files its outcomes under a key of
 * its own. A conformance runner calls it before every case.
 */
export function resetRevocationMemoForTests(): void {
  inEffect('resetRevocationMemoForTests');
  memoKey = {};
}

/** Shortens the installed-build check's one deadline to `seconds`, or with `undefined` restores the channel's own. */
export function setRevocationCheckDeadlineForTests(seconds: number | undefined): void {
  inEffect('setRevocationCheckDeadlineForTests');
  deadlineSeconds = seconds;
}

/** Sets how long a check that ran into its deadline is remembered (`revocationRetrySeconds`), or with `undefined` restores the channel's own. */
export function setRevocationCheckRetryForTests(seconds: number | undefined): void {
  inEffect('setRevocationCheckRetryForTests');
  retrySeconds = seconds;
}
