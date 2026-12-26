/**
 * The seam (`docs/guides/fetch-v1.md` §9): `ensure`, `resolveInstalled`,
 * `listInstalled`, `verifyInstalled`, `fetchSigned`. This is the only file
 * that wires resolve (`oci.ts`), trust (`dsse.ts`), bytes (`unpack.ts`), the
 * cache (`layout.ts`) and the lock (`lock.ts`) together; nothing outside
 * `index.ts` calls into those modules directly. `resolve.ts` (`chtypes
 * resolve`) takes the same resolve and trust steps, through
 * `verifyManifestTrust`, and `prune.ts` (`chtypes prune`) reads and removes
 * cache entries under the in-use hold (`hold.ts`).
 */

import { randomBytes } from 'node:crypto';
import { unlink } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { asString, field, items } from '../json.js';
import { activeChannel, aheadOfRegistry, allowUnsigned, basesOf, noteIgnoredOverrides, offlineMode, refusePinning, unsignedHint, visibleToChannel, warnIgnored } from './channel.js';
import {
  CACHE_ANNOTATION_PREFIX,
  ENV_BASES_NAME,
  ENV_TOKEN_NAME,
  GOLDENS_MAX_BYTES,
  GOLDENS_ARTIFACT_TYPE,
  MEDIA_TYPE_BUNDLE,
  MEDIA_TYPE_MANIFEST,
  PREDICATE_TYPE_ARTIFACT,
  PREDICATE_TYPE_GOLDENS,
  SPELLING_REGEX,
  TAGS_LIST_MAX_BYTES,
  TEXT_PINNED_BUNDLE_NOT_VERIFIED,
  TEXT_WARNING_UNSIGNED,
} from './constants.gen.js';
import { checkArtifactStatement, checkGenericStatement, parseStatement, signatureManifest, skippedDetail, type SkippedReferrers, type TrustResult, verifyAnyReferrerBundle, verifyBundleSignature } from './dsse.js';
import {
  ArtifactCorruptError,
  ArtifactMissingError,
  ArtifactPinnedError,
  ArtifactUnpublishedError,
  ArtifactUntrustedError,
  FetchV1Error,
  SourceUnreachableError,
} from './errors.js';
import { EntryPolicy, PassedOver, passedOverError, type Signer } from './entrypolicy.js';
import { type CallState, endsCall, failureOf, newCall, overBases, type RequestOptions, requestObject } from './http.js';
import { installUntilUsable } from './installstep.js';
import {
  buildRecord,
  cacheRoot,
  encodeRecord,
  ensureLayout,
  type IndexDescriptor,
  installBlob,
  listAnswering,
  listVerified,
  readIndexEntries,
  readLocalBlob,
  readVerifiedRecord,
  systemDirs,
  unpackedDir,
  upsertIndexEntry,
  type VerifiedRecord,
  writeVerifiedRecord,
  zeroXHint,
} from './layout.js';
import { type GoldensCandidate, selectGoldens, statementRevision } from './goldens.js';
import { removedWhileHeld } from './hold.js';
import { discoverSignatureCandidates, readTrustListing, type ReferrerListing } from './referrers.js';
import {
  checkFrozenInstalled,
  checkInstalledOnce,
  checkInstalledStored,
  checkListing,
  checkReadListing,
  checkStored,
  type FoundRevocation,
  refuseRevoked,
  type RevocationContext,
  type RevocationSubject,
  revocationOn,
  settle,
  storedRevocation,
  storePending,
  subjectOfStatement,
} from './revocation.js';
import { checkPlatform, checkReference, checkSpelling } from './checked.js';
import { probeRoots, strictMode, unwritable } from './faults.js';
import { localSignatureReferrers, verifyAndInstallFromLocalBlobs } from './localverify.js';
import { type Descriptor, fetchBlobBytesByDigest, fetchBundleByDigest, fetchManifestByDigest, fetchManifestBytesByDigest, fetchReferrerManifestBytes, type ManifestInfo, parseBuildManifest, parseManifest, resolveTag } from './oci.js';
import { printOf, WHAT_CONFIG, WHAT_SIGNED } from './printed.js';
import { checkBases, checkToken, nextHop, parseHttpAddress, printableUrl, sameOrigin } from './redirect.js';
import { readJson } from './strictjson.js';
import { defaultLockPath, emptyLock, getPin, type LockFile, type LockPin, readLock, withPin, writeLock } from './lock.js';
import { digestOfHex, endpointUrl, hexOfDigest, isPlatformKey, platformInfo, realClock, resolvePlatformOption } from './types.js';
import { prepareTrust, resolvedTrust, trustOf } from './trust.js';
import type { ArtifactPredicate, FetchV1Options, PlatformKey, Resolved, Statement, TrustedKey, VerifyResult } from './types.js';
import { checkSignedPredicateFields, pinDisagreement, readUnsignedConfig } from './unsignedconfig.js';
import { fetchLayer, measureLibrary, verifyAndUnpackLayerBytes, verifyInstalledLibrary } from './unpack.js';

/** The bases as they were given: the caller's or `CHTYPES_ARTIFACTS_URL` when the active contract honors them, else the contract's own (the staging dev channel alone, rule r6). */
export function configuredBases(options: FetchV1Options): readonly string[] {
  const channel = activeChannel();
  if (!channel.overridable) return channel.bases;
  if (options.bases !== undefined && options.bases.length > 0) return options.bases;
  const set = basesOf(process.env[ENV_BASES_NAME]);
  return set.length > 0 ? set : channel.bases;
}

/** The addresses a call with `options` asks, in order: each configured base as `checkBases` let it through. */
export function resolveBases(options: FetchV1Options): readonly string[] {
  return addressesOf(configuredBases(options));
}

/** `bases` as every later step uses them. One that is malformed is refused. */
function addressesOf(bases: readonly string[]): readonly string[] {
  return checkBases(bases, false).map(({ address }) => address);
}

/**
 * The bases, the trust list and the unsigned decision a call with `options`
 * reads under the active contract: exactly what `ensure`, `fetchSigned` and
 * `listTags` use. Not part of the package's entry point; the dev channel's
 * rule r6 tests read it, so they test the derivation rather than restate it.
 */
export function effectiveFetchOptions(options: FetchV1Options): {
  readonly bases: readonly string[];
  readonly trustedKeys: readonly TrustedKey[];
  readonly allowUnsigned: boolean;
} {
  return { bases: resolveBases(options), trustedKeys: resolvedTrust(options), allowUnsigned: allowUnsigned(options) };
}

/** The policy a call with `options` judges an installed entry by: its own trust list, and whether it allows unsigned artifacts (never on the dev channel). */
export function entryPolicy(options: FetchV1Options): EntryPolicy {
  return new EntryPolicy(trustOf(options), allowUnsigned(options));
}

/**
 * `options` for a call that follows a lock's pin: the same, allowing nothing
 * unsigned. A lock pins a signed build, so the whole call takes only what it
 * trusts: the lookup by pin, the bundle, and the entry another process may put
 * in place while this call installs.
 */
function pinnedOptions(options: FetchV1Options): FetchV1Options {
  return { ...options, allowUnsigned: false };
}

/**
 * Refuses a download token and a base that no call accepts, before anything is
 * sent to any base (guide §2, "Redirects and credentials"): every call checks
 * them, one that makes no request included.
 */
export function checkSettings(options: FetchV1Options, bases: readonly string[] = configuredBases(options)): void {
  const token = options.token ?? '';
  checkToken(token, token === process.env[ENV_TOKEN_NAME] ? ENV_TOKEN_NAME : 'the token option');
  checkBases(bases, token !== '');
}

/**
 * The options a call goes on with once its settings (`checkSettings`) and then
 * its trust list (`prepareTrust`) are checked. A caller of several calls that
 * are one operation makes them all with what this returns.
 */
export async function prepareCall(options: FetchV1Options, bases?: readonly string[]): Promise<FetchV1Options> {
  checkSettings(options, bases);
  return prepareTrust(options);
}

/** The request options every fetch over `bases` sends: the clock, the token for the configured bases' origins only, and what the requests of this one call share. */
export function requestOptionsFor(options: FetchV1Options, bases: readonly string[]): Omit<RequestOptions, 'maxBytes'> & { readonly call: CallState } {
  return {
    clock: options.clock ?? realClock(),
    ...(options.token !== undefined ? { token: options.token } : {}),
    tokenBases: bases,
    ...(options.signal !== undefined ? { signal: options.signal } : {}),
    call: newCall(),
  };
}

/**
 * What one revocation check reads from `options` (`revocation.ts`). The override
 * is per call and forensic: it never lets a lock or an update pin a revoked build.
 * `request` is the call's own, when it makes other requests too.
 */
export function revocationContext(options: FetchV1Options, request?: RevocationContext['request']): RevocationContext {
  const bases = resolveBases(options);
  return {
    bases,
    trustedKeys: trustOf(options),
    request: request ?? requestOptionsFor(options, bases),
    cacheRoot: cacheRoot(options.cacheDir),
    roots: searchDirs(options),
    offline: offlineMode(options.offline),
    allowRevoked: options.allowRevoked === true && options.lockWrite !== true && options.update !== true,
    requireRevocationCheck: options.requireRevocationCheck === true,
  };
}

/** `res` with `warnings` added to its own. */
function withWarnings(res: Resolved, warnings: readonly string[]): Resolved {
  return warnings.length === 0 ? res : { ...res, warnings: [...res.warnings, ...warnings] };
}

/** What `checkInstalled` answers: the warnings an open prints, and the refusal, if any. */
export interface InstalledCheck {
  readonly warnings: readonly string[];
  /** `ArtifactRevokedError`, or in strict mode the transport's error; `undefined` when the build may be used. */
  readonly error: FetchV1Error | undefined;
}

