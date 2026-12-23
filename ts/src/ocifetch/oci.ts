/**
 * Resolve (`docs/guides/fetch-v1.md` §3): the version spelling check, the
 * multi-base tag GET returning an OCI image index, platform selection, and
 * by-digest fetches (manifests and blobs) with their own integrity check
 * (size + sha256 against the descriptor that named them — independent of,
 * and prior to, the trust check in `dsse.ts`).
 *
 * Every by-digest fetch tries every configured base in order (guide §7 A5):
 * a 404 moves to the next base, and on the **last** base a 404 is retried
 * within the normal budget before `CHTYPES_SOURCE_UNREACHABLE` ("a listed
 * digest that 404s is a host fault", never `UNPUBLISHED` — that verdict is
 * for the tag alone).
 */

import { createHash } from 'node:crypto';
import { asString, field, items, type Json, parseJsonValue } from '../json.js';
import { aliasTag } from './channel.js';
import { BUNDLE_MAX_BYTES, MANIFEST_MAX_BYTES, MAX_UNPACKED_BYTES, MEDIA_TYPE_INDEX, MEDIA_TYPE_MANIFEST, SPELLING_REFUSE_HINT_REGEX } from './constants.gen.js';
import { ArtifactCorruptError, ArtifactUnpublishedError, SourceIncompatibleError, SourceUnreachableError } from './errors.js';
import { acrossBases, answeredNotFound, isNotFound, type RequestOptions, readFileUrl, requestBuffered, requestToSink } from './http.js';
import { isGone } from './retired.js';
import { digestOfHex, endpointUrl, hexOfDigest, MANIFEST_ACCEPT_HEADER, type PlatformKey, platformInfo } from './types.js';

/**
 * A version spelling `checkSpelling` refuses before any network call (guide
 * §3): the caller's misuse, never a fetch error, so the `chtypes` command
 * exits with the usage status for it, as Go's does.
 */
export class SpellingRefusedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = new.target.name;
  }
}

/**
 * Refuses the two documented spelling mistakes (a `v` prefix, a
 * `-lts`/`-stable` channel suffix) before any network call (guide §3). A
 * spelling that is simply not numeric is NOT refused here: the tag lookup
 * answers for it (`CHTYPES_ARTIFACT_UNPUBLISHED` when nothing matches), the
 * same path any arbitrary OCI tag takes — and the conformance trees publish
 * symbolic tags such as `t-untrusted-key`. `SPELLING_REGEX` is a positive
 * pattern used elsewhere (`versionWithinRequest`) to decide whether a
 * resolved predicate's version is compared against the request at all.
 */
export function checkSpelling(spelling: string): void {
  if (new RegExp(SPELLING_REFUSE_HINT_REGEX).test(spelling)) {
    throw new SpellingRefusedError(
      `chtypes: ${JSON.stringify(spelling)} is not a v1 version spelling (no "v" prefix, no "-lts"/"-stable" suffix); ` +
        'use the bare version, e.g. "26.8" or "26.8.15.10"',
    );
  }
}

/** A descriptor's `size` is absent when it comes from a lock pin (schema 3 stores digests only, never sizes). */
export interface Descriptor {
  readonly mediaType: string;
  readonly digest: string;
  readonly size?: number;
}

export interface ManifestInfo {
  readonly digest: string;
  readonly bytes: Buffer;
  readonly layer: Descriptor;
  readonly config: Descriptor | undefined;
}

/** A `GET …/manifests/<ref>` (the tag resolve) — always carries the manifest `Accept` header (delivery-side review: our host ignores it, a mirror may need it). */
async function getJsonAt(
  url: string,
  maxBytes: number,
  options: RequestOptions,
): Promise<{ status: number; body: Buffer; json: Json | null }> {
  const res = url.startsWith('file:')
    ? await readFileUrl(url, maxBytes)
    : await requestBuffered(url, { ...options, maxBytes, headers: { ...options.headers, accept: MANIFEST_ACCEPT_HEADER } });
  if (res.status !== 200) return { status: res.status, body: res.body, json: null };
  const json = parseJsonValue(res.body);
  return { status: res.status, body: res.body, json };
}

