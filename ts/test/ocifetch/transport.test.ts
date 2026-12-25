/**
 * What a request that got no whole answer was (`docs/guides/fetch-v1.md` §7):
 * its class, whether it is asked again, and a message with none of Node's own
 * text. Every server is this file's own, on loopback.
 */

import dns from 'node:dns';
import { EventEmitter } from 'node:events';
import nodeHttp, * as http from 'node:http';
import * as https from 'node:https';
import { syncBuiltinESMExports } from 'node:module';
import * as net from 'node:net';
import * as tls from 'node:tls';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { NOT_RETRIED_TRANSPORT_CLASSES, RETRIED_TRANSPORT_CLASSES } from '../../src/ocifetch/constants.gen.js';
import type { FetchV1Error } from '../../src/ocifetch/errors.js';
import { failureOf, newCall, overBases, type RequestOptions, requestBuffered, transportClassOf } from '../../src/ocifetch/http.js';
import { parseHttpAddress } from '../../src/ocifetch/redirect.js';
import { send } from '../../src/ocifetch/transport.js';
import { recordingClock, selfSigned } from '../support/wire.js';

const open: net.Server[] = [];
const sockets = new Set<net.Socket>();
beforeEach(() => {
  for (const name of ['HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy']) vi.stubEnv(name, undefined);
});
afterEach(async () => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  for (const s of sockets) s.destroy();
  await Promise.all(open.splice(0).map((s) => new Promise((resolve) => s.close(resolve))));
});

async function listen(server: net.Server, host = '127.0.0.1'): Promise<number> {
  open.push(server);
  server.on('connection', (s: net.Socket) => {
    sockets.add(s);
    s.on('error', () => {});
    s.on('close', () => sockets.delete(s));
  });
  await new Promise<void>((resolve) => server.listen(0, host, resolve));
  return (server.address() as net.AddressInfo).port;
}

/** A server that answers each connection with `raw` once something was sent, counting them. */
async function rawServer(raw: string, end = true): Promise<{ readonly port: number; readonly seen: () => number }> {
  let n = 0;
  const port = await listen(
    net.createServer((s) => {
      s.once('data', () => {
        n += 1;
        if (end) s.end(raw);
        else s.write(raw);
      });
    }),
  );
  return { port, seen: () => n };
}

