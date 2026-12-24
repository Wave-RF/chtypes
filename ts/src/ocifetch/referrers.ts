/**
 * Referrer discovery (`docs/guides/fetch-v1.md` §4): the OCI referrers API,
 * **and** the tag-schema fallback (`sha256-<hex>`) — both implemented, never
 * only one, because which a host serves is a property of that host, not of
 * this fetcher.
 *
 * **The fallback tag is consulted only when the referrers API's own answer
 * has no bundle of the trusted signature artifactType** — an empty list, a
 * list holding only other artifactTypes (goldens, say), or the API itself
 * unsupported (errors, or any non-200). When the referrers API already
 * names a candidate of that artifactType, the fallback tag is never fetched
 * — this keeps the request count the same shape as Go, Python and Rust's
 * lanes, which conformance cases assert on (a case can require "no fallback
 * request" for a referrers-API-only host). A referrers-API 404 reads the
 * same as "unsupported": fall back at once, with no retry — this is a
 * discovery probe, not a promise that a specific digest exists (unlike a
 * by-digest manifest/blob fetch, which does retry a 404 on the last base;
 * `oci.ts`'s `retryOn404`).
 */

import { asString, field, items, type Json, parseJsonValue } from '../json.js';
import { MANIFEST_MAX_BYTES, MAX_REFERRERS, MEDIA_TYPE_BUNDLE, REVOCATION_ARTIFACT_TYPE } from './constants.gen.js';
import { ArtifactCorruptError, SourceForbiddenError, SourceUnauthorizedError, SourceUnreachableError } from './errors.js';
import { acrossBases, type RequestOptions, readFileUrl, requestBuffered } from './http.js';
import { isGone } from './retired.js';
import { endpointUrl, MANIFEST_ACCEPT_HEADER } from './types.js';

export interface ReferrerDescriptor {
  readonly digest: string;
  readonly mediaType: string;
  readonly artifactType: string | undefined;
  readonly size: number;
}

/** The fallback tag schema name for a digest, e.g. `sha256:ab12..` -> `sha256-ab12..`. */
export function fallbackTagFor(digest: string): string {
  const [algo, hex] = digest.split(':', 2);
  if (algo !== 'sha256' || hex === undefined) {
    throw new ArtifactCorruptError(`chtypes: cannot derive a fallback tag from digest ${JSON.stringify(digest)}`);
  }
  return `sha256-${hex}`;
}

async function getJson(
  url: string,
  maxBytes: number,
  options: RequestOptions,
  extraHeaders?: Readonly<Record<string, string>>,
): Promise<{ status: number; json: Json | null }> {
  const res = url.startsWith('file:')
    ? await readFileUrl(url, maxBytes)
    : await requestBuffered(url, {
        ...options,
        maxBytes,
        headers: { ...options.headers, ...extraHeaders },
      });
  if (res.status !== 200) return { status: res.status, json: null };
  const json = parseJsonValue(res.body);
  if (json === null) throw new ArtifactCorruptError(`chtypes: ${url} did not return valid JSON`);
  return { status: res.status, json };
}

function descriptorsFromIndex(json: Json, cap = true): ReferrerDescriptor[] {
  // A host may omit the index's own `mediaType`; the `manifests` array is
  // read either way, so this is not itself a shape check (`oci.ts` checks
  // media types where their presence is load-bearing).
  const manifests = items(field(json, 'manifests'));
  const out: ReferrerDescriptor[] = [];
  for (const m of cap ? manifests.slice(0, MAX_REFERRERS) : manifests) {
    const digest = asString(field(m, 'digest'));
    const descMediaType = asString(field(m, 'mediaType'));
    const artifactTypeField = field(m, 'artifactType');
    const size = numberField(m, 'size');
    if (digest === '') continue;
    out.push({
      digest,
      mediaType: descMediaType,
      artifactType: artifactTypeField === undefined ? undefined : asString(artifactTypeField),
      size,
    });
  }
  return out;
}

