/**
 * The fetch contract this build speaks. A 2.0.0-dev SDK speaks the ABI v2 dev
 * channel (`spec/abi-v2/docs.md`, rules r5 and r6), which is the v1 fetch
 * contract (`docs/guides/fetch-v1.md`) narrowed in five ways:
 *
 *   - it fetches ONLY from `DEV_CHANNEL_BASE` and trusts ONLY the staging key
 *     (`DEV_V2_KEYS`, id `DEV_KEY_ID`); the release key is not in its trust
 *     list;
 *   - it has no override: `CHTYPES_ARTIFACTS_URL`, `CHTYPES_TRUSTED_KEYS` and
 *     `CHTYPES_ALLOW_UNSIGNED`, and the options that set a base, a trust list
 *     or an unsigned fetch (`bases`, `trustedKeys`, `allowUnsigned`, and
 *     `fetchSigned`'s repository), are ignored, each with one loud warning per
 *     process;
 *   - it refuses `frozen`, `lockWrite`, `lockPath` and `update` (`--frozen`,
 *     `--lock`, `--update`) before any network call: a dev build is
 *     replaceable and a superseded one expires, so nothing may pin one;
 *   - its cache is one no released 1.x reader ever reads: `verified.json`
 *     records are schema 2, the default root is
 *     `${XDG_CACHE_HOME:-~/.cache}/chtypes/v2-dev`, and an explicit cache
 *     (`CHTYPES_CACHE`, `--cache`, the `cacheDir` option) is used through its
 *     subroot `<cache>/v2-dev`, never as a whole layout;
 *   - a signed predicate must say abi 2.
 *
 * It also resolves one tag the v1 contract never asks for: a version request
 * fetches `<tag>--fp-<its own fingerprint>` first, the newest dev build of the
 * ABI this binding speaks, and falls back to `<tag>` only when no base has that
 * alias (`docs/guides/fetch-v1.md` §3, "The dev channel's alias step"), so a
 * dev build of a newer fingerprint never strands this one. Its cache lookups
 * (`resolveInstalled`, and `ensure`'s offline answer and its monotonic rule)
 * see only the records whose signed `abi_fingerprint` is its own: a build of
 * another fingerprint in a shared cache is never returned and never kept over
 * this one's own, and it is never removed or rewritten either. It is
 * automatic, with no override; the trust checks are unchanged, and a listing
 * never shows an alias. The fingerprint is the ABI layer's generated `ABI_FINGERPRINT`,
 * never a hand-written copy.
 *
 * The v1 contract's rules stay in this module, unchanged, because the
 * fetch-v1 conformance cases (`tests/fixtures/fetch-v1`) are their
 * specification and the dev channel shares every other rule with them. Only a
 * test reaches them: the package has no selector. The one module that picks
 * the contract, `active.ts`, returns the dev channel, and only this
 * repository's own test runner puts its test-only selectors in that module's
 * place; none of them is in the package.
 */

import { ABI_FINGERPRINT } from '../abi2/decls.gen.js';
import { activeChannel } from './active.js';
import {
  BASE_SEPARATOR,
  DEV_V2_KEYS,
  DEV_V2_SIGNATURE_ALGORITHM,
  ENV_ALLOW_UNSIGNED_NAME,
  ENV_BASES_NAME,
  ENV_TRUSTED_KEYS_NAME,
  PROD_V2_ABI_GENERATION,
  PROD_V2_BASES,
  PROD_V2_CACHE_DIR,
  PROD_V2_KEYS,
  PROD_V2_NAME,
  PROD_V2_RECORD_SCHEMA,
  PROD_V2_SIGNATURE_ALGORITHM,
  PROD_V2_SYSTEM_DIRS,
  REVOCATION_CHECK_S,
  REVOCATION_RETRY_S,
  type SignatureAlgorithmName,
  SPELLING_REGEX,
  TEXT_HINT_ALLOW_UNSIGNED,
  TEXT_WARNING_VARIABLE_NOT_READ,
} from './constants.gen.js';
import { ArtifactUnpublishedError } from './errors.js';
import { fillText } from './texts.js';
import type { FetchV1Options, TrustedKey } from './types.js';

export { activeChannel };