async function closedPort(): Promise<number> {
  const server = net.createServer();
  const port = await listen(server);
  open.pop();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

type Get = typeof requestBuffered;

/** The failure of one GET, its class and the waits before it was given up. */
async function failed(url: string, options: Partial<RequestOptions> = {}, get: Get = requestBuffered, classOf = transportClassOf): Promise<{ readonly kind: string | undefined; readonly message: string; readonly sleeps: readonly number[]; readonly err: FetchV1Error }> {
  const clock = recordingClock();
  const err = await get(url, { maxBytes: 1024, clock, ...options }).then(
    () => {
      throw new Error('it did not fail');
    },
    (e: unknown) => e as FetchV1Error,
  );
  return { kind: classOf(err), message: err.message, sleeps: clock.sleeps, err };
}

const SCHEDULE = [4, 8, 16, 32];

describe('the classes', () => {
  it('refused: one attempt', async () => {
    const url = `http://127.0.0.1:${await closedPort()}/x`;
    const got = await failed(url);
    expect(got).toMatchObject({ kind: 'refused', sleeps: [], message: `chtypes: GET ${url} failed: the connection was refused (after 1 attempt)` });
    expect(got.err.cause).toBeUndefined();
  });

  it.each([
    ['before any answer', ''],
    ['inside the headers', 'HTTP/1.1 200 OK\r\nZq7Marker: '],
    ['inside a body with a length', 'HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nshort'],
    ['inside a chunked body', 'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nshort\r\n'],
  ])('reset: a connection closed %s is asked again', async (_where, raw) => {
    const server = await rawServer(raw);
    const got = await failed(`http://127.0.0.1:${server.port}/x`);
    expect(got).toMatchObject({ kind: 'reset', sleeps: SCHEDULE });
    expect(got.message).toContain('the connection was closed before the answer was complete (after 5 attempts)');
    expect(server.seen()).toBe(5);
  });

  it.each([
    ['a status line', 'Zq7Marker 200\r\n\r\n'],
    ['a chunk', 'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nZq7Marker\r\n'],
  ])('protocol: %s that is not HTTP ends it, and is not shown', async (_what, raw) => {
    const server = await rawServer(raw);
    const got = await failed(`http://127.0.0.1:${server.port}/x`);
    expect(got).toMatchObject({ kind: 'protocol', sleeps: [] });
    expect(server.seen()).toBe(1);
    expect(`${got.err.stack} ${JSON.stringify({ ...got.err })}`).not.toContain('Zq7Marker');
  });

  it('tls: a handshake that fails, and one that is cut short, end it', async () => {
    const plain = await rawServer('HTTP/1.1 400 Bad Request\r\n\r\n');
    expect(await failed(`https://127.0.0.1:${plain.port}/x`)).toMatchObject({ kind: 'tls', sleeps: [] });
    const cut = await rawServer('');
    expect(await failed(`https://127.0.0.1:${cut.port}/x`)).toMatchObject({ kind: 'tls', sleeps: [] });
    expect([plain.seen(), cut.seen()]).toEqual([1, 1]);
  });

  it('certificate: one that does not verify ends it, after one attempt', async () => {
    let handshakes = 0;
    const server = https.createServer(selfSigned('127.0.0.1'), (_req, res) => res.end('ok'));
    server.on('connection', () => (handshakes += 1));
    const got = await failed(`https://127.0.0.1:${await listen(server)}/x`);
    expect(got).toMatchObject({ kind: 'certificate', sleeps: [] });
    expect(got.message).toContain("the server's certificate does not verify (after 1 attempt)");
    expect(handshakes).toBe(1);
  });

  it('read-timeout: an answer that stops, or never starts, is asked again', async () => {
    for (const raw of ['', 'HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nshort']) {
      const server = await rawServer(raw, false);
      const got = await failed(`http://127.0.0.1:${server.port}/x`, { signal: AbortSignal.timeout(100) });
      expect(got).toMatchObject({ kind: 'read-timeout', sleeps: [] }); // the caller's own deadline: not asked again
      expect(got.message).toContain('the answer did not arrive in time');
    }
  });

  it('names the origin a redirect led to, and nothing of the Location', async () => {
    const port = await closedPort();
    const front = await listen(http.createServer((_req, res) => res.writeHead(302, { location: `http://127.0.0.1:${port}/Zq7Marker?Zq7Marker` }).end()));
    const got = await failed(`http://127.0.0.1:${front}/x`);
    expect(got.message).toBe(`chtypes: GET http://127.0.0.1:${front}/x failed: the connection was refused (after a redirect to http://127.0.0.1:${port}) (after 1 attempt)`);
  });

  it('are the published ones', () => {
    expect([...RETRIED_TRANSPORT_CLASSES, ...NOT_RETRIED_TRANSPORT_CLASSES].sort()).toEqual(['certificate', 'connect-timeout', 'dns', 'other', 'protocol', 'proxy', 'read-timeout', 'refused', 'reset', 'tls']);
  });
});

describe('the time a request may take', () => {
  /** Runs `url` with the times of `transport.ts` shortened. */
  async function shortened(url: string, options: Partial<RequestOptions> = {}, idle = 0.4): ReturnType<typeof failed> {
    vi.resetModules();
    vi.doMock('../../src/ocifetch/constants.gen.js', async (original) => ({ ...(await original<object>()), CONNECT_TIMEOUT_S: 0.2, IDLE_READ_TIMEOUT_S: idle }));
    try {
      const fresh = await import('../../src/ocifetch/http.js');
      return await failed(url, options, fresh.requestBuffered, fresh.transportClassOf);
    } finally {
      vi.doUnmock('../../src/ocifetch/constants.gen.js');
      vi.resetModules();
    }
  }
  const once = { single: true };
  const gone = (): Promise<void> => vi.waitFor(() => expect(sockets.size).toBe(0));

  it('is a read-timeout once connected, and a connect-timeout before, a TLS handshake included; both are asked again', async () => {
    const silent = await rawServer('', false);
    expect(await shortened(`http://127.0.0.1:${silent.port}/x`)).toMatchObject({ kind: 'read-timeout', sleeps: SCHEDULE });
    expect(silent.seen()).toBe(5);
    const got = await shortened(`https://127.0.0.1:${silent.port}/x`);
    expect(got).toMatchObject({ kind: 'connect-timeout', sleeps: SCHEDULE });
    expect(got.message).toContain('no connection was made in time (after 5 attempts)');
  }, 20_000);

  it('has a limit of its own for the connection, which the idle time does not stand in for', async () => {
    const silent = await rawServer('', false);
    expect(await shortened(`https://127.0.0.1:${silent.port}/x`, once, 60)).toMatchObject({ kind: 'connect-timeout' });
    await gone();
  });

  /** What a proxy does once it was asked for a tunnel, and never anything after it. */
  const STALLS = [
    ['never answers', ''],
    ['answers half of a head', 'HTTP/1.1 200 OK\r\n'],
    ['opens the tunnel and says nothing more', 'HTTP/1.1 200 Connection established\r\n\r\n'],
    ['opens the tunnel to what is not TLS', 'HTTP/1.1 200 Connection established\r\n\r\nnot tls'],
  ] as const;

  describe.each(STALLS)('holds through a proxy that %s', (_what, raw) => {
    beforeEach(async () => {
      vi.stubEnv('HTTPS_PROXY', `http://127.0.0.1:${(await rawServer(raw, false)).port}`);
    });

    it('for the connection, and the connection is closed', async () => {
      expect(await shortened('https://a.test/x', {}, 60)).toMatchObject({ kind: 'connect-timeout', sleeps: SCHEDULE });
      await gone();
    });

    it('for a caller that stops, before that limit, and the connection is closed', async () => {
      const stop = new AbortController();
      setTimeout(() => stop.abort(), 50);
      const began = performance.now();
      expect(await shortened('https://a.test/x', { ...once, signal: stop.signal }, 60)).toMatchObject({ kind: 'read-timeout' });
      expect(performance.now() - began).toBeLessThan(5000);
      expect(stop.signal.aborted).toBe(true);
      await gone();
    });
  });

  it('is over for a caller that has stopped already, and nothing is sent', async () => {
    const server = await rawServer('HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n');
    let connections = 0;
    open[0]!.on('connection', () => (connections += 1));
    expect(await failed(`http://127.0.0.1:${server.port}/x`, { signal: AbortSignal.abort() })).toMatchObject({ kind: 'read-timeout', sleeps: [] });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(connections).toBe(0);
  });

  it('is not begun again by an answer of the 1xx class', async () => {
    let sent = 0;
    const port = await listen(net.createServer((s) => {
      const timer = setInterval(() => {
        sent += 1;
        s.write('HTTP/1.1 102 Processing\r\n\r\n');
      }, 100);
      s.on('close', () => clearInterval(timer));
    }));
    expect(await shortened(`http://127.0.0.1:${port}/x`, once)).toMatchObject({ kind: 'read-timeout' });
    expect(sent).toBeGreaterThan(0);
    expect(sent).toBeLessThan(20);
    await gone();
  });
});

describe('answers of the 1xx class', () => {
  const INTERIM = 'HTTP/1.1 103 Early Hints\r\n\r\n';
  const OK = 'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok';

  it('up to a hundred come before the answer', async () => {
    const server = await rawServer(INTERIM.repeat(100) + OK, false);
    expect((await requestBuffered(`http://127.0.0.1:${server.port}/x`, { maxBytes: 99, clock: recordingClock() })).body.toString()).toBe('ok');
  });

  it('beyond that are no HTTP: one attempt, and the connection is closed', async () => {
    const server = await rawServer(INTERIM.repeat(101), false);
    const url = `http://127.0.0.1:${server.port}/x`;
    expect(await failed(url)).toMatchObject({ kind: 'protocol', sleeps: [], message: `chtypes: GET ${url} failed: the answer is not HTTP (after 1 attempt)` });
    expect(server.seen()).toBe(1);
    await vi.waitFor(() => expect(sockets.size).toBe(0));
  });
});

describe('a proxy', () => {
  async function fresh(): Promise<{ get: Get; classOf: typeof transportClassOf }> {
    vi.resetModules();
    const { requestBuffered: get, transportClassOf: classOf } = await import('../../src/ocifetch/http.js');
    return { get, classOf };
  }

  it('that refuses, is unreachable or is no URL is asked again, and not shown', async () => {
    const refusing = await rawServer('HTTP/1.1 407 Zq7Marker\r\nContent-Length: 0\r\n\r\n');
    const gone = await closedPort();
    for (const [proxy, urls] of [
      [`http://Zq7Marker:Zq7Marker@127.0.0.1:${refusing.port}`, ['https://a.test/x']],
      [`http://Zq7Marker:Zq7Marker@127.0.0.1:${gone}`, ['https://a.test/x', 'http://a.test/x', 'http://192.0.2.1:9/x']],
      ['http://[Zq7Marker', ['https://a.test/x']],
    ] as const) {
      vi.stubEnv('HTTPS_PROXY', proxy);
      vi.stubEnv('HTTP_PROXY', proxy);
      const { get, classOf } = await fresh();
      for (const url of urls) {
        const got = await failed(url, {}, get, classOf);
        expect(got, `${proxy} ${url}`).toMatchObject({ kind: 'proxy', sleeps: SCHEDULE });
        expect(`${got.err.stack} ${JSON.stringify({ ...got.err })}`).not.toContain('Zq7Marker');
      }
    }
  });

  /** A stand-in for a proxy that counts its connections, set for both schemes, with a `NO_PROXY` that names another host. */
  async function counting(): Promise<() => number> {
    let n = 0;
    const port = await listen(net.createServer((s) => {
      n += 1;
      s.end('HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nproxy');
    }));
    for (const name of ['HTTPS_PROXY', 'HTTP_PROXY', 'https_proxy', 'http_proxy']) vi.stubEnv(name, `http://127.0.0.1:${port}`);
    vi.stubEnv('NO_PROXY', 'other.test');
    return () => n;
  }

  it('never carries a credential of an http request', async () => {
    const proxied = await counting();
    const { get } = await fresh();
    const base = 'http://a.test';
    const clock = recordingClock();
    expect((await get(`${base}/x`, { maxBytes: 99, clock })).body.toString()).toBe('proxy');
    expect(proxied()).toBe(1);
    // a.test does not resolve, which only a request to the host itself finds out.
    vi.spyOn(dns, 'lookup').mockImplementation(((_h: string, _o: unknown, cb: (err: Error) => void) => cb(Object.assign(new Error('x'), { code: 'ENOTFOUND' }))) as never);
    await expect(get(`${base}/x`, { maxBytes: 99, clock, token: 'secret', tokenBases: [`${base}/r`] })).rejects.toThrow('resolve');
    expect(proxied()).toBe(1);
  });

  describe('is never asked for a loopback address, over', () => {
    const answers: http.RequestListener = (req, res) => {
      if (req.url === '/token') return void res.end('{"token":"t"}');
      if (req.url === '/moved') return void res.writeHead(302, { location: '/x' }).end();
      if (req.url === '/private' && req.headers.authorization === undefined) {
        const scheme = 'encrypted' in req.socket ? 'https' : 'http';
        return void res.writeHead(401, { 'www-authenticate': `Bearer realm="${scheme}://${req.headers.host}/token"` }).end();
      }
      res.end('direct');
    };
    /** One GET for each of what a chain may ask: a base, a redirect's target, a realm, and a base with the download token. */
    async function every(origin: string): Promise<void> {
      const { get } = await fresh();
      const clock = recordingClock();
      for (const [path, more] of [['/x', {}], ['/moved', {}], ['/private', {}], ['/x', { token: 'dl', tokenBases: [`${origin}/r`] }]] as const) {
        expect((await get(`${origin}${path}`, { maxBytes: 99, clock, ...more })).body.toString(), path).toBe('direct');
      }
    }

    async function direct(host: string): Promise<void> {
      const proxied = await counting();
      const port = await listen(http.createServer(answers), host);
      await every(`http://${host}:${port}`);
      expect(proxied()).toBe(0);
    }

    it.each(['127.0.0.1', 'localhost'])('http: %s', direct);

    // Linux answers on all of 127.0.0.0/8; elsewhere 127.0.0.1 is the one address of the loopback interface.
    const wholeRange = process.platform === 'linux';
    if (!wholeRange) console.warn(`a proxy is never asked for the loopback address 127.8.9.1: SKIPPED. ${process.platform} has no such address on its loopback interface.`);
    it.skipIf(!wholeRange)('http: 127.8.9.1', () => direct('127.8.9.1'));

    it('https, whose tunnel would show the proxy its host', async () => {
      const proxied = await counting();
      const { key, cert } = selfSigned('127.0.0.1');
      const port = await listen(https.createServer({ key, cert }, answers));
      const before = tls.getCACertificates('default');
      tls.setDefaultCACertificates([...before, cert]);
      try {
        await every(`https://127.0.0.1:${port}`);
      } finally {
        tls.setDefaultCACertificates(before);
      }
      expect(proxied()).toBe(0);
    });
  });
});

describe('a host that does not resolve', () => {
  /** Answers each lookup with the next of `answers`, the last one from then on. */
  function lookups(clock: ReturnType<typeof recordingClock>, answers: readonly (string | undefined)[], seconds = 0): { readonly n: () => number } {
    let n = 0;
    const real = dns.lookup;
    vi.spyOn(dns, 'lookup').mockImplementation(((host: string, options: { all?: boolean }, done: (err: Error | null, address?: unknown, family?: number) => void) => {
      if (net.isIP(host) !== 0) {
        (real as (h: string, o: unknown, d: unknown) => void)(host, options, done);
        return;
      }
      const address = answers[Math.min(n, answers.length - 1)];
      n += 1;
      clock.advance(seconds);
      if (address === undefined) done(Object.assign(new Error(`getaddrinfo ENOTFOUND ${host}`), { code: 'ENOTFOUND', syscall: 'getaddrinfo', hostname: host }));
      else if (options.all === true) done(null, [{ address, family: 4 }]);
      else done(null, address, 4);
    }) as unknown as typeof dns.lookup);
    return { n: () => n };
  }

  const ask = (bases: readonly string[], options: Pick<RequestOptions, 'clock' | 'call' | 'single'>) =>
    overBases(bases, options, async (base) => {
      try {
        return { value: (await requestBuffered(`${base}/x`, { maxBytes: 99, ...options })).body.toString() };
      } catch (err) {
        return { failure: err as Error };
      }
    });

  it('is asked for again a second later, until it does', async () => {
    const port = await listen(http.createServer((_req, res) => res.end('ok')));
    const clock = recordingClock();
    lookups(clock, [undefined, undefined, '127.0.0.1']);
    expect((await ask([`http://a.test:${port}`], { clock })).value).toBe('ok');
    expect(clock.sleeps).toEqual([1, 1]);
  });

  it('has five waits, and five seconds, in one call, whatever its requests', async () => {
    const clock = recordingClock();
    const count = lookups(clock, [undefined]);
    const call = newCall();
    const { failures } = await ask(['http://a.test'], { clock, call });
    expect(clock.sleeps).toEqual([1, 1, 1, 1, 1]);
    expect(failureOf(failures)?.message).toBe('chtypes: GET http://a.test/x failed: the host a.test could not be resolved (after 1 attempt)');
    await ask(['http://a.test'], { clock, call });
    expect(clock.sleeps).toHaveLength(5);
    expect(count.n()).toBe(7);
    await ask(['http://a.test'], { clock, call: newCall() });
    expect(clock.sleeps).toHaveLength(10);
  });

  it('is given up after five seconds when its lookups are slow, and at once by a request of one attempt', async () => {
    const clock = recordingClock();
    const count = lookups(clock, [undefined], 3);
    await ask(['http://a.test'], { clock });
    expect([clock.sleeps, count.n()]).toEqual([[1, 1], 3]);
    await ask(['http://a.test'], { clock, single: true });
    expect([clock.sleeps, count.n()]).toEqual([[1, 1], 4]);
  });

  it('is passed over for a base that answers, and named when none does', async () => {
    const clock = recordingClock();
    lookups(clock, [undefined]);
    const port = await closedPort();
    const { failures } = await ask([`http://a.test`, `http://127.0.0.1:${port}`], { clock });
    expect(clock.sleeps).toEqual([1, 1, 1, 1, 1]);
    expect(failureOf(failures)?.message).toContain('the host a.test could not be resolved');
    const answers = await listen(http.createServer((_req, res) => res.writeHead(404).end()));
    clock.sleeps.length = 0;
    const answered = await overBases(['http://a.test', `http://127.0.0.1:${answers}`], { clock }, async (base) => {
      try {
        await requestBuffered(`${base}/x`, { maxBytes: 99, clock });
        return {};
      } catch (err) {
        return { failure: err as Error };
      }
    });
    expect(answered.value).toBeUndefined();
    expect(clock.sleeps).toEqual([]);
  });
});

describe('a 101', () => {
  const SWITCHING = 'HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\nConnection: Upgrade\r\n\r\n';
  const answers = async (raw: string): Promise<string> => `http://127.0.0.1:${(await rawServer(raw, false)).port}`;
  const get = (url: string, options: Partial<RequestOptions> = {}) => requestBuffered(url, { maxBytes: 99, clock: recordingClock(), ...options });
  const gone = (): Promise<void> => vi.waitFor(() => expect(sockets.size).toBe(0));

  it('without the fields of one is the same, and another 1xx is none', async () => {
    expect((await get(`${await answers('HTTP/1.1 101 Switching Protocols\r\n\r\n')}/x`)).status).toBe(101);
    await gone();
    expect((await get(`${await answers('HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')}/x`)).body.toString()).toBe('ok');
  });

  it('is an answer with that status, and its connection is closed', async () => {
    expect((await get(`${await answers(SWITCHING)}/x`)).status).toBe(101);
    await gone();
    // From a redirect's target.
    const to = await answers(SWITCHING);
    expect((await get(`${await answers(`HTTP/1.1 302 Found\r\nLocation: ${to}/y\r\nContent-Length: 0\r\n\r\n`)}/x`)).status).toBe(101);
    await gone();
  });

  it('from a realm is no token', async () => {
    const realm = await answers(SWITCHING);
    const { err } = await failed(`${await answers(`HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Bearer realm="${realm}/t"\r\nContent-Length: 0\r\n\r\n`)}/x`);
    expect(err.code).toBe('CHTYPES_SOURCE_UNAUTHORIZED');
    await gone();
  });

  it('that comes after the request was stopped is not waited for', async () => {
    const stop = new AbortController();
    const port = await listen(net.createServer((s) => {
      s.once('data', () => {
        stop.abort();
        setTimeout(() => s.write(SWITCHING), 50);
      });
    }));
    expect((await failed(`http://127.0.0.1:${port}/x`, { signal: stop.signal, single: true })).kind).toBe('read-timeout');
  });
});

describe('a request whose connection closes', () => {
  it('without an answer or an error is a reset', async () => {
    const real = http.request;
    nodeHttp.request = (() => Object.assign(new EventEmitter(), { destroy: () => {}, end(this: EventEmitter) { queueMicrotask(() => { this.emit('socket', new EventEmitter()); this.emit('close'); }); } })) as unknown as typeof http.request;
    syncBuiltinESMExports();
    try {
      expect((await failed('http://127.0.0.1:1/x')).kind).toBe('reset');
    } finally {
      nodeHttp.request = real;
      syncBuiltinESMExports();
    }
  });

  it('before its body is read is a reset', async () => {
    const { port } = await rawServer('HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nabc');
    const at = parseHttpAddress(`http://127.0.0.1:${port}/x`);
    const answer = await send(at as Exclude<typeof at, string>, undefined, undefined);
    await vi.waitFor(() => expect(sockets.size).toBe(0));
    await new Promise((resolve) => setTimeout(resolve, 50));
    await expect(answer.read(99, () => {})).rejects.toMatchObject({ transportClass: 'reset' });
  });
});

describe('a body', () => {
  it('whose connection closes with no error is a reset', async () => {
    const { port } = await rawServer('HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nabc', false);
    const at = parseHttpAddress(`http://127.0.0.1:${port}/x`);
    const answer = await send(at as Exclude<typeof at, string>, undefined, undefined);
    const read = answer.read(99, () => answer.discard());
    await expect(read).rejects.toMatchObject({ transportClass: 'reset' });
  });

  it('of a 5xx is not waited for', async () => {
    let writes = 0;
    const port = await listen(http.createServer((_req, res) => {
      res.writeHead(503);
      const timer = setInterval(() => {
        writes++;
        res.write('Zq7Marker'.repeat(1000));
      }, 1);
      res.on('close', () => clearInterval(timer));
    }));
    const got = await failed(`http://127.0.0.1:${port}/x`);
    expect(got.message).toBe(`chtypes: GET http://127.0.0.1:${port}/x returned 503 (after 5 attempts)`);
    await vi.waitFor(() => expect(sockets.size).toBe(0));
    const before = writes;
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(writes).toBe(before);
  });

  it('is read no further than its limit, and is not asked for again', async () => {
    let asked = 0;
    const port = await listen(http.createServer((_req, res) => {
      asked += 1;
      res.end('Zq7Marker'.repeat(100));
    }));
    const got = await failed(`http://127.0.0.1:${port}/x`, { maxBytes: 10 });
    expect(got.err.code).toBe('CHTYPES_ARTIFACT_CORRUPT');
    expect(got.message).toBe(`chtypes: GET http://127.0.0.1:${port}/x: the body is over its 10-byte limit`);
    expect(asked).toBe(1);
  });

  it('is asked for without compression, and its bytes are what was sent', async () => {
    const port = await listen(http.createServer((req, res) => res.writeHead(200, { 'content-encoding': 'gzip' }).end(String(req.headers['accept-encoding']))));
    const res = await requestBuffered(`http://127.0.0.1:${port}/x`, { maxBytes: 99, clock: recordingClock() });
    expect(res.body.toString()).toBe('undefined');
  });
});
