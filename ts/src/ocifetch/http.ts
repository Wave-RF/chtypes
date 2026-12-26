/**
 * One request with its redirects, its credentials and its retries
 * (`docs/guides/fetch-v1.md` §2, "Redirects and credentials", and §7).
 * `redirect.ts` decides where a request may go, `transport.ts` makes it and names
 * its failure, and `chain` below is the one place that follows a redirect or
 * sends a credential.
 */

import { readFile, realpath } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { asString, field } from '../json.js';
import { activeChannel } from './channel.js';
import { bearerChallenge } from './challenge.js';
import {
  BUNDLE_MAX_BYTES,
  DNS_TOTAL_S,
  DNS_WAIT_S,
  IDLE_READ_TIMEOUT_S,
  MAX_REDIRECTS,
  RETIRED_BODY_MAX_BYTES,
  RETRY_AFTER_STATUSES,
  RETRY_ATTEMPTS,
  RETRY_FIRST_WAIT_S,
  RETRY_MULTIPLIER,
  RETRY_STATUSES,
} from './constants.gen.js';
import { ArtifactCorruptError, SourceForbiddenError, SourceIncompatibleError, SourceUnauthorizedError, SourceUnreachableError, TrustConfigurationError } from './errors.js';
import { type HttpAddress, isBearerToken, mayExchange, nextHop, originText, parseHttpAddress, printableHost, printableUrl, realmAddress, sameOrigin } from './redirect.js';
import { goneError, isGone, isRetiredStatus } from './retired.js';
import { readJsonObject } from './strictjson.js';
import { type Answer, BodyTooLarge, observeRequest, retriedOnSchedule, send, type TransportClass, TransportFailure } from './transport.js';
import type { Clock } from './types.js';

export { onRequestForTests, USER_AGENT } from './transport.js';

/**
 * The ceiling past which a `Retry-After` is refused rather than shortened
 * (`docs/guides/fetch-v1.md` §7, A6): the sum of the retry table's own waits,
 * which is also what a read may stay idle for.
 */
export const RETRY_AFTER_BUDGET_S = IDLE_READ_TIMEOUT_S;

/** What the requests of one call share. */
export interface CallState {
  /** When a host first did not resolve in this call, on the call's clock. */
  dnsFailedAt: number | undefined;
  /** How often the call has waited to try such a host again (`overBases`). */
  dnsWaits: number;
  /** What the call's result has to say of what its requests were answered, each once. */
  readonly warnings: string[];
  /** A token server's answer that could not be read is in `warnings`. */
  tokenWarned: boolean;
}

export function newCall(): CallState {
  return { dnsFailedAt: undefined, dnsWaits: 0, warnings: [], tokenWarned: false };
}

/** Adds `text` to what the call's result says, once. */
export function warnOnce(call: CallState, text: string): void {
  if (!call.warnings.includes(text)) call.warnings.push(text);
}

/** An answer whose status the caller reads: 200, 404 or one nobody expects. */
export interface HttpResult {
  readonly status: number;
  /** The URL the request started at, as a message shows it. */
  readonly url: string;
}

export interface BufferedResult extends HttpResult {
  readonly body: Buffer;
  /** The answer's `Link` fields. */
  readonly link: readonly string[];
}

export interface RequestOptions {
  readonly accept?: string;
  /** The most of a 200's body that is read. One byte more is `ArtifactCorruptError`, never retried. */
  readonly maxBytes: number;
  readonly clock: Clock;
  /** The download token, sent only to the origins of `tokenBases`. */
  readonly token?: string;
  readonly tokenBases?: readonly string[];
  /** What this request shares with the others of its call. A request without one is a call of its own. */
  readonly call?: CallState;
  /**
   * `docs/guides/fetch-v1.md` §7's digest rule: "a listed digest that 404s is
   * a host fault" — on the **last** configured base only, a by-digest 404 is
   * retried within the normal budget instead of accepted as terminal.
   */
  readonly retryOn404?: boolean;
  /**
   * One attempt and no sleep, whatever the retry table says: the installed-build
   * revocation check's budget (`revocation.ts`), never the retry table.
   */
  readonly single?: boolean;
  /** Aborts the request (the installed-build revocation check's one deadline). */
  readonly signal?: AbortSignal;
}

