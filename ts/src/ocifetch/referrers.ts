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

import { asString, field, items, type Json } from '../json.js';
import { MANIFEST_MAX_BYTES, MAX_REFERRERS, MEDIA_TYPE_BUNDLE, REVOCATION_ARTIFACT_TYPE } from './constants.gen.js';
import { FetchV1Error, SourceForbiddenError, SourceUnauthorizedError, SourceUnreachableError } from './errors.js';
import { type BufferedResult, endedBySignal, endsCall, failureOf, isTemporary, overBases, type RequestOptions, requestObject } from './http.js';
import { isDigest } from './printed.js';
import { printableUrl } from './redirect.js';
import { readJson } from './strictjson.js';
import { endpointUrl, hexOfDigest, MANIFEST_ACCEPT_HEADER } from './types.js';

export interface ReferrerDescriptor {
  readonly digest: string;
  readonly mediaType: string;
  readonly artifactType: string | undefined;
  readonly size: number;
}

/** The fallback tag schema name for a digest, e.g. `sha256:ab12..` -> `sha256-ab12..`. */
export function fallbackTagFor(digest: string): string {
  return `sha256-${hexOfDigest(digest)}`;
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

/** One source's listing for a goldens lookup: `[]` for every answer that names no referrer of `artifactType`, one that is no listing included. */
async function listed(base: string, url: string, artifactType: string, options: RequestOptions): Promise<ReferrerDescriptor[]> {
  const res = await requestObject(base, url, { ...options, maxBytes: MANIFEST_MAX_BYTES });
  const json = res.status === 200 ? readJson(res.body).value : undefined;
  return json === undefined || !isListing(json) ? [] : descriptorsFromIndex(json).filter((d) => d.artifactType === artifactType);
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
  const api = `${endpointUrl(repositoryRoot, `/referrers/${digest}`)}?artifactType=${encodeURIComponent(artifactType)}`;
  const { value: found } = await overBases([api], options, async (url) => {
    try {
      return { value: await listed(repositoryRoot, url, artifactType, options) };
    } catch (err) {
      // What ends the call is never read as "no candidates here", and never a
      // reason to try the fallback tag.
      if (!(err instanceof FetchV1Error) || endsCall(err, options.signal)) throw err;
      // The referrers API is not guaranteed on every host (mirrors) — read as
      // "no candidates here", exactly as an empty or goldens-only answer would.
      return { failure: err };
    }
  });
  if (found !== undefined && found.length > 0) return found;
  const tag = endpointUrl(repositoryRoot, `/manifests/${fallbackTagFor(digest)}`);
  const fallback = await overBases([tag], options, async (url) => {
    try {
      return { value: await listed(repositoryRoot, url, artifactType, { ...options, accept: MANIFEST_ACCEPT_HEADER }) };
    } catch (err) {
      if (err instanceof SourceUnauthorizedError || err instanceof SourceForbiddenError) return { value: [] };
      if (!(err instanceof SourceUnreachableError) || endsCall(err, options.signal)) throw err;
      return { failure: err };
    }
  });
  if (fallback.value !== undefined) return fallback.value;
  throw failureOf(fallback.failures)!;
}

// ------------------------------------------------------------------ the listing

/**
 * One platform manifest's referrers listing (guide, "Build-level revocation",
 * "The listing"): the first answer that names a signature referrer (the
 * referrers API on every base in order, then the fallback tag on every base),
 * and its signature and revocation referrers. A listing names a signature when an
 * entry of it can be read as one: the signature's artifactType and a sha256 digest.
 *
 * `skipped` is every base asked before that answer, or at all when there is none,
 * that gave no listing, in the order they were asked: nobody knows what such a
 * base lists. `decided` is the base that gave the answer, which is among the
 * skipped when only its fallback tag answered. `failure` is the first failure of
 * them that is not temporary (a 401, a 403), else the first.
 *
 * `unread` is the first of the two lookups made (the referrers API, then the
 * fallback tag) that no base answered, as its failure (`failureOf`). A 404 and
 * a readable listing, one that names no signature included, are answers; a 200
 * that is not a listing is not.
 */
export interface ReferrerListing {
  readonly found: boolean;
  readonly signatures: readonly ReferrerDescriptor[];
  readonly revocations: readonly ReferrerDescriptor[];
  readonly skipped: readonly string[];
  readonly decided: string | undefined;
  readonly failure: Error | undefined;
  readonly unread: Error | undefined;
  /** The failure of the request that the call's own signal ended (`endedBySignal`). */
  readonly ended: Error | undefined;
  /** What a message about signatures ends with when a base answered 401 or 403 to a request for the listing: the first such URL and status. `''` when none did. */
  readonly refused: string;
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

/** The failure that says why bases were skipped: the first that another try would not change, else the first. */
function whySkipped(failed: readonly Error[]): Error | undefined {
  return failed.find((err) => !isTemporary(err)) ?? failed[0];
}

/**
 * `subject`'s listing exactly as the signature lookup reads it (guide §4): the
 * referrers API, unfiltered (the artifactType filter is this function's own), on
 * `bases` in order, and, when no answer of it names a signature referrer, the
 * `sha256-<hex>` fallback tag on `bases` in order. The first listing that names
 * a signature referrer is the one read, whatever its signatures turn out to be,
 * and what the bases before it failed with is kept beside it (`skipped`).
 * Every other answer, a listing that names none included, goes on to the next
 * base: a mirror that holds the build but not its signature never hides one.
 * `options.single` makes one attempt per request with no backoff: the
 * installed-build check's budget. Its only errors are a 410's and a file's outside its base's folder.
 */
export async function readListing(bases: readonly string[], subject: string, options: RequestOptions): Promise<ReferrerListing> {
  const skipped: string[] = [];
  const failed: Error[] = [];
  let unread: Error | undefined;
  let ended: Error | undefined;
  let refused = '';
  const steps: readonly { readonly suffix: string; readonly accept: string | undefined }[] = [
    // The referrers API is not a manifests/<ref> GET, so it sends no Accept.
    { suffix: `/referrers/${subject}`, accept: undefined },
    { suffix: `/manifests/${fallbackTagFor(subject)}`, accept: MANIFEST_ACCEPT_HEADER },
  ];
  for (const step of steps) {
    const request = { ...options, maxBytes: MANIFEST_MAX_BYTES, ...(step.accept !== undefined ? { accept: step.accept } : {}) };
    let answered = false;
    const { value, at, failures } = await overBases(bases, options, async (base) => {
      const url = endpointUrl(base, step.suffix);
      let res: BufferedResult;
      try {
        res = await requestObject(base, url, request);
      } catch (err) {
        const status = err instanceof SourceUnauthorizedError ? 401 : err instanceof SourceForbiddenError ? 403 : undefined;
        if (!(err instanceof FetchV1Error) || endsCall(err, undefined)) throw err;
        if (endedBySignal(err, options.signal)) ended ??= err;
        if (status !== undefined && refused === '') refused = `; the signature listing at ${printableUrl(url)} answered ${status}`;
        return { failure: err };
      }
      if (res.status !== 404) {
        if (res.status !== 200) return { failure: new SourceUnreachableError(`chtypes: ${res.url} returned unexpected status ${res.status}`) };
        const read = readJson(res.body);
        if (read.value === undefined || !isListing(read.value)) {
          return { failure: new SourceUnreachableError(`chtypes: ${res.url} is not a referrers listing${read.failure === undefined ? '' : `: ${read.failure}`}`) };
        }
        const all = descriptorsFromIndex(read.value, false);
        const signatures = all.filter((d) => d.artifactType === MEDIA_TYPE_BUNDLE && isDigest(d.digest));
        if (signatures.length > 0) return { value: { signatures, revocations: all.filter((d) => d.artifactType === REVOCATION_ARTIFACT_TYPE) } };
      }
      answered = true; // with a 404 or an answer that names no signature: the next base may
      return {};
    });
    for (const [i, err] of failures.slice(0, at).entries()) {
      if (err === undefined) continue;
      failed.push(err);
      if (!skipped.includes(bases[i]!)) skipped.push(bases[i]!);
    }
    if (value !== undefined) {
      return { found: true, signatures: capReferrers(value.signatures), revocations: capReferrers(value.revocations), skipped, decided: bases[at!], failure: whySkipped(failed), unread, ended, refused };
    }
    if (!answered) unread ??= failureOf(failures, true);
  }
  return { found: false, signatures: [], revocations: [], skipped, decided: undefined, failure: whySkipped(failed), unread, ended, refused };
}

/**
 * `readListing` for a call that needs the answer to say whether a build is
 * signed: a cancel or a deadline of the call that ends one of the requests is
 * the call's error, because a listing nobody read says nothing about signatures.
 */
export async function readTrustListing(bases: readonly string[], subject: string, options: RequestOptions): Promise<ReferrerListing> {
  const listing = await readListing(bases, subject, options);
  if (listing.ended !== undefined) throw listing.ended;
  return listing;
}
