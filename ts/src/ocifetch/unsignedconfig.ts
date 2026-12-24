/**
 * The config blob as the metadata source when a build is installed unsigned
 * (`CHTYPES_ALLOW_UNSIGNED`): the OCI **config** of the platform manifest
 * (`layout-v2.md` §4.1) carries the same fields as the signed predicate. Under
 * allow-unsigned it stands in for the predicate on every path (a fetch,
 * `--frozen`, a lock-following fetch and `resolve`), and is read and checked
 * against the request as a signed predicate is, before the layer is requested.
 *
 * Nothing here falls back: a config the manifest does not name, one that is
 * unreadable, or one over the manifest's own byte cap, is
 * `CHTYPES_ARTIFACT_CORRUPT`; a config the registry does not
 * serve is the transport's own refusal (unreachable, or retired for a 410).
 */

import { createHash } from 'node:crypto';
import { field, type Json, parseJsonValue } from '../json.js';
import { activeChannel } from './channel.js';
import { MANIFEST_MAX_BYTES, MEDIA_TYPE_EMPTY_CONFIG, SPELLING_REGEX } from './constants.gen.js';
import { parseJsonNoDuplicates, versionWithinRequest } from './dsse.js';
import { ArtifactCorruptError } from './errors.js';
import type { RequestOptions } from './http.js';
import { type Descriptor, fetchBlobBytesByDigest } from './oci.js';
import type { ArtifactPredicate, PlatformKey } from './types.js';
import { platformInfo } from './types.js';

/** What a refusal calls the config blob. */
export const WHAT_CONFIG = 'config blob';
/** What a refusal calls a signed statement's predicate. */
export const WHAT_SIGNED = 'signed predicate';

const BARE_VALUE = /^[A-Za-z0-9._+-]{0,64}$/;

/**
 * A server-supplied value as a refusal prints it: bare when it is at most 64
 * characters, all from `[A-Za-z0-9._+-]`, otherwise its UTF-8 byte length and
 * the first 16 hex digits of its sha256, so a value can never carry a control
 * sequence or an unbounded run into a message.
 */
export function printServerValue(text: string): string {
  if (BARE_VALUE.test(text)) return text;
  const bytes = Buffer.from(text, 'utf8');
  return `(${bytes.length} bytes, sha256 ${createHash('sha256').update(bytes).digest('hex').slice(0, 16)})`;
}

function compactJson(value: Json): string {
  try {
    return JSON.stringify(parseJsonNoDuplicates(value.raw));
  } catch {
    return value.raw.toString('utf8');
  }
}

/** `printServerValue` of a parsed JSON value: a string's contents, any other value as compact JSON, `null` when absent. */
export function printJsonValue(value: Json | undefined): string {
  if (value === undefined) return 'null';
  switch (value.kind) {
    case 'string':
      return printServerValue(value.bytes.toString('utf8'));
    case 'array':
    case 'object':
      return printServerValue(compactJson(value));
    default:
      return printServerValue(value.raw.toString('utf8'));
  }
}

function isJsonInteger(value: Json | undefined): value is Json {
  return value !== undefined && value.kind === 'number' && /^-?(0|[1-9][0-9]*)$/.test(value.raw.toString('utf8'));
}

function isNonNegativeSafeInteger(value: Json | undefined): boolean {
  if (!isJsonInteger(value)) return false;
  const text = value.raw.toString('utf8');
  return !text.startsWith('-') && Number.isSafeInteger(Number(text));
}

function stringValue(value: Json | undefined): string | undefined {
  return value !== undefined && value.kind === 'string' ? value.bytes.toString('utf8') : undefined;
}

function assertNoDuplicateKeys(value: Json): void {
  if (value.kind === 'array') {
    for (const item of value.items) assertNoDuplicateKeys(item);
    return;
  }
  if (value.kind !== 'object') return;
  const seen = new Set<string>();
  for (let i = 0; i < value.keys.length; i++) {
    const key = value.keys[i]!.toString('utf8');
    if (seen.has(key)) {
      throw new ArtifactCorruptError(`${WHAT_CONFIG} is not valid JSON: duplicate key ${printServerValue(key)}`);
    }
    seen.add(key);
    assertNoDuplicateKeys(value.items[i]!);
  }
}

/**
 * The shared field check of a predicate or a config blob, in the order every
 * binding runs it: `abi`, the platform, the version within the request, the
 * string fields, then `library_bytes`. Every failure is `CHTYPES_ARTIFACT_CORRUPT`.
 * `abi` must be a JSON integer and `library_bytes` a non-negative one.
 */
