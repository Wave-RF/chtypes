/**
 * One request on the wire, and what its failure means (`docs/guides/fetch-v1.md`
 * §7, and §8, "What an error may print"). Node's own error is read here for its
 * class and dropped: it can hold a URL with its query, a proxy's address or a
 * line the server sent.
 *
 * Deliberately **not** global `fetch`: Node's built-in `fetch` (undici) does not
 * honor `HTTPS_PROXY` without a process-wide flag, and it follows a redirect
 * itself. `https.Agent({ proxyEnv })` and `tls.getCACertificates` are both real
 * APIs on the v1 Node floor (>=22.21).
 */

import { readFileSync } from 'node:fs';
import * as http from 'node:http';
import * as https from 'node:https';
import { isIP } from 'node:net';
import type { Duplex } from 'node:stream';
import * as tls from 'node:tls';
import { activeChannel, type Channel } from './channel.js';
import { CONNECT_TIMEOUT_S, IDLE_READ_TIMEOUT_S, type NOT_RETRIED_TRANSPORT_CLASSES, RETRIED_TRANSPORT_CLASSES } from './constants.gen.js';
import { type HttpAddress, isLoopback } from './redirect.js';

/** What went wrong with a request that got no whole answer. */
export type TransportClass = (typeof RETRIED_TRANSPORT_CLASSES)[number] | (typeof NOT_RETRIED_TRANSPORT_CLASSES)[number];

/** The words a message has for each class. */
const CLASS_TEXT: Readonly<Record<TransportClass, string>> = {
  dns: 'the host could not be resolved',
  refused: 'the connection was refused',
  'connect-timeout': 'no connection was made in time',
  tls: 'the TLS handshake failed',
  certificate: "the server's certificate does not verify",
  'read-timeout': 'the answer did not arrive in time',
  reset: 'the connection was closed before the answer was complete',
  protocol: 'the answer is not HTTP',
  proxy: 'the proxy refused the request or could not be reached',
  other: 'the request failed',
};

/**
 * A request that got no whole answer: its class, and what it was sent to: the
 * host when that did not resolve, the origin when a redirect led there. It holds
 * nothing else, and never becomes an error's cause.
 */
export class TransportFailure extends Error {
  constructor(readonly transportClass: TransportClass) {
    super(CLASS_TEXT[transportClass]);
    this.name = new.target.name;
  }

  /** The words for a message, `host` or `origin` named where the class has a place for it. A `host` that cannot be shown is `undefined`. */
  text(host: string | undefined, origin: string | undefined): string {
    if (this.transportClass === 'dns') {
      const named = host ?? origin;
      return named === undefined ? this.message : `the host ${named} could not be resolved`;
    }
    return origin === undefined ? this.message : `${this.message} (after a redirect to ${origin})`;
  }
}

/** Whether the retry table's waits apply to a failure of this class. A host that does not resolve is `overBases`' to try again. */
export function retriedOnSchedule(c: TransportClass): boolean {
  return c !== 'dns' && (RETRIED_TRANSPORT_CLASSES as readonly TransportClass[]).includes(c);
}

/** How far one request got: Node's error alone does not say whether a timeout came before the connection or after it, nor whether it was the proxy's. */
interface Progress {
  /** Node gave the request a socket. For https through a proxy that is after the tunnel stands. */
  socket: boolean;
  /** The host's own name was looked up. */
  looked: boolean;
  /** An address was dialed, so whatever name was asked for resolved. */
  dialed: boolean;
  /** The TCP connection stands. */
  reached: boolean;
  /** The connection stands, and for https its handshake is done. */
  connected: boolean;
  /** When that was, by `performance.now()`. */
  since: number;
  proxied: boolean;
  timedOut: boolean;
}

/** `at`'s host as a socket names it. */
function socketHost(at: HttpAddress): string {
  return at.target.hostname.replace(/^\[|\]$/g, '');
}

/** Whether a connection to `address` and `port` is not one to `at` itself: it is one to a proxy. */
function isElsewhere(at: HttpAddress, p: Progress, address: string | undefined, port: number | undefined): boolean {
  const host = socketHost(at);
  return port !== at.port || (isIP(host) !== 0 ? address !== host : !p.looked);
}

/** Notes that `p`'s request has its connection. */
function connected(p: Progress): void {
  if (p.connected) return;
  p.connected = true;
  p.since = performance.now();
}