/** One attempt's outcome, before the retry loop decides what to do with it. */
interface AttemptOutcome {
  readonly ok: boolean;
  readonly retryable: boolean;
  readonly status: number | undefined;
  readonly retryAfterSeconds: number | undefined;
  readonly message: string;
  /** What kind of failure it was, when no whole answer came. */
  readonly transport?: TransportClass;
}

/** The class of the transport failure an error stands for (`transportClassOf`). */
const transportClasses = new WeakMap<Error, TransportClass>();

/** The transport failure `err` stands for, or `undefined` when a server answered, whatever the answer was. */
export function transportClassOf(err: Error | undefined): TransportClass | undefined {
  return err === undefined ? undefined : transportClasses.get(err);
}

/** Whether `err` is how the caller's own signal ended a request: the call is over, and no source said anything. */
export function endedBySignal(err: unknown, signal: AbortSignal | undefined): boolean {
  return signal?.aborted === true && err instanceof Error && transportClassOf(err) !== undefined;
}

/** The refusals of a file for where it lies (`readBaseFile`). */
const outsideErrors = new WeakSet<Error>();

/**
 * Whether `err` ends the whole call wherever it is met, so that no step passes
 * over it for another base, another candidate or a build taken unsigned: a
 * retired repository, a file outside its base's folder, a check of a signature
 * that itself failed, or the end of the call itself, by the caller's own `signal`.
 */
export function endsCall(err: unknown, signal: AbortSignal | undefined): boolean {
  return isGone(err) || err instanceof TrustConfigurationError || (err instanceof Error && outsideErrors.has(err)) || endedBySignal(err, signal);
}

/**
 * Runs `attempt` under the shared retry table (`docs/guides/fetch-v1.md`
 * §7): 5 attempts, waits doubling from 4s, honoring `Retry-After` on 429/503
 * and refusing one past `RETRY_AFTER_BUDGET_S`. `attempt` throwing directly
 * (rather than returning `{ok: false, ...}`) skips the retry loop entirely: a
 * failure that is never transient, such as an oversize response.
 */
export async function withRetry<T>(
  clock: Clock,
  attempt: (attemptNumber: number) => Promise<{ outcome: AttemptOutcome; value?: T }>,
  single = false,
): Promise<T> {
  let last: AttemptOutcome | undefined;
  let made = 0;
  const attempts = single ? 1 : RETRY_ATTEMPTS;
  while (made < attempts) {
    made += 1;
    const { outcome, value } = await attempt(made);
    if (outcome.ok) return value as T;
    last = outcome;
    if (!outcome.retryable || made === attempts) break;
    let waitSeconds = RETRY_FIRST_WAIT_S * RETRY_MULTIPLIER ** (made - 1);
    if (outcome.retryAfterSeconds !== undefined) {
      if (outcome.retryAfterSeconds > RETRY_AFTER_BUDGET_S) {
        throw new SourceUnreachableError(
          `chtypes: ${outcome.message}; its Retry-After is past the ${RETRY_AFTER_BUDGET_S}s retry budget and is refused rather than waited for`,
        );
      }
      waitSeconds = Math.max(0, outcome.retryAfterSeconds);
    }
    await clock.sleep(waitSeconds);
  }
  const err = new SourceUnreachableError(`chtypes: ${last?.message ?? 'request failed'} (after ${made} attempt${made === 1 ? '' : 's'})`);
  if (last?.transport !== undefined) transportClasses.set(err, last.transport);
  throw last?.status === 404 ? answeredNotFound(err) : err;
}

const notFoundErrors = new WeakSet<Error>();

/** Marks `err` as a 404 that outlasted its retries: unreachable to the caller that needed the object, but an answer all the same (`isNotFound`). */
export function answeredNotFound<E extends Error>(err: E): E {
  notFoundErrors.add(err);
  return err;
}

/** Whether `err` is a source's answer that it does not hold the object, rather than a source that did not answer. */
export function isNotFound(err: unknown): boolean {
  return err instanceof Error && notFoundErrors.has(err);
}

// -------------------------------------------------------------- several bases

/** What one base made of a request: a `value`, a `failure`, or neither when it answered that it has nothing. */
export interface Tried<T> {
  readonly value?: T;
  readonly failure?: Error;
}

