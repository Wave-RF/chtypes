/**
 * Trust (`docs/guides/fetch-v1.md` §4): verifying one Sigstore bundle v0.3 by
 * hand — never a Sigstore client library, which cannot verify a key-only
 * bundle at all (`layout-v2.md` §4.3). `node:crypto`'s `verify(null, …)` is
 * ed25519 (no digest algorithm to name), matching Go `crypto/ed25519`,
 * Python's own RFC 8032 verifier and Rust's `ed25519-dalek` — the primitive
 * every binding already ships for v0.
 *
 * The split this module enforces (guide §4): a bundle whose SIGNATURE does
 * not verify under any trusted key is simply "not this one" — a caller tries
 * the next referrer and only reports `UNTRUSTED` once every candidate has
 * failed this way. A bundle whose signature DOES verify but whose STATEMENT
 * fails a content check (wrong predicateType, wrong subject, wrong platform,
 * wrong version, a duplicate JSON key) is `CORRUPT` **immediately** — an
 * authentically-signed statement that asserts the wrong thing is a real
 * inconsistency, never something to paper over by trying another referrer.
 */

import { createHash, createPublicKey, verify as cryptoVerify } from 'node:crypto';
import { activeChannel } from './channel.js';
import {
  DSSE_MAX_SIGNATURES,
  DSSE_PAYLOAD_TYPE,
  ED25519_PUBLIC_KEY_BYTES,
  ED25519_REFUSED_PUBLIC_KEYS_HEX,
  MEDIA_TYPE_BUNDLE,
  SPELLING_REGEX,
} from './constants.gen.js';
import { ArtifactCorruptError, FetchV1Error } from './errors.js';
import { endsCall, isNotFound, newCall, type RequestOptions, warnOnce } from './http.js';
import { fetchBundleByDigest, fetchReferrerManifestBytes, type ManifestInfo, parseManifest } from './oci.js';
import { printSigned } from './printed.js';
import type { ReferrerDescriptor } from './referrers.js';
import { type JsonFailure, readJson, readJsonObject, toPlain } from './strictjson.js';
import type { ArtifactPredicate, Statement, TrustedKey } from './types.js';
import { hexOfDigest } from './types.js';

// -------------------------------------------------------------- strict JSON

/**
 * `bytes` as a plain JS value, refusing a duplicate key **anywhere** in the
 * document (guide §4's "a duplicate key anywhere in the statement's JSON is
 * CORRUPT"; `strictjson.ts`). A document that repeats a key is not valid.
 */
export function parseJsonNoDuplicates(bytes: Buffer): unknown {
  const { value, failure } = readJson(bytes);
  if (value === undefined) throw new ArtifactCorruptError(`chtypes: not a single valid JSON value: ${failure}`);
  return toPlain(value);
}

// ------------------------------------------------------------------- ed25519

/** DSSE's pre-authentication encoding (PAE): `DSSEv1 LEN(type) SP type LEN(body) SP body`. */
/** A key's id: `sha256-first16hex`, the first 16 hex characters of sha256 over the raw 32-byte public key (`spec/fetch-v1/constants.json`, `trust.keyid_algorithm`). */
export function keyIdOfRawKey(publicKeyHex: string): string {
  return createHash('sha256').update(Buffer.from(publicKeyHex, 'hex')).digest('hex').slice(0, 16);
}

export function dssePAE(payloadType: string, payload: Buffer): Buffer {
  const typeBytes = Buffer.from(payloadType, 'utf8');
  return Buffer.concat([
    Buffer.from('DSSEv1 ', 'ascii'),
    Buffer.from(String(typeBytes.length), 'ascii'),
    Buffer.from(' ', 'ascii'),
    typeBytes,
    Buffer.from(' ', 'ascii'),
    Buffer.from(String(payload.length), 'ascii'),
    Buffer.from(' ', 'ascii'),
    payload,
  ]);
}

/**
 * Whether the Ed25519 key that ends a raw public key, a whole Ed25519 key or a
 * composite one, names a point of small order. Anyone can sign for such a key,
 * so no trust list may hold one.
 */
export function isSmallOrderKey(publicKey: Buffer): boolean {
  const hex = publicKey.subarray(-ED25519_PUBLIC_KEY_BYTES).toString('hex');
  return (ED25519_REFUSED_PUBLIC_KEYS_HEX as readonly string[]).includes(hex);
}