/** Follows `req`'s own socket, to tell its connection from one to a proxy. */
function follow(req: http.ClientRequest, at: HttpAddress, p: Progress): void {
  const host = socketHost(at);
  if (isIP(host) !== 0) p.dialed = true;
  req.once('socket', (socket) => {
    p.socket = true;
    socket.on('lookup', (_err: Error | null, _address: string, _family: string | number, name: string) => {
      if (name === host) p.looked = true;
      else p.proxied = true;
    });
    socket.on('connectionAttempt', (address: string, port: number) => {
      p.dialed = true;
      if (isElsewhere(at, p, address, port)) p.proxied = true;
    });
    socket.once('connect', () => {
      p.dialed = true;
      p.reached = true;
      if (at.scheme === 'http') connected(p);
    });
    socket.once('secureConnect', () => connected(p));
    if (at.scheme === 'https' && (socket as tls.TLSSocket & { readonly secureConnecting?: boolean }).secureConnecting === false) connected(p); // through a tunnel
  });
}

const CERTIFICATE_CODE = /^(ERR_TLS_CERT_|CERT_|CRL_|UNABLE_TO_|DEPTH_ZERO_|SELF_SIGNED_|ERROR_IN_C|INVALID_(CA|PURPOSE)|PATH_LENGTH_|HOSTNAME_MISMATCH)/;

/** What Node puts on a socket's error, and on each of an `AggregateError`'s. */
interface SocketError {
  readonly code?: string;
  readonly syscall?: string;
  readonly address?: string;
  readonly port?: number;
}

/** What `err`, from the request or from reading its answer, was. */
function classOf(err: unknown, at: HttpAddress, p: Progress): TransportClass {
  const e = err as SocketError & { readonly errors?: readonly SocketError[] };
  const { code = '', syscall, errors } = e;
  const is = (...codes: readonly string[]): boolean => codes.includes(code) || (errors ?? []).some((e) => codes.includes(e.code ?? ''));
  if (p.timedOut) {
    if (p.connected) return 'read-timeout';
    return p.socket && !p.dialed ? 'dns' : 'connect-timeout';
  }
  if (code.startsWith('ERR_PROXY_')) return 'proxy';
  if (CERTIFICATE_CODE.test(code)) return 'certificate';
  if (code.startsWith('ERR_SSL_') || code === 'EPROTO') return 'tls';
  const dialed = errors?.[0] ?? e;
  const elsewhere = p.proxied || (dialed.syscall === 'connect' && dialed.port !== undefined && isElsewhere(at, p, dialed.address, dialed.port));
  if (!p.socket || (elsewhere && !p.connected)) return 'proxy';
  if (syscall === 'getaddrinfo' || is('ENOTFOUND', 'EAI_AGAIN')) return 'dns';
  if (is('ETIMEDOUT')) return p.connected ? 'read-timeout' : 'connect-timeout';
  if (at.scheme === 'https' && p.reached && !p.connected) return 'tls';
  if (is('ECONNRESET', 'ECONNABORTED', 'EPIPE')) return 'reset';
  if (is('ECONNREFUSED')) return 'refused';
  if (code.startsWith('HPE_')) return 'protocol';
  return 'other';
}

/** The system + bundled CA roots, per `docs/guides/fetch-v1.md` §2. */
function systemAndDefaultCertificates(): string[] {
  const out: string[] = [];
  try {
    out.push(...tls.getCACertificates('default'));
  } catch {
    // Older runtime without this half of the API: fall back to the platform default.
  }
  try {
    out.push(...tls.getCACertificates('system'));
  } catch {
    // No system store reachable (e.g. a minimal container); default-only is still correct.
  }
  return out;
}

/** What a request hands `TunnelAgent`, beside Node's own options: told of each connection made for it. */
interface TunnelOptions extends https.RequestOptions {
  readonly onConnection: (connection: Duplex) => void;
}

/**
 * An https agent that hands each request the connection made for it as soon as
 * it is begun, so that ending the request closes it.
 */
class TunnelAgent extends https.Agent {
  override createConnection(options: https.RequestOptions, callback?: (err: Error | null, stream: Duplex) => void): Duplex | null | undefined {
    const connection = super.createConnection(options, callback);
    if (connection) (options as Partial<TunnelOptions>).onConnection?.(connection);
    return connection;
  }
}

/** One agent of each kind, made when a request first needs it: how `scheme` is sent, and whether a proxy may carry it. */
const agents = new Map<string, http.Agent>();

/**
 * The agent for one request. `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` are
 * honored, with two exceptions, which go to their host itself whatever the
 * variables say: a request to a loopback address, and a credential over http.
 */
