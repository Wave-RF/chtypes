/**
 * `Server`: one ClickHouse server as a profile describes it (`chs_server`,
 * `input:server_profile`, `chs_server_create`, `chs_server_free`), made by
 * `Library.newServer` and passed to `Library.compileTable` as `server`. The
 * binding serializes the profile and validates nothing in it (`./settings.ts`).
 *
 * A server is immutable once made. `close` releases the caller's reference; a
 * schema compiled on the server holds its own counted reference inside the
 * library, so a server and its schemas close in any order. A server
 * that can't be used (closed, or not made by `newServer`) is a `UsageError`
 * before any call (`./objects.ts`). A `FinalizationRegistry`
 * frees what the caller abandons.
 */

import type { ServerHandle } from './abi2/index.js';
import { Objects } from './objects.js';

export type { ServerProfile } from './settings.js';

/** The generated layer's handle behind each `Server`. */
export const servers = new Objects<ServerHandle>('Server');

/** One ClickHouse server, made by `Library.newServer`. */
export class Server {
  /** Not for callers: use `Library.newServer`. */
  constructor(handle: ServerHandle) {
    servers.made(this, handle);
  }

  /** Release this server; idempotent. Schemas compiled on it keep working. */
  close(): void {
    servers.close(this);
  }

  [Symbol.dispose](): void {
    this.close();
  }
}