/** The only base a 2.0.0-dev SDK fetches from (rule r6). */
export const DEV_CHANNEL_BASE = 'https://registry-staging.wavehouse.dev/chtypes/v2-dev';
/** The id of the staging key, the only key a 2.0.0-dev SDK trusts (`DEV_V2_KEYS`, generated). */
export const DEV_KEY_ID = DEV_V2_KEYS.map((k) => k.keyid).join(', ');
/** The dev channel's cache directory name: the default root's last element and an explicit cache's subroot (rule r5). */
export const DEV_CACHE_DIR = 'v2-dev';
/** The `verified.json` schema the dev channel writes, and the only one it reads (rule r5). */
export const DEV_RECORD_SCHEMA = 2;
/** The abi a dev predicate must carry. */
export const DEV_ABI_GENERATION = 2;

/** Joins a tag and a fingerprint into the dev channel's alias tag: `<tag>--fp-<64 lowercase hex>` (`docs/guides/fetch-v1.md` §3). */
export const ALIAS_SEPARATOR = '--fp-';

/**
 * The environment twin of the `offline` option (public issue #528): `CHTYPES_OFFLINE=1` reads the cache only and
 * makes no request. It names no source, so rule r6 holds. Not a generated constant: the generated set is the v1
 * fetch contract's.
 */
export const ENV_OFFLINE_NAME = 'CHTYPES_OFFLINE';

/** Whether offline mode is on: the option is true OR `CHTYPES_OFFLINE=1`; neither turns the other off. Read per call, with the other environment variables. */
export function offlineMode(option: boolean | undefined): boolean {
  return option === true || process.env[ENV_OFFLINE_NAME] === '1';
}

/** What every lock, frozen or update request gets from a 2.0.0-dev SDK, before any network call (rule r6). */
export const PINNING_REFUSED =
  '--lock, --frozen and --update are refused by a 2.0.0-dev SDK: a dev build is replaceable, ' +
  'and a superseded one expires after 14 days, so nothing may pin one (spec/abi-v2/docs.md, rule r6)';

/** One fetch contract. */
export interface Channel {
  readonly name: string;
  /** The abi a signed predicate must carry, and `Resolved.abiGeneration`. */
  readonly abi: number;
  /** The `verified.json` schema written, and the only one read. */
  readonly recordSchema: number;
  /** The default root is `${XDG_CACHE_HOME:-~/.cache}/chtypes/<rootLeaf>`. */
  readonly rootLeaf: string;
  /** An explicit cache is used as `<cache>/<subroot>`; `''` uses it whole. */
  readonly subroot: string;
  /** The read-only system cache directories searched after the cache. */
  readonly systemDirs: readonly string[];
  /** The default bases. */
  readonly bases: readonly string[];
  /** The one signature algorithm this contract verifies. Every key it trusts is of it. */
  readonly signatureAlgorithm: SignatureAlgorithmName;
  /** The default trust list. */
  readonly keys: readonly TrustedKey[];
  /** Whether the base, trust and unsigned overrides are honored. */
  readonly overridable: boolean;
  /** Whether `CHTYPES_TRUSTED_KEYS` gives the trust list a call's option does not: the v1 contract's rule alone. That contract says nothing when a list replaces its default. */
  readonly trustVariable: boolean;
  /** Whether lock, frozen and update are honored. */
  readonly pinnable: boolean;
  /** The fingerprint, 64 lowercase hex, this contract's SDK speaks: a version request resolves its alias tag before the tag itself, and the cache lookups see only records signed with it. `''` does neither (the v1 contract and every production channel). */
  readonly ownFingerprint: string;
  /** Whether build-level revocation is on (`docs/guides/fetch-v1.md`, "Build-level revocation"): generation 2, the dev channel and the production one. The v1 contract has none of it. */
  readonly revocation: boolean;
  /** The installed-build revocation check's one deadline, in seconds: `REVOCATION_CHECK_S`, the guide's 5 s, in every channel this package defines. */
  readonly revocationCheckSeconds: number;
  /** For how long a check that ran into that deadline is remembered, in seconds: `REVOCATION_RETRY_S`, the guide's 30 s. */
  readonly revocationRetrySeconds: number;
  /**
   * What the installed-build revocation check files its in-process outcomes
   * under (`revocation.ts`): an object with no fields, compared by identity.
   * Every channel this package defines has the same one, so a process keeps
   * one set of outcomes.
   */
  readonly revocationMemoKey: object;
  /**
   * Where a warning that a setting is ignored goes (`warnIgnored`, `warnNotRead`): standard
   * error, in every channel this package defines. The settings already warned
   * about are kept per destination, so each is named once per process.
   */
  readonly warn: (text: string) => void;
}

