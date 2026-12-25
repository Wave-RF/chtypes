/**
 * The program `test/ocifetch/proxy-process.test.ts` runs in a Node process of its
 * own, on the production contract. It prints how its one call ended and leaves the
 * process to end by itself, so a connection that is still open shows as a process
 * that does not. `PROXY_PROCESS_CALL` is the call; a `cancel` comes when the
 * program's standard input ends.
 */

import { runCli } from '../../src/cli.js';
import { ensure } from '../../src/ocifetch/ensure.js';
import { requestBuffered } from '../../src/ocifetch/http.js';
import { realClock } from '../../src/ocifetch/types.js';
import { useProdV2TrustingForTests } from './active.js';
import { ANY_KEY } from './keys.js';

useProdV2TrustingForTests(ANY_KEY);
const bases = [process.env['CHTYPES_ARTIFACTS_URL']!];
const clock = realClock();
const stopped = (signal: AbortSignal): Promise<unknown> => requestBuffered(`${bases[0]}/x`, { maxBytes: 9, clock, signal });
const calls: Readonly<Record<string, () => Promise<unknown>>> = {
  fetch: () => ensure('26.8', { bases }),
  deadline: () => stopped(AbortSignal.timeout(1000)),
  cancel: () => {
    const stop = new AbortController();
    process.stdin.once('end', () => stop.abort()).resume();
    return stopped(stop.signal);
  },
  // As `src/cli.ts` runs it: it sets the exit status and does not end the process.
  command: async () => {
    process.exitCode = await runCli(['fetch', '26.8']);
  },
};
await calls[process.env['PROXY_PROCESS_CALL']!]!().catch((err: Error) => process.stdout.write(`${err.message}\n`));