/** Verifies one ed25519 signature over `message` against a raw 32-byte public key given as hex. */
export function verifyEd25519(publicKeyHex: string, message: Buffer, signature: Buffer): boolean {
  const keyBytes = Buffer.from(publicKeyHex, 'hex');
  if (keyBytes.length !== 32) return false;
  let keyObject: ReturnType<typeof createPublicKey>;
  try {
    keyObject = createPublicKey({
      key: { kty: 'OKP', crv: 'Ed25519', x: keyBytes.toString('base64url') },
      format: 'jwk',
    });
  } catch {
    return false;
  }
  try {
    return cryptoVerify(null, message, keyObject, signature);
  } catch {
    return false;
  }
}

// -------------------------------------------------------------------- bundle

interface ParsedEnvelope {
  readonly payloadType: string;
  readonly payload: Buffer;
  /** Whether the envelope's `payload` string is standard base64, padded. */
  readonly payloadIsBase64: boolean;
  /** How many entries the envelope's `signatures` array holds, of any shape. */
  readonly signatureCount: number;
  readonly signatures: readonly { readonly sig: Buffer; readonly keyid: string | undefined }[];
}

const BASE64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;

/**
 * Parses a Sigstore bundle v0.3's DSSE envelope. A malformed or
 * unexpectedly-shaped bundle among several referrer candidates is "not
 * usable", not a hard failure — `null` lets the caller move on to the next
 * candidate instead of raising `CORRUPT` for bytes nothing has authenticated
 * yet. That includes a bundle whose JSON repeats a key in any object, which
 * `parseJsonNoDuplicates` refuses.
 */
function parseEnvelope(bundleBytes: Buffer): ParsedEnvelope | null {
  let bundle: unknown;
  try {
    bundle = parseJsonNoDuplicates(bundleBytes);
  } catch {
    return null;
  }
  if (bundle === null || typeof bundle !== 'object') return null;
  const envelope = (bundle as Record<string, unknown>)['dsseEnvelope'];
  if (envelope === null || typeof envelope !== 'object') return null;
  const e = envelope as Record<string, unknown>;
  const payloadType = e['payloadType'];
  const payloadB64 = e['payload'];
  const signaturesRaw = e['signatures'];
  if (typeof payloadType !== 'string' || typeof payloadB64 !== 'string' || !Array.isArray(signaturesRaw)) return null;
  let payload: Buffer;
  try {
    payload = Buffer.from(payloadB64, 'base64');
  } catch {
    return null;
  }
  if (signaturesRaw.length > DSSE_MAX_SIGNATURES) return null;
  const signatures: { sig: Buffer; keyid: string | undefined }[] = [];
  for (const row of signaturesRaw) {
    if (row === null || typeof row !== 'object') continue;
    const sigB64 = (row as Record<string, unknown>)['sig'];
    const keyid = (row as Record<string, unknown>)['keyid'];
    if (typeof sigB64 !== 'string') continue;
    try {
      signatures.push({ sig: Buffer.from(sigB64, 'base64'), keyid: typeof keyid === 'string' ? keyid : undefined });
    } catch {
      // Not valid base64 — skip this one signature, not the whole bundle.
    }
  }
  return { payloadType, payload, payloadIsBase64: BASE64_RE.test(payloadB64), signatureCount: signaturesRaw.length, signatures };
}

/**
 * Whether `bundleBytes` is a signature bundle this fetcher reads: a JSON
 * object with a DSSE envelope of the in-toto payload type, a base64 payload
 * and from one to `DSSE_MAX_SIGNATURES` signatures. A referrer whose bundle is not one never
 * verifies, and `verifyAnyReferrerBundle` counts it as skipped unreadable.
 */
export function isReadableBundle(bundleBytes: Buffer): boolean {
  const envelope = parseEnvelope(bundleBytes);
  if (envelope === null) return false;
  return envelope.payloadType === DSSE_PAYLOAD_TYPE && envelope.payloadIsBase64 && envelope.signatureCount > 0;
}

/**
 * Throws unless `manifest`'s one layer is of the bundle media type: a
 * signature referrer is exactly that (guide §4), and a caller trying several
 * referrers passes over one that is not.
 */
export function requireBundleLayer(manifest: ManifestInfo): void {
  if (manifest.layer.mediaType !== MEDIA_TYPE_BUNDLE) {
    throw new ArtifactCorruptError(
      `chtypes: signature referrer ${manifest.digest}'s layer has another media type than ${MEDIA_TYPE_BUNDLE}`,
    );
  }
}