/** The one key every channel this package defines files its revocation outcomes under. */
const ONE_PROCESS: object = {};

/** Where every channel this package defines sends its warnings. */
function writeStderr(text: string): void {
  process.stderr.write(text);
}

/** What a 2.0.0-dev SDK speaks, and what every process speaks. */
export const DEV_CHANNEL: Channel = {
  name: DEV_CACHE_DIR,
  abi: DEV_ABI_GENERATION,
  recordSchema: DEV_RECORD_SCHEMA,
  rootLeaf: DEV_CACHE_DIR,
  subroot: DEV_CACHE_DIR,
  systemDirs: [`/usr/local/share/chtypes/${DEV_CACHE_DIR}`, `/opt/chtypes/${DEV_CACHE_DIR}`],
  bases: [DEV_CHANNEL_BASE],
  signatureAlgorithm: DEV_V2_SIGNATURE_ALGORITHM,
  keys: DEV_V2_KEYS,
  overridable: false,
  trustVariable: false,
  pinnable: false,
  // The generated constant (src/abi2/decls.gen.ts), never a hand-written one.
  ownFingerprint: ABI_FINGERPRINT.slice('sha256:'.length),
  revocation: true,
  revocationCheckSeconds: REVOCATION_CHECK_S,
  revocationRetrySeconds: REVOCATION_RETRY_S,
  revocationMemoKey: ONE_PROCESS,
  warn: writeStderr,
};

/**
 * The production generation-2 channel a 2.0.0 SDK speaks after the lock: the v1
 * contract with v2 values, from the generated constants (`docs/guides/fetch-v1.md`,
 * "Generation 2 after the lock"). It has a signature algorithm and a default
 * trust list of its own, honors every override and pin, reads no trust from the
 * environment, and has no alias step. NOT the default: nothing in this
 * package selects it, until the lock change makes it `activeChannel()`'s
 * fallback; only a test speaks it today.
 */
export const PROD_V2_CHANNEL: Channel = {
  name: PROD_V2_NAME,
  abi: PROD_V2_ABI_GENERATION,
  recordSchema: PROD_V2_RECORD_SCHEMA,
  rootLeaf: PROD_V2_CACHE_DIR,
  subroot: PROD_V2_CACHE_DIR,
  systemDirs: PROD_V2_SYSTEM_DIRS,
  bases: PROD_V2_BASES,
  signatureAlgorithm: PROD_V2_SIGNATURE_ALGORITHM,
  keys: PROD_V2_KEYS,
  overridable: true,
  trustVariable: false,
  pinnable: true,
  ownFingerprint: '',
  revocation: true,
  revocationCheckSeconds: REVOCATION_CHECK_S,
  revocationRetrySeconds: REVOCATION_RETRY_S,
  revocationMemoKey: ONE_PROCESS,
  warn: writeStderr,
};

/** The fetch contract this process speaks: `v2-dev`. */
export function channelName(): string {
  return activeChannel().name;
}

/**
 * The alias a version request for `tag` resolves first under a contract with
 * an own fingerprint, or `undefined` when it resolves `tag` alone: under the
 * v1 contract and every production channel, and for a request that is not a
 * version spelling (an arbitrary tag has no alias).
 */
export function aliasTag(tag: string, channel: Channel = activeChannel()): string | undefined {
  if (channel.ownFingerprint === '' || !new RegExp(SPELLING_REGEX).test(tag)) return undefined;
  return `${tag}${ALIAS_SEPARATOR}${channel.ownFingerprint}`;
}

/**
 * Whether a cache record (or a pre-seeded entry) whose SIGNED predicate is
 * `predicate` may answer a request under the active contract: under one with
 * an own fingerprint (the dev channel), only when the predicate's
 * `abi_fingerprint` is that fingerprint; under every other, always. A record
 * it cannot see is never returned and never kept by the monotonic rule, and
 * nothing removes or rewrites it: another SDK of another fingerprint owns it.
 */
export function visibleToChannel(predicate: { readonly abi_fingerprint?: unknown }, channel: Channel = activeChannel()): boolean {
  if (channel.ownFingerprint === '') return true;
  return predicate.abi_fingerprint === `sha256:${channel.ownFingerprint}`;
}

