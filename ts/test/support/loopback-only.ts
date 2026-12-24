/**
 * A guard for a test file that must use no network beyond loopback. From
 * `loopbackOnly()` until `restore()`, every TCP connection this process opens
 * through `node:net` is looked at before it starts, and before its host name
 * is resolved. `node:http`, `node:https`, `node:tls` and the global `fetch` all
 * open theirs that way. One to a loopback address goes ahead and is counted;
 * any other is refused with an error, so nothing leaves the machine, and is
 * kept for `takeRefused()`: the caller under test may swallow the error, so the
 * test asserts the list is empty.
 */

import * as net from 'node:net';

export interface LoopbackGuard {
  /** How many connections to a loopback address were let through. */
  readonly loopbackConnections: number;
  /** The `host:port` of every connection refused since the last call, in order. */
  takeRefused(): string[];
  /** Puts `net.Socket.prototype.connect` back. */
  restore(): void;
}

const LOOPBACK = new net.BlockList();
LOOPBACK.addSubnet('127.0.0.0', 8, 'ipv4');
LOOPBACK.addAddress('::1', 'ipv6');

function isLoopback(host: string): boolean {
  const family = net.isIP(host);
  if (family === 0) return host === 'localhost';
  return LOOPBACK.check(host, family === 6 ? 'ipv6' : 'ipv4');
}

/**
 * Where `socket.connect(...args)` would connect: `undefined` for a local
 * socket path. The arguments are Node's own forms: an options object, a port
 * and an optional host, a path, or the one array `net.connect` passes on.
 */
function destination(args: readonly unknown[]): { readonly host: string; readonly port: string } | undefined {
  const [first, second] = Array.isArray(args[0]) ? (args[0] as unknown[]) : args;
  if (typeof first === 'object' && first !== null) {
    const { path, host, port } = first as { readonly path?: unknown; readonly host?: unknown; readonly port?: unknown };
    if (typeof path === 'string' && path !== '') return undefined; // as Node decides it: a path wins over a port
    return { host: typeof host === 'string' && host !== '' ? host : 'localhost', port: String(port) };
  }
  if (typeof first === 'string' && !/^\d+$/.test(first)) return undefined;
  return { host: typeof second === 'string' && second !== '' ? second : 'localhost', port: String(first) };
}

export function loopbackOnly(): LoopbackGuard {
  const original = net.Socket.prototype.connect;
  let loopbackConnections = 0;
  let refused: string[] = [];
  function connect(this: net.Socket, ...args: unknown[]): net.Socket {
    const to = destination(args);
    if (to !== undefined && !isLoopback(to.host)) {
      const where = `${to.host}:${to.port}`;
      refused.push(where);
      process.nextTick(() => this.destroy(new Error(`loopback-only test: refused a connection to ${where}`)));
      return this;
    }
    if (to !== undefined) loopbackConnections++;
    return Reflect.apply(original, this, args) as net.Socket;
  }
  net.Socket.prototype.connect = connect as typeof original;
  return {
    get loopbackConnections() {
      return loopbackConnections;
    },
    takeRefused() {
      const taken = refused;
      refused = [];
      return taken;
    },
    restore() {
      net.Socket.prototype.connect = original;
    },
  };
}