function descriptorField(json: Json, key: string): Descriptor | undefined {
  const d = field(json, key);
  if (d === undefined) return undefined;
  const digest = asString(field(d, 'digest'));
  if (digest === '') return undefined;
  return {
    mediaType: asString(field(d, 'mediaType')),
    digest,
    ...(field(d, 'size') === undefined ? {} : { size: numberField(d, 'size') }),
  };
}

function numberField(json: Json, key: string): number {
  const v = field(json, key);
  if (v === undefined || v.kind !== 'number') return 0;
  const n = Number(v.raw.toString('utf8'));
  return Number.isFinite(n) ? n : 0;
}

function sha256Hex(buf: Buffer): string {
  return createHash('sha256').update(buf).digest('hex');
}

/**
 * Parses an OCI image manifest's layer (exactly one, required) and config
 * descriptors. `CHTYPES_SOURCE_INCOMPATIBLE` is reserved for a recognized-but-wrong
 * media type (guide §3); unparseable JSON or a manifest that disagrees with
 * its own shape (not exactly one layer) is `CORRUPT` — "a release that
 * disagrees with itself", the same bucket a hash mismatch falls into.
 */
export function parseManifest(digest: string, bytes: Buffer): ManifestInfo {
  const json = parseJsonValue(bytes);
  if (json === null) throw new ArtifactCorruptError(`chtypes: manifest ${digest} is not valid JSON`);
  const mediaType = asString(field(json, 'mediaType'));
  if (mediaType !== '' && mediaType !== MEDIA_TYPE_MANIFEST) {
    throw new SourceIncompatibleError(`chtypes: manifest ${digest} has mediaType ${JSON.stringify(mediaType)}, not ${MEDIA_TYPE_MANIFEST}`);
  }
  const layers = items(field(json, 'layers'));
  if (layers.length !== 1) {
    throw new ArtifactCorruptError(`chtypes: manifest ${digest} has ${layers.length} layers, expected exactly 1`);
  }
  const layerJson = layers[0]!;
  const layerDigest = asString(field(layerJson, 'digest'));
  if (layerDigest === '') throw new ArtifactCorruptError(`chtypes: manifest ${digest}'s layer has no digest`);
  const layer: Descriptor = {
    mediaType: asString(field(layerJson, 'mediaType')),
    digest: layerDigest,
    size: numberField(layerJson, 'size'),
  };
  const config = descriptorField(json, 'config');
  return { digest, bytes, layer, config };
}

/**
 * Verifies fetched bytes against the descriptor that named them (OCI content
 * addressing — independent of signature trust, and checked **before** any
 * decompression or JSON parsing of untrusted content). `size` is checked
 * only when the descriptor carries one — a lock pin (schema 3) has a digest
 * only, never a size. A mismatch is `CORRUPT`: "any hash mismatch along the
 * chain" (the same verdict v0's `ArtifactCorruptError` names), never
 * `SOURCE_INCOMPATIBLE`, which is reserved for a wrong media type.
 */
export function verifyDescriptor(descriptor: Descriptor, bytes: Buffer, what: string): void {
  verifyDigestAndSize(descriptor, sha256Hex(bytes), bytes.length, what);
}

/**
 * The same check as `verifyDescriptor`, for a caller that streamed the bytes
 * through a hasher rather than holding them in one `Buffer` — `unpack.ts`'s
 * layer download, which is never buffered whole in memory.
 */
export function verifyDigestAndSize(descriptor: Descriptor, actualSha256Hex: string, actualSize: number, what: string): void {
  if (descriptor.size !== undefined && actualSize !== descriptor.size) {
    throw new ArtifactCorruptError(`chtypes: ${what} is ${actualSize} bytes, descriptor named ${descriptor.size}`);
  }
  if (actualSha256Hex !== hexOfDigest(descriptor.digest)) {
    throw new ArtifactCorruptError(`chtypes: ${what}'s sha256 does not match its own descriptor`);
  }
}

/**
 * When a by-digest read goes on to the next base. A build's own objects
 * (`temporary`): after a 404 or a temporary error, and any other failure ends
 * the read. A document of a signature lookup (`unserved`, guide §4): after
 * every answer that is not the document, a 401 and a 403 included, so one
 * base's refusal never hides a signature another base serves. Bytes that are
 * not the document's, an oversize body included, and a 410 end both.
 */
