/**
 * The cache (`docs/guides/fetch-v1.md` §1): a standard OCI image layout
 * rooted at `CHTYPES_CACHE` or `${XDG_CACHE_HOME:-~/.cache}/chtypes/v1/` under
 * the v1 contract; under the ABI v2 dev channel (`./channel.ts`, rule r5) at
 * `<CHTYPES_CACHE>/v2-dev` or `${XDG_CACHE_HOME:-~/.cache}/chtypes/v2-dev/`,
 * with `verified.json` records of schema 2, so no released 1.x reader ever
 * reads it,
 * `unpacked/sha256/<manifest-hex>/` beside it, each carrying its own
 * `verified.json` — the durable, **immutable once written** proof a
 * directory was verified, which `resolve_installed`/`--offline` trust
 * instead of `index.json` (guide §6). Read-only system directories are
 * searched after the cache, never written to.
 *
 * `index.json` is written by temp-file-then-atomic-rename and **never
 * edited in place**; a concurrent writer's entry must survive (the
 * `index-race-reapply` case), so every write re-reads the file immediately
 * before renaming and, if it changed since this write started, discards its
 * temp file and retries from the fresh content — an optimistic-concurrency
 * loop, not a lock, because nothing here may block on another process.
 */

import { randomBytes } from 'node:crypto';
import { lstat, mkdir, mkdtemp, readdir, readFile, rename, rm, stat, unlink, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { activeChannel } from './channel.js';
import { CACHE_REVOCATION_RECORD, CACHE_UNPACKED_DIR, CACHE_VERIFIED_RECORD, ENV_CACHE_NAME, PLATFORMS } from './constants.gen.js';
import { ArtifactCorruptError } from './errors.js';
import { isDigest, printServerValue } from './printed.js';
import { type ArtifactPredicate, digestOfHex } from './types.js';

/** An entry under `unpacked/sha256/`: its manifest's digest, 64 lowercase hex. */
const ENTRY_NAME = /^[0-9a-f]{64}$/;

/**
 * The layout root itself, not a parent of it: an explicit cache (the option,
 * else `CHTYPES_CACHE`) through the active contract's subroot, else
 * `${XDG_CACHE_HOME:-~/.cache}/chtypes/<leaf>`. The v1 contract uses an
 * explicit cache whole and `.../chtypes/v1`; the dev channel uses
 * `<cache>/v2-dev`, never `<cache>` itself, which a 1.x binding uses as its
 * whole layout, and `.../chtypes/v2-dev` (rule r5, a MUST).
 */
export function cacheRoot(explicitCacheDir?: string): string {
  const channel = activeChannel();
  const env = process.env[ENV_CACHE_NAME];
  const explicit = explicitCacheDir !== undefined && explicitCacheDir !== '' ? explicitCacheDir : env !== undefined && env !== '' ? env : undefined;
  if (explicit !== undefined) {
    const root = path.resolve(explicit);
    return channel.subroot === '' ? root : path.join(root, channel.subroot);
  }
  const xdg = process.env['XDG_CACHE_HOME'];
  const base = xdg !== undefined && xdg !== '' ? xdg : path.join(os.homedir(), '.cache');
  return path.join(base, 'chtypes', channel.rootLeaf);
}

/** The read-only system directories searched after the cache: the caller's, else the active contract's (`/opt/chtypes/v2-dev` and its sibling on the dev channel: a 1.x system directory is never read). */
export function systemDirs(override?: readonly string[]): readonly string[] {
  return override ?? activeChannel().systemDirs;
}

export function blobsDir(root: string): string {
  return path.join(root, 'blobs', 'sha256');
}

/** Reads a local blob by its hex digest, `undefined` when it is not there — never throws on ENOENT. */
export async function readLocalBlob(root: string, hex: string): Promise<Buffer | undefined> {
  try {
    const bytes = await readFile(path.join(blobsDir(root), hex));
    blobReadSeam.observe?.(root, hex, bytes.length);
    return bytes;
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === 'ENOENT') return undefined;
    throw err;
  }
}

/**
 * The test seam that counts an offline lookup's blob reads (public issue
 * #690): when `observe` is set, it is told of every blob `readLocalBlob`
 * reads. Only tests set it.
 */
