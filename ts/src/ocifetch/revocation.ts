/**
 * Build-level revocation (`docs/guides/fetch-v1.md`, "Build-level revocation";
 * public issue #625). A revocation is a signed referrer of a platform manifest,
 * read from the listing its signature lookup reads; one that verifies refuses the
 * build with `ArtifactRevokedError` and is stored in the build's cache entry, and
 * one that does not is ignored with one warning. A 410 whose body's
 * `errors[0].detail.revoked` is an object is the same code (`retired.ts`). A
 * status that cannot be read fails open with one warning, or in strict mode is the
 * transport's error. Generation 2 only (`Channel.revocation`): the v1 contract has
 * none of it.
 *
 * A status that could not be read is a warning of every call that uses the build.
 *
 * Four paths check, each with its own budget:
 *
 *   - an install, of a signed build or of one the call takes unsigned, reads its
 *     revocation candidates from the trust listing it already made, under the
 *     retry table;
 *   - `--frozen` reads one listing, warm or cold, under the retry table;
 *   - a build already installed and used without a download (a registry open,
 *     preload, an ensure that finds it installed) is checked with one attempt per
 *     base, no backoff, and one deadline for the whole check, and the answer of a
 *     check that was completed is kept in the process (the memo below);
 *   - `--lock` and `update` refuse a revoked build on every platform they pin.
 */