/**
 * What a `CHTYPES_ARTIFACT_UNTRUSTED` message ends with when `n` referrers of
 * the signature artifactType were skipped as unreadable: ones that could not
 * be fetched, are not one layer of the bundle media type, or hold no bundle
 * this fetcher reads (guide §4). Empty for `n === 0`.
 */
export function skippedDetail(n: number): string {
  return n === 0 ? '' : `; unreadable referrers skipped: ${n}`;
}

/** Where `verifyAnyReferrerBundle` counts the candidates it skipped as unreadable. */
export interface SkippedReferrers {
  unreadable: number;
  /** The first candidate whose manifest or bundle could not be read, as that read's own error: no base answered for it, or what one served was not it. Whether it verifies is unknown. A 404 is an answer. */
  failure?: Error;
}

/**
 * Attempts to verify one bundle's DSSE signature against `trustedKeys`.
 * Returns the trusted key id that verified it, or `undefined` when none did
 * (including an unparseable bundle) — callers try the next candidate.
 *
 * This checks the SIGNATURE only. The caller parses and checks the
 * statement's content afterward, using the authenticated `payload` bytes.
 */
export function verifyBundleSignature(
  bundleBytes: Buffer,
  trustedKeys: readonly TrustedKey[],
): { readonly signedBy: string; readonly payload: Buffer } | undefined {
  const envelope = parseEnvelope(bundleBytes);
  if (envelope === null) return undefined;
  if (envelope.payloadType !== DSSE_PAYLOAD_TYPE) return undefined;
  const pae = dssePAE(envelope.payloadType, envelope.payload);
  for (const sig of envelope.signatures) {
    for (const key of trustedKeys) {
      if (verifyEd25519(key.ed25519Hex, pae, sig.sig)) {
        return { signedBy: key.keyid, payload: envelope.payload };
      }
    }
  }
  return undefined;
}

/**
 * Parses an already-authenticated DSSE payload into a `Statement`, refusing
 * a duplicate key anywhere (guide §4). Call this only after
 * `verifyBundleSignature` has returned a `signedBy` for these exact bytes —
 * parsing content checks are meaningless, and must never run, on bytes no
 * signature has covered.
 */
export function parseStatement(payload: Buffer): Statement {
  const { value: json, failure } = readJsonObject(payload);
  if (json === undefined) throw new ArtifactCorruptError(`chtypes: the signed statement is not valid JSON: ${failure}`);
  const value = toPlain(json);
  const v = value as Record<string, unknown>;
  const type = v['_type'];
  const predicateType = v['predicateType'];
  const predicate = v['predicate'];
  const subject = v['subject'];
  if (typeof type !== 'string' || typeof predicateType !== 'string') {
    throw new ArtifactCorruptError('chtypes: the statement is missing _type or predicateType');
  }
  if (predicate === null || typeof predicate !== 'object' || Array.isArray(predicate)) {
    throw new ArtifactCorruptError('chtypes: the statement predicate is not an object');
  }
  if (!Array.isArray(subject) || subject.length === 0) {
    throw new ArtifactCorruptError('chtypes: the statement names no subject');
  }
  const parsedSubjects = subject.map((s) => {
    if (s === null || typeof s !== 'object') throw new ArtifactCorruptError('chtypes: a statement subject is not an object');
    const row = s as Record<string, unknown>;
    const digest = row['digest'];
    const name = row['name'];
    if (digest === null || typeof digest !== 'object') throw new ArtifactCorruptError('chtypes: a subject has no digest');
    const sha256 = (digest as Record<string, unknown>)['sha256'];
    if (typeof sha256 !== 'string') throw new ArtifactCorruptError('chtypes: a subject digest has no sha256');
    return { name: typeof name === 'string' ? name : '', digest: { sha256 } };
  });
  return {
    _type: type,
    predicateType,
    predicate: predicate as Record<string, unknown>,
    subject: parsedSubjects,
  };
}

// --------------------------------------------------------- content checking

/** `clickhouse_version`'s relationship to the original request spelling (guide §4). */
export function versionWithinRequest(actualVersion: string, requestedSpelling: string): boolean {
  const actual = actualVersion.split('.');
  const requested = requestedSpelling.split('.');
  if (requested.length > actual.length) return false;
  for (let i = 0; i < requested.length; i++) {
    if (requested[i] !== actual[i]) return false;
  }
  return true;
}