export function checkPredicateFields(
  doc: Json,
  platform: PlatformKey,
  request: string,
  what: string,
): void {
  const info = platformInfo(platform);
  const want = activeChannel().abi;
  const abi = field(doc, 'abi');
  if (!isJsonInteger(abi)) {
    throw new ArtifactCorruptError(`${what} abi is not an integer`);
  }
  if (Number(abi.raw.toString('utf8')) !== want) {
    throw new ArtifactCorruptError(`${what} abi=${printJsonValue(abi)}, want ${want}`);
  }
  const os = field(doc, 'os');
  const arch = field(doc, 'arch');
  if (stringValue(os) !== info.os || stringValue(arch) !== info.architecture) {
    throw new ArtifactCorruptError(`${what} platform ${printJsonValue(os)}-${printJsonValue(arch)} disagreed with requested ${platform}`);
  }
  const version = field(doc, 'clickhouse_version');
  const versionText = stringValue(version);
  if (versionText === undefined || (new RegExp(SPELLING_REGEX).test(request) && !versionWithinRequest(versionText, request))) {
    throw new ArtifactCorruptError(`${what} version ${printJsonValue(version)} does not lie within requested ${printServerValue(request)}`);
  }
  checkPredicateMembers(doc, what);
}

/** The string members and `library_bytes` of a predicate or a config blob. */
function checkPredicateMembers(doc: Json, what: string): void {
  for (const name of ['build', 'library', 'library_sha256']) {
    const text = stringValue(field(doc, name));
    if (text === undefined || text === '') {
      throw new ArtifactCorruptError(`${what} missing string field ${name}`);
    }
  }
  if (!isNonNegativeSafeInteger(field(doc, 'library_bytes'))) {
    throw new ArtifactCorruptError(`${what} missing integer field library_bytes`);
  }
}

/** The signed predicate's member check (its `abi`, platform and version are already checked with the statement), over the predicate as the statement decoded it. */
export function checkSignedPredicateFields(predicate: ArtifactPredicate): void {
  const doc = parseJsonValue(Buffer.from(JSON.stringify(predicate), 'utf8'));
  if (doc === null) throw new ArtifactCorruptError(`${WHAT_SIGNED} is not valid JSON`);
  checkPredicateMembers(doc, WHAT_SIGNED);
}

/**
 * Reads the config blob of `manifest` and checks it against the request. The
 * result is the config as published, which stands in for the predicate.
 */
export async function readUnsignedConfig(
  bases: readonly string[],
  manifest: { readonly config: Descriptor | undefined },
  platform: PlatformKey,
  request: string,
  baseReqOptions: Omit<RequestOptions, 'maxBytes'>,
): Promise<ArtifactPredicate> {
  const config = manifest.config;
  if (config === undefined || config.digest === '' || config.mediaType === MEDIA_TYPE_EMPTY_CONFIG) {
    throw new ArtifactCorruptError('no trusted signature and no config blob to identify the library');
  }
  // No signature covers the size the descriptor names, so it is held to the
  // manifest's own cap before anything is requested; one that names no size is
  // read under that cap.
  if (config.size !== undefined && config.size > MANIFEST_MAX_BYTES) {
    throw new ArtifactCorruptError(`chtypes: config blob ${config.digest}'s descriptor names ${config.size} bytes, over the ${MANIFEST_MAX_BYTES}-byte cap`);
  }
  // The transport's own refusals (unreachable, retired) and a digest mismatch propagate as themselves.
  const bytes = await fetchBlobBytesByDigest(bases, config, { ...baseReqOptions, maxBytes: 0 }, MANIFEST_MAX_BYTES);
  return checkUnsignedConfigBytes(bytes, platform, request);
}

/** The parse and the checks of `readUnsignedConfig`, over bytes already fetched. */
export function checkUnsignedConfigBytes(bytes: Buffer, platform: PlatformKey, request: string): ArtifactPredicate {
  const doc = parseJsonValue(bytes);
  if (doc === null) throw new ArtifactCorruptError(`${WHAT_CONFIG} is not valid JSON: not a single valid JSON value`);
  assertNoDuplicateKeys(doc);
  if (doc.kind !== 'object') throw new ArtifactCorruptError(`${WHAT_CONFIG} is not a JSON object`);
  checkPredicateFields(doc, platform, request, WHAT_CONFIG);
  return parseJsonNoDuplicates(bytes) as ArtifactPredicate;
}

/**
 * The config blob's version and build against the lock's pin, in the one text
 * both frozen paths refuse with. Every value follows `printServerValue`.
 */
export function pinDisagreement(what: string, version: unknown, build: unknown, pinVersion: string, pinBuild: string): string | undefined {
  if (version === pinVersion && build === pinBuild) return undefined;
  const show = (v: unknown): string => (typeof v === 'string' ? printServerValue(v) : printServerValue(v === undefined ? 'null' : JSON.stringify(v)));
  return `chtypes: --frozen: the ${what}'s version/build ${show(version)}/${show(build)} disagreed with the lock's ${printServerValue(pinVersion)}/${printServerValue(pinBuild)}`;
}