import { createHash, randomBytes } from 'node:crypto';
import { readFile, rename, unlink, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { activeChannel } from './channel.js';
import {
  CACHE_REVOCATION_RECORD,
  CODE_SOURCE_FORBIDDEN,
  CODE_SOURCE_UNAUTHORIZED,
  CODE_SOURCE_UNREACHABLE,
  PREDICATE_TYPE_REVOCATION,
  STATEMENT_TYPE,
} from './constants.gen.js';
import { isReadableBundle, parseStatement, readReferrerManifest, verifyBundleSignature } from './dsse.js';
import { EntryPolicy } from './entrypolicy.js';
import {
  type Advisory,
  ArtifactCorruptError,
  ArtifactRevokedError,
  FetchV1Error,
  type FetchV1ErrorCode,
  SourceForbiddenError,
  SourceUnauthorizedError,
  SourceUnreachableError,
  type Revocation,
  TrustConfigurationError,
} from './errors.js';
import { type CallState, endsCall, type RequestOptions } from './http.js';
import { unpackedDir } from './layout.js';
import { fetchBundleByDigest, fetchReferrerManifestBytes } from './oci.js';
import { printDigest, printSigned } from './printed.js';
import { printableUrl } from './redirect.js';
import { type ReferrerDescriptor, type ReferrerListing, readListing } from './referrers.js';
import { sanitizeRetiredText } from './retired.js';
import { repeatsAKey } from './strictjson.js';
import { hexOfDigest, type Resolved, type Statement, type TrustedKey } from './types.js';

// ------------------------------------------------------------------ the context

/** What one revocation check reads from the call's options, derived once (`ensure.ts`'s `revocationContext`). */
export interface RevocationContext {
  /** The configured bases, in order. */
  readonly bases: readonly string[];
  /** The trust list the build itself is checked under. */
  readonly trustedKeys: readonly TrustedKey[];
  /** The request options every fetch over `bases` sends (`requestOptionsFor`). */
  readonly request: Omit<RequestOptions, 'maxBytes'> & { readonly call: CallState };
  /** The cache root a writable entry lies under. */
  readonly cacheRoot: string;
  /** Every directory a lookup searches, in order: the cache root, then each system directory. A stored revocation is looked for in all of them. */
  readonly roots: readonly string[];
  readonly offline: boolean;
  /** Per call, and never with a lock or an update (`revocationContext` drops it). */
  readonly allowRevoked: boolean;
  /** A revocation status that cannot be read is the transport's error, not a warning. */
  readonly requireRevocationCheck: boolean;
}

/** Whether the active contract has revocation at all. */
export function revocationOn(): boolean {
  return activeChannel().revocation;
}

// ------------------------------------------------------------------- the subject

/**
 * The build a check concerns: its own digests and signed predicate, and its
 * installed entry (`dir`) when it has one, writable when that entry is in the
 * user cache. An `unsigned` build is one no signature this call trusts covers:
 * only its two digests say which build it is, and nothing here reads its
 * `predicate`, `version` or `build`.
 */
export interface RevocationSubject {
  readonly unsigned: boolean;
  readonly manifest: string;
  readonly layer: string;
  readonly predicate: Readonly<Record<string, unknown>>;
  readonly version: string;
  readonly platform: string;
  readonly build: string;
  readonly request: string;
  readonly dir: string;
  readonly writable: boolean;
}

function underDir(root: string, dir: string): boolean {
  const rel = path.relative(root, dir);
  return rel !== '' && rel !== '.' && !rel.startsWith('..') && !path.isAbsolute(rel);
}

/** The subject an installed build's `Resolved` names. The call's own trust list says whether the build is signed, whatever signer its record names. */
export function subjectOf(ctx: RevocationContext, res: Resolved): RevocationSubject {
  return {
    unsigned: !new EntryPolicy(ctx.trustedKeys, false).trusts(res.signedBy),
    manifest: res.digests.manifest,
    layer: res.digests.layer,
    predicate: res.predicate as unknown as Readonly<Record<string, unknown>>,
    version: res.version,
    platform: res.platform,
    build: res.build,
    request: res.request,
    dir: res.dir,
    writable: res.dir !== '' && underDir(ctx.cacheRoot, res.dir),
  };
}

function stringPredicate(pred: Readonly<Record<string, unknown>>, key: string): string {
  const v = pred[key];
  return typeof v === 'string' ? v : '';
}

/** The subject of a build not yet installed: the signed statement verified for it, or `undefined` for a build the call takes unsigned. */
export function subjectOfStatement(statement: Statement | undefined, manifest: string, layer: string, platform: string, request: string): RevocationSubject {
  const pred = statement?.predicate ?? {};
  return {
    unsigned: statement === undefined,
    manifest,
    layer,
    predicate: pred,
    version: stringPredicate(pred, 'clickhouse_version'),
    platform,
    build: stringPredicate(pred, 'build'),
    request,
    dir: '',
    writable: false,
  };
}

// ---------------------------------------------------------------- verification

function isInt(v: unknown): v is number {
  return typeof v === 'number' && Number.isInteger(v);
}

/**
 * One revocation bundle against `sub` (the guide's five rules): the signature
 * under `keys`, the statement and predicate types, the subject and manifest, the
 * build's identity, and the advisory's shape. The revocation, or why it does not
 * verify. A signed payload that is not a statement is ignored, never CORRUPT,
 * unless it repeats a key: a statement a trusted key signed that says two things
 * is `repeatedKey`, and no answer (`verdictOn`).
 *
 * An unsigned build has no identity to compare but its digests: the
 * revocation's own members must still be an integer and strings, and its
 * version and build are the ones to print, made safe as its other strings are.
 */
export function verifyRevocation(
  body: Buffer,
  keys: readonly TrustedKey[],
  sub: RevocationSubject,
): { readonly revocation: Revocation; readonly version: string } | { readonly reason: string; readonly repeatedKey?: true } {
  const signed = verifyBundleSignature(body, keys);
  if (signed === undefined) return { reason: isReadableBundle(body) ? 'no signature verifies under a trusted key' : 'its bundle could not be read' };
  if (repeatsAKey(signed.payload)) return { reason: 'the signed statement is not valid JSON: duplicate key', repeatedKey: true };
  let st: Statement;
  try {
    st = parseStatement(signed.payload);
  } catch (err) {
    if (err instanceof ArtifactCorruptError) return { reason: err.message };
    throw err;
  }
  if (st._type !== STATEMENT_TYPE) return { reason: `statement _type is ${printSigned('_type', st._type)}, expected ${STATEMENT_TYPE}` };
  if (st.predicateType !== PREDICATE_TYPE_REVOCATION) {
    return { reason: `predicateType is ${printSigned('predicateType', st.predicateType)}, expected ${PREDICATE_TYPE_REVOCATION}` };
  }
  const layerHex = sub.layer.startsWith('sha256:') ? sub.layer.slice('sha256:'.length) : sub.layer;
  if (!st.subject.some((s) => s.digest.sha256 === layerHex)) return { reason: `no subject digest is the build's layer ${sub.layer}` };
  const pred = st.predicate;
  const m = pred['manifest'];
  if (m !== sub.manifest) return { reason: `predicate manifest is ${printSigned('manifest', m)}, not the build's ${sub.manifest}` };
  const got = pred['abi'];
  const want = sub.predicate['abi'];
  if (sub.unsigned) {
    if (!isInt(got)) return { reason: 'predicate abi is not an integer' };
  } else if (!isInt(got) || !isInt(want) || got !== want) {
    return { reason: `predicate abi is ${printSigned('abi', got)}, not the build's ${printSigned('abi', want)}` };
  }
  for (const f of ['abi_fingerprint', 'os', 'arch', 'clickhouse_version', 'build']) {
    const g = pred[f];
    const w = sub.predicate[f];
    if (sub.unsigned) {
      if (typeof g !== 'string') return { reason: `predicate ${f} is not a string` };
    } else if (typeof g !== 'string' || typeof w !== 'string' || g !== w) return { reason: `predicate ${f} is ${printSigned(f, g)}, not the build's ${printSigned(f, w)}` };
  }
  const adv = pred['advisory'];
  const advObj = adv !== null && typeof adv === 'object' && !Array.isArray(adv) ? (adv as Record<string, unknown>) : {};
  const id = advObj['id'];
  const url = advObj['url'];
  if (typeof id !== 'string' || id === '' || typeof url !== 'string' || url === '') {
    return { reason: 'predicate advisory does not name an id and a URL' };
  }
  const strs: Record<string, string> = {};
  for (const f of ['class', 'summary', 'superseded_by', 'revoked_at']) {
    const v = pred[f];
    if (typeof v !== 'string') return { reason: `predicate ${f} is not a string` };
    strs[f] = v;
  }
  const advisory: Advisory = {
    id: sanitizeRetiredText(id),
    url: sanitizeRetiredText(url),
    class: sanitizeRetiredText(strs['class']!),
    summary: sanitizeRetiredText(strs['summary']!),
    build: sub.unsigned ? sanitizeRetiredText(stringPredicate(pred, 'build')) : sub.build,
    supersededBy: sanitizeRetiredText(strs['superseded_by']!),
    revokedAt: sanitizeRetiredText(strs['revoked_at']!),
  };
  return {
    revocation: { signed: true, manifest: sub.manifest, advisories: [advisory] },
    version: sub.unsigned ? sanitizeRetiredText(stringPredicate(pred, 'clickhouse_version')) : sub.version,
  };
}

/**
 * The guide's message for a verified revocation: `<version> <platform> build
 * <build> (manifest <digest>) is revoked: <id> <url> (<class>); superseded by
 * build <superseded_by>: <summary>`, a part whose field is empty left out. The
 * version and build are the build's own, or for an unsigned one the revocation's.
 */
export function revokedText(sub: RevocationSubject, found: Pick<FoundRevocation, 'revocation' | 'version'>): string {
  const a = found.revocation.advisories[0]!;
  const [version, build] = sub.unsigned ? [found.version, a.build] : [sub.version, sub.build];
  let msg = `${version} ${sub.platform} build ${build} (manifest ${sub.manifest}) is revoked: ${a.id} ${a.url}`;
  if (a.class !== '') msg += ` (${a.class})`;
  if (a.supersededBy !== '') msg += `; superseded by build ${a.supersededBy}`;
  if (a.summary !== '') msg += `: ${a.summary}`;
  return msg;
}

// ------------------------------------------------------------------- the outcome

/** One verified revocation: the bundle, for the stored record, and what it says. */
export interface FoundRevocation {
  readonly bundle: Buffer;
  readonly revocation: Revocation;
  /** The revoked build's version, as `verifyRevocation` answers it. */
  readonly version: string;
}

/** Why a status could not be read: the text, and the code the transport's error carries in strict mode. */
export interface Unread {
  readonly text: string;
  readonly code: FetchV1ErrorCode;
}

/**
 * What one check learned: a verified revocation, the warnings for the candidates
 * it ignored, and, when it could not read the status, why.
 */
export interface RevocationOutcome {
  verified: FoundRevocation | undefined;
  readonly warnings: string[];
  unread: Unread | undefined;
}

function codeOf(err: unknown): FetchV1ErrorCode {
  if (err instanceof SourceUnauthorizedError) return CODE_SOURCE_UNAUTHORIZED;
  if (err instanceof SourceForbiddenError) return CODE_SOURCE_FORBIDDEN;
  return CODE_SOURCE_UNREACHABLE;
}

function requestFor(ctx: RevocationContext, single: boolean, signal: AbortSignal | undefined): RequestOptions {
  return { ...ctx.request, maxBytes: 0, ...(single ? { single: true } : {}), ...(signal !== undefined ? { signal } : {}) };
}

/** What is said of a failure that is no fetch error, which is this package's own: its kind alone, because nothing says what its text holds. */
function unexpected(err: unknown): string {
  return `the check failed unexpectedly (${err instanceof Error ? err.name : typeof err})`;
}

/** One referrer's bundle, its manifest by digest and then its one layer, or why those bytes are none. */
async function fetchReferrerBundle(bases: readonly string[], cand: ReferrerDescriptor, options: RequestOptions): Promise<{ readonly body: Buffer } | { readonly reason: string }> {
  const read = readReferrerManifest(cand.digest, await fetchReferrerManifestBytes(bases, cand.digest, options), false);
  return read.manifest === undefined ? { reason: read.reason } : { body: await fetchBundleByDigest(bases, read.manifest.layer, options) };
}

/** `verifyRevocation` of the one `name` says, where a signed statement that repeats a key is `ArtifactCorruptError`: no call goes past it. */
function verdictOn(name: string, body: Buffer, ctx: RevocationContext, sub: RevocationSubject): FoundRevocation | { readonly reason: string } {
  const v = verifyRevocation(body, ctx.trustedKeys, sub);
  if ('revocation' in v) return { bundle: body, revocation: v.revocation, version: v.version };
  if (v.repeatedKey === true) throw new ArtifactCorruptError(`chtypes: revocation ${name} for manifest ${sub.manifest}: ${v.reason}`);
  return v;
}

/**
 * Fetches and verifies each revocation candidate in turn; the first that
 * verifies is the answer. A candidate no base served leaves the status unread,
 * and so does one that arrived as other bytes than its digest's or over its limit;
 * one that is there and does not verify is ignored with a warning. Its only errors
 * are what ends the call (`endsCall`) and `verdictOn`'s.
 */
async function checkCandidates(
  ctx: RevocationContext,
  bases: readonly string[],
  cands: readonly ReferrerDescriptor[],
  sub: RevocationSubject,
  single: boolean,
  signal?: AbortSignal,
): Promise<RevocationOutcome> {
  const out: RevocationOutcome = { verified: undefined, warnings: [], unread: undefined };
  for (const cand of cands) {
    const name = printDigest(cand.digest);
    let read: { readonly body: Buffer } | { readonly reason: string };
    try {
      read = await fetchReferrerBundle(bases, cand, requestFor(ctx, single, signal));
    } catch (err) {
      if (endsCall(err, signal === undefined ? ctx.request.signal : undefined)) throw err;
      out.unread = { text: `revocation ${name} could not be read: ${err instanceof FetchV1Error ? err.message : unexpected(err)}`, code: codeOf(err) };
      continue;
    }
    const verdict = 'body' in read ? verdictOn(name, read.body, ctx, sub) : read;
    if ('revocation' in verdict) {
      out.verified = verdict;
      return out;
    }
    out.warnings.push(`chtypes: revocation ${name} for manifest ${sub.manifest} does not verify and is ignored: ${verdict.reason}`);
  }
  return out;
}

/**
 * One network check of `sub`: its listing, then what `checkReadListing` makes of
 * it. A check without a `signal` of its own ends with the call it belongs to, and
 * as it (`endedBySignal`); past its own one its status is unread.
 */
export async function checkListing(ctx: RevocationContext, sub: RevocationSubject, single: boolean, signal?: AbortSignal): Promise<RevocationOutcome> {
  const l = await readListing(ctx.bases, sub.manifest, requestFor(ctx, single, signal));
  if (signal === undefined && l.ended !== undefined) throw l.ended;
  return checkReadListing(ctx, l, sub, single, signal);
}

/**
 * The check over a listing already read, with no listing request of its own:
 * its revocation candidates. The status is unread when no listing names a
 * signature, and when a base was skipped, unless a revocation verifies: that one
 * counts whichever base lists it.
 */
export async function checkReadListing(
  ctx: RevocationContext,
  l: ReferrerListing,
  sub: RevocationSubject,
  single: boolean,
  signal?: AbortSignal,
): Promise<RevocationOutcome> {
  if (!l.found) {
    const text = l.failure === undefined ? 'the listing names no signature' : `${shownBases(l.skipped)} could not be asked for its listing: ${l.failure.message}`;
    return { verified: undefined, warnings: [], unread: { text, code: codeOf(l.failure) } };
  }
  const out = await checkCandidates(ctx, ctx.bases, l.revocations, sub, single, signal);
  if (l.failure !== undefined && l.decided !== undefined) out.unread ??= { text: skippedText(l.skipped, l.decided, l.failure), code: codeOf(l.failure) };
  return out;
}

/** Bases as a message lists them. */
function shownBases(bases: readonly string[]): string {
  return bases.map(printableUrl).join(', ');
}

/** The cause when `skipped` gave no listing before the one of `decided`. No other order of the bases helps when `decided` is one of them. */
function skippedText(skipped: readonly string[], decided: string, failure: Error): string {
  if (skipped.includes(decided)) return failure.message;
  const [first, then] = [shownBases(skipped), shownBases([decided])];
  return `${first} gave no listing, and ${then}, asked after it, shows no valid revocation; try again, take ${first} out of the list, or put ${then} first: ${failure.message}`;
}

/**
 * The guide's fail-open warning, without the `chtypes: ` every warning starts
 * with: `revocation status not checked for manifest <digest> (bases: <base>,
 * <base>): <cause>`.
 */
function notCheckedText(sub: RevocationSubject, bases: readonly string[], cause: string): string {
  return `revocation status not checked for manifest ${sub.manifest} (bases: ${shownBases(bases)}): ${cause}`;
}

function strictError(unread: Unread, text: string): Error {
  const message = `chtypes: ${text}`;
  if (unread.code === CODE_SOURCE_UNAUTHORIZED) return new SourceUnauthorizedError(message);
  if (unread.code === CODE_SOURCE_FORBIDDEN) return new SourceForbiddenError(message);
  return new SourceUnreachableError(message);
}

/**
 * Turns an outcome into the call's answer, its warnings pushed on `warn`: a
 * verified revocation is stored in an installed, writable entry (when `store`)
 * and refuses the build, or with the override becomes one warning; an unread
 * status is one warning, or in strict mode the transport's error.
 */
export async function settle(ctx: RevocationContext, sub: RevocationSubject, out: RevocationOutcome, store: boolean, warn: string[]): Promise<void> {
  warn.push(...out.warnings);
  if (out.verified !== undefined) {
    if (store && sub.writable) {
      // A read-only cache still refuses, for this call and process.
      await writeRevocationRecord(sub.dir, out.verified.bundle).catch(() => {});
    }
    const text = revokedText(sub, out.verified);
    if (ctx.allowRevoked) {
      warn.push(`chtypes: allowing a revoked build: ${text}`);
      return;
    }
    throw new ArtifactRevokedError(`chtypes: ${text}`, out.verified.revocation);
  }
  if (out.unread !== undefined) {
    const text = notCheckedText(sub, ctx.bases, out.unread.text);
    if (ctx.requireRevocationCheck) throw strictError(out.unread, text);
    warn.push(`chtypes: ${text}`);
  }
}

// ------------------------------------------------------------------ the stored record

/** Stores a verified revocation's bundle, byte for byte, in an installed build's entry: a temporary file, then a rename. */
export async function writeRevocationRecord(dir: string, bundle: Buffer): Promise<void> {
  const dest = path.join(dir, CACHE_REVOCATION_RECORD);
  const existing = await readFile(dest).catch(() => undefined);
  if (existing !== undefined && existing.equals(bundle)) return;
  const tmp = path.join(dir, `.${CACHE_REVOCATION_RECORD}.tmp-${process.pid}-${randomBytes(6).toString('hex')}`);
  try {
    await writeFile(tmp, bundle);
    await rename(tmp, dest);
  } catch (err) {
    await unlink(tmp).catch(() => {});
    throw err;
  }
}

/** The revocation an install let through under the override, stored in the entry it installed (a failed write is ignored). */
export async function storePending(ctx: RevocationContext, dir: string, pending: FoundRevocation | undefined): Promise<void> {
  if (pending !== undefined && dir !== '' && underDir(ctx.cacheRoot, dir)) {
    await writeRevocationRecord(dir, pending.bundle).catch(() => {});
  }
}

/**
 * The stored revocation of `sub`'s manifest, the one every stored-record check
 * and `chtypes verify` read: its record in `sub`'s own entry, then in the entry
 * of the same manifest in every other searched root, in order. The first that
 * verifies is the answer, so a revocation known in one root refuses the build
 * from any of them.
 *
 * Each is verified against `sub`, the build being answered, never against the
 * `verified.json` beside it: that one may belong to an entry this call does not
 * trust. One that does not verify is named in `ignored`, and the next is tried.
 */
async function findStored(ctx: RevocationContext, sub: RevocationSubject, ignored: string[]): Promise<FoundRevocation | undefined> {
  const entry = hexOfDigest(sub.manifest);
  const dirs = [...(sub.dir === '' ? [] : [sub.dir]), ...ctx.roots.map((root) => unpackedDir(root, entry))];
  const seen = new Set<string>();
  for (const dir of dirs) {
    const file = path.join(dir, CACHE_REVOCATION_RECORD);
    if (seen.has(path.resolve(file))) continue;
    seen.add(path.resolve(file));
    let body: Buffer;
    try {
      body = await readFile(file);
    } catch {
      continue;
    }
    const v = verdictOn(`record ${file}`, body, ctx, sub);
    if ('revocation' in v) return v;
    ignored.push(`chtypes: revocation record ${file} for manifest ${sub.manifest} does not verify and is ignored: ${v.reason}`);
  }
  return undefined;
}

/**
 * Checks `sub`'s stored revocation (`findStored`): verified, it decides the
 * call (returns `true`; a refusal is thrown); one that does not verify is a
 * warning, and the call goes on.
 */
export async function checkStored(ctx: RevocationContext, sub: RevocationSubject, warn: string[]): Promise<boolean> {
  const found = await findStored(ctx, sub, warn);
  if (found === undefined) return false;
  await settle(ctx, sub, { verified: found, warnings: [], unread: undefined }, false, warn);
  return true;
}

/**
 * For a build no trusted signature covers, in a call that takes none unsigned:
 * refuses it as revoked, and not as untrusted, when a revocation of it verifies,
 * a stored one or one of the listing `l` its signature was looked for in. When
 * none does, or one cannot be read, this answers nothing and says nothing. A 410
 * is the call's error. A call with the override is left to the other refusal.
 */
export async function refuseRevoked(ctx: RevocationContext, l: ReferrerListing, sub: RevocationSubject): Promise<void> {
  if (!revocationOn() || ctx.allowRevoked) return;
  const found = (await findStored(ctx, sub, [])) ?? (await checkCandidates(ctx, ctx.bases, l.revocations, sub, false)).verified;
  if (found !== undefined) await settle(ctx, sub, { verified: found, warnings: [], unread: undefined }, true, []);
}

/** The stored revocation of `res` (`findStored`), and its message (`chtypes verify`'s). */
export async function storedRevocation(ctx: RevocationContext, res: Resolved): Promise<{ readonly revocation: Revocation; readonly text: string } | undefined> {
  const sub = subjectOf(ctx, res);
  const found = await findStored(ctx, sub, []);
  return found === undefined ? undefined : { revocation: found.revocation, text: revokedText(sub, found) };
}

/** The check every call that answers from the cache with no request makes (`--offline`, `--frozen --offline`): the stored record. */
export async function checkInstalledStored(ctx: RevocationContext, res: Resolved): Promise<readonly string[]> {
  if (!revocationOn()) return [];
  const warn: string[] = [];
  await checkStored(ctx, subjectOf(ctx, res), warn);
  return warn;
}

/** `--frozen`'s check of the build installed under its pin: the stored record, then one listing under the retry table. */
export async function checkFrozenInstalled(ctx: RevocationContext, res: Resolved): Promise<readonly string[]> {
  if (!revocationOn()) return [];
  const warn: string[] = [];
  const sub = subjectOf(ctx, res);
  if (await checkStored(ctx, sub, warn)) return warn;
  const out = await checkListing(ctx, sub, false);
  await settle(ctx, sub, out, true, warn);
  return warn;
}

// ------------------------------------------------------------------------ the memo

/** How a check ended for every call that waits for it: what it found, or the error each of them has (a 410, a revocation that `verdictOn` refuses to judge, or a check of a signature that itself failed). */
type CheckEnd = Pick<RevocationOutcome, 'verified' | 'unread'> & { readonly error?: FetchV1Error | TrustConfigurationError };

/** What this process remembers of its installed-build checks. No key in it can be read back: each is a SHA-256. */
interface Memo {
  /** By `checkKey`: the check in progress, or the answer of one that was completed. It never rejects. */
  readonly checks: Map<string, Promise<CheckEnd>>;
  /** By `basesKey`: until when, on `performance.now()`'s clock, bases that ran a check into its deadline are not asked again. */
  readonly late: Map<string, number>;
}

/**
 * The memo, filed under the active channel's `revocationMemoKey`, which every
 * channel this package defines shares, so a process has one.
 */
const memos = new WeakMap<object, Memo>();

function memo(): Memo {
  const key = activeChannel().revocationMemoKey;
  let m = memos.get(key);
  if (m === undefined) {
    m = { checks: new Map(), late: new Map() };
    memos.set(key, m);
  }
  return m;
}

function sha256Of(parts: readonly unknown[]): string {
  return createHash('sha256').update(JSON.stringify(parts)).digest('hex');
}

/** The members of a signed build's predicate that a revocation's are compared with. */
const COMPARED = ['abi', 'abi_fingerprint', 'os', 'arch', 'clickhouse_version', 'build'] as const;

/**
 * What a completed check's answer is kept by: everything it depends on (guide,
 * "What a process keeps of a check"). The override, strict mode and the cache
 * directory are not among it.
 */
function checkKey(ctx: RevocationContext, sub: RevocationSubject): string {
  const facts = sub.unsigned ? null : COMPARED.map((f) => sub.predicate[f]);
  const keys = ctx.trustedKeys.map((k) => [k.keyid, k.algorithm, k.publicKeyHex]).sort();
  return sha256Of([sub.manifest, sub.layer, facts, keys, basesKey(ctx)]);
}

/** The bases a check asks, in order, with the token that goes with its requests. */
function basesKey(ctx: RevocationContext): string {
  return sha256Of([ctx.bases, ctx.request.token || null]);
}

/** One network check under the installed-build check's budget. Passing the deadline is an unread status, and `late`. */
async function checkWithDeadline(ctx: RevocationContext, sub: RevocationSubject): Promise<RevocationOutcome & { readonly late: boolean }> {
  const deadlineSeconds = activeChannel().revocationCheckSeconds;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), deadlineSeconds * 1000);
  try {
    const out = await checkListing(ctx, sub, true, controller.signal);
    const late = out.verified === undefined && out.unread !== undefined && controller.signal.aborted;
    if (late) out.unread = { ...out.unread!, text: `the check passed its ${deadlineSeconds}s deadline: ${out.unread!.text}` };
    return { ...out, late };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * The one check that every call with `key` waits for. It belongs to none of
 * them. Its answer stays under `key`; a check that could not be completed leaves
 * nothing there. `ignored` takes its warnings about revocations that do not
 * verify, which are the call's that began it and are never kept.
 */
async function sharedCheck(ctx: RevocationContext, sub: RevocationSubject, key: string, { checks, late }: Memo, ignored: string[]): Promise<CheckEnd> {
  let end: CheckEnd;
  try {
    const out = await checkWithDeadline(ctx, sub);
    ignored.push(...out.warnings);
    if (out.late) late.set(basesKey(ctx), performance.now() + activeChannel().revocationRetrySeconds * 1000);
    else late.delete(basesKey(ctx));
    end = { verified: out.verified, unread: out.verified === undefined ? out.unread : undefined };
  } catch (err) {
    const known = err instanceof FetchV1Error || err instanceof TrustConfigurationError;
    if (known) late.delete(basesKey(ctx));
    end = known ? { verified: undefined, unread: undefined, error: err } : { verified: undefined, unread: { text: unexpected(err), code: CODE_SOURCE_UNREACHABLE } };
  }
  if (end.error !== undefined || end.unread !== undefined) checks.delete(key);
  return end;
}

/** Whether the bases of `ctx` ran a check into its deadline a short while ago. */
function askedInVain(ctx: RevocationContext, { late }: Memo): boolean {
  const key = basesKey(ctx);
  const until = late.get(key);
  if (until === undefined) return false;
  if (performance.now() < until) return true;
  late.delete(key);
  return false;
}

/**
 * The installed-build check: the stored record, then, unless offline, the kept
 * answer, the check in progress with the same key, or one of its own, with one
 * attempt per base, no backoff and one deadline. A call that does not require the
 * check starts none over bases that did not answer the last one in time. A check
 * that could not be completed is each waiting call's own warning or refusal, and
 * nothing of it is kept but that time. Warnings go on `warn`; a refusal is thrown.
 */
export async function checkInstalledOnce(ctx: RevocationContext, res: Resolved, warn: string[]): Promise<void> {
  if (!revocationOn()) return;
  const sub = subjectOf(ctx, res);
  if ((await checkStored(ctx, sub, warn)) || ctx.offline) return;
  const kept = memo();
  const key = checkKey(ctx, sub);
  const ignored: string[] = [];
  let check = kept.checks.get(key);
  if (check === undefined) {
    if (!ctx.requireRevocationCheck && askedInVain(ctx, kept)) {
      const { revocationCheckSeconds: deadline, revocationRetrySeconds: retry } = activeChannel();
      const text = `the last check over these bases passed its ${deadline}s deadline, and for ${retry}s after it they are not asked again`;
      return settle(ctx, sub, { verified: undefined, warnings: [], unread: { text, code: CODE_SOURCE_UNREACHABLE } }, false, warn);
    }
    check = sharedCheck(ctx, sub, key, kept, ignored);
    kept.checks.set(key, check);
  }
  const { verified, unread, error } = await check;
  if (error !== undefined) throw error;
  await settle(ctx, sub, { verified, warnings: ignored, unread }, true, warn);
}