export const blobReadSeam: { observe: ((root: string, hex: string, bytes: number) => void) | undefined } = {
  observe: undefined,
};

/** The size of a blob under `blobs/sha256/`, or `undefined` when it cannot be read. */
export async function localBlobSize(root: string, hex: string): Promise<number | undefined> {
  try {
    return (await stat(path.join(blobsDir(root), hex))).size;
  } catch {
    return undefined;
  }
}

/** Every blob hex name present under `blobs/sha256/` — `[]` when the directory does not exist. */
export async function listLocalBlobHexes(root: string): Promise<readonly string[]> {
  try {
    return await readdir(blobsDir(root));
  } catch {
    return [];
  }
}

export function unpackedDir(root: string, manifestDigestHex: string): string {
  return path.join(root, CACHE_UNPACKED_DIR, manifestDigestHex);
}

function indexJsonPath(root: string): string {
  return path.join(root, 'index.json');
}

async function tempPathNear(target: string): Promise<string> {
  const rand = randomBytes(6).toString('hex');
  return `${target}.tmp-${process.pid}-${rand}`;
}

/** Creates the layout root (and `oci-layout`) if it does not exist yet. Safe to call every time — idempotent. */
export async function ensureLayout(root: string): Promise<void> {
  await mkdir(root, { recursive: true });
  await mkdir(blobsDir(root), { recursive: true });
  await mkdir(path.join(root, CACHE_UNPACKED_DIR), { recursive: true });
  const marker = path.join(root, 'oci-layout');
  try {
    await readFile(marker);
  } catch {
    const tmp = await tempPathNear(marker);
    await writeFile(tmp, `${JSON.stringify({ imageLayoutVersion: '1.0.0' })}\n`);
    await rename(tmp, marker);
  }
}

/** Installs one verified blob into `blobs/sha256/<hex>` by temp-then-rename. A no-op if it is already there (content-addressed). */
export async function installBlob(root: string, digestHex: string, bytes: Buffer): Promise<string> {
  const dest = path.join(blobsDir(root), digestHex);
  try {
    await readFile(dest);
    return dest;
  } catch {
    // Not present yet — fall through and install it.
  }
  const tmp = await tempPathNear(dest);
  await writeFile(tmp, bytes);
  try {
    await rename(tmp, dest);
  } catch (err) {
    await unlink(tmp).catch(() => {});
    throw err;
  }
  return dest;
}

// ------------------------------------------------------------- index.json

export interface IndexDescriptor {
  readonly mediaType: string;
  readonly digest: string;
  readonly size: number;
  readonly artifactType?: string;
  readonly platform?: { readonly os: string; readonly architecture: string };
  readonly annotations?: Readonly<Record<string, string>>;
}

interface IndexJson {
  readonly schemaVersion: 2;
  readonly manifests: readonly IndexDescriptor[];
}

const EMPTY_INDEX: IndexJson = { schemaVersion: 2, manifests: [] };

async function readRawIndex(root: string): Promise<string | undefined> {
  try {
    return await readFile(indexJsonPath(root), 'utf8');
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === 'ENOENT') return undefined;
    throw err;
  }
}

/**
 * `index.json` is our own durable bookkeeping (plus whatever `oras copy
 * --to-oci-layout` pre-seeded) — parsed with plain `JSON.parse` here rather
 * than `../json.ts`'s duplicate-key-aware reader, which is reserved for
 * untrusted, attacker-reachable bytes (DSSE statements, referrer listings).
 * This file is local and either ours or a trusted tool's.
 */
function parseIndex(raw: string | undefined): IndexJson {
  if (raw === undefined) return EMPTY_INDEX;
  try {
    const parsed = JSON.parse(raw) as Partial<IndexJson>;
    if (!Array.isArray(parsed.manifests)) return EMPTY_INDEX;
    return { schemaVersion: 2, manifests: parsed.manifests as IndexDescriptor[] };
  } catch {
    return EMPTY_INDEX;
  }
}

