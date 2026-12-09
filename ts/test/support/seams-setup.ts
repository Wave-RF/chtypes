/**
 * Runs before every test file (vitest.config.ts, `setupFiles`). It imports
 * `src/ocifetch/active.ts` the way `src/` does and fails the run before any
 * test unless what it got is `test/support/active.ts`, the module this suite
 * imports its channel selectors from. Without it a broken resolver plugin
 * would run every test on the dev channel, and the failures would point
 * nowhere near the cause.
 */

import * as resolved from '../../src/ocifetch/active.js';
import * as seams from './active.js';

const got = resolved as Record<string, unknown>;
if (got['SEAMS'] !== true || got['activeChannel'] !== seams.activeChannel) {
  throw new Error(
    'chtypes test setup: src/ocifetch/active.ts was not replaced by test/support/active.ts ' +
      '(ts/vitest.config.ts, its resolveId plugin): the channel selectors would have no effect',
  );
}