/**
 * The check a registry makes after `resolveInstalled` answers and before it
 * loads the build (guide §9, `check_installed`). The build is judged by the
 * record its entry holds now, not by the one `resolveInstalled` read: with none
 * that can be read, or one of another manifest, it is not installed any more
 * (`recordNow`). First its signer: one this call's policy does not serve is
 * `ArtifactUntrustedError`, whatever lookup answered it. Then its revocation: the
 * stored record, then, unless offline, the kept answer or a check
 * (`checkInstalledOnce`). The warnings the open prints, on every open, are
 * returned even when the build is refused. The v1 contract has no revocation.
 */
export async function checkInstalled(found: Resolved, callOptions: FetchV1Options = {}): Promise<InstalledCheck> {
  try {
    checkSettings(callOptions);
  } catch (err) {
    if (err instanceof FetchV1Error) return { warnings: [], error: err };
    throw err;
  }
  const options = await prepareTrust(callOptions);
  const record = await recordNow(found.dir, found.digests.manifest);
  if (record === undefined) return { warnings: [], error: goneSince(found.request, found.dir) };
  const res = resolvedFromRecord(record, found.platform, found.request, found.dir, found.source, found.alreadyInstalled, []);
  const policy = entryPolicy(options);
  if (!policy.serves(res.signedBy)) {
    return { warnings: [], error: passedOverError(res.signedBy, res.request, res.platform) };
  }
  // The lookup has warned of a build it took unsigned. One that is unsigned only by now gets its warning here.
  const warnings: string[] = policy.trusts(res.signedBy) || found.warnings.some((w) => w.startsWith(TEXT_WARNING_UNSIGNED)) ? [] : [TEXT_WARNING_UNSIGNED];
  const rctx = revocationContext(options);
  let error: FetchV1Error | undefined;
  try {
    await checkInstalledOnce(rctx, res, warnings);
  } catch (err) {
    if (!(err instanceof FetchV1Error)) throw err;
    error = err;
  }
  return { warnings: withNew(warnings, rctx.request.call.warnings), error };
}

/** The record the entry at `dir` holds at this moment, `undefined` when it holds none of `manifest` that can be read. */
async function recordNow(dir: string, manifest: string): Promise<VerifiedRecord | undefined> {
  const record = await readVerifiedRecord(dir);
  return record?.manifestDigest === manifest ? record : undefined;
}

/**
 * What an offline fetch answers for the entry its lookup found: the entry as the
 * record it holds now says, by the rule the lookup used. One without a record
 * of the build is not installed any more (`goneSince`), and one this call does
 * not serve by now is `ArtifactUntrustedError`.
 */
async function answerNow(hit: Resolved, options: FetchV1Options): Promise<Resolved> {
  const record = await recordNow(hit.dir, hit.digests.manifest);
  if (record === undefined) throw goneSince(hit.request, hit.dir);
  const policy = entryPolicy(options);
  if (!policy.serves(record.signedBy)) throw passedOverError(record.signedBy, hit.request, hit.platform);
  const warnings = hit.warnings.filter((w) => w !== TEXT_WARNING_UNSIGNED); // said again when it is so now
  return servedFromRecord(policy, record, hit.platform, hit.request, hit.dir, hit.source, hit.alreadyInstalled, warnings);
}

/** What `goneSince` answers, which a fetch tells from every other missing build. */
class RecordGoneError extends ArtifactMissingError {}

/** `CHTYPES_ARTIFACT_MISSING` for a build whose record is gone between the lookup and the check. */
function goneSince(request: string, dir: string): ArtifactMissingError {
  return new RecordGoneError(`chtypes: the build found for ${request} is not installed any more: ${dir} holds no record of it that can be read; ask again`);
}

/**
 * The `Resolved` of the entry that answers a call. A trusted entry is its
 * record. One the call takes unsigned names no signer and no bundle, whatever
 * its record says, because this call verified neither, and its warnings start
 * with the one that says so, which ends with `refused` (`ReferrerListing.refused`).
 */
function servedFromRecord(
  policy: EntryPolicy,
  record: VerifiedRecord,
  platform: PlatformKey,
  request: string,
  dir: string,
  source: string,
  alreadyInstalled: boolean,
  warnings: readonly string[],
  refused = '',
): Resolved {
  if (policy.trusts(record.signedBy)) return resolvedFromRecord(record, platform, request, dir, source, alreadyInstalled, warnings);
  const unsigned: VerifiedRecord = { ...record, signedBy: null, bundleDigest: null, bundleManifestDigest: null };
  return resolvedFromRecord(unsigned, platform, request, dir, source, alreadyInstalled, [TEXT_WARNING_UNSIGNED + refused, ...warnings]);
}

/** Builds the `Resolved` the seam promises, from a `verified.json` record as it stands plus where it came from. An answer goes through `servedFromRecord`. */
function resolvedFromRecord(
  record: VerifiedRecord,
  platform: PlatformKey,
  request: string,
  dir: string,
  source: string,
  alreadyInstalled: boolean,
  warnings: readonly string[],
): Resolved {
  return {
    abiGeneration: activeChannel().abi,
    platform,
    request,
    version: record.version,
    ...(record.channel !== null ? { channel: record.channel } : {}),
    build: record.build,
    libraryPath: path.join(dir, record.library),
    dir,
    digests: {
      ...(record.indexDigest !== null ? { index: record.indexDigest } : {}),
      manifest: record.manifestDigest,
      layer: record.layerDigest,
      bundle: record.bundleDigest ?? '',
      ...(record.bundleManifestDigest !== null ? { bundleManifest: record.bundleManifestDigest } : {}),
    },
    predicate: record.predicate,
    signedBy: record.signedBy ?? '',
    source,
    alreadyInstalled,
    warnings,
  };
}

// ------------------------------------------------------------- resolveInstalled

/**
 * Never touches the network (guide §9). The source of truth is the
 * immutable `unpacked/sha256/*\/verified.json` records (guide §6) — never
 * `index.json` directly, though a pre-seeded `index.json` entry with no
 * `verified.json` of its own yet is verified and unpacked from local blobs
 * first (guide §1), exactly once, so every call after the first reads the
 * same way `verified.json`-backed entries always have. Among the records whose
 * platform matches and whose `clickhouse_version` lies within `request`, every
 * entry this call trusts comes before every one it does not, and then the
 * newest (version, then build, both compared as fixed-width strings per the
 * guide's monotonicity rule).
 *
 * An entry the call does not trust answers only a call that allows unsigned
 * artifacts. When such entries are all there is and the call does not, it is
 * `ArtifactUntrustedError`; `undefined` is for nothing installed at all.
 */
export async function resolveInstalled(
  request: string,
  platform: PlatformKey,
  callOptions: FetchV1Options = {},
): Promise<Resolved | undefined> {
  noteIgnoredOverrides(callOptions);
  checkSpelling(request);
  checkPlatform(platform);
  const options = await prepareCall(callOptions);
  const root = cacheRoot(options.cacheDir);
  const warnings = await probeRoots(
    searchRoots(options).map((r) => r.root),
    strictMode(options.strictCache),
  );
  const trustedKeys = trustOf(options);
  const policy = entryPolicy(options);
  await verifyPreseededEntries(root, root, platform, trustedKeys);
  for (const sysDir of systemDirs(options.systemDirs)) {
    await verifyPreseededEntries(sysDir, root, platform, trustedKeys);
  }

  // One root order (guide §1; public issue #486): the cache, then every
  // system directory in order, read the same way. Trusted entries first, then
  // the newest (version, build) among every record that answers the request,
  // and a tie goes to the earlier root.
  const candidates: { record: VerifiedRecord; dir: string; source: string; rank: number; trusted: boolean }[] = [];
  const passedOver = new PassedOver();
  for (const [rank, r] of searchRoots(options).entries()) {
    for (const { dir, record } of await listAnswering(r.root)) {
      if (record.platform !== platform) continue;
      if (!withinRequest(record.version, request)) continue;
      // Under the dev channel, only its own fingerprint's builds (`visibleToChannel`).
      if (!visibleToChannel(record.predicate)) continue;
      if (!policy.serves(record.signedBy)) {
        passedOver.note(record.signedBy);
        continue;
      }
      candidates.push({ record, dir, source: r.source, rank, trusted: policy.trusts(record.signedBy) });
    }
  }
  if (candidates.length === 0) {
    if (passedOver.any()) throw passedOver.error(request, platform);
    return undefined;
  }
  candidates.sort((a, b) => Number(b.trusted) - Number(a.trusted) || compareRecords(b.record, a.record) || a.rank - b.rank);
  const best = candidates[0]!;
  return servedFromRecord(policy, best.record, platform, request, best.dir, best.source, true, warnings);
}

/**
 * The build id of the cached record of this SDK's OWN fingerprint that
 * `resolveInstalled` would answer the request with (its filter, the entries
 * this call serves only, and its order), `''` when it names none, or
 * `undefined` when the cache holds no such record (public issue #581).
 */
async function cachedOwnBuild(options: FetchV1Options, platform: PlatformKey, request: string): Promise<string | undefined> {
  const policy = entryPolicy(options);
  let best: VerifiedRecord | undefined;
  for (const r of searchRoots(options)) {
    for (const { record } of await listAnswering(r.root)) {
      if (record.platform !== platform) continue;
      if (!withinRequest(record.version, request)) continue;
      if (!visibleToChannel(record.predicate)) continue;
      if (!policy.serves(record.signedBy)) continue;
      const trustOrder = best === undefined ? 1 : Number(policy.trusts(record.signedBy)) - Number(policy.trusts(best.signedBy));
      if (best === undefined || trustOrder > 0 || (trustOrder === 0 && compareRecords(record, best) > 0)) best = record;
    }
  }
  return best === undefined ? undefined : best.build;
}

/** The cache, then every system directory in order: the one search order every lookup uses. */
function searchRoots(options: FetchV1Options): readonly { readonly root: string; readonly source: string }[] {
  return [{ root: cacheRoot(options.cacheDir), source: 'cache' }, ...systemDirs(options.systemDirs).map((d) => ({ root: d, source: `system:${d}` }))];
}

