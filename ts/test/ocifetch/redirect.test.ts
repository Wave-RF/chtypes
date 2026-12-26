/**
 * Redirects and credentials (`docs/guides/fetch-v1.md` §2): every row of the
 * shared table (`tests/fixtures/redirect-rules/cases.json`), on the functions
 * that decide and on the requests that are made, then the rules of one chain.
 */

import { readFileSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { runCli } from '../../src/cli.js';
import { bearerChallenge } from '../../src/ocifetch/challenge.js';
import { BUNDLE_MAX_BYTES, PROD_V2_BASES } from '../../src/ocifetch/constants.gen.js';
import { checkInstalled, configuredBases, ensure, fetchSigned, listInstalled, listTags, resolveInstalled, verifyInstalled } from '../../src/ocifetch/ensure.js';
import { FetchV1Error } from '../../src/ocifetch/errors.js';
import { newCall, requestBuffered, type RequestOptions } from '../../src/ocifetch/http.js';
import { prune } from '../../src/ocifetch/prune.js';
import { checkBases, checkToken, type HttpAddress, isBearerToken, nextHop, originText, parseHttpAddress, printableUrl, realmAddress, sameOrigin } from '../../src/ocifetch/redirect.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import type { FetchV1Options, Resolved } from '../../src/ocifetch/types.js';
import { cacheRoot, Registry, searchDirs } from '../../src/registry.js';
import { useProdV2TrustingForTests } from '../support/active.js';
import { ANY_KEY } from '../support/keys.js';
import { answerRequests, recordingClock, type Reply, type Sent } from '../support/wire.js';

interface Named {
  readonly name: string;
}
interface Table {
  readonly locations: readonly (Named & { readonly from: string; readonly location: string; readonly to?: string; readonly refused?: string })[];
  readonly origins: readonly (Named & { readonly a: string; readonly b: string; readonly same: boolean })[];
  readonly token_bases: readonly (Named & { readonly base: string; readonly allowed: boolean })[];
  readonly realms: readonly (Named & { readonly from: string; readonly realm: string; readonly allowed: boolean })[];
  readonly bases: readonly (Named & { readonly base: string; readonly allowed: boolean })[];
  readonly tokens: readonly (Named & { readonly token: string; readonly allowed: boolean; readonly repeat?: number })[];
  readonly challenges: readonly (Named & { readonly headers: readonly string[]; readonly realm: string | null; readonly readable: boolean })[];
  readonly malformed_bases: readonly (Named & { readonly base?: string; readonly setting?: string; readonly option_only?: boolean; readonly with_token?: boolean; readonly text: string; readonly code?: string; readonly hidden: readonly string[] })[];
  readonly base_settings: readonly (Named & { readonly setting: string; readonly bases: readonly string[] })[];
  /** Read by printed-objects.test.ts. */
  readonly printed_objects: readonly Named[];
  readonly printing_ways: readonly Named[];
  readonly printed_origins: readonly (Named & { readonly url: string; readonly printed: string })[];
  readonly download_tokens: readonly (Named & { readonly token: string; readonly allowed: boolean; readonly repeat?: number })[];
}
const table = JSON.parse(readFileSync(new URL('../../../tests/fixtures/redirect-rules/cases.json', import.meta.url), 'utf8')) as Table;

const at = (url: string): HttpAddress => {
  const read = parseHttpAddress(url);
  if (typeof read === 'string') throw new Error(`${url}: ${read}`);
  return read;
};

let wire: ReturnType<typeof answerRequests> | undefined;
afterEach(() => {
  wire?.restore();
  wire = undefined;
  vi.unstubAllEnvs();
});

/** `requestBuffered` of `url` against `reply`: what was sent, what was slept, and what it ended in. */
async function get(
  url: string,
  reply: (sent: Sent, n: number) => Reply,
  options: Partial<RequestOptions> = {},
): Promise<{ readonly sent: readonly Sent[]; readonly sleeps: readonly number[]; readonly body?: string; readonly status?: number; readonly error?: FetchV1Error }> {
  wire?.restore();
  wire = answerRequests(reply);
  const { sent } = wire;
  const clock = recordingClock();
  try {
    const res = await requestBuffered(url, { maxBytes: 1024, clock, ...options });
    return { sent, sleeps: clock.sleeps, body: res.body.toString('utf8'), status: res.status };
  } catch (err) {
    if (!(err instanceof FetchV1Error)) throw err;
    return { sent, sleeps: clock.sleeps, error: err };
  }
}

const BASE = 'https://a.test/v2/r/manifests/26.8';
const TOKEN = 'dl-token';
const withToken = { token: TOKEN, tokenBases: ['https://a.test/r'] };
const redirectTo = (location: string): Reply => ({ status: 302, headers: { location: [location] } });
const challenge = (...headers: readonly string[]): Reply => ({ status: 401, headers: { 'www-authenticate': headers } });
const OK: Reply = { status: 200, body: 'ok' };

describe('the shared table', () => {
  it('has the parts read here, with rows in each, and no other', () => {
    const { _comment, locations, origins, token_bases, realms, bases, tokens, challenges, download_tokens, printed_origins, malformed_bases, base_settings, printed_objects, printing_ways, ...unread } = table as Table & { readonly _comment: unknown };
    for (const part of [locations, origins, token_bases, realms, bases, tokens, challenges, download_tokens, printed_origins, malformed_bases, base_settings, printed_objects, printing_ways]) expect(part.length).toBeGreaterThan(0);
    expect(Object.keys(unread)).toEqual([]);
  });

  it.each(table.base_settings)('base_settings: $name', ({ setting, bases }) => {
    const restore = useProdV2TrustingForTests(ANY_KEY);
    try {
      vi.stubEnv('CHTYPES_ARTIFACTS_URL', setting);
      expect(configuredBases({})).toEqual(bases.length > 0 ? bases : PROD_V2_BASES);
    } finally {
      restore();
    }
  });

  it.each(table.printed_origins)('printed_origins: $name', async (row) => {
    if (typeof parseHttpAddress(row.url) === 'string') {
      // Its host is none, so nothing is asked there, and nothing of it is said.
      expect(row.printed).toBe('https://(unreadable host)');
      const { hostname } = new URL(row.url);
      for (const first of [challenge(`Bearer realm="${row.url}"`), redirectTo(row.url)]) {
        const got = await get(BASE, () => first);
        expect(got.sent).toHaveLength(1);
        expect(got.error?.message).not.toContain(hostname);
      }
      return;
    }
    expect(originText(at(row.url))).toBe(row.printed);
    const call = newCall();
    const asked = await get(BASE, (sent) => (sent.url === BASE ? challenge(`Bearer realm="${row.url}"`) : { status: 200, body: '{}' }), { call });
    expect(asked.error?.code).toBe('CHTYPES_SOURCE_UNAUTHORIZED');
    expect(call.warnings).toEqual([`chtypes: the token server at ${row.printed} sent an answer that could not be read; the request goes on without a token`]);
    const led = await get(BASE, (sent) => {
      if (sent.url === BASE) return redirectTo(row.url);
      throw Object.assign(new Error('planted'), { code: 'CERT_HAS_EXPIRED' });
    });
    expect(led.error?.message).toContain(` (after a redirect to ${row.printed})`);
  });

  it.each(table.locations)('locations: $name', async (row) => {
    const next = nextHop(at(row.from), [row.location]);
    const got = await get(row.from, (_sent, n) => (n === 1 ? redirectTo(row.location) : OK));
    if (row.to === undefined) {
      expect(typeof next).toBe('string');
      expect(got.sent.map((s) => s.url)).toEqual([at(row.from).target.toString()]);
      expect(got.error?.code).toBe('CHTYPES_SOURCE_UNREACHABLE');
      expect(got.sleeps).toEqual([]);
    } else {
      const to = at(row.to).target.toString();
      expect((next as HttpAddress).target.toString()).toBe(to);
      expect(got.sent[1]?.url).toBe(to);
      expect(got.body).toBe('ok');
    }
  });

  it.each(table.origins)('origins: $name', async (row) => {
    const [a, b] = [parseHttpAddress(row.a), parseHttpAddress(row.b)];
    // One whose host is none is never asked, so it shares an origin with nothing.
    if (typeof a === 'string' || typeof b === 'string') return expect(row.same).toBe(false);
    expect(sameOrigin(a, b)).toBe(row.same);
    expect(sameOrigin(b, a)).toBe(row.same);
  });

  it.each(table.realms)('realms: $name', async (row) => {
    expect(typeof realmAddress(at(row.from), row.realm) !== 'string').toBe(row.allowed);
    const got = await get(row.from, (sent, n) => (n === 1 ? challenge(`Bearer realm="${row.realm.replace(/["\\]/g, '\\$&')}"`) : sent.authorization === undefined ? { status: 200, body: '{"token":"anon"}' } : OK));
    if (row.allowed) {
      expect(got.sent.map((s) => s.authorization)).toEqual([undefined, undefined, 'Bearer anon']);
      expect(got.sent[1]?.url).toBe(at(row.realm).target.toString());
      expect(got.body).toBe('ok');
    } else {
      expect(got.sent).toHaveLength(1);
      expect(got.error?.code).toBe('CHTYPES_SOURCE_UNAUTHORIZED');
    }
  });

  it.each(table.bases)('bases: $name', (row) => {
    const check = (): unknown => checkBases([row.base], false);
    if (row.allowed) expect(check).not.toThrow();
    else expect(check).toThrow(expect.objectContaining({ code: 'CHTYPES_SOURCE_INCOMPATIBLE' }));
  });

  it.each(table.token_bases)('token_bases: $name', (row) => {
    const check = (): unknown => checkBases([row.base], true);
    if (row.allowed) expect(check).not.toThrow();
    else expect(check).toThrow(expect.objectContaining({ code: 'CHTYPES_SOURCE_INCOMPATIBLE' }));
  });

  it.each(table.tokens)('tokens: $name', async (row) => {
    const token = row.token.repeat(row.repeat ?? 1);
    expect(isBearerToken(token)).toBe(row.allowed);
    const got = await get(BASE, (sent, n) => (n === 1 ? challenge('Bearer realm="https://auth.test/token"') : sent.url.startsWith('https://auth.test/') ? { status: 200, body: JSON.stringify({ token }) } : OK));
    expect(got.sent.map((s) => s.authorization)).toEqual(row.allowed ? [undefined, undefined, `Bearer ${token}`] : [undefined, undefined]);
  });

  it.each(table.challenges)('challenges: $name', (row) => {
    const { params, readable } = bearerChallenge(row.headers);
    expect(readable).toBe(row.readable);
    if (row.readable) expect(params?.get('realm') ?? null).toBe(row.realm);
  });

  it.each(table.download_tokens)('download_tokens: $name', async (row) => {
    const token = row.token.repeat(row.repeat ?? 1);
    const refusal = 'chtypes: the token option holds a line break or another character that is not allowed';
    if (row.allowed) {
      expect(() => checkToken(token, 'the token option')).not.toThrow();
      const got = await get(BASE, () => OK, { token, tokenBases: ['https://a.test/r'] });
      expect(got.sent[0]?.authorization).toBe(`Bearer ${token}`);
    } else {
      expect(() => checkToken(token, 'the token option')).toThrow(expect.objectContaining({ code: 'CHTYPES_SOURCE_INCOMPATIBLE', message: refusal }));
    }
  });
});

describe('a host that a URL parser rewrites', () => {
  it.each(['https://%61.test/x', '//%61.test/x', 'https://a.test%2f/x', 'https://b.test:0443/x'])('is read as its text says, or not at all: %s', (location) => {
    const next = nextHop(at(BASE), [location]);
    if (location.includes('%')) expect(next).toBe('it is not a URL this package reads');
    else expect(next).toMatchObject({ host: 'b.test', port: 443 });
  });
});

describe('a download token', () => {
  it('names where a refused one came from, in the whole message', async () => {
    const clock = recordingClock();
    const refused = async (options: FetchV1Options): Promise<string> => listTags({ bases: ['file:///srv/r'], clock, ...options }).then(() => 'ok', (err: Error) => err.message);
    const text = 'holds a line break or another character that is not allowed';
    expect(await refused({ token: 'Zq7Marker\n' })).toBe(`chtypes: the token option ${text}`);
    vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', 'Zq7Marker\n');
    expect(await refused({ token: 'Zq7Marker\n' })).toBe(`chtypes: CHTYPES_DOWNLOAD_TOKEN ${text}`);
  });

  it('goes to the origins of the configured bases and to no other', async () => {
    for (const [url, sent] of [
      [BASE, true],
      ['https://a.test:443/v2/r/x', true],
      ['https://a.test:8443/v2/r/x', false],
      ['http://a.test/v2/r/x', false],
      ['https://b.test/v2/r/x', false],
    ] as const) {
      expect((await get(url, () => OK, withToken)).sent[0]?.authorization, url).toBe(sent ? `Bearer ${TOKEN}` : undefined);
    }
  });

  it('stays on a redirect within the origin, and never comes back once a chain has left it', async () => {
    const got = await get(BASE, (_sent, n) => [redirectTo('/two'), redirectTo('https://b.test/three'), redirectTo('https://a.test/four'), OK][n - 1]!, withToken);
    expect(got.sent.map((s) => [s.url, s.authorization])).toEqual([
      [BASE, `Bearer ${TOKEN}`],
      ['https://a.test/two', `Bearer ${TOKEN}`],
      ['https://b.test/three', undefined],
      ['https://a.test/four', undefined],
    ]);
  });

  it('is not exchanged for another when it is refused', async () => {
    const got = await get(BASE, () => challenge('Bearer realm="https://auth.test/token"'), withToken);
    expect(got.sent).toHaveLength(1);
    expect(got.error?.message).toBe(`chtypes: ${BASE} returned 401`);
  });
});

describe('a chain', () => {
  it('that fails on its own origin says nothing of a redirect', async () => {
    for (const code of ['CERT_HAS_EXPIRED', 'ERR_SSL_WRONG_VERSION_NUMBER', 'ECONNREFUSED']) {
      for (const hops of [0, 2]) {
        const { error, sent } = await get(BASE, (_s, n) => {
          if (n <= hops) return redirectTo(n === 1 ? '/other' : 'https://A.test:443/third');
          throw Object.assign(new Error('planted'), { code });
        }, { single: true });
        expect(sent).toHaveLength(hops + 1);
        expect(error?.message).toMatch(/^chtypes: GET https:\/\/a\.test\/v2\/r\/manifests\/26\.8 failed: [^()]* \(after 1 attempt\)$/);
      }
    }
  });

  it('follows five redirects and refuses the sixth, asked once', async () => {
    const hop = (last: number) => (_sent: Sent, n: number): Reply => (n > last ? OK : redirectTo(`/hop${n}`));
    expect((await get(BASE, hop(5))).sent).toHaveLength(6);
    const refused = await get(BASE, hop(6));
    expect(refused.sent).toHaveLength(6);
    expect(refused.sleeps).toEqual([]);
    expect(refused.error?.message).toBe(`chtypes: GET ${BASE}: more than 5 redirects (after 1 attempt)`);
  });

  it('starts at the first URL again on a retry, with a new count and the first credentials', async () => {
    const got = await get(BASE, (sent, n) => (n === 8 ? OK : n === 4 ? { status: 503 } : sent.url.includes('/hop') || sent.url === BASE ? redirectTo(`https://b.test/hop${n}`) : OK), withToken);
    expect(got.sleeps).toEqual([4]);
    expect(got.sent[4]).toEqual({ url: BASE, authorization: `Bearer ${TOKEN}` });
    expect(got.body).toBe('ok');
  });

  it.each([300, 304, 305, 306])('does not follow a %i', async (status) => {
    const got = await get(BASE, () => ({ status, headers: { location: ['https://a.test/x'] } }));
    expect(got.sent).toHaveLength(1);
    expect(got.status).toBe(status);
  });

  it('follows no redirect that names no place, or two', async () => {
    for (const location of [[], ['https://a.test/x', 'https://a.test/y'], ['https://a.test/x', 'https://a.test/x']]) {
      const got = await get(BASE, () => ({ status: 302, headers: { location } }));
      expect(got.sent).toHaveLength(1);
      expect(got.error?.message).toBe(`chtypes: GET ${BASE}: a redirect was not followed: it is not a URL this package reads (after 1 attempt)`);
    }
  });

  it('reads a 410 of the origin asked, and takes one from elsewhere for a status nobody expects', async () => {
    const gone = { status: 410, body: '{"errors":[{"message":"Zq7Marker"}]}' };
    const here = await get(BASE, (_s, n) => (n === 1 ? redirectTo('/x') : gone));
    expect(here.error?.code).toBe('CHTYPES_SOURCE_RETIRED');
    expect(here.error?.message).toContain(`${BASE} answered 410 Gone`);
    const there = await get(BASE, (_s, n) => (n === 1 ? redirectTo('https://b.test/x') : gone));
    expect(there).toMatchObject({ status: 410, body: '' });
  });

  it('ignores a Retry-After that is neither a whole number nor a date, and refuses one too large to hold', async () => {
    const retry = (value: string) => get(BASE, (_s, n) => (n === 1 ? { status: 503, headers: { 'retry-after': [value] } } : OK));
    expect((await retry('7')).sleeps).toEqual([7]);
    for (const value of ['-1', '+1', '1.5', '0x10', '1e1', '', 'soon', '2026-10-01', 'Thu, 32 Oct 2026']) expect((await retry(value)).sleeps, value).toEqual([4]);
    const huge = await retry('9'.repeat(400));
    expect(huge.sleeps).toEqual([]);
    expect(huge.error?.message).toContain('retry budget');
    expect(huge.error?.message).not.toContain('999');
  });
});

describe('the next page of a tag list', () => {
  it('is asked for only on the origin of the page that names it', async () => {
    const restore = useProdV2TrustingForTests(ANY_KEY);
    try {
      for (const [next, asked] of [
        ['/v2/r/tags/list?last=1', 'https://a.test/v2/r/tags/list?last=1'],
        ['https://a.test/two', 'https://a.test/two'],
        ['https://b.test/two', undefined],
        ['http://a.test/two', undefined],
        ['https://a.test:8443/two', undefined],
        ['file:///etc/passwd', undefined],
      ] as const) {
        wire?.restore();
        wire = answerRequests((_sent, n) => ({ status: 200, headers: n === 1 ? { link: [`<${next}>; rel="next"`] } : {}, body: `{"tags":["26.${n}"]}` }));
        const lines = await listTags({ bases: ['https://a.test/r'], token: TOKEN, clock: recordingClock() });
        expect(wire.sent.slice(1).map((s) => s.url), next).toEqual(asked === undefined ? [] : [asked]);
        expect(lines).toEqual(asked === undefined ? ['26.1'] : ['26.1', '26.2']);
      }
    } finally {
      restore();
    }
  });
});

describe('an anonymous token', () => {
  const REALM = 'https://auth.test/token';
  const exchange = (answer: Reply, call = newCall()) =>
    get(BASE, (sent) => (sent.url.startsWith(REALM) ? answer : sent.authorization === undefined ? challenge(`Bearer realm="${REALM}",service="s x",scope=""`) : OK), { call }).then((got) => ({ ...got, call }));
  const WARNING = 'chtypes: the token server at https://auth.test sent an answer that could not be read; the request goes on without a token';

  it('is asked for once, with the challenge\'s service and no empty scope', async () => {
    const got = await exchange({ status: 200, body: '{"token":"anon"}' });
    expect(got.sent.map((s) => s.url)).toEqual([BASE, `${REALM}?service=s+x`, BASE]);
    expect(got.call.warnings).toEqual([]);
  });

  it('is not asked for after a chain has left its origin, even back on it', async () => {
    for (const back of ['https://b.test/x', 'https://a.test/x']) {
      const got = await get(BASE, (_s, n) => (n === 1 ? redirectTo('https://b.test/y') : n === 2 ? redirectTo(back) : challenge(`Bearer realm="${REALM}"`)));
      expect(got.sent).toHaveLength(3);
      expect(got.error?.code).toBe('CHTYPES_SOURCE_UNAUTHORIZED');
    }
  });

  it('is kept for the retries of its request, and never asked for twice', async () => {
    let served = 0;
    const got = await get(BASE, (sent) => {
      if (sent.url.startsWith(REALM)) return { status: 200, body: '{"access_token":"anon"}' };
      if (sent.authorization === undefined) return challenge(`Bearer realm="${REALM}"`);
      served += 1;
      return served === 1 ? { status: 503 } : OK;
    });
    expect(got.sent.map((s) => s.authorization)).toEqual([undefined, undefined, 'Bearer anon', 'Bearer anon']);
    expect(got.sleeps).toEqual([4]);
  });

  it('that a retry finds refused is not exchanged for another', async () => {
    let served = 0;
    const got = await get(BASE, (sent) => {
      if (sent.url.startsWith(REALM)) return { status: 200, body: '{"token":"anon"}' };
      served += 1;
      return served === 2 ? { status: 503 } : challenge(`Bearer realm="${REALM}"`);
    });
    expect(got.sent.map((s) => s.url)).toEqual([BASE, REALM, BASE, BASE]);
    expect(got.error?.code).toBe('CHTYPES_SOURCE_UNAUTHORIZED');
  });

  it.each([
    ['no JSON', 'Zq7Marker'],
    ['no object', '["Zq7Marker"]'],
    ['a repeated key', '{"token":"Zq7Marker","token":"Zq7Marker"}'],
    ['a repeated key beside it', '{"token":"Zq7Marker","x":{"y":1,"\\u0079":2}}'],
    ['a null token beside another', '{"token":null,"access_token":"Zq7Marker"}'],
    ['a number', '{"token":7}'],
    ['a token that cannot be sent', '{"token":"Zq7 Marker"}'],
    ['more than its limit', `{"token":"Zq7Marker"}${' '.repeat(BUNDLE_MAX_BYTES)}`],
  ])('is not used from an answer that is %s, and one warning says so', async (_what, body) => {
    const got = await exchange({ status: 200, body });
    expect(got.sent).toHaveLength(2);
    expect(got.error?.message).toBe(`chtypes: ${BASE} returned 401; the token server's answer could not be read`);
    expect(got.call.warnings).toEqual([WARNING]);
    await exchange({ status: 200, body }, got.call);
    expect(got.call.warnings).toEqual([WARNING]);
  });

  it('is not asked for again when the realm redirects, refuses or fails, and nothing more is said', async () => {
    for (const answer of [redirectTo('https://auth.test/other'), challenge(`Bearer realm="${REALM}"`), { status: 503 }]) {
      const got = await exchange(answer);
      expect(got.sent).toHaveLength(2);
      expect(got.sleeps).toEqual([]);
      expect(got.error?.message).toBe(`chtypes: ${BASE} returned 401`);
      expect(got.call.warnings).toEqual([]);
    }
  });

  it('is not asked for when the challenge cannot be read, and the error says so', async () => {
    const got = await get(BASE, () => challenge('Bearer realm="https://auth.test/token'));
    expect(got.sent).toHaveLength(1);
    expect(got.error?.message).toBe(`chtypes: ${BASE} returned 401; the login challenge could not be read`);
  });
});

describe('a base with user information', () => {
  let tmp: string;
  let restore: () => void;
  beforeEach(async () => {
    restore = useProdV2TrustingForTests(ANY_KEY);
    tmp = await mkdtemp(path.join(os.tmpdir(), 'userinfo-'));
  });
  afterEach(async () => {
    restore();
    await rm(tmp, { recursive: true, force: true });
  });

  const BAD = 'http://Zq7Marker:Zq7Marker@127.0.0.1:1/r';
  const ENTRY_POINTS: Readonly<Record<string, (o: FetchV1Options) => Promise<unknown>>> = {
    ensure: (o) => ensure('26.8', o),
    'ensure --offline': (o) => ensure('26.8', { ...o, offline: true }),
    'ensure --frozen': (o) => ensure('26.8', { ...o, frozen: true }),
    resolveInstalled: (o) => resolveInstalled('26.8', 'linux-amd64', o),
    checkInstalled: async (o) => {
      const { error } = await checkInstalled({ signedBy: '', request: '26.8', platform: 'linux-amd64' } as Resolved, o);
      if (error !== undefined) throw error;
    },
    resolveBuilds: (o) => resolveBuilds('26.8', o),
    listTags: (o) => listTags(o),
    listInstalled: (o) => listInstalled(o),
    verifyInstalled: (o) => verifyInstalled(o),
    prune: (o) => prune(o, { keep: 1 }),
    fetchSigned: (o) => fetchSigned(o.bases!, `sha256:${'0'.repeat(64)}`, 'x', o),
  };

  it.each(Object.keys(ENTRY_POINTS))('is refused by %s before any request, and its text is not shown', async (name) => {
    wire = answerRequests(() => OK);
    for (const bases of [[BAD], ['https://a.test/r', BAD], ['file://Zq7Marker@/srv/r']]) {
      const err = await ENTRY_POINTS[name]!({ bases, cacheDir: tmp, systemDirs: [], platform: 'linux-amd64', clock: recordingClock() }).then(
        () => undefined,
        (e: unknown) => e as FetchV1Error,
      );
      expect(err?.code).toBe('CHTYPES_SOURCE_INCOMPATIBLE');
      expect(err?.message).toContain('was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead');
      expect(`${err?.stack} ${JSON.stringify({ ...err })} ${String(err?.cause)}`).not.toContain('Zq7Marker');
    }
    expect(wire.sent).toEqual([]);
  });

  const NOT_A_URL = 'chtypes: the base (not shown) is not a URL';
  const OTHER_SCHEME = 'chtypes: the base (not shown) has a scheme that is not https, http or file';
  const userInfo = (shown: string): string => `chtypes: the base ${shown} was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead`;
  /** Bases whose text a message must not repeat, and all that it says. */
  const HIDDEN: readonly (readonly [base: string, said: string])[] = [
    ['bob:Zq7Marker@reg.test/r?next=https://x.test/Qx9Query', userInfo('(not shown)')],
    ['bob:Zq7Marker@reg.test/r#https://x.test/Qx9Query', userInfo('(not shown)')],
    ['bob:Zq7Marker@reg.test/r/https://x.test/y', userInfo('(not shown)')],
    ['reg.test/r?next=https://x.test/Qx9Query', NOT_A_URL],
    ['bob:Zq7Marker@reg.test', userInfo('(not shown)')],
    ['//bob:Zq7Marker@reg.test/r', NOT_A_URL],
    ['http:/bob:Zq7Marker@reg.test/r', NOT_A_URL],
    ['https:bob:Zq7Marker@reg.test/r', userInfo('(not shown)')],
    ['HTTPS:\\\\bob:Zq7Marker@reg.test/r', userInfo('(not shown)')],
    [' https://bob:Zq7Marker@reg.test/r', NOT_A_URL],
    ['Zq7Marker/r', NOT_A_URL],
    ['HTTPS://bob:Zq7Marker@reg.test/r?q=Qx9Query', userInfo('https://reg.test/r')],
    ['https://bob:Zq7@Marker@reg.test?q=Qx9Query', userInfo('https://reg.test')],
    ['ftp://bob:Zq7Marker@reg.test/r', OTHER_SCHEME],
    ['Zq7Marker://reg.test/r', OTHER_SCHEME],
    ['https:///Zq7Marker?q=Qx9Query', 'chtypes: the base https://(unreadable host) names no host'],
    ['ftp:///Zq7Marker', OTHER_SCHEME],
    ...['https://', 'https:///r', 'https://?Qx9Query', 'https://#Qx9Query', 'https://:443/r', 'https://:/r'].map((base) => [base, 'chtypes: the base https://(unreadable host) names no host'] as const),
  ];
  const opened = (o: FetchV1Options) => Registry.open({ fetch: { ...o, trustedKeys: undefined }, autofetch: true });
  const PUBLIC_CALLS = {
    ...ENTRY_POINTS,
    cacheRoot: async (o: FetchV1Options) => cacheRoot({ ...o, trustedKeys: undefined }),
    searchDirs: async (o: FetchV1Options) => searchDirs({ ...o, trustedKeys: undefined }),
    'Registry.for': (o: FetchV1Options) => opened(o).then((r) => r.for('26.8')),
    'Registry.fetch': (o: FetchV1Options) => opened(o).then((r) => r.fetch('26.8')),
    'Registry.installed': (o: FetchV1Options) => opened(o).then((r) => r.installed()),
    'Registry.open with preload': (o: FetchV1Options) => Registry.open({ fetch: { ...o, trustedKeys: undefined }, preload: ['26.8'] }),
  };

  it.each(Object.entries(PUBLIC_CALLS))('is named by its scheme, host and path alone, or not at all when it is no URL: %s', async (_name, call) => {
    wire = answerRequests(() => OK);
    for (const [base, said] of HIDDEN) {
      for (const bases of [[base], ['https://a.test/r', base]]) {
        const err = await call({ bases, cacheDir: tmp, systemDirs: [] }).then(
          () => undefined,
          (e: unknown) => e as FetchV1Error,
        );
        expect({ code: err?.code, message: err?.message }).toEqual({ code: 'CHTYPES_SOURCE_INCOMPATIBLE', message: said });
        expect(`${err?.stack} ${JSON.stringify({ ...err })} ${String(err?.cause)}`).not.toMatch(/Zq7|Marker|Qx9Query/);
      }
    }
    expect(wire.sent).toEqual([]);
  });

  it('is named so on the command line, for a base of the variable', async () => {
    wire = answerRequests(() => OK);
    vi.stubEnv('CHTYPES_CACHE', tmp);
    vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', '');
    // A comma in a password makes several bases of one, and the part between two of them is no URL.
    for (const [base, said] of [...HIDDEN.filter(([b]) => !b.startsWith(' ')), ['https://bob:1,Zq7Marker,2@reg.test/r', NOT_A_URL]] as const) {
      vi.stubEnv('CHTYPES_ARTIFACTS_URL', base);
      for (const argv of [['fetch', '26.8'], ['fetch', '--all'], ['resolve', '26.8'], ['resolve', '--json', '26.8'], ['list']]) {
        let out = '';
        let err = '';
        const code = await runCli(argv, { stdout: (t) => (out += t), stderr: (t) => (err += t) });
        expect(code, argv.join(' ')).not.toBe(0);
        expect(out).toBe('');
        expect(err).toContain(`${said} [CHTYPES_SOURCE_INCOMPATIBLE]\n`);
        expect(err).not.toMatch(/Zq7|Marker|Qx9Query/);
      }
    }
    expect(wire.sent).toEqual([]);
  });

  it('is not shown on the command line by a command that asks no base, whatever it makes of it', async () => {
    wire = answerRequests(() => OK);
    vi.stubEnv('CHTYPES_CACHE', tmp);
    for (const [base] of HIDDEN) {
      vi.stubEnv('CHTYPES_ARTIFACTS_URL', base);
      for (const argv of [['list', '--offline'], ['verify'], ['prune'], ['where'], ['where', '--all']]) {
        let said = '';
        await runCli(argv, { stdout: (t) => (said += t), stderr: (t) => (said += t) });
        expect(said).not.toMatch(/Zq7|Marker|Qx9Query/);
      }
    }
    expect(wire.sent).toEqual([]);
  });

  it('is refused after a token of another form, which every call names first', async () => {
    wire = answerRequests(() => OK);
    for (const call of Object.values(PUBLIC_CALLS)) {
      for (const [base] of HIDDEN) await expect(call({ bases: [base], cacheDir: tmp, systemDirs: [], token: 'Zq7 Marker' })).rejects.toThrow(/^chtypes: the token option holds a line break or another character that is not allowed$/);
    }
    expect(wire.sent).toEqual([]);
  });

  it('is refused for what a base is before the token is weighed against any of them', async () => {
    wire = answerRequests(() => OK);
    for (const [setting, said] of [
      ['http://bob:111,222@reg.test/r', userInfo('(not shown)')],
      ['http://bob:111,222,333@reg.test/r', NOT_A_URL],
      ['http://a.test/r,https://', 'chtypes: the base https://(unreadable host) names no host'],
      ['http://a.test/r', 'chtypes: CHTYPES_DOWNLOAD_TOKEN is set, and it is sent only over https or over http to loopback, not to the base http://a.test/r'],
    ] as const) {
      vi.stubEnv('CHTYPES_ARTIFACTS_URL', setting);
      for (const call of [ENTRY_POINTS['ensure']!, ENTRY_POINTS['resolveBuilds']!, ENTRY_POINTS['listTags']!]) {
        await expect(call({ cacheDir: tmp, systemDirs: [], platform: 'linux-amd64', token: 'Zq7Token' })).rejects.toMatchObject({ code: 'CHTYPES_SOURCE_INCOMPATIBLE', message: said });
      }
    }
    expect(wire.sent).toEqual([]);
  });

  it('is named by the place it has among the bases, before one that is malformed in another way, and that before the token', () => {
    const [user, none, scheme, host, bad, bare] = ['https://bob:Zq7Marker@reg.test/r', 'reg.test/r', 'ftp://reg.test/r', 'https:///r', 'https://reg.test/R', 'http://reg.test/r'];
    const said: readonly (readonly [readonly string[], string])[] = [
      [[bare, bad, user, none, scheme, host], userInfo('https://reg.test/r')],
      [[bare, bad, none, user, scheme, host], NOT_A_URL],
      [[bare, bad, scheme, host, none, user], OTHER_SCHEME],
      [[bare, bad, host, scheme, none, user], 'chtypes: the base https://(unreadable host) names no host'],
      [[bare, bad], 'chtypes: the base (not shown) is malformed'],
      [[bare], 'chtypes: CHTYPES_DOWNLOAD_TOKEN is set, and it is sent only over https or over http to loopback, not to the base http://reg.test/r'],
    ];
    for (const [bases, message] of said) expect(() => checkBases(bases, true)).toThrow(expect.objectContaining({ code: 'CHTYPES_SOURCE_INCOMPATIBLE', message }));
  });

  it('is told from one with an "@" further on, which is malformed for another reason', () => {
    for (const base of ['https://reg.test/r@x', 'https://reg.test?u=a:b@x', 'https://reg.test#a:b@x']) expect(() => checkBases([base], false)).toThrow(/^chtypes: the base \(not shown\) is malformed$/);
  });

  it.each(table.malformed_bases)('malformed_bases: $name', async (row) => {
    wire = answerRequests(() => OK);
    vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', '');
    const o: FetchV1Options = { cacheDir: tmp, systemDirs: [], platform: 'linux-amd64', clock: recordingClock(), ...(row.with_token === true ? { token: 'Zq7Token' } : {}) };
    const refused = async (call: Promise<unknown>): Promise<void> => {
      const err = await call.then(
        () => undefined,
        (e: unknown) => e as FetchV1Error,
      );
      expect(err).toBeInstanceOf(FetchV1Error);
      // A row without a code is refused where the base would be asked, and says more.
      if (row.code !== undefined) expect({ code: err?.code, message: err?.message }).toEqual({ code: row.code, message: `chtypes: ${row.text}` });
      else expect(err?.message).toContain(row.text);
      for (const hidden of row.hidden) expect(`${err?.stack} ${JSON.stringify({ ...err })} ${String(err?.cause)}`).not.toContain(hidden);
    };
    for (const call of ['ensure', 'ensure --offline', 'resolveBuilds', 'listTags'].filter((name) => row.code !== undefined || name !== 'ensure --offline').map((name) => ENTRY_POINTS[name]!)) {
      if (row.base !== undefined) await refused(call({ ...o, bases: [row.base] }));
      if (row.base !== undefined && row.code !== undefined) await refused(call({ ...o, bases: ['https://a.test/r', row.base] }));
      if (row.option_only === true) continue;
      vi.stubEnv('CHTYPES_ARTIFACTS_URL', row.setting ?? row.base);
      await refused(call(o));
    }
    expect(wire.sent).toEqual([]);
  });

  it.each(HIDDEN.filter(([base]) => !/^https?:\/\//i.test(base)))('is shown nowhere else either: %j', (base) => {
    expect(printableUrl(base)).toBe('(not shown)');
  });

  it.each([
    ['https://u:p@a.test:8443/r?q=Zq7Marker#f', 'https://a.test:8443/r'],
    ['http://a@b@c.test/r', 'http://c.test/r'],
    ['http://[::1]:5000/r', 'http://[::1]:5000/r'],
    ['file:///srv/a?b#c', 'file:///srv/a?b#c'],
    ['https://a.test/\u001b[31m', 'https://a.test/(unreadable path)'],
    ['https://a\u0007.test/r', 'https://(unreadable host)'],
  ])('is shown without it: %j', (url, shown) => {
    expect(printableUrl(url)).toBe(shown);
    expect(printableUrl(shown)).toBe(shown);
  });
});