/**
 * Upserts one descriptor (by digest) into `index.json`, surviving a
 * concurrent writer: re-reads the file immediately before the atomic rename
 * and, if it changed since this call started, re-merges onto the fresh
 * content and tries again (bounded — a layout should never see sustained
 * contention). `beforeRename` is a test-only hook (`index-race-reapply`)
 * that runs after the temp file is written and before the race check.
 */
export async function upsertIndexEntry(
  root: string,
  descriptor: IndexDescriptor,
  beforeRename?: () => Promise<void> | void,
): Promise<void> {
  const indexPath = indexJsonPath(root);
  for (let attempt = 0; attempt < 8; attempt++) {
    const before = await readRawIndex(root);
    const current = parseIndex(before);
    const withoutExisting = current.manifests.filter((m) => m?.digest !== descriptor.digest);
    const merged: IndexJson = { schemaVersion: 2, manifests: [...withoutExisting, descriptor] };
    const tmp = await tempPathNear(indexPath);
    await writeFile(tmp, JSON.stringify(merged));
    if (beforeRename) await beforeRename();
    const after = await readRawIndex(root);
    if (after !== before) {
      // Lost the race: someone else wrote in between. Discard this attempt
      // and re-merge onto what is actually there now.
      await unlink(tmp).catch(() => {});
      continue;
    }
    await rename(tmp, indexPath);
    return;
  }
  throw new Error(`chtypes: index.json at ${indexPath} would not settle after 8 attempts (sustained concurrent writers)`);
}

/** Every descriptor `index.json` currently lists, `[]` if the file is absent or unreadable. An entry whose digest is none is absent: no path is built of it. */
export async function readIndexEntries(root: string): Promise<readonly IndexDescriptor[]> {
  return parseIndex(await readRawIndex(root)).manifests.filter((m) => typeof m?.digest === 'string' && isDigest(m.digest));
}

// ------------------------------------------------------------- verified.json

/**
 * One `unpacked/sha256/<hex>/verified.json`, in memory. Its on-disk form is
 * the one canonical record every binding reads and writes
 * (`spec/fetch-v1/schema/verified.schema.json`, guide §1): see
 * `encodeRecord` and `decodeRecord`. Optional members are `null` here and
 * on disk.
 */
export interface VerifiedRecord {
  readonly platform: string;
  readonly version: string;
  readonly channel: string | null;
  readonly build: string;
  /** The library's file name, relative to the unpacked directory. */
  readonly library: string;
  readonly librarySha256: string;
  readonly libraryBytes: number;
  readonly indexDigest: string | null;
  readonly manifestDigest: string;
  readonly layerDigest: string;
  readonly bundleDigest: string | null;
  readonly bundleManifestDigest: string | null;
  /** `null` only under allow-unsigned. */
  readonly signedBy: string | null;
  readonly predicate: ArtifactPredicate;
}

export interface RecordSource {
  readonly platform: string;
  readonly predicate: ArtifactPredicate;
  /** The unpacked library as measured on disk (`measureLibrary`), never copied from an unsigned config. */
  readonly library: { readonly sha256: string; readonly bytes: number };
  readonly indexDigest: string | null;
  readonly manifestDigest: string;
  readonly layerDigest: string;
  readonly bundleDigest: string | null;
  readonly bundleManifestDigest: string | null;
  readonly signedBy: string | null;
}

/** Builds the canonical record for one verified install from what the install itself established. */
export function buildRecord(src: RecordSource): VerifiedRecord {
  const channel = src.predicate.channel;
  return {
    platform: src.platform,
    version: src.predicate.clickhouse_version,
    channel: typeof channel === 'string' && channel !== '' ? channel : null,
    build: src.predicate.build,
    library: src.predicate.library,
    librarySha256: src.library.sha256,
    libraryBytes: src.library.bytes,
    indexDigest: src.indexDigest,
    manifestDigest: src.manifestDigest,
    layerDigest: src.layerDigest,
    bundleDigest: src.bundleDigest,
    bundleManifestDigest: src.bundleManifestDigest,
    signedBy: src.signedBy,
    predicate: src.predicate,
  };
}

const HEX64 = /^[0-9a-f]{64}$/;
const VERSION4 = /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/;