function agentFor(at: HttpAddress, withCredential: boolean): http.Agent {
  const direct = isLoopback(at) || (withCredential && at.scheme === 'http');
  const kind = `${at.scheme}${direct ? ' direct' : ''}`;
  let agent = agents.get(kind);
  if (agent === undefined) {
    const proxy = direct ? {} : { proxyEnv: process.env };
    agent = at.scheme === 'https' ? new TunnelAgent({ ...proxy, ca: systemAndDefaultCertificates() } as https.AgentOptions) : new http.Agent(proxy as http.AgentOptions);
    agents.set(kind, agent);
  }
  return agent;
}

const USER_AGENT_DEV_VERSION = '0.0.0-dev';

/** The package's own version, from its `package.json` (one level above `src/` and `dist/` alike). */
function readPackageVersion(): string {
  try {
    const raw: unknown = JSON.parse(readFileSync(new URL('../../package.json', import.meta.url), 'utf8'));
    const v = raw !== null && typeof raw === 'object' ? (raw as Record<string, unknown>)['version'] : undefined;
    return typeof v === 'string' && /^[0-9A-Za-z.+-]+$/.test(v) ? v : USER_AGENT_DEV_VERSION;
  } catch {
    return USER_AGENT_DEV_VERSION;
  }
}

/**
 * `chtypes-ts/<version>`, the User-Agent on every request this module makes
 * (`docs/guides/fetch-v1.md` §2): delivery hosts may refuse a generic library
 * agent. Never omitted; `0.0.0-dev` when the version cannot be read.
 */
export const USER_AGENT = `chtypes-ts/${readPackageVersion()}`;

/** What `onRequestForTests` registers: the observer of each request, and where an error it throws goes. */
interface RequestObserver {
  readonly request: (method: string, url: string) => void;
  readonly error: (err: unknown) => void;
}

/** The request observers a test registered with `onRequestForTests`, keyed by the channel each one watches. */
const requestObservers = new WeakMap<Channel, RequestObserver>();

/**
 * Test only: `observer.request` is called with the method and the absolute URL of every request made while
 * `channel` is the active channel: each attempt, redirect hop and token exchange (`send`), and each object
 * read from a `file:` base, as `GET` (`readFileUrl`). It only observes: what it returns is discarded, and when it
 * throws, the request goes on exactly as it would without it and the error is handed to `observer.error` on a
 * microtask of its own. `undefined` removes it. Not part of the public API.
 *
 * @internal
 */
export function onRequestForTests(channel: Channel, observer: RequestObserver | undefined): void {
  if (observer === undefined) requestObservers.delete(channel);
  else requestObservers.set(channel, observer);
}

/** Tells the observer registered for the active channel, if there is one, of one request; nothing else. */
export function observeRequest(method: string, url: string): void {
  const observer = requestObservers.get(activeChannel());
  if (observer === undefined) return;
  try {
    observer.request(method, url);
  } catch (err) {
    queueMicrotask(() => observer.error(err));
  }
}

/** A body over its limit. What the server sent past the limit is not kept. */
export class BodyTooLarge extends Error {
  constructor(readonly limit: number) {
    super(`the body is over its ${limit}-byte limit`);
    this.name = new.target.name;
  }
}

/** One answer, its body not yet read. */
export interface Answer {
  readonly status: number;
  /** The values of one field, one for each time the server sent it. */
  header(name: string): readonly string[];
  /** Hands the body to `write` and answers its length, at most `limit` bytes: one byte more is `BodyTooLarge`. A body that ends early is a `TransportFailure`. */
  read(limit: number, write: (chunk: Buffer) => void): Promise<number>;
  /** Ends the request without reading the rest of the body. */
  discard(): void;
}

/**
 * The most answers of the 1xx class one request takes before its answer. A
 * server that sends more has not answered.
 */
const MAX_INTERIM_ANSWERS = 100;

/**
 * Makes one GET to `at`. It follows nothing and retries nothing. Every request
 * this package makes to a host is made here, so the user agent is set here and
 * nowhere else. Its error is always a `TransportFailure`, and so is that of
 * reading the body. It ends at its time limits and when `signal` aborts, whatever
 * the connection is waiting for, and one that failed leaves no connection behind.
 */
