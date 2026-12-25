/**
 * What a name must look like before it becomes part of a request or of a path
 * (`docs/guides/fetch-v1.md` §3, "Checked names"): one function for each kind.
 * A text is judged whole and as it stands: nothing is trimmed, decoded or put in
 * lower case to make it fit. `tests/fixtures/checked-names/cases.json` lists
 * names of each kind, which every binding judges alike. `redirect.ts`, which
 * also has the words of a refusal, is the one reader of an address.
 */

import { isIPv6 } from 'node:net';
import { SPELLING_REFUSE_HINT_REGEX } from './constants.gen.js';
import { isDigest, lengthAndHash } from './printed.js';
import { isPlatformKey, type PlatformKey } from './types.js';

/**
 * A version, a platform or a digest that the caller asked for and that no call
 * takes (guide §3): the caller's misuse, never a fetch error, so it has no
 * shared code and the `chtypes` command exits with the usage status for it.
 */
export class SpellingRefusedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = new.target.name;
  }
}

/** What a refusal shows of a name the caller gave, in a call or in a lock: the name in quotes, or of one that is no short line of text its length and hash. */
export function printGivenName(name: unknown): string {
  if (typeof name !== 'string') return `a ${typeof name}`;
  return /^[\x20-\x7e]{0,128}$/.test(name) ? JSON.stringify(name) : lengthAndHash(name);
}

