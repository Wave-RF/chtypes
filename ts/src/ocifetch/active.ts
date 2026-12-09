/**
 * The one place the fetch contract this process speaks is chosen. A 2.0.0-dev
 * SDK speaks the dev channel and nothing else: this module has no state and
 * no selector, and every caller reaches it through `channel.ts`'s
 * `activeChannel`. This module and `channel.ts` import each other, so it reads
 * `DEV_CHANNEL` only when called, never while the modules load.
 */

import { type Channel, DEV_CHANNEL } from './channel.js';

/** The contract this process fetches under: the dev channel. */
export function activeChannel(): Channel {
  return DEV_CHANNEL;
}