/**
 * The dev channel's answer for an SDK whose fingerprint no published build
 * carries yet (`docs/guides/fetch-v1.md` §3; public issue #578): when every
 * base answered its own alias 404 (`aliasAbsent`) and the build the tag names
 * is signed for another fingerprint (`predicate`, the SIGNED predicate, the
 * field `visibleToChannel` keys on), it throws `ArtifactUnpublishedError`, the
 * code a request no build answers gets, naming both fingerprints. Nothing is
 * installed and an install of that build is never reported, because the
 * lookup this SDK opens through would refuse it. It returns in every other
 * case: the alias answered, the tag's build is this SDK's own, or the contract
 * has no own fingerprint.
 *
 * The expired alias with a usable cache (public issue #581): `cachedOwnBuild`
 * looks up, through the filter open uses, the cache's verified record of this
 * SDK's OWN fingerprint for the request, and resolves to its build id (`''`
 * for a record that names none) or `undefined` for no record. When there is
 * one the message grows by `cachedOwnSuffix`; the code does not change.
 */
export async function aheadOfRegistry(
  aliasAbsent: boolean,
  predicate: { readonly abi_fingerprint?: unknown; readonly build?: unknown },
  cachedOwnBuild?: () => Promise<string | undefined>,
  channel: Channel = activeChannel(),
): Promise<void> {
  if (!aliasAbsent || visibleToChannel(predicate, channel)) return;
  let message = aheadMessage(channel.ownFingerprint, predicate);
  const cached = cachedOwnBuild === undefined ? undefined : await cachedOwnBuild();
  if (cached !== undefined) message += cachedOwnSuffix(cached);
  throw new ArtifactUnpublishedError(`chtypes: ${message}`);
}

/**
 * The clause `aheadOfRegistry` appends when the cache holds an own-fingerprint
 * build: "; a cached build for this fingerprint (build <id>) is still usable
 * by open; upgrade the SDK to get newer builds", the parenthesis dropped when
 * the record names no build.
 */
function cachedOwnSuffix(build: string): string {
  const named = build === '' ? '' : ` (build ${build})`;
  return `; a cached build for this fingerprint${named} is still usable by open; upgrade the SDK to get newer builds`;
}

/**
 * `aheadOfRegistry`'s message: "no published build for this SDK's fingerprint
 * <own>; newest published on this channel is <fp> (build <id>)", each
 * fingerprint 64 lowercase hex without its `sha256:` prefix, the parenthesis
 * dropped when the predicate names no build, and "unnamed" for a predicate
 * that names no fingerprint.
 */
function aheadMessage(own: string, predicate: { readonly abi_fingerprint?: unknown; readonly build?: unknown }): string {
  const named = typeof predicate.abi_fingerprint === 'string' ? predicate.abi_fingerprint : '';
  const theirs = named.startsWith('sha256:') ? named.slice('sha256:'.length) : named;
  let message = `no published build for this SDK's fingerprint ${own}; newest published on this channel is ${theirs === '' ? 'unnamed' : theirs}`;
  if (typeof predicate.build === 'string' && predicate.build !== '') message += ` (build ${predicate.build})`;
  return message;
}

// ------------------------------------------------------------ the warnings

/** The settings warned about so far, per destination: one set per process, since every channel this package defines has one destination. */
const warnedBy = new WeakMap<(text: string) => void, Set<string>>();

function warnedSet(sink: (text: string) => void): Set<string> {
  let set = warnedBy.get(sink);
  if (set === undefined) {
    set = new Set<string>();
    warnedBy.set(sink, set);
  }
  return set;
}

/** Prints `text` as one line, unless this process has already warned about `setting`. */
function warnOnce(setting: string, text: string): void {
  const sink = activeChannel().warn;
  const warned = warnedSet(sink);
  if (warned.has(setting)) return;
  warned.add(setting);
  sink(`${text}\n`);
}

/** Prints, once per process per setting, that a dev SDK ignores it (rule r6: "a dev SDK says so, once and loudly"). */
export function warnIgnored(setting: string): void {
  warnOnce(
    setting,
    `chtypes: WARNING: ${setting} is set and IGNORED: this is a 2.0.0-dev SDK, which fetches only from ${DEV_CHANNEL_BASE} ` +
      `and trusts only the staging key ${DEV_KEY_ID} (spec/abi-v2/docs.md, rule r6)`,
  );
}

/** Prints, once per process per variable, that a channel which honors the overrides does not read the variable `name`. */
function warnNotRead(name: string): void {
  warnOnce(name, fillText(TEXT_WARNING_VARIABLE_NOT_READ, { name }));
}