export interface ArtifactStatementCheck {
  readonly os: string;
  readonly arch: string;
  /**
   * Omit only when there is no one request to check against yet —
   * `localverify.ts`'s local-blob scan verifies a pre-seeded entry on its
   * own terms first, and the caller checks the resulting predicate's own
   * `clickhouse_version` against whatever request prompted the scan
   * afterward. Every other caller always supplies this.
   */
  readonly requestedSpelling?: string;
}

/**
 * The full statement check for a **platform artifact** manifest (guide §4):
 * predicateType, subject digest, `abi` (never `abi_revision`), os/arch and
 * — when `check.requestedSpelling` is given — the version-within-request
 * rule. Throws `ArtifactCorruptError` naming the first failing check.
 */
export function checkArtifactStatement(
  statement: Statement,
  expectedPredicateType: string,
  expectedLayerDigest: string,
  check: ArtifactStatementCheck,
): ArtifactPredicate {
  if (statement.predicateType !== expectedPredicateType) {
    throw new ArtifactCorruptError(
      `chtypes: statement predicateType is ${printSigned('predicateType', statement.predicateType)}, expected ${expectedPredicateType}`,
    );
  }
  const expectedHex = hexOfDigest(expectedLayerDigest);
  if (statement.subject[0]?.digest.sha256 !== expectedHex) {
    throw new ArtifactCorruptError(
      `chtypes: statement subject digest does not match the manifest's own layer digest`,
    );
  }
  const p = statement.predicate;
  // The active contract's generation: 2 on the ABI v2 dev channel (rule r6),
  // so a 1.x build's abi-1 predicate is refused there.
  const abi = activeChannel().abi;
  if (p['abi'] !== abi) {
    throw new ArtifactCorruptError(`chtypes: statement predicate.abi is ${printSigned('abi', p['abi'])}, not ${abi}`);
  }
  if (p['os'] !== check.os || p['arch'] !== check.arch) {
    throw new ArtifactCorruptError(
      `chtypes: statement predicate is for ${printSigned('os', p['os'])}-${printSigned('arch', p['arch'])}, not ${check.os}-${check.arch}`,
    );
  }
  const version = p['clickhouse_version'];
  if (typeof version !== 'string') {
    throw new ArtifactCorruptError(`chtypes: statement predicate.clickhouse_version is not a string`);
  }
  if (check.requestedSpelling !== undefined && new RegExp(SPELLING_REGEX).test(check.requestedSpelling) && !versionWithinRequest(version, check.requestedSpelling)) {
    throw new ArtifactCorruptError(
      `chtypes: statement predicate.clickhouse_version ${printSigned('clickhouse_version', version)} does not lie within requested ${JSON.stringify(check.requestedSpelling)}`,
    );
  }
  return p as unknown as ArtifactPredicate;
}

/**
 * The reduced statement check `fetchSigned` uses for goldens and fixtures
 * (guide §9): predicateType and subject digest only. These objects' own
 * predicate shapes are not yet specified (blocked on the producer, plan
 * §1.2), so `fetchSigned`'s caller reads `statement.predicate` itself.
 */
export function checkGenericStatement(statement: Statement, expectedPredicateType: string, expectedLayerDigest: string): void {
  if (statement.predicateType !== expectedPredicateType) {
    throw new ArtifactCorruptError(
      `chtypes: statement predicateType is ${printSigned('predicateType', statement.predicateType)}, expected ${expectedPredicateType}`,
    );
  }
  const expectedHex = hexOfDigest(expectedLayerDigest);
  if (statement.subject[0]?.digest.sha256 !== expectedHex) {
    throw new ArtifactCorruptError("chtypes: statement subject digest does not match the fetched object's own layer digest");
  }
}

// --------------------------------------------------------- end-to-end trust

export interface TrustResult {
  readonly statement: Statement;
  /** The trusted key id that verified it, or the fixture test key's id under `trust: "test"`. */
  readonly signedBy: string;
  /** The digest of the verified bundle blob itself (the referrer manifest's layer), as a lock pin's `bundle` records it. */
  readonly bundleDigest: string;
  /** The digest of the referrer manifest that carried the bundle. */
  readonly bundleManifestDigest: string;
}

/** What a listed referrer's manifest is: one layer to read, or why it is not one. */
export type ReferrerManifest =
  | { readonly manifest: ManifestInfo }
  /** `unread`: it is no JSON object, or repeats a key. */
  | { readonly manifest?: undefined; readonly unread?: JsonFailure; readonly reason: string };