const TAG = /^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/;
const PLATFORM = /^(?=.{1,64}$)[a-z0-9_]+(-[a-z0-9_]+){1,3}$/;
const REPOSITORY = /^[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*(\/[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*)*$/;

/** Whether `text` is a version or a tag: an OCI tag. */
export function isTag(text: string): boolean {
  return TAG.test(text);
}

/** Whether `text` has the form of a platform's name, whether or not this SDK knows the platform. */
export function isPlatformName(text: string): boolean {
  return PLATFORM.test(text);
}

/** Whether `text` is an OCI repository name. */
export function isRepositoryName(text: string): boolean {
  return REPOSITORY.test(text);
}

/**
 * Refuses a version the caller asked for that is no tag, and the two documented
 * mistakes, which are tags: a `v` prefix and a `-lts`/`-stable` suffix (guide
 * §3). A tag that names no version is not refused: its lookup answers for it.
 */
export function checkSpelling(spelling: string): void {
  if (typeof spelling === 'string' && new RegExp(SPELLING_REFUSE_HINT_REGEX).test(spelling)) {
    throw new SpellingRefusedError(
      `chtypes: ${printGivenName(spelling)} is not a v1 version spelling (no "v" prefix, no "-lts"/"-stable" suffix); ` +
        'use the bare version, e.g. "26.8" or "26.8.15.10"',
    );
  }
  if (typeof spelling !== 'string' || !isTag(spelling)) {
    throw new SpellingRefusedError(`chtypes: ${printGivenName(spelling)} is not a version: use one such as "26.8" or "26.8.15.10"`);
  }
}

/** Refuses a platform the caller asked for that is not one this SDK knows. */
export function checkPlatform(platform: string): asserts platform is PlatformKey {
  if (typeof platform !== 'string' || !isPlatformName(platform) || !isPlatformKey(platform)) {
    throw new SpellingRefusedError(`chtypes: ${printGivenName(platform)} is not a platform this SDK knows`);
  }
}

/** Refuses a reference of a signed fetch that is no digest: a tag is none. */
export function checkReference(ref: string): void {
  if (typeof ref !== 'string' || !isDigest(ref)) {
    throw new SpellingRefusedError(`chtypes: a signed fetch takes a digest, sha256: and 64 hexadecimal digits in lower case, not ${printGivenName(ref)}`);
  }
}

// ------------------------------------------------------------------- a host

const NAME = /^[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?(\.[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?)*$/;
/** A name whose last label is one of these is an IPv4 address to some readers, so it has to be one for all of them. */
const LAST_LABEL_NUMBER = /(^|\.)([0-9]+|0[xX][0-9A-Fa-f]*)$/;
const IPV4 = /^(0|[1-9][0-9]?|1[0-9][0-9]|2[0-4][0-9]|25[0-5])(\.(0|[1-9][0-9]?|1[0-9][0-9]|2[0-4][0-9]|25[0-5])){3}$/;

/** `text` with its ASCII capitals in lower case, and nothing else folded. */
export function lowerAscii(text: string): string {
  return text.replace(/[A-Z]/g, (c) => c.toLowerCase());
}

/** Whether `URL` takes `host` for the host it names. Node 22's refuses an `xn--` label that stands for no name, and every one shortens an IPv6 address. */
function urlReads(host: string): boolean {
  let read: string;
  try {
    read = new URL(`http://${host}/`).hostname;
  } catch {
    return false;
  }
  return host.startsWith('[') ? read.startsWith('[') : read === lowerAscii(host);
}

/**
 * Whether `text` is a host: a name, an IPv4 address in its one form, or an IPv6
 * address in brackets. The one judge of a host, for a configured address, for
 * where a redirect leads and for a realm.
 */
export function isHost(text: string): boolean {
  if (text.startsWith('[')) return /^\[[0-9A-Fa-f:]+\]$/.test(text) && isIPv6(text.slice(1, -1)) && urlReads(text);
  if (!NAME.test(text) || (LAST_LABEL_NUMBER.test(text) && !IPV4.test(text))) return false;
  return urlReads(text);
}

/** The port `text` names, one to five digits from 1 to 65535, else `undefined`. The one judge of a port. */
export function portOf(text: string): number | undefined {
  const port = /^[0-9]{1,5}$/.test(text) ? Number(text) : 0;
  return port >= 1 && port <= 65535 ? port : undefined;
}

/** What stands between a URL's `//` and its path: a host as it is written, and the text after the `:` behind it, `undefined` without one. */
export interface Authority {
  readonly host: string;
  readonly port: string | undefined;
}

/** Reads an authority, or answers `undefined` when its host is none. Outside brackets the host ends at the first `:`. The port is not judged. */
export function readAuthority(text: string): Authority | undefined {
  const end = text.startsWith('[') ? text.indexOf(']') + 1 : /^[^:]*/.exec(text)![0].length;
  const host = text.slice(0, end);
  const rest = text.slice(end);
  if ((rest !== '' && !rest.startsWith(':')) || rest.indexOf(':', 1) > 0 || !isHost(host)) return undefined;
  return { host, port: rest === '' ? undefined : rest.slice(1) };
}

// ---------------------------------------------------------------- an address

/** A registry address that was let through: the text every later step uses, its scheme in lower case and without a `/` at its end, and whether its port can be used at all. */
export interface RegistryAddress {
  readonly address: string;
  /** `false` for a port that no connection can be made to: the address is asked nothing, as one that refuses the connection. */
  readonly portUsable: boolean;
}

/** Why a text is no registry address: the first thing wrong with it. */
export type AddressFault = 'no URL' | 'another scheme' | 'user information' | 'no host' | 'malformed';

/** How a registry address begins. A `://` further on, in a path or a query, makes no URL of it. */
const ADDRESS_SCHEME = /^([A-Za-z][A-Za-z0-9+.-]*):\/\//;
/** The characters an http or https address has anywhere: printable ASCII without a space, `%`, `\`, `?` and `#`. */
const ADDRESS_TEXT = /^[!"$&-;=<>@-[\]-~]*$/;

/** Reads a configured registry address, or says what is wrong with it first. */
export function readAddress(text: string): RegistryAddress | AddressFault {
  const start = ADDRESS_SCHEME.exec(text);
  const scheme = lowerAscii(start?.[1] ?? '');
  if (start !== null && scheme !== 'https' && scheme !== 'http' && scheme !== 'file') return 'another scheme';
  const rest = text.slice(start?.[0].length ?? 0);
  const authority = /^[^/?#]*/.exec(rest)![0];
  if (authority.includes('@')) return 'user information';
  if (start === null) return 'no URL';
  const path = rest.slice(authority.length).replace(/\/+$/, '');
  if (scheme === 'file') return authority === '' && isFolderPath(path) ? { address: `file://${path}`, portUsable: true } : 'malformed';
  if (/^(:[0-9]*)?$/.test(authority)) return 'no host';
  if (!ADDRESS_TEXT.test(rest)) return 'malformed';
  const read = readAuthority(authority);
  if (read === undefined) return 'malformed';
  const address = `${scheme}://${authority}${path}`;
  if (read.port !== undefined && portOf(read.port) === undefined) return { address, portUsable: false };
  return path.startsWith('/') && isRepositoryName(path.slice(1)) ? { address, portUsable: true } : 'malformed';
}

/** Whether `text` is the absolute path of a folder as a `file://` address writes it. Its `%XX` octets are decoded once, and it is what they give that must be a path. */
function isFolderPath(text: string): boolean {
  if (!text.startsWith('/') || /[?#\\]|%2f/i.test(text)) return false;
  let path: string;
  try {
    path = decodeURIComponent(text);
    encodeURIComponent(path); // half of a pair is no text
  } catch {
    return false;
  }
  return ![...path].some((c) => c < ' ' || c === '\u007f' || c === '\\') && !path.split('/').some((part) => part === '.' || part === '..');
}
