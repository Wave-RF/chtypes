/**
 * Lock schema 3 (`docs/guides/fetch-v1.md` §6, `spec/fetch-v1/schema/lock3.schema.json`):
 * per declared platform, the request, the exact version and build, and the
 * platform manifest/layer/bundle digests — never a hostname. Schema 1 and 2
 * (v0) are refused outright, never silently reinterpreted, exactly as v0
 * refuses a lock newer than it understands.
 */

import { mkdir, readFile, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { randomBytes } from 'node:crypto';
import { LOCK_DEFAULT_FILE, LOCK_SCHEMA, PLATFORMS } from './constants.gen.js';
import { activeChannel } from './channel.js';
import { isPlatformName, isTag, printGivenName } from './checked.js';
import { ArtifactCorruptError, ArtifactPinnedError } from './errors.js';
import { isDigest, printOf, printServerValue, WHAT_CONFIG } from './printed.js';
import { readJson, toPlain } from './strictjson.js';
import { isPlatformKey, type PlatformKey } from './types.js';

export interface LockPin {
  readonly version: string;
  readonly build: string;
  readonly manifest: string;
  readonly layer: string;
  readonly bundle: string;
  readonly index?: string;
}

export interface LockFile {
  readonly schema: 3;
  /** The ABI generation of the channel that wrote it (1 for v1, 2 for production v2). */
  readonly abi: number;
  /** The platforms it pins. One this SDK does not know may be among them: its pins are not used, and are written back as they were read. */
  readonly platforms: readonly string[];
  /** Keyed by the originally-requested spelling, then by platform key. Every request a lock names is an own key, `__proto__` included. */
  readonly requests: Readonly<Record<string, Readonly<Record<string, LockPin>>>>;
}

export function emptyLock(): LockFile {
  return { schema: LOCK_SCHEMA, abi: activeChannel().abi, platforms: [], requests: {} };
}

export function defaultLockPath(cwd: string = process.cwd()): string {
  return path.join(cwd, LOCK_DEFAULT_FILE);
}

function pinName(digest: string, field: string, pin: string): void {
  if (!isDigest(digest)) {
    throw new ArtifactPinnedError(`chtypes: ${pin} has a ${field} ${printServerValue(digest)} that is not a sha256 digest; re-lock with \`fetch --lock\``);
  }
}

/**
 * Validates and narrows a parsed JSON value into a `LockFile`. Any v0 lock
 * (`schema: 1` or `schema: 2` in v0's own numbering) and any other
 * malformed shape is `ArtifactPinnedError`, naming re-lock — `--frozen`
 * reads this the same way a missing pin does (guide §6). Every name in it is
 * checked, those of the entries a call does not use too (guide §3, "Checked
 * names"); a platform that is well formed and not known is no fault.
 */
export function validateLock(parsed: unknown, path_: string): LockFile {
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new ArtifactPinnedError(`chtypes: ${path_} is not a lock file object; re-lock with \`fetch --lock\``);
  }
  const doc = parsed as Record<string, unknown>;
  const schema = doc['schema'];
  if (schema !== LOCK_SCHEMA) {
    throw new ArtifactPinnedError(
      `chtypes: ${path_} is schema ${printOf(WHAT_CONFIG, 'schema', schema)}, not v1's schema ${LOCK_SCHEMA}` +
        (schema === 1 || schema === 2 ? ' (a v0 lock is never reinterpreted)' : '') +
        '; re-lock with `fetch --lock`',
    );
  }
  const abi = activeChannel().abi;
  if (doc['abi'] !== abi) {
    throw new ArtifactPinnedError(`chtypes: ${path_}'s abi is ${printOf(WHAT_CONFIG, 'abi', doc['abi'])}, not ${abi}; re-lock with \`fetch --lock\``);
  }
  const platformsRaw = doc['platforms'];
  if (!Array.isArray(platformsRaw) || platformsRaw.length === 0) {
    throw new ArtifactPinnedError(`chtypes: ${path_} names no platforms; re-lock with \`fetch --lock\``);
  }
  const platforms: string[] = [];
  for (const p of platformsRaw) {
    if (typeof p !== 'string' || !isPlatformName(p)) {
      throw new ArtifactPinnedError(`chtypes: ${path_} names a platform ${printOf(WHAT_CONFIG, 'platform', p)}, which is no platform's name`);
    }
    platforms.push(p);
  }
  const requestsRaw = doc['requests'];
  if (requestsRaw === null || typeof requestsRaw !== 'object' || Array.isArray(requestsRaw)) {
    throw new ArtifactPinnedError(`chtypes: ${path_} has no readable requests table`);
  }
  const requests: [string, Record<string, LockPin>][] = [];
  for (const [spelling, byPlatform] of Object.entries(requestsRaw as Record<string, unknown>)) {
    if (!isTag(spelling)) throw new ArtifactPinnedError(`chtypes: ${path_} has a request ${printGivenName(spelling)}, which is not a version`);
    if (byPlatform === null || typeof byPlatform !== 'object' || Array.isArray(byPlatform)) {
      throw new ArtifactPinnedError(`chtypes: ${path_}'s request ${printServerValue(spelling)} is malformed`);
    }
    const row: Record<string, LockPin> = {};
    for (const [platform, pinRaw] of Object.entries(byPlatform as Record<string, unknown>)) {
      if (!platforms.includes(platform)) {
        throw new ArtifactPinnedError(`chtypes: ${path_}'s request ${printServerValue(spelling)} names platform ${printServerValue(platform)}, not in its own platforms list`);
      }
      if (pinRaw === null || typeof pinRaw !== 'object' || Array.isArray(pinRaw)) {
        throw new ArtifactPinnedError(`chtypes: ${path_}'s pin for ${printServerValue(spelling)}/${platform} is malformed`);
      }
      const pin = `${path_}'s pin for ${printServerValue(spelling)}/${platform}`;
      const p = pinRaw as Record<string, unknown>;
      const version = p['version'];
      const build = p['build'];
      const manifest = p['manifest'];
      const layer = p['layer'];
      const bundle = p['bundle'];
      const index = p['index'];
      if (typeof version !== 'string' || typeof build !== 'string') {
        throw new ArtifactPinnedError(`chtypes: ${path_}'s pin for ${printServerValue(spelling)}/${platform} is missing version or build`);
      }
      if (typeof manifest !== 'string' || typeof layer !== 'string' || typeof bundle !== 'string') {
        throw new ArtifactPinnedError(`chtypes: ${path_}'s pin for ${printServerValue(spelling)}/${platform} is missing a digest`);
      }
      pinName(manifest, 'manifest', pin);
      pinName(layer, 'layer', pin);
      pinName(bundle, 'bundle', pin);
      if (index !== undefined) {
        if (typeof index !== 'string') throw new ArtifactPinnedError(`chtypes: ${path_}'s pin for ${printServerValue(spelling)}/${platform} has a non-string index`);
        pinName(index, 'index', pin);
      }
      const known: LockPin = { version, build, manifest, layer, bundle, ...(index !== undefined ? { index } : {}) };
      row[platform] = isPlatformKey(platform) ? known : (pinRaw as LockPin);
    }
    requests.push([spelling, row]);
  }
  // From entries, never by assignment: `__proto__` is a request like any other.
  return { schema: LOCK_SCHEMA, abi: activeChannel().abi, platforms, requests: Object.fromEntries(requests) };
}