/** Reads a listed referrer's manifest from its bytes: a signature's, or with any layer a revocation's. */
export function readReferrerManifest(digest: string, bytes: Buffer, signature: boolean): ReferrerManifest {
  const { failure: unread } = readJsonObject(bytes);
  if (unread !== undefined) return { unread, reason: `its manifest could not be read: ${unread}` };
  try {
    const manifest = parseManifest(digest, bytes);
    if (signature) requireBundleLayer(manifest);
    return { manifest };
  } catch (err) {
    if (err instanceof FetchV1Error) return { reason: err.message };
    throw err;
  }
}

/**
 * The manifest of a listed signature of `subject`, or `undefined` when these
 * bytes are not one whose single layer is a bundle. One that cannot be read at
 * all is also one warning of the call.
 */
export function signatureManifest(subject: string, digest: string, bytes: Buffer, options: Pick<RequestOptions, 'call'>): ManifestInfo | undefined {
  const read = readReferrerManifest(digest, bytes, true);
  if (read.manifest === undefined && read.unread !== undefined) {
    warnOnce(options.call ?? newCall(), `chtypes: signature ${digest} for manifest ${subject} could not be read and is ignored`);
  }
  return read.manifest;
}

/**
 * Fetches and verifies a signature of `subject` among `candidates`, the signature
 * referrers a listing named (`referrers.ts`), from `bases`: each one's own
 * manifest-then-layer hop (a referrer is itself a small OCI artifact; its layer
 * blob holds the actual bundle JSON), tried in order until one verifies. Each
 * document is asked of every base in order until one serves it.
 *
 * `checkContent` is the caller's statement check (`checkArtifactStatement`
 * for the main artifact, `checkGenericStatement` for `fetchSigned`) — it
 * throws `ArtifactCorruptError` on a content mismatch, and that throw
 * propagates immediately, out of this function, without trying further
 * candidates (this module's header explains why).
 *
 * A candidate whose manifest or layer cannot even be fetched is skipped
 * (treated the same as a signature that failed to verify) rather than
 * aborting the whole search — a dangling or unreachable referrer should not
 * prevent trying another.
 *
 * `skipped` counts the candidates skipped as unreadable: one that could not be
 * fetched or is not one layer of the bundle media type (`requireBundleLayer`),
 * and one whose bundle is not readable (`isReadableBundle`). A readable bundle
 * no trusted key signed is not counted. It also keeps the first failure that
 * leaves open whether a candidate verifies.
 *
 * Returns `undefined` when no candidate's signature verified under any
 * trusted key at all — the caller raises `ArtifactUntrustedError` (or
 * honors allow-unsigned).
 */
export async function verifyAnyReferrerBundle(
  bases: readonly string[],
  subject: string,
  candidates: readonly ReferrerDescriptor[],
  trustedKeys: readonly TrustedKey[],
  checkContent: (statement: Statement) => void,
  options: RequestOptions,
  skipped: SkippedReferrers,
): Promise<TrustResult | undefined> {
  // A candidate's document, or `undefined` when it could not be read.
  const read = async (document: Promise<Buffer>): Promise<Buffer | undefined> => {
    try {
      return await document;
    } catch (err) {
      if (endsCall(err, options.signal)) throw err; // never a reason to try the next candidate
      if (!isNotFound(err)) skipped.failure ??= err instanceof Error ? err : new Error(String(err));
      return undefined;
    }
  };
  for (const candidate of candidates) {
    const manifestBytes = await read(fetchReferrerManifestBytes(bases, candidate.digest, options));
    const referrerManifest = manifestBytes === undefined ? undefined : signatureManifest(subject, candidate.digest, manifestBytes, options);
    const bundleBytes = referrerManifest === undefined ? undefined : await read(fetchBundleByDigest(bases, referrerManifest.layer, options));
    if (referrerManifest === undefined || bundleBytes === undefined) {
      skipped.unreadable += 1;
      continue;
    }
    const verified = verifyBundleSignature(bundleBytes, trustedKeys);
    if (verified === undefined) {
      if (!isReadableBundle(bundleBytes)) skipped.unreadable += 1;
      continue;
    }
    const statement = parseStatement(verified.payload);
    checkContent(statement);
    return { statement, signedBy: verified.signedBy, bundleDigest: referrerManifest.layer.digest, bundleManifestDigest: referrerManifest.digest };
  }
  return undefined;
}