type NextBase = 'temporary' | 'unserved';

async function fetchByDigestAcrossBases(
  bases: readonly string[],
  pathFor: (digest: string) => string,
  descriptor: Descriptor,
  what: string,
  defaultMaxBytes: number,
  options: RequestOptions,
  nextBase: NextBase,
  extraHeaders?: Readonly<Record<string, string>>,
): Promise<Buffer> {
  if (bases.length === 0) throw new Error('chtypes: no base URLs configured');
  let unserved: Error | undefined;
  // A base that answered 404 answered for the object, whatever the others do:
  // the failure then says so (`isNotFound`).
  let answered = false;
  const failed = <E extends Error>(err: E): E => (answered ? answeredNotFound(err) : err);
  for (let i = 0; i < bases.length; i++) {
    const base = bases[i]!;
    const isLast = i === bases.length - 1;
    const url = endpointUrl(base, pathFor(descriptor.digest));
    const maxBytes = descriptor.size ?? defaultMaxBytes;
    let res: { status: number; body: Buffer };
    try {
      res = url.startsWith('file:')
        ? await readFileUrl(url, maxBytes)
        : await requestBuffered(url, {
            ...options,
            maxBytes,
            retryOn404: isLast,
            headers: { ...options.headers, ...extraHeaders },
          });
    } catch (err) {
      // A temporary error (guide §2: a timeout, a 5xx exhausted, a dead
      // host) moves to the next base — never a verification failure, which
      // propagates immediately (`mirror-no-failover-on-verify-fail`).
      const goesOn = nextBase === 'unserved' ? !isGone(err) && !(err instanceof ArtifactCorruptError) : err instanceof SourceUnreachableError && !isLast;
      if (goesOn && err instanceof Error) {
        answered ||= isNotFound(err);
        unserved = acrossBases(unserved, err);
        continue;
      }
      // Bytes that are not the object's stand, whatever another base answered.
      throw err instanceof Error && !(err instanceof ArtifactCorruptError) ? failed(err) : err;
    }
    if (res.status === 404) {
      answered = true;
      continue;
    }
    if (res.status !== 200) {
      const err = new SourceUnreachableError(`chtypes: ${url} returned status ${res.status}`);
      if (nextBase === 'temporary') throw failed(err);
      unserved = acrossBases(unserved, err);
      continue;
    }
    verifyDescriptor(descriptor, res.body, what);
    return res.body;
  }
  if (unserved !== undefined) throw failed(unserved);
  // Unreachable through an ordinary persistent 404 on the last base: that
  // already throws `SourceUnreachableError` from inside `requestBuffered`
  // (via `retryOn404`) before control returns here. This covers only an
  // empty `bases` list.
  throw answeredNotFound(new SourceUnreachableError(`chtypes: ${what} (${descriptor.digest}) was not found on any configured base`));
}

/**
 * `GET manifests/<digest>`, tried across every base (guide §6: `--frozen`'s
 * manifest fetch; also `fetchSigned`'s referrer manifest hop), always with
 * the manifest `Accept` header (delivery-side review).
 */
export async function fetchManifestBytesByDigest(
  bases: readonly string[],
  descriptor: Descriptor,
  options: RequestOptions,
  nextBase: NextBase = 'temporary',
): Promise<Buffer> {
  if (descriptor.size !== undefined && descriptor.size > MANIFEST_MAX_BYTES) {
    throw new ArtifactCorruptError(
      `chtypes: manifest ${descriptor.digest}'s descriptor names ${descriptor.size} bytes, over the ${MANIFEST_MAX_BYTES}-byte manifest cap`,
    );
  }
  return fetchByDigestAcrossBases(bases, (d) => `/manifests/${d}`, descriptor, `manifest ${descriptor.digest}`, MANIFEST_MAX_BYTES, options, nextBase, {
    accept: MANIFEST_ACCEPT_HEADER,
  });
}

