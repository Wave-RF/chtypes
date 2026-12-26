/**
 * The program `test/unsigned-once.test.ts` runs in a Node process of its own:
 * the public `Registry.fetch`, the same request twice, then once more from
 * another registry, on the channel named by `UNSIGNED_PROCESS_CHANNEL`. It is
 * offline over an empty cache, so each fetch must fail with a chtypes code.
 * Nothing here prints; the exit status is 0 only when all three failed that way.
 */

import { Registry } from '../../src/registry.js';
import { useDevChannelForTests, useProdV2TrustingForTests } from './active.js';
import { ANY_KEY } from './keys.js';

if (process.env['UNSIGNED_PROCESS_CHANNEL'] === 'v2') useProdV2TrustingForTests(ANY_KEY);
else useDevChannelForTests();

const open = (): Promise<Registry> => Registry.open({ fetch: { cacheDir: process.env['UNSIGNED_PROCESS_CACHE'], systemDirs: [], offline: true } });
const first = await open();
let refused = 0;
for (const registry of [first, first, await open()]) {
  await registry.fetch('26.8').catch((err: { code?: unknown }) => {
    if (err.code === 'CHTYPES_ARTIFACT_MISSING') refused++;
  });
}
process.exitCode = refused === 3 ? 0 : 1;
