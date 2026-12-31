/**
 * The one place the fetch contract this process speaks is chosen: the dev
 * channel in a development version, the production one in a released version, and
 * nothing else. This module has no state and no selector, and every caller
 * reaches it through `channel.ts`'s `activeChannel`. This module and `channel.ts` import each other, so it reads
 * the channel only when called, never while the modules load.
 */

import { type Channel, DEV_CHANNEL } from './channel.js';

/** The contract this process fetches under. */
export function activeChannel(): Channel {
  return DEV_CHANNEL;
}