/** `GET blobs/<digest>`, tried across every base, fully buffered — a bundle, never the (potentially huge) library layer. A descriptor that names no size is read under `defaultMaxBytes`. */
export async function fetchBlobBytesByDigest(
  bases: readonly string[],
  descriptor: Descriptor,
  options: RequestOptions,
  defaultMaxBytes: number = MAX_UNPACKED_BYTES,
): Promise<Buffer> {
  return fetchByDigestAcrossBases(bases, (d) => `/blobs/${d}`, descriptor, `blob ${descriptor.digest}`, defaultMaxBytes, options, 'temporary');
}

/** A bundle's bytes, a signature's or a revocation's, at most `BUNDLE_MAX_BYTES`, from the first base that serves them (`NextBase`, `unserved`). */
export async function fetchBundleByDigest(bases: readonly string[], descriptor: Descriptor, options: RequestOptions): Promise<Buffer> {
  if (descriptor.size !== undefined && descriptor.size > BUNDLE_MAX_BYTES) {
    throw new ArtifactCorruptError(`chtypes: bundle ${descriptor.digest}'s descriptor names ${descriptor.size} bytes, over the ${BUNDLE_MAX_BYTES}-byte bundle cap`);
  }
  return fetchByDigestAcrossBases(bases, (d) => `/blobs/${d}`, descriptor, `blob ${descriptor.digest}`, BUNDLE_MAX_BYTES, options, 'unserved');
}

/** A listed referrer's manifest bytes, from the first base that serves them (`NextBase`, `unserved`). */
export async function fetchReferrerManifestBytes(bases: readonly string[], digest: string, options: RequestOptions): Promise<Buffer> {
  return fetchManifestBytesByDigest(bases, { mediaType: MEDIA_TYPE_MANIFEST, digest }, options, 'unserved');
}

export interface ByteSink {
  reset(): void;
  write(chunk: Buffer): void;
}

/**
 * `GET blobs/<digest>` straight into `sink` (`unpack.ts`'s hashing temp
 * file) — the library layer, which is never buffered whole in memory. Tries
 * every base in order, same as every other by-digest fetch in this module. A
 * `file://` base has no streaming primitive of its own, so it is read whole
 * and written to the sink in one call — acceptable because fixture layers
 * are small test artifacts, never the multi-hundred-megabyte real ones.
 */
export async function fetchBlobToSink(bases: readonly string[], descriptor: Descriptor, options: RequestOptions, sink: ByteSink): Promise<void> {
  if (bases.length === 0) throw new Error('chtypes: no base URLs configured');
  const maxBytes = descriptor.size ?? MAX_UNPACKED_BYTES;
  let lastUnreachable: SourceUnreachableError | undefined;
  for (let i = 0; i < bases.length; i++) {
    const base = bases[i]!;
    const isLast = i === bases.length - 1;
    const url = endpointUrl(base, `/blobs/${descriptor.digest}`);
    try {
      if (url.startsWith('file:')) {
        const res = await readFileUrl(url, maxBytes);
        if (res.status === 404) continue;
        if (res.status !== 200) throw new SourceUnreachableError(`chtypes: ${url} returned status ${res.status}`);
        sink.reset();
        sink.write(res.body);
        return;
      }
      const res = await requestToSink(url, { ...options, maxBytes, retryOn404: isLast }, sink);
      if (res.status === 404) continue;
      if (res.status !== 200 && res.status !== 206) throw new SourceUnreachableError(`chtypes: ${url} returned status ${res.status}`);
      return;
    } catch (err) {
      if (err instanceof SourceUnreachableError && !isLast) {
        lastUnreachable = err;
        continue;
      }
      throw err;
    }
  }
  if (lastUnreachable !== undefined) throw lastUnreachable;
  throw new SourceUnreachableError(`chtypes: blob ${descriptor.digest} was not found on any configured base`);
}

/** `fetchManifestBytesByDigest` plus parsing — `--frozen`'s and `fetchSigned`'s "give me this manifest" primitive. */
export async function fetchManifestByDigest(bases: readonly string[], digest: string, options: RequestOptions): Promise<ManifestInfo> {
  const bytes = await fetchManifestBytesByDigest(bases, { mediaType: MEDIA_TYPE_MANIFEST, digest }, options);
  return parseManifest(digest, bytes);
}