/** The canonical `verified.json` text: every member present, `null` where the schema allows it, and the active contract's schema (2 on the dev channel, rule r5). */
export function encodeRecord(record: VerifiedRecord): string {
  return JSON.stringify({
    schema: activeChannel().recordSchema,
    platform: record.platform,
    version: record.version,
    channel: record.channel,
    build: record.build,
    library: record.library,
    library_sha256: record.librarySha256,
    library_bytes: record.libraryBytes,
    digests: {
      index: record.indexDigest,
      manifest: record.manifestDigest,
      layer: record.layerDigest,
      bundle: record.bundleDigest,
      bundle_manifest: record.bundleManifestDigest,
    },
    signed_by: record.signedBy,
    predicate: record.predicate,
  });
}

function isObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

function nullableString(v: unknown): string | null | undefined {
  if (v === null) return null;
  return typeof v === 'string' ? v : undefined;
}

/**
 * Accepts exactly the canonical record of the active contract's schema (1 for
 * v1; 2 for the dev channel, rule r5, so neither reads the other's). Anything
 * else (not JSON, another schema, a missing member, a member of the wrong
 * type, a broken rule) is `undefined`, which every caller treats as an ABSENT
 * record — never fatal by itself and never trusted.
 */
export function decodeRecord(raw: string): VerifiedRecord | undefined {
  let doc: unknown;
  try {
    doc = JSON.parse(raw);
  } catch {
    return undefined;
  }
  if (!isObject(doc)) return undefined;
  for (const key of ['schema', 'platform', 'version', 'channel', 'build', 'library', 'library_sha256', 'library_bytes', 'digests', 'signed_by', 'predicate']) {
    if (!(key in doc)) return undefined;
  }
  const digests = doc['digests'];
  if (!isObject(digests)) return undefined;
  for (const key of ['index', 'manifest', 'layer', 'bundle', 'bundle_manifest']) {
    if (!(key in digests)) return undefined;
  }
  if (doc['schema'] !== activeChannel().recordSchema) return undefined;
  const platform = doc['platform'];
  const version = doc['version'];
  const build = doc['build'];
  const library = doc['library'];
  const sha = doc['library_sha256'];
  const bytes = doc['library_bytes'];
  if (typeof platform !== 'string' || !PLATFORMS.some((p) => p.key === platform)) return undefined;
  if (typeof version !== 'string' || !VERSION4.test(version)) return undefined;
  if (typeof build !== 'string' || build === '') return undefined;
  if (typeof library !== 'string' || library === '' || library === '.' || library === '..' || library.includes('/') || library.includes('\\')) return undefined;
  if (typeof sha !== 'string' || !HEX64.test(sha)) return undefined;
  if (typeof bytes !== 'number' || !Number.isInteger(bytes) || bytes < 0) return undefined;
  if (!isObject(doc['predicate'])) return undefined;
  const channel = nullableString(doc['channel']);
  const signedBy = nullableString(doc['signed_by']);
  const index = nullableString(digests['index']);
  const manifest = digests['manifest'];
  const layer = digests['layer'];
  const bundle = nullableString(digests['bundle']);
  const bundleManifest = nullableString(digests['bundle_manifest']);
  if (channel === undefined || signedBy === undefined || index === undefined || bundle === undefined || bundleManifest === undefined) return undefined;
  if (typeof manifest !== 'string' || !isDigest(manifest) || typeof layer !== 'string' || !isDigest(layer)) return undefined;
  for (const d of [index, bundle, bundleManifest]) {
    if (d !== null && !isDigest(d)) return undefined;
  }
  return {
    platform,
    version,
    channel,
    build,
    library,
    librarySha256: sha,
    libraryBytes: bytes,
    indexDigest: index,
    manifestDigest: manifest,
    layerDigest: layer,
    bundleDigest: bundle,
    bundleManifestDigest: bundleManifest,
    signedBy,
    predicate: doc['predicate'] as unknown as ArtifactPredicate,
  };
}

/**
 * Writes the directory's own durable proof of verification — **the source
 * of truth for `--offline` and `resolve_installed`** (guide §6), never
 * `index.json`. Written once, by temp-then-rename, immediately after a
 * successful unpack; a directory with no acceptable `verified.json` is
 * treated as unverified regardless of what `index.json` claims about it.
 * A record that would not read back (it breaks the schema) is refused here
 * rather than left behind as a directory no reader will trust.
 */
