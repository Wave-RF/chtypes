/**
 * Where a request may go (`docs/guides/fetch-v1.md` §2, "Redirects and
 * credentials"): one place reads every URL that is not this package's own, a
 * `Location`, a Bearer challenge's realm and a configured base. Each is decided
 * on its text first; `URL` reads it only afterwards, and one whose host or port
 * it reads differently is refused, because `URL` rewrites several spellings of a
 * host into another. `tests/fixtures/redirect-rules/cases.json` is the table
 * every binding answers alike.
 */

import { isIPv4 } from 'node:net';
import { type AddressFault, lowerAscii, portOf, readAddress, readAuthority, type RegistryAddress } from './checked.js';
import { ANONYMOUS_TOKEN_MAX_BYTES, ENV_TOKEN_NAME } from './constants.gen.js';
import { SourceIncompatibleError } from './errors.js';

/** An http or https URL whose text was read and accepted. */
export interface HttpAddress {
  /** What is requested; it has no user information and no fragment. */
  readonly target: URL;
  readonly scheme: 'http' | 'https';
  /** The host as its text names it, in lower case, an IPv6 address in its brackets. */
  readonly host: string;
  /** The host as its text writes it, for a message. */
  readonly written: string;
  readonly port: number;
}

/** Why a URL is not used. It never holds any part of the URL. */
export type Refusal =
  | 'it names a scheme other than http and https'
  | 'it is not a URL this package reads'
  | 'it leads from https to http'
  | 'the request was not made over https, nor over http to loopback';

const SCHEME: Refusal = 'it names a scheme other than http and https';
const UNPARSABLE: Refusal = 'it is not a URL this package reads';
const DOWNGRADE: Refusal = 'it leads from https to http';
const NO_EXCHANGE: Refusal = 'the request was not made over https, nor over http to loopback';

const SCHEME_PREFIX = /^[A-Za-z][A-Za-z0-9+.-]*:/;
/** What a URL sent in a header can have: printable ASCII, no space, and no backslash, which some parsers read as a slash. */
const URL_TEXT = /^[\x21-\x5b\x5d-\x7e]+$/;

function defaultPort(scheme: 'http' | 'https'): number {
  return scheme === 'https' ? 443 : 80;
}