/** `undefined` when no lock file exists at `lockPath`. One that repeats a key is `ArtifactCorruptError`, any other that is not JSON `ArtifactPinnedError`. */
export async function readLock(lockPath: string): Promise<LockFile | undefined> {
  let raw: Buffer;
  try {
    raw = await readFile(lockPath);
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === 'ENOENT') return undefined;
    throw err;
  }
  const { value, failure } = readJson(raw);
  if (failure === 'duplicate key') throw new ArtifactCorruptError(`chtypes: ${lockPath} is not valid JSON: ${failure}`);
  if (value === undefined) throw new ArtifactPinnedError(`chtypes: ${lockPath} is not valid JSON: ${failure}`);
  return validateLock(toPlain(value), lockPath);
}

export async function writeLock(lockPath: string, lock: LockFile): Promise<void> {
  const serializable = { schema: LOCK_SCHEMA, abi: activeChannel().abi, platforms: lock.platforms, requests: lock.requests };
  await mkdir(path.dirname(lockPath), { recursive: true });
  const tmp = `${lockPath}.tmp-${process.pid}-${randomBytes(6).toString('hex')}`;
  await writeFile(tmp, `${JSON.stringify(serializable, null, 2)}\n`);
  await rename(tmp, lockPath);
}

/** The pins of `spelling`, by platform. */
function pinsOf(lock: LockFile, spelling: string): Readonly<Record<string, LockPin>> {
  return Object.hasOwn(lock.requests, spelling) ? lock.requests[spelling]! : {};
}

export function getPin(lock: LockFile, spelling: string, platform: PlatformKey): LockPin | undefined {
  return pinsOf(lock, spelling)[platform];
}

/** Returns a new lock with `pin` set for `spelling`/`platform`, adding `platform` to the declared list if new. */
export function withPin(lock: LockFile, spelling: string, platform: string, pin: LockPin): LockFile {
  // Platforms are kept in the contract's own order (`PLATFORMS`), never
  // insertion order, so two writers that pinned the same set agree byte for byte.
  // Those this SDK does not know stay, after them, in the order they had.
  const unsorted = lock.platforms.includes(platform) ? lock.platforms : [...lock.platforms, platform];
  const platforms = [...PLATFORMS.map((p) => p.key as string).filter((k) => unsorted.includes(k)), ...unsorted.filter((k) => !isPlatformKey(k))];
  const row = { ...pinsOf(lock, spelling), [platform]: pin };
  return { ...lock, platforms, requests: { ...lock.requests, [spelling]: row } };
}