export async function writeVerifiedRecord(dir: string, record: VerifiedRecord): Promise<void> {
  const text = encodeRecord(record);
  if (decodeRecord(text) === undefined) {
    throw new ArtifactCorruptError(`chtypes: refusing to write a verified.json that breaks its own schema (version ${printServerValue(record.version)}, build ${printServerValue(record.build)})`);
  }
  const dest = path.join(dir, CACHE_VERIFIED_RECORD);
  const tmp = await tempPathNear(dest);
  await writeFile(tmp, text);
  await rename(tmp, dest);
}

/** `undefined` when the directory has no acceptable `verified.json` (missing, unparsable, another schema, or a broken rule) — never partially trusted. */
export async function readVerifiedRecord(dir: string): Promise<VerifiedRecord | undefined> {
  try {
    return decodeRecord(await readFile(path.join(dir, CACHE_VERIFIED_RECORD), 'utf8'));
  } catch {
    return undefined;
  }
}

/**
 * The record of the build that belongs at `dir`, an entry's directory, which is
 * named by its manifest. A record of another manifest says nothing of that
 * build, so it is `undefined`, as one that cannot be read.
 */
export async function readEntryRecord(dir: string): Promise<VerifiedRecord | undefined> {
  const record = await readVerifiedRecord(dir);
  return record?.manifestDigest === digestOfHex(path.basename(dir)) ? record : undefined;
}

/** `listVerified` without the entries that hold another manifest's record (`readEntryRecord`): the ones a lookup may answer from. */
export async function listAnswering(root: string): Promise<readonly { readonly dir: string; readonly record: VerifiedRecord }[]> {
  return (await listVerified(root)).filter(({ dir, record }) => record.manifestDigest === digestOfHex(path.basename(dir)));
}

/** Every `unpacked/sha256/*` directory that carries a `verified.json` — `list_installed`'s and monotonicity's source. */
export async function listVerified(root: string): Promise<readonly { readonly dir: string; readonly record: VerifiedRecord }[]> {
  const base = path.join(root, CACHE_UNPACKED_DIR);
  let names: string[];
  try {
    names = (await readdir(base)).sort();
  } catch {
    return [];
  }
  const out: { dir: string; record: VerifiedRecord }[] = [];
  for (const name of names) {
    // Only <manifest-hex> names are entries: an installer's temporary
    // directory beside them (.staging-*, .stale-*, another binding's
    // unpack-* or .tmp-*) may already carry a record, and is renamed away a
    // moment later.
    if (!ENTRY_NAME.test(name)) continue;
    const dir = path.join(base, name);
    const record = await readVerifiedRecord(dir);
    if (record !== undefined) out.push({ dir, record });
  }
  return out;
}

/** A 0.x registry directory's per-line entry, `26.8`. */
const ZERO_X_MINOR = /^[0-9]+\.[0-9]+$/;

async function lstatOrUndefined(p: string): Promise<Awaited<ReturnType<typeof lstat>> | undefined | 'unreadable'> {
  try {
    return await lstat(p);
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === 'ENOENT' ? undefined : 'unreadable';
  }
}

/**
 * The `<minor>/manifest.json` a 0.x registry directory holds, when `root` has
 * that shape: no `oci-layout`, no `unpacked/`, and at least one
 * `<minor>/manifest.json` (the first by name). A missing `oci-layout` alone is
 * not the shape (a Python-written 1.x cache has none), and a directory that
 * has `unpacked/` is a 1.x cache whoever wrote it. `undefined` for anything
 * else, including a directory that is missing or cannot be read.
 */
export async function zeroXShape(root: string): Promise<string | undefined> {
  for (const name of ['oci-layout', 'unpacked']) {
    if ((await lstatOrUndefined(path.join(root, name))) !== undefined) return undefined;
  }
  let names: string[];
  try {
    names = (await readdir(root)).sort();
  } catch {
    return undefined;
  }
  for (const name of names) {
    if (!ZERO_X_MINOR.test(name)) continue;
    const dir = await lstatOrUndefined(path.join(root, name));
    if (dir === undefined || dir === 'unreadable' || !dir.isDirectory()) continue;
    const manifest = await lstatOrUndefined(path.join(root, name, 'manifest.json'));
    if (manifest !== undefined && manifest !== 'unreadable' && manifest.isFile()) return `${name}/manifest.json`;
  }
  return undefined;
}

