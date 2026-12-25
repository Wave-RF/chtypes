/**
 * Resolve (`docs/guides/fetch-v1.md` §3): the version spelling check, the
 * multi-base tag GET returning an OCI image index, platform selection, and
 * by-digest fetches (manifests and blobs) with their own integrity check
 * (size + sha256 against the descriptor that named them — independent of,
 * and prior to, the trust check in `dsse.ts`).
 *
 * Every fetch tries every configured base in order (`firstServed`; guide §7
 * A5): a 404 moves to the next base, and on the **last** base a digest's 404 is retried
 * within the normal budget before `CHTYPES_SOURCE_UNREACHABLE` ("a listed
 * digest that 404s is a host fault", never `UNPUBLISHED` — that verdict is
 * for the tag alone).
 */

import { createHash } from 'node:crypto';
import { asString, field, items, type Json } from '../json.js';
import { aliasTag } from './channel.js';
import { checkSpelling, isPlatformName } from './checked.js';
import { BUNDLE_MAX_BYTES, MANIFEST_MAX_BYTES, MAX_UNPACKED_BYTES, MEDIA_TYPE_INDEX, MEDIA_TYPE_LAYER, MEDIA_TYPE_MANIFEST } from './constants.gen.js';
import { ArtifactCorruptError, ArtifactUnpublishedError, FetchV1Error, SourceForbiddenError, SourceIncompatibleError, SourceUnauthorizedError, SourceUnreachableError } from './errors.js';
import { answeredNotFound, type BodySink, failureOf, type HttpResult, isNotFound, overBases, type RequestOptions, readBaseFile, requestObject, requestToSink } from './http.js';
import { isDigest, lengthAndHash } from './printed.js';
import { isGone } from './retired.js';
import { readJson } from './strictjson.js';
import { digestOfHex, endpointUrl, hexOfDigest, isPlatformKey, MANIFEST_ACCEPT_HEADER, type PlatformKey, platformInfo } from './types.js';

export { SpellingRefusedError } from './checked.js';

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

function descriptorField(json: Json, key: string): Descriptor | undefined {
  const d = field(json, key);
  if (d === undefined) return undefined;
  const digest = asString(field(d, 'digest'));
  requireDigest(digest);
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
  const { value: json, failure } = readJson(bytes);
  if (json === undefined) throw new ArtifactCorruptError(`chtypes: manifest ${digest} is not valid JSON: ${failure}`);
  const mediaType = asString(field(json, 'mediaType'));
  if (mediaType !== '' && mediaType !== MEDIA_TYPE_MANIFEST) {
    throw new SourceIncompatibleError(`chtypes: manifest ${digest} has another mediaType than ${MEDIA_TYPE_MANIFEST}`);
  }
  const layers = items(field(json, 'layers'));
  if (layers.length !== 1) {
    throw new ArtifactCorruptError(`chtypes: manifest ${digest} has ${layers.length} layers, expected exactly 1`);
  }
  const layerJson = layers[0]!;
  const layerDigest = asString(field(layerJson, 'digest'));
  requireDigest(layerDigest);
  const layer: Descriptor = {
    mediaType: asString(field(layerJson, 'mediaType')),
    digest: layerDigest,
    size: numberField(layerJson, 'size'),
  };
  const config = descriptorField(json, 'config');
  return { digest, bytes, layer, config };
}