/**
 * Asks each base in order until one has a value, and answers it and which base
 * that was (`at`), with each base's last failure in order. An error `ask` throws ends the call.
 *
 * A base whose host does not resolve is passed over without waiting. It is asked
 * again only when no base answered: after a wait of `DNS_WAIT_S` each time,
 * within `DNS_TOTAL_S` of the call's first such failure and for as many waits as
 * they hold. A request of one attempt never waits.
 */
export async function overBases<T>(
  bases: readonly string[],
  options: Pick<RequestOptions, 'clock' | 'call' | 'single' | 'signal'>,
  ask: (base: string, index: number) => Promise<Tried<T>>,
): Promise<{ readonly value?: T; readonly at?: number; readonly failures: readonly (Error | undefined)[] }> {
  const call = options.call ?? newCall();
  const failures = new Array<Error | undefined>(bases.length).fill(undefined);
  let order = bases.map((_, i) => i);
  for (;;) {
    let answered = false;
    const again: number[] = [];
    for (const i of order) {
      const tried = await ask(bases[i]!, i);
      if (tried.value !== undefined) return { value: tried.value, at: i, failures };
      failures[i] = tried.failure;
      const kind = transportClassOf(tried.failure);
      if (kind === 'dns') {
        call.dnsFailedAt ??= options.clock.now();
        again.push(i);
      } else if (kind === undefined) answered = true;
    }
    if (answered || again.length === 0 || options.single === true || options.signal?.aborted === true) return { failures };
    if (call.dnsWaits >= DNS_TOTAL_S / DNS_WAIT_S || options.clock.now() - call.dnsFailedAt! >= DNS_TOTAL_S * 1000) return { failures };
    call.dnsWaits += 1;
    await options.clock.sleep(DNS_WAIT_S);
    order = again;
  }
}

/** Whether another try may end otherwise: every failure to reach a source, and no answer of it. */
export function isTemporary(err: Error): boolean {
  return err instanceof SourceUnreachableError;
}

/**
 * The error of a read no base served, from each base's failure in order: the last
 * one, or for a signature lookup (`lasting`) the first that is not temporary (a
 * 401, a 403) when there is one. When no base answered and a host did not
 * resolve, it is that host's, because it is what the call waited for.
 */
export function failureOf(failures: readonly (Error | undefined)[], lasting = false): Error | undefined {
  if (failures.length > 0 && failures.every((err) => transportClassOf(err) !== undefined)) {
    const unresolved = failures.findLast((err) => transportClassOf(err) === 'dns');
    if (unresolved !== undefined) return unresolved;
  }
  return lasting ? firstLasting(failures) : failures.findLast((err) => err !== undefined);
}

/** The first of `failures` that is not temporary, else the last one. */
function firstLasting(failures: readonly (Error | undefined)[]): Error | undefined {
  return failures.find((err) => err !== undefined && !isTemporary(err)) ?? failures.findLast((err) => err !== undefined);
}

// ---------------------------------------------------------------- Retry-After