/** The sentence a `CHTYPES_ARTIFACT_MISSING` answer from a cache with the 0.x shape carries (guide, "Upgrading from 0.x"). */
export async function zeroXHint(root: string): Promise<string | undefined> {
  const shape = await zeroXShape(root);
  if (shape === undefined) return undefined;
  return `${root} holds a 0.x registry (${shape}); chtypes 1.x uses an OCI layout at \${XDG_CACHE_HOME:-~/.cache}/chtypes/v1 — point CHTYPES_CACHE at an empty or 1.x directory.`;
}

/** A fresh, empty staging directory beside `unpacked/`, for temp-then-rename of a whole unpacked tree. */
export async function freshStagingDir(root: string): Promise<string> {
  const base = path.join(root, CACHE_UNPACKED_DIR);
  await mkdir(base, { recursive: true });
  const dir = path.join(base, `.staging-${process.pid}-${randomBytes(6).toString('hex')}`);
  await mkdir(dir, { recursive: true });
  return dir;
}

/** The bounded retries of `commitStaging`: each follows another process changing the entry under it. */
const COMMIT_ATTEMPTS = 8;

/**
 * Moves a staged, fully verified unpack (its `verified.json` already
 * written) into its final content-addressed home by rename, and never
 * removes an entry another process may be using (public issue #482). It is
 * the same rule Go, Python and Rust follow, so several processes of any
 * binding can install one build into one cache at once:
 *
 * - The rename comes first. It fails while the entry exists, so the first
 *   installer wins and every later one finds the entry in place.
 * - An entry is kept, and the staging directory discarded, when it holds a
 *   readable record that `keeps` accepts: one at least as trusted, by the
 *   installing call's own trust list, as the build being installed
 *   (`EntryPolicy.atLeastAsTrusted`). So a verified build replaces an
 *   untrusted entry, and unsigned installs of one build never keep replacing
 *   each other's.
 * - Any other entry (one `keeps` refuses, or one WITHOUT a readable record:
 *   foreign, torn or older format) is moved aside, into a fresh `.stale-*`
 *   directory beside it, and replaced. If what was moved turns out to be one
 *   to keep (another installer's rename landed in between), it is put back.
 * - A replaced entry's stored revocation moves into the staging directory
 *   before the rename that puts that directory in place, or into the entry
 *   another installer put there meanwhile, so a build known to be revoked is
 *   still refused offline. When it cannot move, the entry goes back and the
 *   install fails.
 *
 * The one question is asked three times: before the rename, after a rename
 * that failed, and after the move aside.
 *
 * Returns true when the entry already in place was kept. What is on disk
 * afterwards may not be what was staged, so the caller reads the record there
 * (`readBack`) rather than answer from the one it staged. The staging directory is consumed
 * either way. A filesystem failure is thrown as it came; the caller and the
 * public layer type it (`isFilesystemError`). When the attempts run out it is
 * the last one's: the failure to move the entry aside, else the rename's, onto
 * an entry that was there each time.
 */