/** The directories every lookup reads, in order: the cache root, then each system directory (public issue #530). It reads and creates nothing. */
export function searchDirs(options: FetchV1Options = {}): readonly string[] {
  return searchRoots(options).map((r) => r.root);
}

/** Two records by (version, build): the version numerically, part by part, then the fixed-width build. */
function compareRecords(a: VerifiedRecord, b: VerifiedRecord): number {
  const av = a.version.split('.').map(Number);
  const bv = b.version.split('.').map(Number);
  for (let i = 0; i < Math.max(av.length, bv.length); i++) {
    const diff = (av[i] ?? 0) - (bv[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return a.build < b.build ? -1 : a.build > b.build ? 1 : 0;
}

/**
 * What a `CHTYPES_ARTIFACT_MISSING` answer from the cache `options` names adds
 * to its message, each a complete sentence: the 0.x hint when the cache is a
 * 0.x registry directory (guide, "Upgrading from 0.x"; public issue #486). The
 * registry's own MISSING adds the same notes as the offline fetch's.
 */
export async function missingNotes(options: FetchV1Options = {}): Promise<readonly string[]> {
  const notes = await probeRoots(
    searchRoots(options).map((r) => r.root),
    false,
  );
  const hint = await zeroXHint(cacheRoot(options.cacheDir));
  return hint === undefined ? notes : [...notes, hint];
}

/** Checks the cache and its system dirs by the mode `options` asks for: the default mode's warnings, or strict mode's `CacheUnusableError`. `chtypes where --strict` is this check. */
export async function probeCache(options: FetchV1Options = {}): Promise<readonly string[]> {
  return probeRoots(
    searchRoots(options).map((r) => r.root),
    strictMode(options.strictCache),
  );
}

/** `message` with `notes`, each a complete sentence, appended. */
export function withNotes(message: string, notes: readonly string[]): string {
  return notes.length === 0 ? message : `${message}. ${notes.join(' ')}`;
}

/**
 * For every `index.json` entry in `sourceDir` matching `platform` that has
 * no `verified.json` this call trusts yet, attempts a local-blob
 * verify-and-install (`localverify.ts`), reading from `sourceDir` and
 * writing into `writeRoot` — the same directory for the user's own cache,
 * always `writeRoot` (never `sourceDir`) for a read-only system directory
 * (`system-dir-readonly`: "the system dir is never written"). Every
 * platform-matching entry is verified unconditionally (not pre-filtered by
 * the index's own unverified `org.opencontainers.image.ref.name`
 * annotation) — a real cache's pre-seeded set is small, and verifying one
 * extra irrelevant entry is cheap next to the alternative of trusting
 * unverified metadata to decide what is even worth checking.
 */
async function verifyPreseededEntries(
  sourceDir: string,
  writeRoot: string,
  platform: PlatformKey,
  trustedKeys: readonly TrustedKey[],
): Promise<void> {
  const info = platformInfo(platform);
  const policy = new EntryPolicy(trustedKeys, false);
  const installedIn = async (root: string, hex: string): Promise<boolean> => policy.trusts((await recordNow(unpackedDir(root, hex), digestOfHex(hex)))?.signedBy);
  let entries: readonly IndexDescriptor[];
  try {
    entries = await readIndexEntries(sourceDir);
  } catch {
    return;
  }
  // Pass 1: the entries still pre-seeded, each with its manifest read; no
  // layer is read here. An entry with a record this call trusts, in either
  // root, is installed, not pre-seeded (guide §6), and costs no blob read. One
  // whose record it does not trust is still pre-seeded: its own signature may
  // verify from the blobs beside it.
  const candidates: string[] = [];
  const candidateLayers = new Set<string>();
  const manifestsRead = new Map<string, Buffer>();
  for (const entry of entries) {
    if (entry.platform != null && (entry.platform.os !== info.os || entry.platform.architecture !== info.architecture)) continue;
    const hex = hexOfDigest(entry.digest);
    if (await installedIn(writeRoot, hex)) continue;
    if (sourceDir !== writeRoot && (await installedIn(sourceDir, hex))) continue;
    candidates.push(entry.digest);
    try {
      const bytes = await readLocalBlob(sourceDir, hex);
      if (bytes === undefined) continue;
      manifestsRead.set(hex, bytes);
      candidateLayers.add(hexOfDigest(parseManifest(entry.digest, bytes).layer.digest));
    } catch {
      // Not a readable manifest: verifyAndInstallFromLocalBlobs rules it out below.
    }
  }
  if (candidates.length === 0) return;
  // The layout's signature referrers, read once for every candidate, never
  // by reading a candidate's layer (public issue #690).
  const referrers = await localSignatureReferrers(sourceDir, candidateLayers, manifestsRead);
  for (const digest of candidates) {
    await verifyAndInstallFromLocalBlobs(sourceDir, writeRoot, digest, platform, trustedKeys, true, referrers);
  }
}

/**
 * Whether a library whose own `clickhouse_version` is `version` answers
 * `request`: equal to an exact (four-part) request, or within a floating
 * one. A request that is not a version spelling (an arbitrary tag) names no
 * version, so it constrains nothing and this returns true. The registry
 * uses it to refuse a library outside its request, whatever the cache did
 * (guide §9; public issue #481).
 */
export function satisfiesRequest(request: string, version: string): boolean {
  if (!new RegExp(SPELLING_REGEX).test(request)) return true;
  return withinRequest(version, request);
}

function withinRequest(actualVersion: string, requestedSpelling: string): boolean {
  const actual = actualVersion.split('.');
  const requested = requestedSpelling.split('.');
  if (requested.length > actual.length) return false;
  for (let i = 0; i < requested.length; i++) if (requested[i] !== actual[i]) return false;
  return true;
}

/** Version first, then build — both as fixed-width strings, per the guide's monotonicity rule. */
function compareVersionThenBuild(a: ArtifactPredicate, b: ArtifactPredicate): number {
  const av = a.clickhouse_version.split('.').map(Number);
  const bv = b.clickhouse_version.split('.').map(Number);
  for (let i = 0; i < Math.max(av.length, bv.length); i++) {
    const diff = (av[i] ?? 0) - (bv[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return a.build.localeCompare(b.build);
}

/**
 * `monotonic-warning`: the registry offering a version/build **lower** than
 * one already installed WITHIN THE REQUEST is not an error (a mirror or a
 * rollback can legitimately offer an older build), but the newer install is
 * kept, with a warning, rather than replaced by an older one it was not
 * asked to roll back to. Returns the newest such install.
 *
 * Scoped to the request (guide §9; public issue #481): an install of
 * another line never answers a line request, and an exact request is
 * answered only by that exact version, so for it only a newer BUILD of the
 * same version counts. A request that is not a version spelling (an
 * arbitrary tag) names no range, so nothing is kept for it.
 *
 * Under the dev channel only an install of its own fingerprint counts
 * (`visibleToChannel`): a newer build of another fingerprint, installed by
 * another dev SDK, is never kept over this one's own.
 *
 * An install is kept only when it is also at least as trusted as the build
 * offered (`incomingSigner`): beside a verified build only a trusted install
 * counts. Beside an unsigned one every install does, and the newest trusted one
 * is kept before any other: allowing an unsigned build never prefers one.
 */
async function checkMonotonic(
  root: string,
  platform: PlatformKey,
  request: string,
  incoming: ArtifactPredicate,
  policy: EntryPolicy,
  incomingSigner: Signer,
): Promise<{ readonly warning: string; readonly existing: VerifiedRecord; readonly dir: string } | undefined> {
  if (!new RegExp(SPELLING_REGEX).test(request)) return undefined;
  let best: { record: VerifiedRecord; dir: string } | undefined;
  for (const { dir, record } of await listAnswering(root)) {
    if (record.platform !== platform) continue;
    if (!withinRequest(record.version, request)) continue;
    if (!visibleToChannel(record.predicate)) continue;
    if (!policy.atLeastAsTrusted(record.signedBy, incomingSigner)) continue;
    if (compareVersionThenBuild(incoming, record.predicate) >= 0) continue;
    const trustOrder = best === undefined ? 1 : Number(policy.trusts(record.signedBy)) - Number(policy.trusts(best.record.signedBy));
    if (best === undefined || trustOrder > 0 || (trustOrder === 0 && compareVersionThenBuild(best.record.predicate, record.predicate) < 0)) best = { record, dir };
  }
  if (best === undefined) return undefined;
  const what = policy.trusts(incomingSigner) ? WHAT_SIGNED : WHAT_CONFIG;
  return {
    warning: `chtypes: the registry offered ${printOf(what, 'clickhouse_version', incoming.clickhouse_version)} build ${printOf(what, 'build', incoming.build)}, older than ${printOf(WHAT_CONFIG, 'clickhouse_version', best.record.version)} build ${printOf(WHAT_CONFIG, 'build', best.record.build)} already installed within ${request} (monotonic warning); keeping the newer install`,
    existing: best.record,
    dir: best.dir,
  };
}

// ------------------------------------------------------------------ listInstalled

export async function listInstalled(options: FetchV1Options = {}): Promise<readonly Resolved[]> {
  noteIgnoredOverrides(options);
  checkSettings(options);
  const warnings = await probeCache(options);
  const out: Resolved[] = [];
  for (const r of searchRoots(options)) {
    for (const { dir, record } of await listVerified(r.root)) {
      const platform = record.platform as PlatformKey;
      out.push(resolvedFromRecord(record, platform, record.version, dir, r.source, true, warnings));
    }
  }
  return out;
}

// ----------------------------------------------------------------- verifyInstalled

/** Re-checks every installed library's bytes against its own `verified.json` record (guide §9). */
export async function verifyInstalled(callOptions: FetchV1Options = {}): Promise<readonly VerifyResult[]> {
  noteIgnoredOverrides(callOptions);
  const options = await prepareCall(callOptions);
  await probeCache(options);
  const rctx = revocationContext(options);
  const out: VerifyResult[] = [];
  for (const r of searchRoots(options)) {
    for (const { dir, record } of await listVerified(r.root)) {
      const platform = record.platform as PlatformKey;
      let result: VerifyResult;
      try {
        await verifyInstalledLibrary(path.join(dir, record.library), record.librarySha256, record.libraryBytes);
        result = { platform, version: record.version, dir, ok: true, detail: '' };
      } catch (err) {
        result = { platform, version: record.version, dir, ok: false, detail: err instanceof Error ? err.message : String(err) };
      }
      // A build a stored revocation refuses is reported as revoked, whatever its bytes say.
      let stored: Awaited<ReturnType<typeof storedRevocation>>;
      try {
        if (revocationOn()) stored = await storedRevocation(rctx, resolvedFromRecord(record, platform, record.version, dir, r.source, true, []));
      } catch (err) {
        if (!(err instanceof ArtifactCorruptError)) throw err;
        result = { platform, version: record.version, dir, ok: false, detail: err.message };
      }
      out.push(stored === undefined ? result : { ...result, detail: stored.text, revocation: stored.revocation });
    }
  }
  return out;
}

// ------------------------------------------------------------------------ ensure

/**
 * `ensure(request, options)`: resolve unless `frozen` or `offline`, verify
 * trust, download and unpack bytes, install into the cache, optionally write
 * a lock entry. See `docs/guides/fetch-v1.md` §9 for the full contract. On the
 * dev channel (`./channel.ts`) every pinning option is refused first, before
 * any request, and every base, trust or unsigned override is ignored with one
 * warning (spec/abi-v2/docs.md, rule r6).
 */
export async function ensure(request: string, callOptions: FetchV1Options = {}): Promise<Resolved> {
  refusePinning(callOptions);
  noteIgnoredOverrides(callOptions);
  // In this order: what was asked for, every address, the trust list, the lock, and only then the cache.
  checkSpelling(request);
  const platform = resolvePlatformOption(callOptions.platform, os.platform(), os.arch());
  const options = await prepareCall(callOptions);
  try {
    return await ensureIn(request, platform, options);
  } catch (err) {
    // A write the fetch layer needed that failed, under the cache: one class
    // in every mode, never a raw Node error (public issue #486).
    throw await unwritable(err, cacheRoot(options.cacheDir));
  }
}

async function ensureIn(request: string, platform: PlatformKey, options: FetchV1Options): Promise<Resolved> {
  const root = cacheRoot(options.cacheDir);

  // An offline lookup is read-only: it creates nothing, so a read-only mount
  // reads cleanly (guide §6; public issue #486). Only a fetch makes the layout.
  if (offlineMode(options.offline)) {
    // Offline makes no request, so only a stored revocation can refuse it (guide,
    // "Build-level revocation").
    if (options.frozen === true) {
      const frozenHit = await answerNow(await resolveFrozenOffline(request, platform, options), pinnedOptions(options));
      return withWarnings(frozenHit, await checkInstalledStored(revocationContext(options), frozenHit));
    }
    const found = await resolveInstalled(request, platform, options);
    if (found === undefined) {
      throw new ArtifactMissingError(
        withNotes(`chtypes: ${request} (${platform}) is not installed, and --offline forbids fetching it`, await missingNotes(options)),
      );
    }
    const hit = await answerNow(found, options);
    return withWarnings(hit, await checkInstalledStored(revocationContext(options), hit));
  }
  // A lock this call reads or rewrites is read before anything of the cache is
  // made: one that is refused leaves nothing behind.
  const pin = options.frozen === true ? await lockedPin(request, platform, options) : undefined;
  if (pin === undefined && options.update === true) await lockToUpdate(options);
  else if (pin === undefined && options.lockWrite === true) await readLock(lockPathOf(options));
  if (strictMode(options.strictCache)) {
    // Strict: the cache is checked before anything is fetched into it.
    await probeCache(options);
  }
  await ensureLayout(root);

  if (pin !== undefined) {
    return ensureFrozen(request, platform, options, pin);
  }

  try {
    return await ensureOnline(request, platform, options, root);
  } catch (err) {
    // A fetch installs what is not installed, so one whose build went away while
    // it asked starts over, and takes nothing from the record that is gone. Once:
    // a second loss is the call's answer.
    if (!(err instanceof RecordGoneError)) throw err;
    return ensureOnline(request, platform, options, root);
  }
}

/** One attempt of an `ensure` that may use the network and has no pin. */
async function ensureOnline(request: string, platform: PlatformKey, options: FetchV1Options, root: string): Promise<Resolved> {
  const bases = resolveBases(options);
  const baseReqOptions = requestOptionsFor(options, bases);
  const trustedKeys = trustOf(options);
  const policy = entryPolicy(options);
  const rctx = revocationContext(options, baseReqOptions);

  const resolveResult = await resolveTag(bases, request, platform, { ...baseReqOptions, maxBytes: 0 });
  const manifestHex = hexOfDigest(resolveResult.manifest.digest);
  const finalDir = unpackedDir(root, manifestHex);

  // A record of another manifest installs nothing here, as one that cannot be read.
  const existing = await recordNow(finalDir, resolveResult.manifest.digest);
  let record: VerifiedRecord;
  let recordDir = finalDir;
  let warnings: string[] = [];
  let alreadyInstalled: boolean;
  // The build is answered from the cache with no download, so it gets the
  // installed-build revocation check (guide, "Build-level revocation").
  let usedInstalled = false;
  // The revocation an override let this call install past, stored beside it.
  let pending: FoundRevocation | undefined;
  let refused = '';

  if (existing !== undefined && policy.trusts(existing.signedBy)) {
    // An install of another fingerprint's build, reached through the tag
    // because the registry has none at this SDK's own, is never reported
    // installed (public issue #578): refused before the cache is touched.
    await aheadOfRegistry(resolveResult.aliasAbsent, existing.predicate, () => cachedOwnBuild(options, platform, request));
    record = existing;
    alreadyInstalled = true;
    // A NEWER build within the request, installed beside it, is still the
    // answer (`monotonic-warning`, guide §9).
    const monotonic = await checkMonotonic(root, platform, request, recordedPredicate(existing), policy, existing.signedBy);
    if (monotonic !== undefined) {
      record = monotonic.existing;
      recordDir = monotonic.dir;
      warnings = [...warnings, monotonic.warning];
    }
    usedInstalled = true;
  } else {
    // Nothing is installed under this manifest, or only an entry this call does
    // not trust, which counts as not installed: a signature is looked for either
    // way, and one that verifies replaces that entry. When none does, the entry
    // is the answer only of a call that allows unsigned artifacts. The warning
    // for an unsigned answer is added to whatever answers, at the end.
    const subject = (statement: Statement | undefined): RevocationSubject => ({
      ...subjectOfStatement(statement, resolveResult.manifest.digest, resolveResult.manifest.layer.digest, platform, request),
      dir: finalDir,
    });
    const verified = await verifyManifestTrust(
      bases,
      resolveResult.repositoryRoot,
      resolveResult.manifest,
      resolveResult.aliasAbsent,
      platform,
      request,
      options,
      baseReqOptions,
      existing,
      // Stored in the entry there is, though this call may not use it.
      (listing) => refuseRevoked(rctx, listing, { ...subject(undefined), writable: existing !== undefined }),
    );
    const { trust, predicate, signedBy } = verified;
    refused = verified.listing.refused;

    // A revocation of the candidate, from the trust listing just read (no extra
    // listing request), refuses it before the monotonic rule and before its layer
    // is requested: a revoked build is never downloaded. With the override, it is
    // installed, and its revocation stored beside it. A build this call takes
    // unsigned gets the same check, by its digests alone. One already installed
    // gets the installed-build check below instead, as any entry that answers.
    if (revocationOn() && (trust !== undefined || existing === undefined)) {
      const sub = subject(trust?.statement);
      // A revocation already stored for this manifest decides first, as it does
      // for an installed build.
      if (!(await checkStored(rctx, sub, warnings))) {
        const out = await checkReadListing(rctx, verified.listing, sub, false);
        await settle(rctx, sub, out, false, warnings);
        pending = out.verified;
      }
    }

    const monotonic = await checkMonotonic(root, platform, request, predicate, policy, signedBy);
    if (monotonic !== undefined) {
      // The registry is offering something OLDER than what is already
      // installed for this platform (`monotonic-warning`): warn loudly, but
      // never replace a newer install with an older one it was not asked to
      // roll back to — hand back the existing, newer record instead of
      // downloading and installing the one just resolved.
      record = monotonic.existing;
      recordDir = monotonic.dir;
      alreadyInstalled = true;
      warnings = [...warnings, monotonic.warning];
      usedInstalled = true;
      if (options.lockWrite === true) refuseUnsignedLock(policy, record.signedBy, platform);
    } else if (existing !== undefined && trust === undefined) {
      record = existing;
      alreadyInstalled = true;
      usedInstalled = true;
      if (options.lockWrite === true) refuseUnsignedLock(policy, record.signedBy, platform);
    } else {
      // Before the layer is requested: a build no lock may pin is not downloaded for one.
      if (options.lockWrite === true) refuseUnsignedLock(policy, signedBy, platform);
      const tempLayerPath = path.join(root, `.tmp-layer-${process.pid}-${randomBytes(6).toString('hex')}`);
      let layerBytes: Buffer | undefined;
      const stage = async (staging: string): Promise<VerifiedRecord> => {
        layerBytes ??= await fetchLayer([resolveResult.repositoryRoot], resolveResult.manifest.layer, tempLayerPath, { ...baseReqOptions, maxBytes: 0 });
        const entries = await verifyAndUnpackLayerBytes(layerBytes, resolveResult.manifest.layer, staging);
        if (!entries.some((e) => e.name === predicate.library)) {
          throw new ArtifactUnpublishedError(`chtypes: the layer does not contain its own predicate's library`);
        }
        await verifyInstalledLibrary(
          path.join(staging, predicate.library),
          predicate.library_sha256,
          predicate.library_bytes,
          trust === undefined ? WHAT_CONFIG : WHAT_SIGNED,
        );
        const newRecord = buildRecord({
          platform,
          predicate,
          library: await measureLibrary(path.join(staging, predicate.library)),
          indexDigest: resolveResult.indexDigest,
          manifestDigest: resolveResult.manifest.digest,
          layerDigest: resolveResult.manifest.layer.digest,
          bundleDigest: trust === undefined ? null : trust.bundleDigest,
          bundleManifestDigest: trust === undefined ? null : trust.bundleManifestDigest,
          signedBy: trust === undefined ? null : signedBy,
        });
        await writeVerifiedRecord(staging, newRecord);
        return newRecord;
      };
      const { onDisk, kept, wrote } = await installUntilUsable(
        root,
        finalDir,
        (signer, than) => policy.atLeastAsTrusted(signer, than),
        (signer) => policy.serves(signer),
        stage,
      ).finally(() => unlink(tempLayerPath).catch(() => {}));

      const manifestDescriptor: Descriptor = { mediaType: MEDIA_TYPE_MANIFEST, digest: resolveResult.manifest.digest };
      await upsertIndexEntry(
        root,
        { ...manifestDescriptor, size: resolveResult.manifest.bytes.length, annotations: { [`${CACHE_ANNOTATION_PREFIX}request`]: request } },
        options.beforeIndexRename,
      );
      await storePending(rctx, finalDir, pending);
      if (onDisk === undefined) throw removedWhileHeld(request, finalDir);
      record = onDisk;
      alreadyInstalled = false;
      // An entry another process put there, before this install or over it, is a
      // build used with no download, so it gets the same check as any other.
      usedInstalled = kept || !sameRecord(onDisk, wrote);
    }
  }

  if (usedInstalled && revocationOn()) {
    // The record was read before this call's requests, and another process may
    // have replaced the entry since: the one there now is judged, and answers.
    const now = await recordNow(recordDir, record.manifestDigest);
    if (now === undefined) throw goneSince(request, recordDir);
    if (!policy.serves(now.signedBy)) throw passedOverError(now.signedBy, request, platform);
    if (options.lockWrite === true) refuseUnsignedLock(policy, now.signedBy, platform);
    record = now;
    const used = resolvedFromRecord(record, platform, request, recordDir, resolveResult.repositoryRoot, true, []);
    const checked: string[] = [];
    await checkInstalledOnce(rctx, used, checked);
    warnings = withNew(warnings, checked);
  }

  if (options.lockWrite === true) {
    warnings = [
      ...warnings,
      ...(await writeLockEntry(request, platform, record, policy, options, bases, resolveResult.repositoryRoot, resolveResult.indexBytes, baseReqOptions, rctx)),
    ];
  }
  if (options.update === true) {
    // `update` re-resolves every locked request and rewrites the lock from
    // scratch (guide §6: it never merges a stale entry with a fresh one), in
    // addition to resolving the request above.
    warnings = [...warnings, ...(await updateLock(options, bases, baseReqOptions, trustedKeys, rctx))];
  }

  warnings = withNew(warnings, rctx.request.call.warnings);
  return servedFromRecord(policy, record, platform, request, recordDir, printableUrl(resolveResult.repositoryRoot), alreadyInstalled, warnings, refused);
}

/** `warnings`, then each of `more` it does not already hold: one call may check one build's revocation twice, before its download and after an install step that kept another process's entry. */
export function withNew(warnings: readonly string[], more: readonly string[]): string[] {
  return [...warnings, ...more.filter((w) => !warnings.includes(w))];
}

/** An installed record's predicate, with the version and build the record itself names. */
function recordedPredicate(record: VerifiedRecord): ArtifactPredicate {
  return { ...record.predicate, clickhouse_version: record.version, build: record.build };
}

/** Whether the record read back is the one this call wrote: the same bytes as it is stored. */
function sameRecord(onDisk: VerifiedRecord, wrote: VerifiedRecord): boolean {
  return encodeRecord(onDisk) === encodeRecord(wrote);
}

/** A lock pins only a build this call trusts, whatever its record says of a bundle. */
function refuseUnsignedLock(policy: EntryPolicy, signer: Signer, platform: PlatformKey): void {
  if (policy.trusts(signer)) return;
  throw new ArtifactUntrustedError(`chtypes: --lock: no trusted signature covers the build for ${platform}, and a lock never pins an unsigned build`);
}

/** What `verifyManifestTrust` established for one platform manifest. */
export interface ManifestTrust {
  /** The verified signature, or `undefined` when the call proceeds unsigned (allow-unsigned). */
  readonly trust: TrustResult | undefined;
  /** The signed predicate, or under allow-unsigned the config blob's (`readUnsignedConfig`). */
  readonly predicate: ArtifactPredicate;
  /** The key id that verified the signature, `''` when unsigned. */
  readonly signedBy: string;
  readonly warnings: readonly string[];
  /** The referrers listing the trust step read, whose revocation candidates an install, a lock and an update check at no extra listing request. */
  readonly listing: ReferrerListing;
}

/**
 * The trust step of a fetch for one platform manifest (guide §4), exactly as
 * `ensure` takes it before anything is downloaded: a signature referrer of the
 * manifest verified under the trust list, its statement checked against the
 * manifest's layer, the platform and `request`; no signature that verifies is
 * `ArtifactUntrustedError` unless allow-unsigned is honored, when the config
 * blob's metadata stands in with a warning. A signed build is then checked by
 * the dev channel's ahead-of-registry rule (public issue #578: the alias for
 * its own fingerprint answered 404 on every base, and the tag's build is
 * signed for another), refused from the signed statement, before any layer is
 * requested. `chtypes resolve` takes the same step for every platform.
 *
 * The signature is looked up on every one of `bases`, not only on
 * `repositoryRoot`, the one that served the index.
 *
 * Under allow-unsigned a signature source that could not be read is that
 * source's own error (`unreadSource`): it does not say that nothing verifies.
 *
 * `installed` is an entry already installed under this manifest that the call
 * does not trust. When nothing verifies, allow-unsigned takes its metadata
 * rather than the config blob's, so the entry answers with no further request.
 *
 * `beforeUntrusted` runs just before a build is refused as untrusted, with the
 * listing: a revocation of it that verifies is the answer instead (`refuseRevoked`).
 */
export async function verifyManifestTrust(
  bases: readonly string[],
  repositoryRoot: string,
  manifest: ManifestInfo,
  aliasAbsent: boolean,
  platform: PlatformKey,
  request: string,
  options: FetchV1Options,
  baseReqOptions: Omit<RequestOptions, 'maxBytes'>,
  installed?: VerifiedRecord,
  beforeUntrusted?: (listing: ReferrerListing) => Promise<void>,
): Promise<ManifestTrust> {
  const info = platformInfo(platform);
  const listing = await readTrustListing(bases, manifest.digest, { ...baseReqOptions, maxBytes: 0 });
  const skipped: SkippedReferrers = { unreadable: 0 };
  const trust = await verifyAnyReferrerBundle(
    bases,
    manifest.digest,
    listing.signatures,
    trustOf(options),
    (statement) =>
      checkArtifactStatement(statement, PREDICATE_TYPE_ARTIFACT, manifest.layer.digest, {
        os: info.os,
        arch: info.architecture,
        requestedSpelling: request,
      }),
    { ...baseReqOptions, maxBytes: 0 },
    skipped,
  );
  if (trust === undefined) {
    if (!allowUnsigned(options)) {
      await beforeUntrusted?.(listing);
      throw new ArtifactUntrustedError(
        (activeChannel().overridable
          ? `chtypes: no referrer of ${manifest.digest} verified under a trusted key`
          : `chtypes: no referrer of ${manifest.digest} verified under the staging key ${activeChannel().keys.map((k) => k.keyid).join(', ')}`) +
          unsignedHint(options) +
          skippedDetail(skipped.unreadable) +
          listing.refused,
      );
    }
    const unread = unreadSource(listing, skipped);
    if (unread !== undefined) throw unread;
    if (installed !== undefined) {
      const recorded = recordedPredicate(installed);
      await aheadOfRegistry(aliasAbsent, recorded, () => cachedOwnBuild(options, platform, request));
      return { trust, predicate: recorded, signedBy: '', warnings: [TEXT_WARNING_UNSIGNED + listing.refused], listing };
    }
    const predicate = await readUnsignedConfig([repositoryRoot], manifest, platform, request, baseReqOptions);
    return { trust, predicate, signedBy: '', warnings: [TEXT_WARNING_UNSIGNED + listing.refused], listing };
  }
  const predicate = trust.statement.predicate as unknown as ArtifactPredicate;
  checkSignedPredicateFields(predicate);
  await aheadOfRegistry(aliasAbsent, predicate, () => cachedOwnBuild(options, platform, request));
  return { trust, predicate, signedBy: trust.signedBy, warnings: [], listing };
}

/**
 * Why a trust step that verified nothing cannot say that nothing verifies: no
 * base answered a lookup of the listing, or of a signature the listing names, or
 * what one served was not that signature. The first such failure, or `undefined`
 * when every lookup was answered (a 404 is an answer). A call that allows
 * unsigned artifacts fails with it instead of going on unsigned.
 */
function unreadSource(listing: ReferrerListing, skipped: SkippedReferrers): Error | undefined {
  return listing.unread ?? skipped.failure;
}

function lockPathOf(options: FetchV1Options): string {
  return options.lockPath ?? defaultLockPath();
}

/** The lock an update re-resolves: no lock file is `CHTYPES_ARTIFACT_PINNED`. */
async function lockToUpdate(options: FetchV1Options): Promise<LockFile> {
  const lockPath = lockPathOf(options);
  const lock = await readLock(lockPath);
  if (lock === undefined) throw new ArtifactPinnedError(`chtypes: update with no lock file at ${lockPath}`);
  return lock;
}

/**
 * The lock's pin for `request`/`platform`: no lock file, or a lock with no
 * entry for them, is `CHTYPES_ARTIFACT_PINNED`.
 */
async function lockedPin(request: string, platform: PlatformKey, options: FetchV1Options): Promise<LockPin> {
  const lockPath = lockPathOf(options);
  const lock = await readLock(lockPath);
  if (lock === undefined) {
    throw new ArtifactPinnedError(`chtypes: --frozen with no lock file at ${lockPath}; run \`fetch --lock\` first`);
  }
  const pin = getPin(lock, request, platform);
  if (pin === undefined) {
    throw new ArtifactPinnedError(`chtypes: ${lockPath} names no entry for ${request}/${platform}; re-lock with \`fetch --lock\``);
  }
  return pin;
}

/**
 * The installed build a lock pin names, with no network: an unpacked
 * directory named by the pinned manifest digest, in the cache or a system
 * directory, whose `verified.json` names a signer this call trusts, is for this
 * platform and records exactly the pinned manifest, layer and bundle digests
 * (public issues #414, #487). `undefined` when no installed build matches.
 */
async function installedByPin(request: string, platform: PlatformKey, options: FetchV1Options, pin: LockPin): Promise<Resolved | undefined> {
  return (await lookupByPin(request, platform, options, pin)).hit;
}

/**
 * `installedByPin`, also saying what else lies under the pinned manifest: a
 * record the call trusts that disagrees with the pin, and the entries passed
 * over because the call does not trust them, whether or not it allows unsigned
 * artifacts. Trust is asked before the pin is compared, in every searched
 * directory.
 */
async function lookupByPin(
  request: string,
  platform: PlatformKey,
  options: FetchV1Options,
  pin: LockPin,
): Promise<{ readonly hit: Resolved | undefined; readonly mismatch: boolean; readonly passedOver: PassedOver }> {
  const policy = entryPolicy(options);
  const passedOver = new PassedOver();
  let mismatch = false;
  const warnings = await probeRoots(
    searchRoots(options).map((r) => r.root),
    strictMode(options.strictCache),
  );
  for (const r of searchRoots(options)) {
    const dir = unpackedDir(r.root, hexOfDigest(pin.manifest));
    const record = await recordNow(dir, pin.manifest);
    if (record === undefined) continue; // nothing here, or another manifest's record: not installed
    if (!policy.trusts(record.signedBy)) {
      passedOver.note(record.signedBy);
      continue;
    }
    if (
      record.platform === platform &&
      record.layerDigest === pin.layer &&
      record.bundleDigest === pin.bundle
    ) {
      return { hit: resolvedFromRecord(record, platform, request, dir, r.source, true, warnings), mismatch: false, passedOver };
    }
    mismatch = true;
  }
  return { hit: undefined, mismatch, passedOver };
}

/** `--frozen --offline`: verify the installed build against the lock, with zero network. No lock entry, or an installed record that does not match the pin, is `CHTYPES_ARTIFACT_PINNED`; only entries the call does not trust under the pinned manifest is `CHTYPES_ARTIFACT_UNTRUSTED`; a pinned build that is not installed is `CHTYPES_ARTIFACT_MISSING`. It reads no bundle, so what it says of an untrusted entry is what every lookup says. */
async function resolveFrozenOffline(request: string, platform: PlatformKey, callOptions: FetchV1Options): Promise<Resolved> {
  const options = pinnedOptions(callOptions);
  const pin = await lockedPin(request, platform, options);
  const { hit, mismatch, passedOver } = await lookupByPin(request, platform, options, pin);
  if (hit === undefined) {
    if (mismatch) {
      throw new ArtifactPinnedError(`chtypes: --frozen --offline: the installed build for ${request} (${platform}) does not match the lock's pin ${pin.manifest}`);
    }
    if (passedOver.any()) throw passedOver.error(request, platform);
    throw new ArtifactMissingError(
      withNotes(
        `chtypes: --frozen --offline: the build the lock pins (${pin.manifest}) is not installed for ${request} (${platform})`,
        await missingNotes(options),
      ),
    );
  }
  return hit;
}

/** A pin whose version or build disagrees with the predicate, before anything else is read on the way. */
function throwOnPinDisagreement(what: string, predicate: ArtifactPredicate, pin: LockPin): void {
  const disagreement = pinDisagreement(what, predicate.clickhouse_version, predicate.build, pin.version, pin.build);
  if (disagreement !== undefined) throw new ArtifactPinnedError(disagreement);
}

/**
 * `--frozen`: exactly what the lock pins, by digest, and only signed: a pinned
 * bundle that does not verify under a key this call trusts is
 * `CHTYPES_ARTIFACT_UNTRUSTED` before the layer is requested, and the option
 * that allows unsigned artifacts has no part in it.
 */
async function ensureFrozen(request: string, platform: PlatformKey, callOptions: FetchV1Options, pin: LockPin): Promise<Resolved> {
  const options = pinnedOptions(callOptions);
  const root = cacheRoot(options.cacheDir);
  const policy = entryPolicy(options);
  // A build already installed under exactly the pinned digests is used as it
  // is: zero requests (guide §6; public issues #414 and #487).
  const installed = await installedByPin(request, platform, options, pin);
  const bases = resolveBases(options);
  const baseReqOptions = requestOptionsFor(options, bases);
  const rctx = revocationContext(options, baseReqOptions);
  // Under generation 2, the one listing a warm --frozen fetch makes (guide §6,
  // "Build-level revocation").
  if (installed !== undefined) return withWarnings(installed, withNew(await checkFrozenInstalled(rctx, installed), baseReqOptions.call.warnings));
  const trustedKeys = trustOf(options);
  const info = platformInfo(platform);

  // `--frozen` skips resolution and discovery entirely (guide §6): every
  // request is by digest — the manifest, the layer and the bundle blob all
  // come from the lock's own pin, from any configured base.
  const manifest = parseBuildManifest(
    pin.manifest,
    await fetchManifestBytesByDigest(bases, { mediaType: MEDIA_TYPE_MANIFEST, digest: pin.manifest }, { ...baseReqOptions, maxBytes: 0 }),
  );
  if (manifest.layer.digest !== pin.layer) {
    throw new ArtifactCorruptError(`chtypes: manifest ${manifest.digest}'s layer does not match the locked digest ${pin.layer}`);
  }
  const manifestHex = hexOfDigest(manifest.digest);
  const finalDir = unpackedDir(root, manifestHex);
  // The bundle, then (generation 2) the one revocation listing, and only then the
  // layer, so a revoked pin is never downloaded.
  const bundleBytes = await fetchBundleByDigest(bases, { mediaType: MEDIA_TYPE_BUNDLE, digest: pin.bundle }, { ...baseReqOptions, maxBytes: 0 });
  const verified = verifyBundleSignature(bundleBytes, trustedKeys);
  if (verified === undefined) throw new ArtifactUntrustedError(`chtypes: ${TEXT_PINNED_BUNDLE_NOT_VERIFIED}`);
  const statement = parseStatement(verified.payload);
  const predicate = checkArtifactStatement(statement, PREDICATE_TYPE_ARTIFACT, manifest.layer.digest, {
    os: info.os,
    arch: info.architecture,
    requestedSpelling: request,
  });
  checkSignedPredicateFields(predicate);
  throwOnPinDisagreement(WHAT_SIGNED, predicate, pin);
  let warnings: string[] = [];
  let pending: FoundRevocation | undefined;
  if (revocationOn()) {
    const sub = { ...subjectOfStatement(statement, pin.manifest, manifest.layer.digest, platform, request), dir: finalDir };
    if (!(await checkStored(rctx, sub, warnings))) {
      const out = await checkListing(rctx, sub, false);
      await settle(rctx, sub, out, false, warnings);
      pending = out.verified;
    }
  }

  const tempLayerPath = path.join(root, `.tmp-layer-${process.pid}-${randomBytes(6).toString('hex')}`);
  let layerBytes: Buffer | undefined;
  const stage = async (staging: string): Promise<VerifiedRecord> => {
    layerBytes ??= await fetchLayer(bases, manifest.layer, tempLayerPath, { ...baseReqOptions, maxBytes: 0 });
    const entries = await verifyAndUnpackLayerBytes(layerBytes, manifest.layer, staging);
    if (!entries.some((e) => e.name === predicate.library)) {
      throw new ArtifactUnpublishedError(`chtypes: the layer does not contain its own predicate's library`);
    }
    await verifyInstalledLibrary(
      path.join(staging, predicate.library),
      predicate.library_sha256,
      predicate.library_bytes,
      WHAT_SIGNED,
    );
    const record = buildRecord({
      platform,
      predicate,
      library: await measureLibrary(path.join(staging, predicate.library)),
      indexDigest: null,
      manifestDigest: manifest.digest,
      layerDigest: manifest.layer.digest,
      bundleDigest: pin.bundle,
      bundleManifestDigest: null,
      signedBy: verified.signedBy,
    });
    await writeVerifiedRecord(staging, record);
    return record;
  };
  const { onDisk, kept, wrote } = await installUntilUsable(
    root,
    finalDir,
    (signer, than) => policy.atLeastAsTrusted(signer, than),
    (signer) => policy.serves(signer),
    stage,
  ).finally(() => unlink(tempLayerPath).catch(() => {}));
  await storePending(rctx, finalDir, pending);
  if (onDisk === undefined) throw removedWhileHeld(request, finalDir);
  if (kept || !sameRecord(onDisk, wrote)) {
    // An entry another process put there, before this install or over it, is a
    // build used with no download, so it gets the check a pinned build found
    // installed gets.
    const used = resolvedFromRecord(onDisk, platform, request, finalDir, bases[0]!, true, []);
    warnings = withNew(warnings, await checkFrozenInstalled(rctx, used));
  }
  return servedFromRecord(policy, onDisk, platform, request, finalDir, printableUrl(bases[0]!), false, withNew(warnings, baseReqOptions.call.warnings));
}

/**
 * `update`: re-resolve every (request, platform) pair the existing lock
 * names against the current index and rewrite the lock from that fresh set
 * alone — never a merge with a stale entry (guide §6). A request with no
 * platform that verifies is dropped rather than carried over stale.
 */
async function updateLock(
  options: FetchV1Options,
  bases: readonly string[],
  baseReqOptions: Omit<RequestOptions, 'maxBytes'>,
  trustedKeys: readonly TrustedKey[],
  rctx: RevocationContext,
): Promise<string[]> {
  const existing = await lockToUpdate(options);
  let fresh: LockFile = emptyLock();
  const warnings: string[] = [];
  for (const [spelling, byPlatform] of Object.entries(existing.requests)) {
    for (const key of Object.keys(byPlatform)) {
      if (!isPlatformKey(key)) {
        fresh = withPin(fresh, spelling, key, byPlatform[key]!); // not this SDK's to resolve: kept as it was read
        continue;
      }
      const platformKey = key;
      const info = platformInfo(platformKey);
      const resolved = await resolveTag(bases, spelling, platformKey, { ...baseReqOptions, maxBytes: 0 });
      const listing = await readTrustListing(bases, resolved.manifest.digest, { ...baseReqOptions, maxBytes: 0 });
      const skipped: SkippedReferrers = { unreadable: 0 };
      const trust = await verifyAnyReferrerBundle(
        bases,
        resolved.manifest.digest,
        listing.signatures,
        trustedKeys,
        (statement) =>
          checkArtifactStatement(statement, PREDICATE_TYPE_ARTIFACT, resolved.manifest.layer.digest, {
            os: info.os,
            arch: info.architecture,
            requestedSpelling: spelling,
          }),
        { ...baseReqOptions, maxBytes: 0 },
        skipped,
      );
      if (trust === undefined) {
        const unread = allowUnsigned(options) ? unreadSource(listing, skipped) : undefined;
        if (unread !== undefined) throw unread;
        continue;
      }
      // A revoked build on any platform the update would pin refuses it.
      if (revocationOn()) {
        const sub = subjectOfStatement(trust.statement, resolved.manifest.digest, resolved.manifest.layer.digest, platformKey, spelling);
        const out = await checkReadListing(rctx, listing, sub, false);
        await settle(rctx, sub, out, false, warnings);
      }
      const predicate = trust.statement.predicate as unknown as ArtifactPredicate;
      fresh = withPin(fresh, spelling, platformKey, {
        version: predicate.clickhouse_version,
        build: predicate.build,
        manifest: resolved.manifest.digest,
        layer: resolved.manifest.layer.digest,
        bundle: trust.bundleDigest,
      });
    }
  }
  await writeLock(lockPathOf(options), fresh);
  return warnings;
}

async function writeLockEntry(
  request: string,
  platform: PlatformKey,
  record: VerifiedRecord,
  policy: EntryPolicy,
  options: FetchV1Options,
  bases: readonly string[],
  repositoryRoot: string,
  indexBytes: Buffer,
  baseReqOptions: Omit<RequestOptions, 'maxBytes'>,
  rctx: RevocationContext,
): Promise<string[]> {
  // Asked again of the entry on disk after the install step: it may not be the one this call verified.
  refuseUnsignedLock(policy, record.signedBy, platform);
  const warnings: string[] = [];
  const lockPath = lockPathOf(options);
  let lock: LockFile = (await readLock(lockPath)) ?? emptyLock();
  lock = withPin(lock, request, platform, {
    version: record.version,
    build: record.build,
    manifest: record.manifestDigest,
    layer: record.layerDigest,
    bundle: record.bundleDigest ?? '',
  });

  if (options.lockAllPlatforms !== false) {
    const manifests = items(field(readJson(indexBytes).value, 'manifests'));
    const trustedKeys = trustOf(options);
    for (const m of manifests) {
      const p = field(m, 'platform');
      const key = `${asString(field(p, 'os'))}-${asString(field(p, 'architecture'))}`;
      if (key === platform) continue; // already pinned above, with its layer downloaded
      if (!isPlatformKey(key)) continue;
      const digest = asString(field(m, 'digest'));
      let otherManifest: Awaited<ReturnType<typeof fetchManifestByDigest>> | undefined;
      let listing: ReferrerListing | undefined;
      let trust: TrustResult | undefined;
      const skipped: SkippedReferrers = { unreadable: 0 };
      try {
        otherManifest = await fetchManifestByDigest([repositoryRoot], digest, { ...baseReqOptions, maxBytes: 0 });
        const otherInfo = platformInfo(key);
        const layerDigest = otherManifest.layer.digest;
        listing = await readTrustListing(bases, otherManifest.digest, { ...baseReqOptions, maxBytes: 0 });
        trust = await verifyAnyReferrerBundle(
          bases,
          otherManifest.digest,
          listing.signatures,
          trustedKeys,
          (statement) =>
            checkArtifactStatement(statement, PREDICATE_TYPE_ARTIFACT, layerDigest, {
              os: otherInfo.os,
              arch: otherInfo.architecture,
              requestedSpelling: request,
            }),
          { ...baseReqOptions, maxBytes: 0 },
          skipped,
        );
      } catch (err) {
        // What ends the call fails the write: it is never a platform to leave out.
        if (endsCall(err, baseReqOptions.signal)) throw err;
        // Best-effort: a platform whose bundle cannot be fetched/verified is
        // left out of the lock rather than failing the whole write.
        continue;
      }
      if (trust === undefined || otherManifest === undefined || listing === undefined) {
        const unread = allowUnsigned(options) && listing !== undefined ? unreadSource(listing, skipped) : undefined;
        if (unread !== undefined) throw unread;
        continue;
      }
      // A revoked build on any platform the lock would pin refuses the write,
      // whatever the override says (`revocationContext` drops it for a lock).
      if (revocationOn()) {
        const sub = subjectOfStatement(trust.statement, otherManifest.digest, otherManifest.layer.digest, key, request);
        const out = await checkReadListing(rctx, listing, sub, false);
        await settle(rctx, sub, out, false, warnings);
      }
      const otherPredicate = trust.statement.predicate as unknown as ArtifactPredicate;
      lock = withPin(lock, request, key, {
        version: otherPredicate.clickhouse_version,
        build: otherPredicate.build,
        manifest: otherManifest.digest,
        layer: otherManifest.layer.digest,
        bundle: trust.bundleDigest,
      });
    }
  }

  await writeLock(lockPath, lock);
  return warnings;
}

// ------------------------------------------------------------------ fetchSigned

export interface FetchSignedResult {
  readonly path: string;
  readonly statement: unknown;
  readonly digests: { readonly manifest: string; readonly layer: string };
  /** Empty when a signature verified; one warning when the call went on unsigned (allow-unsigned). */
  readonly warnings: readonly string[];
}

/**
 * The generic signed-artifact fetch (guide §9): `repository` is a full
 * repository root (like a base — see `types.ts`'s `endpointUrl`), or a list of
 * them to ask in order, as a fetch asks its bases; `ref` a
 * manifest's digest, never a tag (guide §3). Fetches the manifest, downloads and verifies its single
 * layer, and verifies a referrer bundle of `predicateType` against it, which
 * any of the repositories may list (`readListing`); a signature source that
 * could not be read fails the call, as a build's does (`unreadSource`) —
 * `predicateType` and subject digest only (`checkGenericStatement`): these
 * objects' predicate shapes are not yet specified (blocked on the producer,
 * plan §1.2), so the caller reads `statement.predicate` itself. Returns the
 * verified blob's path on disk (written into this layout's `blobs/`, not
 * unpacked — unpacking is this fetch's caller's job, since goldens and
 * fixtures are not necessarily tarballs).
 *
 * For `predicateType` = `PREDICATE_TYPE_GOLDENS`, `ref` is instead a
 * PLATFORM manifest digest: the registry is append-only, so a corrected
 * goldens set is a second goldens referrer of it, and the result is the
 * highest-`revision` verified one (`goldens.ts`, guide §9). It is read from one
 * repository: a list of any other length is an error, so that none is left out
 * unsaid.
 */
export async function fetchSigned(
  repository: string | readonly string[],
  ref: string,
  predicateType: string,
  callOptions: FetchV1Options = {},
): Promise<FetchSignedResult> {
  noteIgnoredOverrides(callOptions);
  checkReference(ref);
  const named = channelRepositories(typeof repository === 'string' ? [repository] : repository);
  if (predicateType === PREDICATE_TYPE_GOLDENS && named.length !== 1) {
    throw new RangeError(`chtypes: a goldens fetch reads one repository, not ${named.length}`);
  }
  const options = await prepareCall(callOptions, named);
  const repositories = addressesOf(named);
  const root = cacheRoot(options.cacheDir);
  await ensureLayout(root);
  const baseReqOptions = requestOptionsFor(options, repositories);
  const trustedKeys = trustOf(options);

  if (predicateType === PREDICATE_TYPE_GOLDENS) {
    return fetchGoldens(repositories[0] as string, ref, root, trustedKeys, allowUnsigned(options), { ...baseReqOptions, maxBytes: 0 });
  }

  const manifest = await fetchManifestByDigest(repositories, ref, { ...baseReqOptions, maxBytes: 0 });
  const layerBytes = await fetchBlobBytesByDigest(repositories, manifest.layer, { ...baseReqOptions, maxBytes: 0 });

  const listing = await readTrustListing(repositories, manifest.digest, { ...baseReqOptions, maxBytes: 0 });
  const skipped: SkippedReferrers = { unreadable: 0 };
  const trust = await verifyAnyReferrerBundle(
    repositories,
    manifest.digest,
    listing.signatures,
    trustedKeys,
    (statement) => checkGenericStatement(statement, predicateType, manifest.layer.digest),
    { ...baseReqOptions, maxBytes: 0 },
    skipped,
  );
  if (trust === undefined) {
    if (!allowUnsigned(options)) {
      throw new ArtifactUntrustedError(`chtypes: no referrer of ${manifest.digest} verified under a trusted key${skippedDetail(skipped.unreadable)}${listing.refused}`);
    }
    const unread = unreadSource(listing, skipped);
    if (unread !== undefined) throw unread;
  }

  const dest = await installBlob(root, hexOfDigest(manifest.layer.digest), layerBytes);
  return {
    path: dest,
    statement: trust?.statement,
    digests: { manifest: manifest.digest, layer: manifest.layer.digest },
    warnings: withNew(trust === undefined ? [TEXT_WARNING_UNSIGNED + listing.refused] : [], baseReqOptions.call.warnings),
  };
}

/**
 * The repositories `fetchSigned` reads: the caller's when the active contract
 * honors a base, else the contract's own, with one warning when the caller
 * named any other (the dev channel's goldens are its own release's referrers,
 * signed with the staging key; rule r6).
 */
function channelRepositories(caller: readonly string[]): readonly string[] {
  const channel = activeChannel();
  if (channel.overridable) return caller;
  const own = channel.bases[0] as string;
  if (caller.some((repository) => repository !== '' && repository !== own)) warnIgnored("fetchSigned's repository argument");
  return [own];
}

/**
 * `fetchSigned` for the goldens predicate type: the highest-revision verified
 * goldens referrer of the platform manifest `subject`.
 *
 * Every candidate is verified on its own (its blob against its descriptor,
 * its own signature referrer, the statement's subject against the blob
 * digest, the predicateType). A candidate that fails is skipped: never
 * chosen, never a tie. If none verifies, the first failure is thrown. A
 * VERIFIED candidate whose `revision` is unusable is not skipped: it could be
 * the newest document, and quietly choosing an older set is the stale pick
 * this rule exists to prevent.
 *
 * A document for which any bundle verifies is a signed one, and never an
 * unsigned choice. When no document has a bundle that both verifies and names
 * it, and some document's verified bundle names something else, the call is
 * that document's `ArtifactCorruptError`, wherever it is listed and whether or
 * not the call allows unsigned artifacts.
 */
async function fetchGoldens(
  repository: string,
  subject: string,
  root: string,
  trustedKeys: readonly TrustedKey[],
  allowUnsigned: boolean,
  reqOptions: RequestOptions,
): Promise<FetchSignedResult> {
  const listed = await discoverSignatureCandidates(repository, subject, GOLDENS_ARTIFACT_TYPE, reqOptions);
  if (listed.length === 0) throw new ArtifactUnpublishedError(`chtypes: no goldens referrer for ${subject}`);

  const verified: GoldensCandidate[] = [];
  const unsigned: { manifest: string; blob: string; bytes: Buffer }[] = [];
  let firstFailure: unknown;
  const note = (err: unknown): void => {
    firstFailure ??= err;
  };
  let mismatched: ArtifactCorruptError | undefined;
  const seen = new Set<string>();

  for (const referrer of listed) {
    if (seen.has(referrer.digest)) continue;
    seen.add(referrer.digest);
    let blob: Buffer;
    let blobDigest: string;
    try {
      const manifest = await fetchManifestByDigest([repository], referrer.digest, reqOptions);
      blobDigest = manifest.layer.digest;
      if (manifest.layer.size !== undefined && manifest.layer.size > GOLDENS_MAX_BYTES) {
        throw new ArtifactCorruptError(`chtypes: goldens manifest ${referrer.digest} names a document of ${manifest.layer.size} bytes, over the ${GOLDENS_MAX_BYTES}-byte limit`);
      }
      blob = await fetchBlobBytesByDigest([repository], manifest.layer, reqOptions);
    } catch (err) {
      // What ends the call is the answer, never a candidate to pass over.
      if (!(err instanceof FetchV1Error) || endsCall(err, reqOptions.signal)) throw err;
      note(err);
      continue;
    }

    let found: GoldensCandidate | undefined;
    const bundles = await discoverSignatureCandidates(repository, referrer.digest, MEDIA_TYPE_BUNDLE, reqOptions);
    for (const bundleRef of bundles) {
      let bundleBytes: Buffer;
      let bundleDigest: string;
      try {
        const bundleManifest = signatureManifest(referrer.digest, bundleRef.digest, await fetchReferrerManifestBytes([repository], bundleRef.digest, reqOptions), reqOptions);
        if (bundleManifest === undefined) continue;
        bundleDigest = bundleManifest.layer.digest;
        bundleBytes = await fetchBundleByDigest([repository], bundleManifest.layer, reqOptions);
      } catch (err) {
        if (endsCall(err, reqOptions.signal)) throw err;
        continue;
      }
      const signed = verifyBundleSignature(bundleBytes, trustedKeys);
      if (signed === undefined) {
        note(new ArtifactUntrustedError(`chtypes: no goldens signature of ${referrer.digest} verifies under a trusted key`));
        continue;
      }
      let statement: ReturnType<typeof parseStatement>;
      try {
        statement = parseStatement(signed.payload);
        checkGenericStatement(statement, PREDICATE_TYPE_GOLDENS, blobDigest);
      } catch (err) {
        if (!(err instanceof ArtifactCorruptError)) throw err;
        mismatched ??= err;
        continue;
      }
      found = {
        manifest: referrer.digest,
        blob: blobDigest,
        revision: statementRevision(signed.payload),
        bytes: blob,
        predicate: statement.predicate,
        signedBy: signed.signedBy,
        bundle: bundleDigest,
      };
      break;
    }
    if (found !== undefined) verified.push(found);
    else unsigned.push({ manifest: referrer.digest, blob: blobDigest, bytes: blob });
  }

  let chosen: { manifest: string; blob: string; bytes: Buffer; predicate: unknown };
  let warnings: readonly string[] = [];
  if (verified.length > 0) {
    chosen = selectGoldens(verified);
  } else if (mismatched !== undefined) {
    // Before the unsigned choice: that document is signed, so it is never one of them.
    throw mismatched;
  } else if (allowUnsigned && unsigned.length === 1) {
    chosen = { ...unsigned[0]!, predicate: undefined };
    warnings = [TEXT_WARNING_UNSIGNED];
  } else if (allowUnsigned && unsigned.length > 1) {
    throw new ArtifactCorruptError(
      `chtypes: ${unsigned.length} unsigned goldens documents of ${subject}: no signature to read a revision from, so none can be chosen`,
    );
  } else if (firstFailure !== undefined) {
    throw firstFailure;
  } else {
    throw new ArtifactUntrustedError(`chtypes: no goldens referrer of ${subject} verifies under a trusted key`);
  }

  const dest = await installBlob(root, hexOfDigest(chosen.blob), chosen.bytes);
  return { path: dest, statement: chosen.predicate, digests: { manifest: chosen.manifest, layer: chosen.blob }, warnings: withNew(warnings, reqOptions.call?.warnings ?? []) };
}

// ---------------------------------------------------------------------- listTags

/** The published lines: exactly two numeric parts, no leading zeros (Go's `lineTag`). */
const LINE_SPELLING = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;

/** Compares two version spellings component by component, numerically. */
export function compareSpellings(a: string, b: string): number {
  const pa = a.split('.').map(Number);
  const pb = b.split('.').map(Number);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const d = (pa[i] ?? -1) - (pb[i] ?? -1);
    if (d !== 0) return d;
  }
  return 0;
}

/**
 * The lines a repository publishes: `GET tags/list` from the first base that
 * has the repository, every tag that is not a two-part line (three- and
 * four-part versions, aliases, the `sha256-<hex>` referrers fallback tags,
 * symbolic tags) dropped, the rest in ascending numeric order. A tag names a
 * line, not a platform: whether a platform is offered is that tag's index,
 * which only a resolve reads. A next page is followed through the `Link`
 * header.
 */
export async function listTags(options: FetchV1Options = {}): Promise<readonly string[]> {
  noteIgnoredOverrides(options);
  checkSettings(options);
  const bases = resolveBases(options);
  const reqOptions = { ...requestOptionsFor(options, bases), maxBytes: TAGS_LIST_MAX_BYTES };
  const { value, failures } = await overBases(bases, reqOptions, async (base) => {
    const tags = new Set<string>();
    let url: string | undefined = endpointUrl(base, '/tags/list');
    try {
      for (let page = 0; url !== undefined && page < MAX_TAG_PAGES; page++) {
        const res = await requestObject(base, url, reqOptions);
        if (res.status === 404) return page === 0 ? {} : { value: tags };
        if (res.status !== 200) return { failure: new SourceUnreachableError(`chtypes: ${res.url} returned unexpected status ${res.status}`) };
        for (const tag of tagsIn(res.body, res.url)) {
          if (LINE_SPELLING.test(tag)) tags.add(tag);
        }
        url = nextPage(url, res.link);
      }
    } catch (err) {
      if (!(err instanceof SourceUnreachableError)) throw err;
      return { failure: err };
    }
    return { value: tags };
  });
  if (value !== undefined) return [...value].sort(compareSpellings);
  throw failureOf(failures) ?? new ArtifactUnpublishedError(`chtypes: no base serves a tag list (${bases.map(printableUrl).join(', ')})`);
}

/** How many pages of one tag list are read. */
const MAX_TAG_PAGES = 64;

/** The tags of one page. Anything that is not a list of strings, or repeats a key, is `CHTYPES_ARTIFACT_CORRUPT`. */
function tagsIn(body: Buffer, url: string): readonly string[] {
  const { value, failure } = readJson(body);
  if (value === undefined) throw new ArtifactCorruptError(`chtypes: ${url} is not a tag list: ${failure}`);
  const tags = field(value, 'tags');
  const list = items(tags);
  if (value.kind !== 'object' || (tags !== undefined && tags.kind !== 'array' && tags.kind !== 'null') || list.some((t) => t.kind !== 'string')) {
    throw new ArtifactCorruptError(`chtypes: ${url} is not a tag list`);
  }
  return list.map((t) => asString(t));
}

/** The next page a `Link` header names, on the origin of this one only. */
function nextPage(url: string, link: readonly string[]): string | undefined {
  const named = /<([^>]+)>\s*;\s*rel="?next"?/.exec(link.join(', '))?.[1];
  const from = parseHttpAddress(url);
  if (named === undefined || typeof from === 'string') return undefined;
  const next = nextHop(from, [named]);
  return typeof next !== 'string' && sameOrigin(from, next) ? next.target.toString() : undefined;
}