/** The three forms of an HTTP date (RFC 9110 §5.6.7). */
const HTTP_DATE =
  /^((Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT|(Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day, \d{2}-[A-Z][a-z]{2}-\d{2} \d{2}:\d{2}:\d{2} GMT|(Mon|Tue|Wed|Thu|Fri|Sat|Sun) [A-Z][a-z]{2} [ \d]\d \d{2}:\d{2}:\d{2} \d{4})$/;

function httpDate(text: string): number | undefined {
  if (!HTTP_DATE.test(text)) return undefined;
  const at = Date.parse(text.endsWith('GMT') ? text : `${text} GMT`);
  return Number.isNaN(at) ? undefined : at;
}

/**
 * `Retry-After`, in both forms (`docs/guides/fetch-v1.md` §7): a whole number of
 * seconds in digits alone, or an HTTP date, for which the delay is the date minus
 * the response's own `Date` header (or `clock.now()` when absent). Anything else
 * is `undefined`, and ignored.
 */
export function parseRetryAfterSeconds(value: string, responseDateHeader: string | undefined, clock: Clock): number | undefined {
  const text = value.trim();
  if (/^[0-9]+$/.test(text)) return Number(text); // one too large to hold is Infinity, over any budget
  const target = httpDate(text);
  if (target === undefined) return undefined;
  const from = httpDate(responseDateHeader?.trim() ?? '') ?? clock.now();
  return Math.max(0, (target - from) / 1000);
}

// ------------------------------------------------------------------ one chain

/** Where a 200's body goes. Every attempt starts it over. */
export interface BodySink {
  reset(): void;
  write(chunk: Buffer): void;
}

/** What a chain ended on. */
interface ChainEnd {
  readonly status: number;
  /** A 410's body, from the origin asked. */
  readonly gone?: Buffer;
  readonly retryAfterSeconds?: number | undefined;
  readonly link: readonly string[];
  /** The answer came from another origin than the one the chain started at. */
  readonly elsewhere: boolean;
  /** The URL that sent it. */
  readonly from: HttpAddress;
  /** A 401's `WWW-Authenticate` fields, when it may be answered with a token: the chain never left its first origin, and that is https or loopback. */
  readonly challenges: readonly string[] | undefined;
}

/** A redirect that was not followed. It never holds the `Location`. */
class RedirectRefused extends Error {}

/** A transport failure with the words that name what it was sent to. */
class ChainFailure extends Error {
  constructor(
    message: string,
    readonly transport: TransportClass,
  ) {
    super(message);
  }
}

/** A redirect. Any other 3xx is a status nobody expects. */
const REDIRECTS: readonly number[] = [301, 302, 303, 307, 308];

/**
 * One attempt at `first`: the request and the redirects that follow it, at most
 * `MAX_REDIRECTS` of them (§2). `credential` goes only to the origin the chain
 * started at, and never again once a redirect has left it.
 */
async function chain(first: HttpAddress, credential: string | undefined, options: RequestOptions, sink: BodySink): Promise<ChainEnd> {
  let at = first;
  let left = false;
  const named = async <T>(step: Promise<T>): Promise<T> => {
    try {
      return await step;
    } catch (err) {
      if (!(err instanceof TransportFailure)) throw err;
      throw new ChainFailure(err.text(printableHost(at), sameOrigin(first, at) ? undefined : originText(at)), err.transportClass);
    }
  };
  for (let followed = 0; ; followed++) {
    const answer: Answer = await named(send(at, left ? undefined : credential, options.accept, options.signal));
    const { status } = answer;
    if (REDIRECTS.includes(status)) {
      answer.discard();
      if (followed === MAX_REDIRECTS) throw new RedirectRefused(`more than ${MAX_REDIRECTS} redirects`);
      const next = nextHop(at, answer.header('location'));
      if (typeof next === 'string') throw new RedirectRefused(`a redirect was not followed: ${next}`);
      if (!sameOrigin(first, next)) left = true;
      at = next;
      continue;
    }
    const end = { status, link: answer.header('link'), elsewhere: !sameOrigin(first, at), from: at, challenges: undefined };
    if (status === 200) {
      sink.reset();
      await named(answer.read(options.maxBytes, (chunk) => sink.write(chunk)));
      return end;
    }
    if (isRetiredStatus(status) && !end.elsewhere) return { ...end, gone: await readGone(answer) };
    answer.discard();
    if (status === 401 && !left && mayExchange(at)) return { ...end, challenges: answer.header('www-authenticate') };
    if ((RETRY_AFTER_STATUSES as readonly number[]).includes(status)) {
      const retryAfter = answer.header('retry-after')[0];
      if (retryAfter !== undefined) return { ...end, retryAfterSeconds: parseRetryAfterSeconds(retryAfter, answer.header('date')[0], options.clock) };
    }
    return end;
  }
}

/** At most `RETIRED_BODY_MAX_BYTES` of a 410's body. One that fails part way is no body. */
async function readGone(answer: Answer): Promise<Buffer> {
  const chunks: Buffer[] = [];
  try {
    await answer.read(RETIRED_BODY_MAX_BYTES, (chunk) => chunks.push(chunk));
  } catch (err) {
    if (!(err instanceof BodyTooLarge)) return Buffer.alloc(0);
  }
  return Buffer.concat(chunks);
}

/** What the error of a 401 says beside its status. */
const CHALLENGE_UNREAD = 'the login challenge could not be read';
const TOKEN_UNREAD = "the token server's answer could not be read";

/**
 * Asks a 401's realm for an anonymous token (`WWW-Authenticate: Bearer
 * realm="…",service="…",scope="…"`). It is one plain request that carries no
 * credential, and nothing it answers is followed, retried or answered. Without a
 * token, `unread` says what could not be read, if anything: the challenge, or an
 * answer of 200, and that whole, with no token that can be used. The second is
 * also one warning in a call.
 */
async function anonymousToken(end: ChainEnd, call: CallState, signal: AbortSignal | undefined): Promise<{ readonly token?: string; readonly unread?: string }> {
  const { params, readable } = bearerChallenge(end.challenges ?? []);
  if (!readable) return { unread: CHALLENGE_UNREAD };
  const realm = realmAddress(end.from, params?.get('realm') ?? '');
  if (typeof realm === 'string') return {};
  for (const name of ['service', 'scope']) {
    const value = params?.get(name) ?? '';
    if (value !== '') realm.target.searchParams.set(name, value);
  }
  const chunks: Buffer[] = [];
  let whole = true;
  try {
    const answer = await send(realm, undefined, undefined, signal);
    if (answer.status !== 200) {
      answer.discard();
      return {};
    }
    await answer.read(BUNDLE_MAX_BYTES, (chunk) => chunks.push(chunk));
  } catch (err) {
    // The time for the whole request is over, which is no answer to the challenge.
    if (signal?.aborted === true && err instanceof TransportFailure) throw new ChainFailure(err.message, err.transportClass);
    if (!(err instanceof BodyTooLarge)) return {};
    whole = false;
  }
  const token = whole ? tokenIn(Buffer.concat(chunks)) : undefined;
  if (token !== undefined) return { token };
  if (!call.tokenWarned) {
    call.tokenWarned = true;
    warnOnce(call, `chtypes: the token server at ${originText(realm)} sent an answer that could not be read; the request goes on without a token`);
  }
  return { unread: TOKEN_UNREAD };
}

/** The token in a realm's answer: the string under `token`, or under `access_token` in an answer that has no key `token`, when it is one that can be sent. */
function tokenIn(body: Buffer): string | undefined {
  const { value: doc } = readJsonObject(body);
  const token = asString(field(doc, 'token') ?? field(doc, 'access_token'));
  return isBearerToken(token) ? token : undefined;
}

/** The credential of a chain's first request: the download token, when `first` is on a configured base's origin. */
function tokenFor(first: HttpAddress, options: RequestOptions): string | undefined {
  if (options.token === undefined || options.token === '') return undefined;
  const ours = (options.tokenBases ?? []).some((base) => {
    const at = parseHttpAddress(base);
    return typeof at !== 'string' && sameOrigin(at, first);
  });
  return ours ? options.token : undefined;
}

/**
 * GET an object into `sink`: its redirects, its retries, its `Retry-After` and
 * its credentials. A 401 or a 403 that stands is `SourceUnauthorizedError` or
 * `SourceForbiddenError`, a 410 from the origin asked `goneError`'s, and a body
 * over `options.maxBytes` `ArtifactCorruptError`; none is retried. Any other
 * status is returned for the caller to interpret (a 404 means different things to
 * a tag and to a digest). Everything else is `SourceUnreachableError`.
 *
 * A retry starts a new chain at `startUrl`, with a new count and the credentials
 * of a first request.
 */
export async function requestToSink(startUrl: string, options: RequestOptions, sink: BodySink): Promise<HttpResult & { readonly link: readonly string[] }> {
  const shown = printableUrl(startUrl);
  const first = parseHttpAddress(startUrl);
  if (typeof first === 'string') {
    // Nothing can be asked there, as where the connection is refused, and no wait changes that.
    const err = new SourceUnreachableError(`chtypes: ${shown} was not requested: ${first}`);
    transportClasses.set(err, 'refused');
    throw err;
  }
  let credential = tokenFor(first, options);
  let exchanged = options.token !== undefined && options.token !== '';
  let unread: string | undefined;
  const failed = (message: string, more: Partial<AttemptOutcome> = {}) => ({
    outcome: { ok: false, retryable: false, status: undefined, retryAfterSeconds: undefined, message: `GET ${shown}${message}`, ...more },
  });
  return withRetry(
    options.clock,
    async () => {
      let end: ChainEnd;
      try {
        end = await chain(first, credential, options, sink);
        if (end.status === 401 && end.challenges !== undefined && !exchanged) {
          exchanged = true;
          const asked = await anonymousToken(end, options.call ?? newCall(), options.signal);
          unread = asked.unread;
          if (asked.token !== undefined) {
            credential = asked.token;
            end = await chain(first, credential, options, sink);
          }
        }
      } catch (err) {
        if (err instanceof BodyTooLarge) throw new ArtifactCorruptError(`chtypes: GET ${shown}: ${err.message}`);
        if (err instanceof RedirectRefused) return failed(`: ${err.message}`);
        if (!(err instanceof ChainFailure)) throw err;
        const retryable = retriedOnSchedule(err.transport) && options.signal?.aborted !== true;
        return failed(` failed: ${err.message}`, { retryable, transport: err.transport });
      }
      const { status } = end;
      if (end.gone !== undefined) throw goneError(shown, status, end.gone, activeChannel().revocation);
      if (status === 401) throw new SourceUnauthorizedError(`chtypes: ${shown} returned 401${unread === undefined ? '' : `; ${unread}`}`);
      if (status === 403) throw new SourceForbiddenError(`chtypes: ${shown} returned 403`);
      if ((RETRY_STATUSES as readonly number[]).includes(status) || (status === 404 && options.retryOn404 === true)) {
        return failed(` returned ${status}`, { retryable: true, status, retryAfterSeconds: end.retryAfterSeconds });
      }
      return { outcome: { ok: true, retryable: false, status, retryAfterSeconds: undefined, message: '' }, value: { status, url: shown, link: end.link } };
    },
    options.single === true,
  );
}

/** `requestToSink` of a small object, held whole (a manifest, a referrers listing, `tags/list`, a bundle). */
export async function requestBuffered(startUrl: string, options: RequestOptions): Promise<BufferedResult> {
  let chunks: Buffer[] = [];
  const res = await requestToSink(startUrl, options, {
    reset: () => {
      chunks = [];
    },
    write: (chunk) => {
      chunks.push(chunk);
    },
  });
  return { ...res, body: res.status === 200 ? Buffer.concat(chunks) : Buffer.alloc(0) };
}

/**
 * Reads one object of a `file://` base: no retry and no redirect. One that is not
 * there is a 404, so callers share one not-found path across transports, one this
 * process may not read is `SourceForbiddenError`, and an oversize one
 * `ArtifactCorruptError`, as a registry's answer would be. `file` is the path it
 * is read at, when the caller has followed its links.
 */
export async function readFileUrl(url: string, maxBytes: number, file: string = fileURLToPath(url)): Promise<BufferedResult> {
  observeRequest('GET', url);
  const shown = printableUrl(url);
  let body: Buffer;
  try {
    body = await readFile(file);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code;
    if (code === 'ENOENT' || code === 'ENOTDIR' || code === 'EISDIR') return { status: 404, url: shown, link: [], body: Buffer.alloc(0) };
    if (code === 'EACCES' || code === 'EPERM') throw new SourceForbiddenError(`chtypes: ${shown} may not be read`);
    throw new SourceUnreachableError(`chtypes: ${shown} could not be read`);
  }
  if (body.length > maxBytes) throw new ArtifactCorruptError(`chtypes: ${shown}: the body is over its ${maxBytes}-byte limit`);
  return { status: 200, url: shown, link: [], body };
}

/**
 * `readFileUrl` of an object of `base`, a `file://` address, which stays in its
 * folder: the file's real path, with every link on the way followed, lies in the
 * folder's own. One that does not is `SourceIncompatibleError`, which ends the
 * call. A link that leads to nothing is a missing file.
 */
export async function readBaseFile(base: string, url: string, maxBytes: number): Promise<BufferedResult> {
  let file: string;
  let folder: string;
  try {
    [file, folder] = [await realpath(fileURLToPath(url)), await realpath(fileURLToPath(base))];
  } catch {
    return readFileUrl(url, maxBytes); // which says what is wrong with it
  }
  if (!file.startsWith(folder.endsWith(path.sep) ? folder : folder + path.sep)) {
    const err = new SourceIncompatibleError(`chtypes: ${printableUrl(url)} is a link that leads out of its registry's folder`);
    outsideErrors.add(err);
    throw err;
  }
  return readFileUrl(url, maxBytes, file);
}

/** One object of `base`, whatever its scheme. */
export function requestObject(base: string, url: string, options: RequestOptions): Promise<BufferedResult> {
  return url.startsWith('file:') ? readBaseFile(base, url, options.maxBytes) : requestBuffered(url, options);
}