/** Reads a whole http or https URL, one of this package's own or one a server sent: its host and its port are judged alike in both. */
export function parseHttpAddress(text: string): HttpAddress | Refusal {
  if (!URL_TEXT.test(text)) return UNPARSABLE;
  const prefix = SCHEME_PREFIX.exec(text)?.[0];
  if (prefix === undefined) return UNPARSABLE;
  const scheme = lowerAscii(prefix).slice(0, -1);
  const rest = text.slice(prefix.length);
  if (!rest.startsWith('//') || (scheme !== 'http' && scheme !== 'https')) return SCHEME;
  const authority = readAuthority(/^[^/?#]*/.exec(rest.slice(2))![0]);
  if (authority === undefined) return UNPARSABLE;
  const port = authority.port === undefined ? defaultPort(scheme) : portOf(authority.port);
  if (port === undefined) return UNPARSABLE;
  let target: URL;
  try {
    target = new URL(text);
  } catch {
    return UNPARSABLE;
  }
  target.hash = '';
  return { target, scheme, host: lowerAscii(authority.host), written: authority.host, port };
}

/** Where a `Location` sent by `from` leads, or why it is not followed. `locations` is every such field of the answer: none and several name no place to go. */
export function nextHop(from: HttpAddress, locations: readonly string[]): HttpAddress | Refusal {
  const location = locations.length === 1 ? locations[0]! : '';
  if (!URL_TEXT.test(location)) return UNPARSABLE;
  let next: HttpAddress | Refusal;
  if (SCHEME_PREFIX.test(location)) next = parseHttpAddress(location);
  else if (location.startsWith('//')) next = parseHttpAddress(`${from.scheme}:${location}`);
  else {
    // A colon in the first segment of a relative path is no scheme.
    const relative = /^[/?#]/.test(location) ? location : `./${location}`;
    let target: URL;
    try {
      target = new URL(relative, from.target);
    } catch {
      return UNPARSABLE;
    }
    if (target.origin !== from.target.origin) return UNPARSABLE;
    target.hash = '';
    next = { ...from, target };
  }
  if (typeof next === 'string') return next;
  return from.scheme === 'https' && next.scheme !== 'https' ? DOWNGRADE : next;
}

/**
 * The token endpoint a Bearer challenge from `from` names, or why it is not
 * asked: a token is exchanged only for a request made over https or over http to
 * loopback, and only at an https realm, which for loopback http may also be a
 * loopback http one.
 */
export function realmAddress(from: HttpAddress, realm: string): HttpAddress | Refusal {
  if (!mayExchange(from)) return NO_EXCHANGE;
  const read = parseHttpAddress(realm);
  if (typeof read === 'string') return read;
  return read.scheme === 'https' || (from.scheme === 'http' && isLoopback(read)) ? read : DOWNGRADE;
}

/** Whether a 401 from `at` may be answered with a token at all. */
export function mayExchange(at: HttpAddress): boolean {
  return at.scheme === 'https' || isLoopback(at);
}

/** Whether two addresses share a scheme, a host and a port: the host without ASCII case and with no other folding. */
export function sameOrigin(a: HttpAddress, b: HttpAddress): boolean {
  return a.scheme === b.scheme && a.host === b.host && a.port === b.port;
}

/** Where a redirect led or what a realm names, as a message shows it: a scheme and a host, as it was written, with its port. A host over `HOST_SHOWN_MAX` is not shown. */
export function originText(at: HttpAddress): string {
  if (printableHost(at) === undefined) return `${at.scheme}://(unreadable host)`;
  return `${at.scheme}://${at.written}${at.port === defaultPort(at.scheme) ? '' : `:${at.port}`}`;
}

/** Whether `at`'s text names loopback: localhost in any case, four decimal numbers without leading zeros in 127.0.0.0/8, or `[::1]`. No other spelling is loopback here. */
export function isLoopback(at: Pick<HttpAddress, 'host'>): boolean {
  return at.host === 'localhost' || at.host === '[::1]' || (isIPv4(at.host) && at.host.startsWith('127.'));
}

/** Whether a base may have the scheme `scheme`, given in lowercase. */
function isBaseScheme(scheme: string): boolean {
  return scheme === 'https' || scheme === 'http' || scheme === 'file';
}

/** What a message says of a base that is no registry address, and what it shows of it. */
function refusal(base: string, fault: AddressFault): SourceIncompatibleError {
  const why = {
    'another scheme': 'has a scheme that is not https, http or file',
    'user information': `was given with user information, which is not accepted; set ${ENV_TOKEN_NAME} instead`,
    'no URL': 'is not a URL',
    'no host': 'names no host',
    malformed: 'is malformed',
  }[fault];
  return new SourceIncompatibleError(`chtypes: the base ${fault === 'malformed' ? '(not shown)' : printableUrl(base)} ${why}`);
}

/**
 * Reads the configured bases of a call, or refuses them before anything is sent to
 * any, and in calls that send nothing (guide §2, rules 8 and 9, and §3, "A
 * registry address"). The message never holds the user information or the token,
 * nor any part of a base that is no URL, has another scheme or is malformed: a
 * password with a comma or a slash makes such bases, and nobody knows which part
 * is one. So a base that is plainly not meant as one, or holds a password, is
 * named before one that is malformed in any other way, and what each base is comes
 * before the token is weighed against any.
 */
export function checkBases(bases: readonly string[], withToken: boolean): readonly RegistryAddress[] {
  const read: RegistryAddress[] = [];
  let malformed: SourceIncompatibleError | undefined;
  for (const base of bases) {
    const address = readAddress(base);
    if (address === 'malformed') malformed ??= refusal(base, address);
    else if (typeof address === 'string') throw refusal(base, address);
    else read.push(address);
  }
  if (malformed !== undefined) throw malformed;
  const bare = withToken ? read.find((address) => !takesToken(address)) : undefined;
  if (bare !== undefined) {
    throw new SourceIncompatibleError(`chtypes: ${ENV_TOKEN_NAME} is set, and it is sent only over https or over http to loopback, not to the base ${printableUrl(bare.address)}`);
  }
  return read;
}

/** Whether a call with a download token may ask `base`: every scheme but plain http to a host that is not loopback. */
function takesToken({ address }: RegistryAddress): boolean {
  const authority = /^http:\/\/([^/]*)/.exec(address)?.[1];
  return authority === undefined || isLoopback({ host: lowerAscii(readAuthority(authority)?.host ?? '') });
}

/** What a Bearer credential looks like (RFC 6750 §2.1). `$` ends the text here, never a line of it. */
const BEARER_TOKEN = /^[A-Za-z0-9._~+/-]+=*$/;

/**
 * Refuses a configured download token that cannot be sent as it is, for every
 * call, whatever its bases are. `setting` is where it came from; `''` is no
 * token. The message holds neither the token nor its length.
 */
export function checkToken(token: string, setting: string): void {
  if (token === '' || BEARER_TOKEN.test(token)) return;
  throw new SourceIncompatibleError(`chtypes: ${setting} holds a line break or another character that is not allowed`);
}

/** Whether a realm's answer is a token to send. */
export function isBearerToken(token: string): boolean {
  return token.length <= ANONYMOUS_TOKEN_MAX_BYTES && BEARER_TOKEN.test(token);
}

/** The longest host a message names. */
const HOST_SHOWN_MAX = 255;

/** `at`'s host as a message may name it, as it was written and without the brackets of an IPv6 address; `undefined` when it is too long for one. */
export function printableHost(at: Pick<HttpAddress, 'written'>): string | undefined {
  const host = at.written.replace(/^\[|\]$/g, '');
  return host.length <= HOST_SHOWN_MAX ? host : undefined;
}

/**
 * A URL the client started from as a message shows it: its scheme, its host with
 * the port, and its path, never user information, a query or a fragment (which a
 * file URL does not have: those characters are its path's). A host or a path that
 * is no text to print is not shown at all, and nothing is shown of a text that
 * does not start with one of the three schemes of a base. What it returns is
 * printed as itself again.
 */
export function printableUrl(text: string): string {
  const m = /^([A-Za-z][A-Za-z0-9+.-]*):\/\/([\s\S]*)$/.exec(text);
  if (m === null || !isBaseScheme(lowerAscii(m[1]!))) return '(not shown)';
  const scheme = lowerAscii(m[1]!);
  const isFile = scheme === 'file';
  const rest = isFile ? m[2]! : /^[^?#]*/.exec(m[2]!)![0];
  const slash = rest.indexOf('/');
  const named = slash < 0 ? rest : rest.slice(0, slash);
  const path = slash < 0 ? '' : rest.slice(slash);
  const authority = named.slice(named.lastIndexOf('@') + 1);
  const read = readAuthority(authority);
  const hostShown = read !== undefined && printableHost({ written: read.host }) !== undefined && (read.port === undefined || portOf(read.port) !== undefined);
  if (!hostShown && !(isFile && authority === '')) return `${scheme}://(unreadable host)`;
  return `${scheme}://${authority}${/^[\p{L}\p{M}\p{N}\p{P}\p{S} ]*$/u.test(path) ? path : '/(unreadable path)'}`;
}