function numberField(json: Json, key: string): number {
  const v = field(json, key);
  if (v === undefined || v.kind !== 'number') return 0;
  const n = Number(v.raw.toString('utf8'));
  return Number.isFinite(n) ? n : 0;
}

/**
 * Every referrer of `artifactType` for `digest` within `repositoryRoot`,
 * from the referrers API alone. `[]` whenever the API's own answer has no
 * bundle of this `artifactType` — an empty list, a list of only other
 * artifactTypes, a 404 (treated as "unsupported here", not retried — see
 * this module's header), or any other error — and in every one of those
 * cases `discoverSignatureCandidates` then also tries the fallback tag.
 */
export async function discoverReferrers(
  repositoryRoot: string,
  digest: string,
  artifactType: string,
  options: RequestOptions,
): Promise<ReferrerDescriptor[]> {
  const url = `${endpointUrl(repositoryRoot, `/referrers/${digest}`)}?artifactType=${encodeURIComponent(artifactType)}`;
  const fromApi: ReferrerDescriptor[] = [];
  try {
    const { status, json } = await getJson(url, MANIFEST_MAX_BYTES, options);
    if (status === 200 && json !== null) {
      for (const d of descriptorsFromIndex(json)) {
        if (d.artifactType === artifactType) fromApi.push(d);
      }
    }
  } catch (err) {
    // A retired repository (a 410, guide §2) is permanent: never read as "no
    // candidates here", and never a reason to try the fallback tag.
    if (isGone(err)) throw err;
    // The referrers API is not guaranteed on every host (mirrors) — read as
    // "no candidates here", exactly as an empty or goldens-only answer would.
  }
  return fromApi;
}

/**
 * The fallback tag's own referrer list for `digest` (the tag-schema index,
 * `GET manifests/<tag>` — always with the manifest `Accept` header), filtered
 * the same way as the referrers API. Only ever called by
 * `discoverSignatureCandidates` when the referrers API found nothing of the
 * trusted artifactType.
 */
export async function discoverFallbackTag(
  repositoryRoot: string,
  digest: string,
  artifactType: string,
  options: RequestOptions,
): Promise<ReferrerDescriptor[]> {
  const tag = fallbackTagFor(digest);
  const url = endpointUrl(repositoryRoot, `/manifests/${tag}`);
  const { status, json } = await getJson(url, MANIFEST_MAX_BYTES, options, { accept: MANIFEST_ACCEPT_HEADER });
  if (status !== 200 || json === null) return [];
  return descriptorsFromIndex(json).filter((d) => d.artifactType === artifactType);
}

/**
 * The candidate list a caller should try verifying in order, stopping at
 * the first success. Queries the referrers API first; the fallback tag is
 * fetched **only** when the referrers API named no candidate of
 * `artifactType` at all (see this module's header) — never unconditionally,
 * so a referrers-API-only host sees exactly one discovery request, matching
 * Go, Python and Rust.
 */
export async function discoverSignatureCandidates(
  repositoryRoot: string,
  digest: string,
  artifactType: string,
  options: RequestOptions,
): Promise<ReferrerDescriptor[]> {
  const fromApi = await discoverReferrers(repositoryRoot, digest, artifactType, options);
  if (fromApi.length > 0) return fromApi;
  return discoverFallbackTag(repositoryRoot, digest, artifactType, options);
}

// ------------------------------------------------------------------ the listing

/**
 * One platform manifest's referrers listing (guide, "Build-level revocation",
 * "The listing"): the first answer that names a signature referrer (the
 * referrers API on every base in order, then the fallback tag on every base),
 * its signature and revocation referrers, and, when no answer named a signature,
 * the last failure that kept a base from answering (`undefined` when every base
 * answered 404 or a listing without one).
 *
 * `unread` is the first of the two lookups made (the referrers API, then the
 * fallback tag) that no base answered, as its failure (`acrossBases`). A 404 and
 * a readable listing, one that names no signature included, are answers; a 200
 * that is not a listing is not.
 */
export interface ReferrerListing {
  readonly found: boolean;
  readonly signatures: readonly ReferrerDescriptor[];
  readonly revocations: readonly ReferrerDescriptor[];
  readonly failure: Error | undefined;
  readonly unread: Error | undefined;
}

