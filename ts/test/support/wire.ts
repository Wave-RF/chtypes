/**
 * What a request test stands on: `node:http` and `node:https` whose `request` is
 * answered here, so any host can be asked and nothing is sent, and a certificate
 * made for the run.
 */

import { createPrivateKey, generateKeyPairSync, sign } from 'node:crypto';
import { EventEmitter } from 'node:events';
import http from 'node:http';
import https from 'node:https';
import { syncBuiltinESMExports } from 'node:module';
import { Readable } from 'node:stream';
import type { Clock } from '../../src/ocifetch/types.js';

export interface Sent {
  readonly url: string;
  readonly authorization: string | undefined;
}

export interface Reply {
  readonly status: number;
  readonly headers?: Readonly<Record<string, readonly string[]>>;
  readonly body?: string;
  /** Instead of an answer, a failure of the request's socket with this code. */
  readonly fails?: string;
}

/** Answers every request with `reply` until `restore`, and records what was asked. */
export function answerRequests(reply: (sent: Sent, n: number) => Reply): { readonly sent: Sent[]; readonly restore: () => void } {
  const sent: Sent[] = [];
  const real = { http: http.request, https: https.request };
  const request = (url: URL, options: http.RequestOptions): http.ClientRequest => {
    const asked = { url: url.toString(), authorization: (options.headers as Record<string, string>)['authorization'] };
    sent.push(asked);
    const { status, headers = {}, body = '', fails } = reply(asked, sent.length);
    if (fails !== undefined) {
      const failed: EventEmitter = Object.assign(new EventEmitter(), {
        destroy: () => {},
        end: () =>
          queueMicrotask(() => {
            failed.emit('socket', new EventEmitter());
            failed.emit('error', Object.assign(new Error('planted'), { code: fails }));
            failed.emit('close');
          }),
      });
      return failed as unknown as http.ClientRequest;
    }
    const res = Object.assign(Readable.from([Buffer.from(body)]), { statusCode: status, headersDistinct: headers });
    const req = Object.assign(new EventEmitter(), { end: () => queueMicrotask(() => req.emit('response', res)), destroy: () => {} });
    res.once('close', () => req.emit('close'));
    return req as unknown as http.ClientRequest;
  };
  http.request = request as typeof http.request;
  https.request = request as typeof https.request;
  syncBuiltinESMExports();
  return {
    sent,
    restore: () => {
      http.request = real.http;
      https.request = real.https;
      syncBuiltinESMExports();
    },
  };
}

/** A clock that never waits: a sleep moves its time and is recorded. */
export function recordingClock(): Clock & { readonly sleeps: number[]; advance(seconds: number): void } {
  const sleeps: number[] = [];
  let at = 0;
  return {
    sleeps,
    now: () => at,
    advance: (seconds) => {
      at += seconds * 1000;
    },
    sleep: async (seconds) => {
      sleeps.push(seconds);
      at += seconds * 1000;
    },
  };
}

function der(tag: number, ...parts: readonly Buffer[]): Buffer {
  const body = Buffer.concat(parts);
  const n = body.length;
  const length = n < 0x80 ? [n] : n < 0x100 ? [0x81, n] : [0x82, n >> 8, n & 0xff];
  return Buffer.concat([Buffer.from([tag, ...length]), body]);
}

/** A self-signed certificate for `address` (IPv4), valid for a day, and its key: `tls` server options. */
export function selfSigned(address: string): { readonly key: string; readonly cert: string } {
  const { publicKey, privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' });
  const algorithm = der(0x30, Buffer.from('06082a8648ce3d040302', 'hex')); // ecdsa-with-SHA256
  const name = der(0x30, der(0x31, der(0x30, Buffer.from('0603550403', 'hex'), der(0x0c, Buffer.from('chtypes test')))));
  const time = (offsetMs: number): Buffer => der(0x17, Buffer.from(`${new Date(Date.now() + offsetMs).toISOString().replace(/[-:T]/g, '').slice(2, 14)}Z`));
  const day = 24 * 60 * 60 * 1000;
  const altName = der(0x30, der(0x87, Buffer.from(address.split('.').map(Number))));
  const extensions = der(0xa3, der(0x30, der(0x30, Buffer.from('0603551d11', 'hex'), der(0x04, altName))));
  const tbs = der(
    0x30,
    der(0xa0, der(0x02, Buffer.from([2]))),
    der(0x02, Buffer.from([1])),
    algorithm,
    name,
    der(0x30, time(-day), time(day)),
    name,
    publicKey.export({ type: 'spki', format: 'der' }),
    extensions,
  );
  const signature = sign('sha256', tbs, createPrivateKey(privateKey.export({ type: 'pkcs8', format: 'pem' })));
  const cert = der(0x30, tbs, algorithm, der(0x03, Buffer.from([0]), signature));
  const pem = `-----BEGIN CERTIFICATE-----\n${cert.toString('base64').replace(/.{64}/g, '$&\n')}\n-----END CERTIFICATE-----\n`;
  return { key: privateKey.export({ type: 'pkcs8', format: 'pem' }) as string, cert: pem };
}
