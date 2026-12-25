/**
 * The program each worker thread of `test/ocifetch/revocation-check.test.ts`
 * runs: it waits until all of them are there, makes its calls one after the
 * other, and posts how each ended: an error's code, or `used` and its warnings.
 */

import { parentPort, workerData } from 'node:worker_threads';
import { checkInstalled, ensure, resolveInstalled } from '../../src/ocifetch/ensure.js';
import type { FetchV1Options, PlatformKey, TrustedKey } from '../../src/ocifetch/types.js';
import { useProdV2ForTests } from './active.js';

const { gate, workers, calls, base, cacheDir, platform, trustedKey } = workerData as {
  readonly gate: Int32Array;
  readonly workers: number;
  readonly calls: readonly ('open' | 'fetch')[];
  readonly base: string;
  readonly cacheDir: string;
  readonly platform: PlatformKey;
  readonly trustedKey: TrustedKey;
};
const options: FetchV1Options = { bases: [base], cacheDir, systemDirs: [], trustedKeys: [trustedKey], platform };

async function open(): Promise<readonly string[]> {
  const { warnings, error } = await checkInstalled((await resolveInstalled('26.8', platform, options))!, options);
  if (error !== undefined) throw error;
  return warnings;
}

useProdV2ForTests();
if (Atomics.add(gate, 0, 1) + 1 === workers) Atomics.notify(gate, 0);
for (let n = Atomics.load(gate, 0); n < workers; n = Atomics.load(gate, 0)) Atomics.wait(gate, 0, n, 1000);
const got: string[] = [];
for (const call of calls) {
  const warnings = call === 'open' ? open() : ensure('26.8', options).then((r) => r.warnings);
  got.push(await warnings.then((said) => ['used', ...said].join('; '), (err: { code?: unknown }) => String(err.code)));
}
parentPort!.postMessage(got);