export interface IndexResolveResult {
  readonly repositoryRoot: string;
  readonly indexDigest: string;
  readonly indexBytes: Buffer;
  readonly manifest: ManifestInfo;
  /**
   * The index is the tag's, reached after every base answered this SDK's own
   * alias 404 (guide §3): the registry has no build at this SDK's fingerprint,
   * and the build the tag names is checked against it (`aheadOfRegistry`).
   * `false` when no alias was asked for, or the alias answered.
   */
  readonly aliasAbsent: boolean;
}

/** One tag's index, fetched from the first base that serves it. */
interface IndexAtBase {
  readonly base: string;
  readonly url: string;
  readonly body: Buffer;
  readonly json: Json | null;
}

/**
 * `GET manifests/<ref>` across `bases` in order. A temporary error (guide §2: a
 * timeout, a 5xx exhausted, a dead host) on any but the last base, and a 404 on
 * any, move to the next base. Returns `undefined` when every base 404'd.
 *
 * Under `alias` (the dev channel's `<tag>--fp-<fingerprint>`, guide §3) only a
 * 404 on EVERY base is `undefined`, the one outcome the caller answers with the
 * tag itself: a temporary error on any base is thrown once every base was tried,
 * so a transient error can never route a request to the tag, which may name a
 * build of another fingerprint.
 */
async function indexAcrossBases(
  bases: readonly string[],
  ref: string,
  options: RequestOptions,
  triedBases: string[],
  alias: boolean,
): Promise<IndexAtBase | undefined> {
  let aliasFailure: SourceUnreachableError | undefined;
  for (let baseIndex = 0; baseIndex < bases.length; baseIndex++) {
    const base = bases[baseIndex]!;
    const isLastBase = baseIndex === bases.length - 1;
    const url = endpointUrl(base, `/manifests/${ref}`);
    let status: number;
    let body: Buffer;
    let json: Json | null;
    try {
      ({ status, body, json } = await getJsonAt(url, MANIFEST_MAX_BYTES, options));
    } catch (err) {
      // A temporary error moves to the next base, same as a tag 404 — never
      // a verification failure, which propagates immediately.
      if (err instanceof SourceUnreachableError && !isLastBase) {
        triedBases.push(base);
        if (alias) aliasFailure = err;
        continue;
      }
      throw err;
    }
    if (status === 404) {
      triedBases.push(base);
      continue;
    }
    if (status !== 200) {
      // A persistent retryable status on the last base already threw from
      // inside `requestBuffered`; anything reaching here (400, 418, …) is an
      // anomaly this fetcher does not have a specific verdict for.
      throw new SourceUnreachableError(`chtypes: ${url} returned status ${status}`);
    }
    return { base, url, body, json };
  }
  if (aliasFailure !== undefined) throw aliasFailure;
  return undefined;
}

/** A tag's image index, resolved (`resolveIndex`): the base that served it, and its bytes, parsed. */
export interface ResolvedIndex {
  /** The base that served the index: the repository its referrers are discovered in. */
  readonly repositoryRoot: string;
  readonly url: string;
  readonly body: Buffer;
  readonly json: Json;
  /** As `IndexResolveResult.aliasAbsent`. */
  readonly aliasAbsent: boolean;
}

/**
 * `GET manifests/<spelling>` across `bases` in order (guide §3, §7 A5's tag
 * rule: a tag 404 moves to the next base, and every base 404ing is
 * `UNPUBLISHED`), and the index's own shape. Under the dev channel a version
 * spelling resolves its own fingerprint's alias first (`aliasTag`, guide §3),
 * and the tag only when every base 404'd the alias.
 */