export function send(at: HttpAddress, credential: string | undefined, accept: string | undefined, signal?: AbortSignal): Promise<Answer> {
  if (signal?.aborted === true) return Promise.reject(new TransportFailure('read-timeout')); // nothing is sent
  observeRequest('GET', at.target.toString());
  const headers: Record<string, string> = { 'user-agent': USER_AGENT };
  if (accept !== undefined) headers['accept'] = accept;
  if (credential !== undefined) headers['authorization'] = `Bearer ${credential}`;
  const progress: Progress = { socket: false, looked: false, dialed: false, reached: false, connected: false, since: 0, proxied: false, timedOut: false };
  return new Promise((resolve, reject) => {
    // The first error is the one that says why: closing the connection makes others.
    let first: unknown;
    const failure = (err: unknown): TransportFailure => {
      first ??= err;
      return new TransportFailure(signal?.aborted === true ? 'read-timeout' : classOf(first, at, progress));
    };
    let req: http.ClientRequest;
    let connection: Duplex | undefined;
    try {
      const requested: TunnelOptions = {
        method: 'GET',
        agent: agentFor(at, credential !== undefined),
        headers,
        timeout: IDLE_READ_TIMEOUT_S * 1000,
        onConnection: (made) => {
          connection = made;
        },
      };
      req = (at.scheme === 'https' ? https : http).request(at.target, requested);
    } catch (err) {
      reject(failure(err)); // a proxy setting that is no URL
      return;
    }
    follow(req, at, progress);
    let settled = false;
    let interim: NodeJS.Timeout | undefined;
    const settle = (): void => {
      settled = true;
      clearTimeout(connecting);
      clearTimeout(interim);
    };
    /** Ends the request for `err`. The promise is settled here and not by what the request says of its end: one that has no socket yet says nothing. */
    const stop = (err: Error): void => {
      if (!settled) {
        settle();
        signal?.removeEventListener('abort', aborted);
        reject(failure(err));
      }
      req.destroy(err); // of an answer whose body is being read, this is the body's error
      connection?.destroy();
    };
    const timedOut = (): void => {
      progress.timedOut = true;
      stop(new Error('timeout'));
    };
    const aborted = (): void => stop(new Error('aborted'));
    signal?.addEventListener('abort', aborted, { once: true });
    // Node's own timeout starts with the request's socket, which a proxy that does not answer never gives it.
    const connecting = setTimeout(() => {
      if (!progress.connected) timedOut();
    }, CONNECT_TIMEOUT_S * 1000);
    const answer = (a: Answer): void => {
      if (settled) return a.discard();
      settle();
      connected(progress);
      resolve(a);
    };
    req.once('close', () => {
      signal?.removeEventListener('abort', aborted);
      if (!settled) stop(closed()); // it ended with neither an answer nor an error
    });
    req.once('timeout', timedOut);
    req.on('error', (err) => {
      if (settled) first ??= err; // of the body: its reader asks what the first error was
      else stop(err);
    });
    // A 1xx comes before the answer and is none. Each starts Node's idle timer
    // again, so from the first one on the wait for the answer has a timer that no
    // answer of the kind moves: it ends when the idle time since the connection is over.
    let seen = 0;
    req.on('information', () => {
      seen += 1;
      if (settled) return;
      if (seen > MAX_INTERIM_ANSWERS) stop(Object.assign(new Error('interim answers without end'), { code: 'HPE_INVALID_STATUS' }));
      else interim ??= setTimeout(timedOut, IDLE_READ_TIMEOUT_S * 1000 - (performance.now() - progress.since));
    });
    // A 101 is the last answer of its request. With `Connection: Upgrade` and
    // `Upgrade` Node hands over the connection here; any other 101 arrives as a response.
    req.once('upgrade', (_res, socket) => {
      socket.on('error', () => {});
      socket.destroy();
      answer({ status: 101, header: () => [], read: async () => 0, discard: () => {} });
    });
    req.once('response', (res) => {
      res.on('error', () => {}); // of a body nobody reads
      answer({
        status: res.statusCode ?? 0,
        header: (name) => res.headersDistinct[name] ?? [],
        read: (limit, write) => readBody(res, limit, write, failure),
        discard: () => {
          res.destroy();
        },
      });
    });
    req.end();
  });
}

/** The error of a connection that was closed too early. */
function closed(): Error {
  return Object.assign(new Error('closed'), { code: 'ECONNRESET' });
}

function readBody(res: http.IncomingMessage, limit: number, write: (chunk: Buffer) => void, failure: (err: unknown) => TransportFailure): Promise<number> {
  return new Promise((resolve, reject) => {
    if (res.closed) {
      reject(failure(closed())); // it says nothing more
      return;
    }
    let size = 0;
    const stop = (err: unknown): void => {
      reject(err);
      res.destroy();
    };
    res.on('data', (chunk: Buffer) => {
      size += chunk.length;
      if (size > limit) {
        stop(new BodyTooLarge(limit));
        return;
      }
      try {
        write(chunk);
      } catch (err) {
        stop(err); // the disk's, not the server's
      }
    });
    res.once('end', () => resolve(size));
    res.once('error', (err) => reject(failure(err)));
    res.once('close', () => reject(failure(closed())));
  });
}