/** Whether a 200's JSON is a listing at all: an object whose `manifests`, when it has one, is an array or null. */
function isListing(json: Json): boolean {
  if (json.kind !== 'object') return false;
  const manifests = field(json, 'manifests');
  return manifests === undefined || manifests.kind === 'array' || manifests.kind === 'null';
}

function capReferrers(d: readonly ReferrerDescriptor[]): readonly ReferrerDescriptor[] {
  return d.length > MAX_REFERRERS ? d.slice(0, MAX_REFERRERS) : d;
}

/**
 * `subject`'s listing exactly as the signature lookup reads it (guide §4): the
 * referrers API, unfiltered (the artifactType filter is this function's own), on
 * `bases` in order, and, when no answer of it names a signature referrer, the
 * `sha256-<hex>` fallback tag on `bases` in order. The first listing that names
 * a signature referrer is the one read, whatever its signatures turn out to be.
 * Every other answer, a listing that names none included, goes on to the next
 * base: a mirror that holds the build but not its signature never hides one.
 * `options.single` makes one attempt per request with no backoff: the
 * installed-build check's budget. Its only error is a 410's.
 */
export async function readListing(bases: readonly string[], subject: string, options: RequestOptions): Promise<ReferrerListing> {
  let failure: Error | undefined;
  let unread: Error | undefined;
  const steps: readonly { readonly suffix: string; readonly accept: string | undefined }[] = [
    // The referrers API is not a manifests/<ref> GET, so it sends no Accept.
    { suffix: `/referrers/${subject}`, accept: undefined },
    { suffix: `/manifests/${fallbackTagFor(subject)}`, accept: MANIFEST_ACCEPT_HEADER },
  ];
  for (const step of steps) {
    let answered = false;
    let unanswered: Error | undefined;
    const failed = (err: Error): void => {
      failure = err;
      unanswered = acrossBases(unanswered, err);
    };
    for (const base of bases) {
      let url: string;
      try {
        url = endpointUrl(base, step.suffix);
      } catch {
        continue;
      }
      let res: Awaited<ReturnType<typeof requestBuffered>>;
      try {
        res = url.startsWith('file:')
          ? await readFileUrl(url, MANIFEST_MAX_BYTES)
          : await requestBuffered(url, {
              ...options,
              maxBytes: MANIFEST_MAX_BYTES,
              headers: { ...options.headers, ...(step.accept !== undefined ? { accept: step.accept } : {}) },
            });
      } catch (err) {
        if (isGone(err)) throw err;
        failed(err instanceof Error ? err : new SourceUnreachableError(`chtypes: ${url}: ${String(err)}`));
        continue;
      }
      if (res.status === 404) {
        answered = true;
        continue;
      }
      if (res.status === 401) {
        failed(new SourceUnauthorizedError(`chtypes: ${url} returned 401`));
        continue;
      }
      if (res.status === 403) {
        failed(new SourceForbiddenError(`chtypes: ${url} returned 403`));
        continue;
      }
      if (res.status !== 200) {
        failed(new SourceUnreachableError(`chtypes: ${url} returned unexpected status ${res.status}`));
        continue;
      }
      const json = parseJsonValue(res.body);
      if (json === null || !isListing(json)) {
        failed(new SourceUnreachableError(`chtypes: ${url} is not a referrers listing`));
        continue;
      }
      answered = true;
      const all = descriptorsFromIndex(json, false);
      const signatures = all.filter((d) => d.artifactType === MEDIA_TYPE_BUNDLE);
      if (signatures.length === 0) continue; // an answer that names no signature: the next base may
      return {
        found: true,
        signatures: capReferrers(signatures),
        revocations: capReferrers(all.filter((d) => d.artifactType === REVOCATION_ARTIFACT_TYPE)),
        failure: undefined,
        unread,
      };
    }
    if (!answered) unread ??= unanswered;
  }
  return { found: false, signatures: [], revocations: [], failure, unread };
}