export async function resolveIndex(bases: readonly string[], spelling: string, options: RequestOptions): Promise<ResolvedIndex> {
  checkSpelling(spelling);
  if (bases.length === 0) throw new Error('chtypes: no base URLs configured');
  const triedBases: string[] = [];
  const alias = aliasTag(spelling);
  let found = alias === undefined ? undefined : await indexAcrossBases(bases, alias, options, [], true);
  const aliasAbsent = alias !== undefined && found === undefined;
  if (found === undefined) found = await indexAcrossBases(bases, spelling, options, triedBases, false);
  if (found === undefined) {
    throw new ArtifactUnpublishedError(`chtypes: ${spelling} is unpublished: every base 404d the tag (${triedBases.join(', ')})`);
  }
  const { base, url, body, json } = found;
  if (json === null) {
    throw new ArtifactCorruptError(`chtypes: ${url} did not return valid JSON`);
  }
  const mediaType = asString(field(json, 'mediaType'));
  if (mediaType !== '' && mediaType !== MEDIA_TYPE_INDEX) {
    throw new SourceIncompatibleError(`chtypes: ${url} has mediaType ${JSON.stringify(mediaType)}, not ${MEDIA_TYPE_INDEX}`);
  }
  return { repositoryRoot: base, url, body, json, aliasAbsent };
}

/**
 * The descriptor of `platform`'s manifest in a resolved index. An index that
 * offers no manifest for it is `ArtifactUnpublishedError` (the one outcome
 * `chtypes resolve` passes over); one that names it twice is
 * `ArtifactCorruptError`, and one of the wrong media type
 * `SourceIncompatibleError`.
 */
export function selectPlatformDescriptor(index: ResolvedIndex, spelling: string, platform: PlatformKey): Descriptor {
  const info = platformInfo(platform);
  const manifests = items(field(index.json, 'manifests'));
  const matches = manifests.filter((m) => {
    const p = field(m, 'platform');
    return asString(field(p, 'os')) === info.os && asString(field(p, 'architecture')) === info.architecture;
  });
  if (matches.length === 0) {
    const offered = manifests
      .map((m) => {
        const p = field(m, 'platform');
        return `${asString(field(p, 'os'))}-${asString(field(p, 'architecture'))}`;
      })
      .filter((k) => k !== '-');
    throw new ArtifactUnpublishedError(
      `chtypes: ${spelling} offers no manifest for ${platform}; the index offers: ${offered.join(', ') || '(none)'}`,
    );
  }
  if (matches.length > 1) {
    // `index-duplicate-platform`: the index disagrees with itself about
    // which manifest is this platform's — `CORRUPT`, the plan's own
    // annotation for this case.
    throw new ArtifactCorruptError(`chtypes: ${spelling}'s index names ${platform} more than once`);
  }
  const d = matches[0]!;
  const manifestDigest = asString(field(d, 'digest'));
  if (manifestDigest === '') throw new ArtifactCorruptError(`chtypes: ${spelling}'s ${platform} descriptor has no digest`);
  const manifestDescriptor: Descriptor = {
    mediaType: asString(field(d, 'mediaType')),
    digest: manifestDigest,
    size: numberField(d, 'size'),
  };
  if (manifestDescriptor.mediaType !== MEDIA_TYPE_MANIFEST) {
    throw new SourceIncompatibleError(
      `chtypes: ${spelling}'s ${platform} descriptor has mediaType ${JSON.stringify(manifestDescriptor.mediaType)}, not ${MEDIA_TYPE_MANIFEST}`,
    );
  }
  return manifestDescriptor;
}

/**
 * The tag's index (`resolveIndex`), then the platform's manifest by digest
 * across every base (`selectPlatformDescriptor`; mirrors may carry the same
 * tag pointing at the same digest, so a base that served the index is not the
 * only one asked for its blobs). What the dev channel's alias names is checked
 * exactly as the tag's answer would be.
 */
export async function resolveTag(
  bases: readonly string[],
  spelling: string,
  platform: PlatformKey,
  options: RequestOptions,
): Promise<IndexResolveResult> {
  const index = await resolveIndex(bases, spelling, options);
  const manifestDescriptor = selectPlatformDescriptor(index, spelling, platform);
  const manifestBytes = await fetchManifestBytesByDigest(bases, manifestDescriptor, options);
  const manifest = parseManifest(manifestDescriptor.digest, manifestBytes);
  return {
    repositoryRoot: index.repositoryRoot,
    indexDigest: digestOfHex(sha256Hex(index.body)),
    indexBytes: index.body,
    manifest,
    aliasAbsent: index.aliasAbsent,
  };
}