/** The settings warned about so far, sorted. */
export function ignoredSettingsWarned(): readonly string[] {
  return [...warnedSet(activeChannel().warn)].sort();
}

/**
 * The bases that a value of `CHTYPES_ARTIFACTS_URL` gives, in order: its parts
 * between commas, each without the spaces, tabs, carriage returns and line feeds
 * at its ends, and none that is empty then. Any other character is the base's
 * own, for `checkBases` to judge. None at all counts as not set.
 */
export function basesOf(setting: string | undefined): readonly string[] {
  return (setting ?? '')
    .split(BASE_SEPARATOR)
    .map((part) => part.replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, ''))
    .filter((part) => part !== '');
}

function envSet(name: string, trim: boolean): boolean {
  const v = process.env[name];
  return v !== undefined && (trim ? v.trim() : v) !== '';
}

/**
 * Names, once each and loudly, every base, trust and unsigned override
 * `options` or the environment sets, when the active contract has none (rule
 * r6). A contract that honors the overrides still does not read
 * `CHTYPES_ALLOW_UNSIGNED`, nor `CHTYPES_TRUSTED_KEYS` but for the v1 one
 * (`trustVariable`): any value but the empty one, not trimmed, is named there. Every seam entry point calls it first, so an ignored setting is named
 * whatever the command does with the network.
 */
export function noteIgnoredOverrides(options: FetchV1Options): void {
  const channel = activeChannel();
  if (channel.overridable) {
    if (!channel.trustVariable && envSet(ENV_TRUSTED_KEYS_NAME, false)) warnNotRead(ENV_TRUSTED_KEYS_NAME);
    if (envSet(ENV_ALLOW_UNSIGNED_NAME, false)) warnNotRead(ENV_ALLOW_UNSIGNED_NAME);
    return;
  }
  if (options.bases !== undefined && options.bases.length > 0) warnIgnored('the bases option');
  if (basesOf(process.env[ENV_BASES_NAME]).length > 0) warnIgnored(ENV_BASES_NAME);
  if (options.trustedKeys !== undefined) warnIgnored('the trustedKeys option');
  if (envSet(ENV_TRUSTED_KEYS_NAME, true)) warnIgnored(ENV_TRUSTED_KEYS_NAME);
  if (options.allowUnsigned === true) warnIgnored('the allowUnsigned option');
  if (envSet(ENV_ALLOW_UNSIGNED_NAME, false)) warnIgnored(ENV_ALLOW_UNSIGNED_NAME);
}

/** Whether the call's own option asks for an unsigned fetch and the active contract honors it. No environment variable does. */
export function allowUnsigned(options: FetchV1Options): boolean {
  return activeChannel().overridable && options.allowUnsigned === true;
}

/**
 * What the refusal of a build no trusted signature covers says of the way round
 * it: the `--allow-unsigned` flag and the option, in parentheses. Nothing under
 * a contract that honors no override, and nothing for a call that writes or
 * updates a lock, since a lock never pins an unsigned build.
 */
export function unsignedHint(options: FetchV1Options): string {
  if (!activeChannel().overridable || options.lockWrite === true || options.update === true) return '';
  return ` (${TEXT_HINT_ALLOW_UNSIGNED})`;
}

// ------------------------------------------------------------ the pinning

/** The pinning requests `options` makes, by name. */
export function pinningRequested(options: FetchV1Options): readonly string[] {
  const set: string[] = [];
  if (options.frozen === true) set.push('frozen');
  if (options.lockWrite === true) set.push('lock');
  if (options.update === true) set.push('update');
  if (options.lockPath !== undefined && options.lockPath !== '') set.push('a lock path');
  if (options.lockAllPlatforms === true) set.push('lock all platforms');
  return set;
}

/** A lock, frozen or update request refused by a 2.0.0-dev SDK. It is the caller's misuse, never an artifact failure: the CLI exits with the usage status. */
export class PinningRefusedError extends Error {
  readonly requested: readonly string[];

  constructor(requested: readonly string[]) {
    super(`chtypes: ${PINNING_REFUSED} (requested: ${requested.join(', ')})`);
    this.name = new.target.name;
    this.requested = requested;
  }
}

/** Throws `PinningRefusedError` when the active contract refuses the pinning `options` asks for: before anything else, the network above all (rule r6). */
export function refusePinning(options: FetchV1Options): void {
  if (activeChannel().pinnable) return;
  const set = pinningRequested(options);
  if (set.length > 0) throw new PinningRefusedError(set);
}