/** `parseManifest` of a build's own manifest, whose layer is the library's tarball: one of another media type is `CHTYPES_SOURCE_INCOMPATIBLE`. */
export function parseBuildManifest(digest: string, bytes: Buffer): ManifestInfo {
  const manifest = parseManifest(digest, bytes);
  if (manifest.layer.mediaType !== MEDIA_TYPE_LAYER) {
    throw new SourceIncompatibleError(`chtypes: manifest ${digest} has a layer of another mediaType than ${MEDIA_TYPE_LAYER}`);
  }
  return manifest;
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
 * What a request asks for, which says when it goes on to the next base (guide
 * §2, §4 and §7).
 *
 *   - `tag`: after a 404, which on every base is `CHTYPES_ARTIFACT_UNPUBLISHED`;
 *   - `alias`: after a 404 too, and a 404 on every base is no failure at all;
 *   - `digest`: a build's own object. A 404 on the last base is a host fault,
 *     retried and then `CHTYPES_SOURCE_UNREACHABLE`;
 *   - `signature`: a document of a signature lookup, by digest. A 401 and a 403
 *     go on as well, so one base's refusal never hides a signature another base
 *     serves.
 *
 * All go on after a base that could not be reached, a redirect that is not
 * followed and a status nobody expects. For the first three a 401 and a 403 end
 * the call. Bytes that are not the object's, an oversize body included, and a
 * 410 end all of them.
 */
type Wanted = 'tag' | 'alias' | 'digest' | 'signature';

/** The first base's answer that serves `suffix`, or `undefined` when no base has the alias. `ask` makes the request, and answers a status it does not throw. */
async function firstServed<R extends HttpResult>(
  bases: readonly string[],
  suffix: string,
  wanted: Wanted,
  options: RequestOptions,
  ask: (base: string, url: string, options: RequestOptions) => Promise<R>,
): Promise<{ readonly base: string; readonly res: R } | undefined> {
  if (bases.length === 0) throw new Error('chtypes: no base URLs configured');
  const byDigest = wanted === 'digest' || wanted === 'signature';
  const goesOn = (err: unknown): err is FetchV1Error =>
    err instanceof SourceUnreachableError ||
    (wanted === 'signature' && (err instanceof SourceUnauthorizedError || err instanceof SourceForbiddenError));
  // A base that answered 404 answered for the object, whatever the others do:
  // the failure then says so (`isNotFound`).
  let notFound = false;
  const { value, failures } = await overBases(bases, options, async (base, i) => {
    const url = endpointUrl(base, suffix);
    let res: R;
    try {
      res = await ask(base, url, { ...options, retryOn404: byDigest && i === bases.length - 1 });
    } catch (err) {
      if (!goesOn(err)) throw notFound && err instanceof FetchV1Error && !(err instanceof ArtifactCorruptError) && !isGone(err) ? answeredNotFound(err) : err;
      notFound ||= isNotFound(err);
      return { failure: err };
    }
    if (res.status === 200) return { value: { base, res } };
    if (res.status !== 404) return { failure: new SourceUnreachableError(`chtypes: ${res.url} returned unexpected status ${res.status}`) };
    notFound = true;
    if (wanted === 'alias') return {};
    if (wanted === 'tag') return { failure: new ArtifactUnpublishedError(`chtypes: unpublished: no tag at ${res.url}`) };
    return { failure: new SourceUnreachableError(`chtypes: no object at ${res.url}`) };
  });
  if (value !== undefined) return value;
  const failure = failureOf(failures, wanted === 'signature');
  if (failure === undefined) return undefined;
  throw notFound && byDigest ? answeredNotFound(failure) : failure;
}

/** Refuses a name that is no digest before it is part of a request: a document asked for by digest is asked for by nothing else a server sent. */
function requireDigest(digest: string): void {
  if (!isDigest(digest)) throw new ArtifactCorruptError(`chtypes: a document is named by ${lengthAndHash(digest)}, which is not a digest`);
}

/** One object by digest, held whole and checked against its descriptor. `what` names it in a message. */
async function fetchByDigest(
  bases: readonly string[],
  route: 'manifests' | 'blobs',
  descriptor: Descriptor,
  what: string,
  defaultMaxBytes: number,
  options: RequestOptions,
  wanted: 'digest' | 'signature',
): Promise<Buffer> {
  requireDigest(descriptor.digest);
  const request = { ...options, maxBytes: descriptor.size ?? defaultMaxBytes, ...(route === 'manifests' ? { accept: MANIFEST_ACCEPT_HEADER } : {}) };
  const served = await firstServed(bases, `/${route}/${descriptor.digest}`, wanted, request, requestObject);
  const { body } = served!.res; // `undefined` is an alias's alone
  verifyDescriptor(descriptor, body, `${what} ${descriptor.digest}`);
  return body;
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
  wanted: 'digest' | 'signature' = 'digest',
): Promise<Buffer> {
  requireDigest(descriptor.digest);
  if (descriptor.size !== undefined && descriptor.size > MANIFEST_MAX_BYTES) {
    throw new ArtifactCorruptError(
      `chtypes: manifest ${descriptor.digest}'s descriptor names ${descriptor.size} bytes, over the ${MANIFEST_MAX_BYTES}-byte manifest cap`,
    );
  }
  return fetchByDigest(bases, 'manifests', descriptor, 'manifest', MANIFEST_MAX_BYTES, options, wanted);
}

/** `GET blobs/<digest>`, tried across every base, fully buffered — a config, a goldens document or a fixture, never the (potentially huge) library layer. A descriptor that names no size is read under `defaultMaxBytes`. */
export async function fetchBlobBytesByDigest(
  bases: readonly string[],
  descriptor: Descriptor,
  options: RequestOptions,
  defaultMaxBytes: number = MAX_UNPACKED_BYTES,
): Promise<Buffer> {
  return fetchByDigest(bases, 'blobs', descriptor, 'blob', defaultMaxBytes, options, 'digest');
}

/** A bundle's bytes, a signature's or a revocation's, at most `BUNDLE_MAX_BYTES`, from the first base that serves them (`Wanted`, `signature`). */
export async function fetchBundleByDigest(bases: readonly string[], descriptor: Descriptor, options: RequestOptions): Promise<Buffer> {
  requireDigest(descriptor.digest);
  if (descriptor.size !== undefined && descriptor.size > BUNDLE_MAX_BYTES) {
    throw new ArtifactCorruptError(`chtypes: bundle ${descriptor.digest}'s descriptor names ${descriptor.size} bytes, over the ${BUNDLE_MAX_BYTES}-byte bundle cap`);
  }
  return fetchByDigest(bases, 'blobs', descriptor, 'blob', BUNDLE_MAX_BYTES, options, 'signature');
}

/** A listed referrer's manifest bytes, from the first base that serves them (`Wanted`, `signature`). */
export async function fetchReferrerManifestBytes(bases: readonly string[], digest: string, options: RequestOptions): Promise<Buffer> {
  return fetchManifestBytesByDigest(bases, { mediaType: MEDIA_TYPE_MANIFEST, digest }, options, 'signature');
}

/**
 * `GET blobs/<digest>` straight into `sink` (`unpack.ts`'s hashing temp
 * file) — the library layer, which is never buffered whole in memory. Tries
 * every base in order, same as every other by-digest fetch in this module. A
 * `file://` base has no streaming primitive of its own, so it is read whole
 * and written to the sink in one call — acceptable because fixture layers
 * are small test artifacts, never the multi-hundred-megabyte real ones.
 */
export async function fetchBlobToSink(bases: readonly string[], descriptor: Descriptor, options: RequestOptions, sink: BodySink): Promise<void> {
  requireDigest(descriptor.digest);
  const request = { ...options, maxBytes: descriptor.size ?? MAX_UNPACKED_BYTES };
  await firstServed<HttpResult>(bases, `/blobs/${descriptor.digest}`, 'digest', request, async (base, url, o) => {
    if (!url.startsWith('file:')) return requestToSink(url, o, sink);
    const res = await readBaseFile(base, url, o.maxBytes);
    if (res.status === 200) {
      sink.reset();
      sink.write(res.body);
    }
    return res;
  });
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

/** A tag's image index, resolved (`resolveIndex`): the base that served it, and its bytes, parsed. */
export interface ResolvedIndex {
  /** The base that served the index: the repository its referrers are discovered in. */
  readonly repositoryRoot: string;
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
  const request = { ...options, maxBytes: MANIFEST_MAX_BYTES, accept: MANIFEST_ACCEPT_HEADER };
  const alias = aliasTag(spelling);
  let served = alias === undefined ? undefined : await firstServed(bases, `/manifests/${alias}`, 'alias', request, requestObject);
  const aliasAbsent = alias !== undefined && served === undefined;
  served ??= await firstServed(bases, `/manifests/${spelling}`, 'tag', request, requestObject);
  const { base, res } = served!; // `undefined` is an alias's alone
  const { value: json, failure } = readJson(res.body);
  if (json === undefined) {
    throw new ArtifactCorruptError(`chtypes: the index at ${res.url} is not valid JSON: ${failure}`);
  }
  const mediaType = asString(field(json, 'mediaType'));
  if (mediaType !== '' && mediaType !== MEDIA_TYPE_INDEX) {
    throw new SourceIncompatibleError(`chtypes: the index at ${res.url} has another mediaType than ${MEDIA_TYPE_INDEX}`);
  }
  checkIndexNames(json, res.url);
  return { repositoryRoot: base, body: res.body, json, aliasAbsent };
}

/** Refuses an index with a name of another form anywhere in it: an entry's digest, or its platform, when it has one. One of a platform this SDK does not know is well formed. */
function checkIndexNames(index: Json, url: string): void {
  for (const entry of items(field(index, 'manifests'))) {
    requireDigest(asString(field(entry, 'digest')));
    const platform = field(entry, 'platform');
    if (platform === undefined || platform.kind === 'null') continue;
    const name = platformNameOf(platform);
    if (!isPlatformName(name)) throw new ArtifactCorruptError(`chtypes: the index at ${url} names a platform ${lengthAndHash(name)}, which is no platform's name`);
  }
}

/** The name of the platform an index's entry is for. */
function platformNameOf(platform: Json): string {
  return `${asString(field(platform, 'os'))}-${asString(field(platform, 'architecture'))}`;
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
    // The platforms this SDK knows are named; the others are a server's text, and counted.
    const keys = manifests.map((m) => field(m, 'platform')).filter((p) => p !== undefined && p.kind === 'object').map((p) => platformNameOf(p!));
    const offered: string[] = keys.filter(isPlatformKey);
    if (offered.length < keys.length) offered.push(`${keys.length - offered.length} this SDK does not know`);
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
  const manifestDescriptor: Descriptor = {
    mediaType: asString(field(d, 'mediaType')),
    digest: manifestDigest,
    size: numberField(d, 'size'),
  };
  if (manifestDescriptor.mediaType !== MEDIA_TYPE_MANIFEST) {
    throw new SourceIncompatibleError(
      `chtypes: ${spelling}'s ${platform} descriptor has another mediaType than ${MEDIA_TYPE_MANIFEST}`,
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
  const manifest = parseBuildManifest(manifestDescriptor.digest, manifestBytes);
  return {
    repositoryRoot: index.repositoryRoot,
    indexDigest: digestOfHex(sha256Hex(index.body)),
    indexBytes: index.body,
    manifest,
    aliasAbsent: index.aliasAbsent,
  };
}