export async function commitStaging(stagingDir: string, finalDir: string, keeps: (existing: VerifiedRecord) => boolean): Promise<boolean> {
  const kept = async (dir: string): Promise<boolean> => {
    const record = await readVerifiedRecord(dir);
    return record !== undefined && keeps(record);
  };
  let lastErr: unknown;
  let moveErr: unknown;
  try {
    if (await kept(finalDir)) return true;
    for (let attempt = 0; attempt < COMMIT_ATTEMPTS; attempt++) {
      try {
        await rename(stagingDir, finalDir);
        return false;
      } catch (err) {
        lastErr = err;
      }
      if (await kept(finalDir)) {
        await carryRevocation(stagingDir, finalDir);
        return true;
      }
      if (!(await pathExists(finalDir))) continue; // what stood there went away: try the rename again
      const stale = await mkdtemp(path.join(path.dirname(finalDir), '.stale-'));
      const aside = path.join(stale, 'old');
      await commitSeam.beforeMoveAside?.(finalDir);
      try {
        await rename(finalDir, aside);
        moveErr = undefined;
      } catch (err) {
        await rm(stale, { recursive: true, force: true }).catch(() => {});
        moveErr = isFilesystemError(err) && err.code === 'ENOENT' ? undefined : err; // ENOENT: another process moved it
        continue; // look again
      }
      if (await kept(aside)) {
        await commitSeam.beforePutBack?.(finalDir);
        const back = await rename(aside, finalDir).then(
          () => true,
          () => false, // re-occupied meanwhile: look again
        );
        if (back) {
          await rm(stale, { recursive: true, force: true }).catch(() => {});
          await carryRevocation(stagingDir, finalDir);
          return true;
        }
      }
      try {
        await carryRevocation(aside, stagingDir);
      } catch (err) {
        // Replacing the entry now would drop its revocation: put it back.
        await rename(aside, finalDir).catch(() => {});
        throw err;
      } finally {
        await rm(stale, { recursive: true, force: true }).catch(() => {});
      }
    }
    throw moveErr ?? lastErr;
  } finally {
    await rm(stagingDir, { recursive: true, force: true }).catch(() => {});
    await commitSeam.afterCommit?.(finalDir);
  }
}

/** How long `readBack` looks for a record that is not there. */
const READ_BACK_MS = 2000;

/**
 * The record of the entry an install step left at `dir`. Another process may be
 * replacing that entry at this moment, two renames apart, so a record that
 * cannot be read is looked for again for a short while before it is
 * `undefined`. The wait is real time, never a request's own clock.
 */
export async function readBack(dir: string): Promise<VerifiedRecord | undefined> {
  const until = performance.now() + READ_BACK_MS;
  for (;;) {
    const record = await readEntryRecord(dir);
    if (record !== undefined || performance.now() >= until) return record;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}

/**
 * The test seams of `commitStaging`, where a test puts another installer's
 * entry in between: `beforeMoveAside` is awaited just before an entry is moved
 * aside, `beforePutBack` just before one is put back, and `afterCommit` when
 * the step is over, before its caller reads the entry back. Only tests set them.
 */
export const commitSeam: {
  beforeMoveAside: ((finalDir: string) => Promise<void>) | undefined;
  beforePutBack: ((finalDir: string) => Promise<void>) | undefined;
  afterCommit: ((finalDir: string) => Promise<void>) | undefined;
} = { beforeMoveAside: undefined, beforePutBack: undefined, afterCommit: undefined };

/**
 * Moves the stored revocation of the entry `from`, its bytes untouched and
 * unread, into the entry `to`. One that `to` already holds is its own, and
 * stays. Both are entries of one manifest, and readers verify the record
 * themselves.
 */
async function carryRevocation(from: string, to: string): Promise<void> {
  const target = path.join(to, CACHE_REVOCATION_RECORD);
  if (await pathExists(target)) return;
  try {
    await rename(path.join(from, CACHE_REVOCATION_RECORD), target);
  } catch (err) {
    // Nothing stored there, or `from` is no directory at all.
    const code = (err as NodeJS.ErrnoException).code;
    if (code !== 'ENOENT' && code !== 'ENOTDIR') throw err;
  }
}

async function pathExists(p: string): Promise<boolean> {
  try {
    await lstat(p);
    return true;
  } catch {
    return false;
  }
}

/**
 * A failure of the filesystem itself (`EACCES`, `ENOSPC`, `EROFS`,
 * `ENOTEMPTY`, ...), as Node raises it: an `Error` with a string `code` and
 * a `syscall`. Never one of this module's own errors.
 */
export function isFilesystemError(err: unknown): err is NodeJS.ErrnoException {
  return (
    err instanceof Error &&
    typeof (err as NodeJS.ErrnoException).code === 'string' &&
    typeof (err as NodeJS.ErrnoException).syscall === 'string'
  );
}

export async function removeStaging(stagingDir: string): Promise<void> {
  await rm(stagingDir, { recursive: true, force: true }).catch(() => {});
}
