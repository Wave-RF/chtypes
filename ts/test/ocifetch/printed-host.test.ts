/**
 * A host that a server named, as a warning or an error shows it
 * (`docs/guides/fetch-v1.md` §8, "What an error may print"): whole texts, for a
 * token server, for a redirect's target, and on the command line.
 */

import { EventEmitter } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import type { ClientRequest } from 'node:http';
import https from 'node:https';
import { syncBuiltinESMExports } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { runCli } from '../../src/cli.js';
import { newCall, requestBuffered } from '../../src/ocifetch/http.js';
import { useProdV2TrustingForTests } from '../support/active.js';
import { ANY_KEY } from '../support/keys.js';
import { answerRequests, recordingClock, type Reply } from '../support/wire.js';

/** A name of `n` characters, in labels of at most 63. */
const long = (n: number): string => `${`${'a'.repeat(63)}.`.repeat(Math.floor(n / 64))}${'b'.repeat(n % 64)}`;

/** Hosts, some with a port, that a `Location` or a `realm` may name, and whether a message shows each. */
const HOSTS: readonly (readonly [host: string, shown: boolean])[] = [
  ...['b.test', 'b.test:8443', 'b_1-c.test', '192.0.2.1:8443', '[2001:db8::1]:8443', 'B.Test:8443', '[2001:DB8:0:0::1]:8443', long(254), long(255), `${long(255)}:8443`].map((h) => [h, true] as const),
  ...[long(257), `${long(257)}:8443`, `${'a.'.repeat(2000)}test`].map((h) => [h, false] as const),
];
/** Texts that are no host, in a URL that names them as one. */
const NO_HOSTS = ["a'b.test", "a'b.test:8443", 'a(b).test', 'a!b.test', 'a$b.test', 'a&b.test', 'a*b.test', 'a+b.test', 'a,b.test', 'a;b.test', 'a=b.test', 'a~b.test', `${'a'.repeat(300)}.test`];
const shownAt = (host: string, shown: boolean): string => `https://${shown ? host : '(unreadable host)'}`;
const cases = HOSTS.map(([host, shown]) => ({ name: host.length > 60 ? `${host.length} bytes` : host, host, shown }));

const FROM = 'https://a.test/x';
const OK: Reply = { status: 200, body: 'ok' };
let undo: (() => void)[] = [];
afterEach(() => {
  for (const f of undo.reverse()) f();
  undo = [];
  vi.unstubAllEnvs();
});

/** Answers the requests to `a.test` with `reply`, and every other with `there`, or with a failure of its socket that has this code; how many of those there were. */
function answer(reply: Reply, there: Reply | string): () => number {
  let asked = 0;
  const { restore } = answerRequests((sent) => {
    if (sent.url.startsWith('https://a.test/')) return reply;
    asked++;
    return there as Reply;
  });
  undo.push(restore);
  if (typeof there === 'string') {
    const answered = https.request as unknown as (url: URL, options: https.RequestOptions) => ClientRequest;
    https.request = ((url: URL, options: https.RequestOptions) => {
      if (url.hostname === 'a.test') return answered(url, options);
      asked++;
      const req = Object.assign(new EventEmitter(), { destroy: () => {}, end: () => queueMicrotask(fail) });
      const fail = (): void => {
        req.emit('socket', new EventEmitter());
        req.emit('error', Object.assign(new Error('planted'), { code: there }));
        req.emit('close');
      };
      return req as unknown as ClientRequest;
    }) as typeof https.request;
    syncBuiltinESMExports();
  }
  return () => asked;
}
const said = (call: Promise<unknown>): Promise<string> =>
  call.then(
    () => 'no error',
    (err: Error) => err.message,
  );

describe('a host that a server named is shown only in the form of a host', () => {
  it.each(NO_HOSTS)('one that is none is not asked, and not shown: %s', async (host) => {
    for (const reply of [{ status: 401, headers: { 'www-authenticate': [`Bearer realm="https://${host}/token"`] } }, { status: 302, headers: { location: [`https://${host}/y`] } }]) {
      const asked = answer(reply, OK);
      const call = newCall();
      const got = await said(requestBuffered(FROM, { maxBytes: 10, clock: recordingClock(), call }));
      expect(asked()).toBe(0);
      expect(got).toBe(reply.status === 401 ? `chtypes: ${FROM} returned 401` : `chtypes: GET ${FROM}: a redirect was not followed: it is not a URL this package reads (after 1 attempt)`);
      expect(call.warnings).toEqual([]);
    }
  });

  it.each(cases)('a token server, in the one warning about its answer: $name', async ({ host, shown }) => {
    const asked = answer({ status: 401, headers: { 'www-authenticate': [`Bearer realm="https://${host}/token?q=1"`] } }, { status: 200, body: '{"no":"token"}' });
    const call = newCall();
    expect(await said(requestBuffered(FROM, { maxBytes: 10, clock: recordingClock(), call }))).toBe(`chtypes: ${FROM} returned 401; the token server's answer could not be read`);
    expect(asked()).toBe(1);
    expect(call.warnings).toEqual([`chtypes: the token server at ${shownAt(host, shown)} sent an answer that could not be read; the request goes on without a token`]);
  });

  it.each(cases)("a redirect's target, in the error of a request that failed there: $name", async ({ host, shown }) => {
    const asked = answer({ status: 302, headers: { location: [`https://${host}/y?q=1`] } }, 'ECONNREFUSED');
    const got = await said(requestBuffered(FROM, { maxBytes: 10, clock: recordingClock(), single: true }));
    expect(asked()).toBe(1);
    expect(got).toBe(`chtypes: GET ${FROM} failed: the connection was refused (after a redirect to ${shownAt(host, shown)}) (after 1 attempt)`);
  });

  it.each(cases)("a redirect's target that does not resolve: $name", async ({ host, shown }) => {
    answer({ status: 302, headers: { location: [`https://${host}/y?q=1`] } }, 'ENOTFOUND');
    const got = await said(requestBuffered(FROM, { maxBytes: 10, clock: recordingClock(), single: true }));
    const named = shown ? host.replace(/:8443$/, '').replace(/^\[|\]$/g, '') : shownAt(host, false);
    expect(got).toBe(`chtypes: GET ${FROM} failed: the host ${named} could not be resolved (after 1 attempt)`);
  });

  it.each(cases)('on the command line: $name', async ({ host, shown }) => {
    const tmp = await mkdtemp(path.join(os.tmpdir(), 'printed-host-'));
    undo.push(useProdV2TrustingForTests(ANY_KEY));
    for (const [name, value] of Object.entries({ CHTYPES_ARTIFACTS_URL: 'https://a.test/r', CHTYPES_CACHE: tmp, CHTYPES_DOWNLOAD_TOKEN: '', CHTYPES_TARGET: 'linux-amd64' })) vi.stubEnv(name, value);
    answer({ status: 302, headers: { location: [`https://${host}/y?q=1`] } }, 'ECONNREFUSED');
    let printed = '';
    const print = (text: string): void => {
      printed += text;
    };
    expect(await runCli(['resolve', '26.8'], { stdout: print, stderr: print })).not.toBe(0);
    expect(printed).toContain(`(after a redirect to ${shownAt(host, shown)})`);
    if (!shown) expect(printed).not.toContain(host.slice(0, 200));
    await rm(tmp, { recursive: true, force: true });
  });
});
