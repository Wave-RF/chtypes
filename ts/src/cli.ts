#!/usr/bin/env node
/**
 * `chtypes`: the one CLI every SDK carries, over the v1 fetch layer
 * (`docs/guides/fetch-v1.md`), spelled identically in all four.
 *
 * The version says which channel the command speaks, and the last paragraph of
 * `chtypes --help` says what that means. A development version, 2.0.0-dev.N, is
 * UNSTABLE, staging only, not for production: it speaks the ABI v2 dev channel
 * (`./ocifetch/channel.ts`; `spec/abi-v2/docs.md`, rules r5 and r6), so it
 * fetches only from the staging dev channel under the staging key, ignores every
 * base and trust override with one warning each, refuses `--frozen`, `--lock` and
 * `--update` with the usage status before anything else, and keeps its cache
 * under `v2-dev`. A released version speaks the production channel, which has
 * overrides and pins, and its cache is `v2` (`docs/guides/fetch-v1.md`, "Generation 2
 * after the lock").
 *
 *   chtypes fetch <version>... | --all  [--frozen] [--offline] [--lock <file>] [--update] [--strict]
 *                                       [--allow-revoked] [--require-revocation-check] [--allow-unsigned]
 *                                       [--trusted-keys <file>]
 *   chtypes verify [--trusted-keys <file>]
 *                                       re-hash every installed library against its verified record
 *   chtypes list                        what is installed, and the lines the registry publishes
 *   chtypes where [--all]               the v1 cache root; --all: every directory searched
 *   chtypes resolve <version> [--json] [--allow-unsigned] [--trusted-keys <file>]
 *                                       the build and manifest each platform resolves to, verified; installs nothing
 *   chtypes prune [--line <line>] [--keep <n>] [--dry-run]
 *                                       remove the builds of each line newer ones supersede, keeping the newest n
 *
 * Options per cli-common: `fetch` takes `--platform`, `--cache`, `--lock`, `--frozen`,
 * `--offline`, `--update`, `--allow-revoked`, `--require-revocation-check`, `--allow-unsigned`, `--trusted-keys`; `verify`, `list` and `where` take
 * `--cache` (`list` also `--offline`, `verify` also `--trusted-keys`); `resolve` takes `--cache`,
 * `--offline`, `--json`, `--allow-unsigned` and `--trusted-keys`; `prune` takes
 * `--cache`, `--line`, `--keep` and `--dry-run`; every command takes `--strict`;
 * `-h/--help` anywhere, `--version` at top level. The registry base comes only from
 * `CHTYPES_ARTIFACTS_URL`.
 *
 * Exit statuses: 0 ok, 2 usage, and for every fetch error the status the
 * `errors` table of `spec/fetch-v1/constants.json` gives its code (generated
 * into `ERROR_EXIT_CODES`; no number is repeated here). A failed `verify` exits
 * with `CHTYPES_ARTIFACT_CORRUPT`'s. Progress goes to stderr; `fetch` prints one
 * installed directory per request on stdout alone, so it composes:
 *
 *   dir="$(npx @wavehouse/chtypes fetch 26.8)"
 *
 * `runCli` is exported so the suite can drive the command in-process; the file
 * runs `main` only when it is the process's entry point (the `bin`).
 */

import { realpathSync } from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { ChtypesError, UsageError } from './abi2/index.js';
import { withEnvironment } from './env.js';
import { CODE_ARTIFACT_CORRUPT, CODE_ARTIFACT_REVOKED, ERROR_EXIT_CODES, TEXT_TRUST_LIST_FILE } from './ocifetch/constants.gen.js';
import { compareSpellings } from './ocifetch/ensure.js';
import { strictMode } from './ocifetch/faults.js';
import {
  activeChannel,
  ArtifactMissingError,
  ArtifactUnpublishedError,
  ArtifactUntrustedError,
  cacheRoot,
  ensure,
  exitStatusOf,
  FetchV1Error,
  type FetchV1Options,
  helpNotice,
  hostPlatformKey,
  isFilesystemError,
  isLine,
  isPlatformKey,
  lineOf,
  listInstalled,
  listTags,
  missingNotes,
  offlineMode,
  PinningRefusedError,
  type PlatformKey,
  pinningRequested,
  prepareCall,
  probeCache,
  prune,
  readTrustedKeysFile,
  resolveBuilds,
  searchDirs,
  SpellingRefusedError,
  TrustConfigurationError,
  verifyInstalled,
  withNotes,
} from './ocifetch/index.js';
import { checkSpelling } from './ocifetch/checked.js';
import { oneLine, printed } from './printed.js';

/** The exit status of a usage error: the one status the error table does not own. */
export const EXIT_USAGE = 2;
/** Success. */
export const EXIT_OK = 0;

/** An error that is neither a fetch error nor a usage error. */
const EXIT_OTHER = 1;

/** Where the command writes; the suite captures both. */
export interface CliIo {
  readonly stdout: (text: string) => void;
  readonly stderr: (text: string) => void;
}

/** The usage text but for its last paragraph, the channel's. */
const USAGE_HEAD = `usage: chtypes <command> [options]

  chtypes fetch <version>... | --all  [--frozen] [--offline] [--lock <file>] [--update] [--strict]
                                      [--allow-revoked] [--require-revocation-check] [--allow-unsigned] [--trusted-keys <file>]
  chtypes verify [--strict] [--trusted-keys <file>]
  chtypes list [--strict]
  chtypes where [--strict] [--all]
  chtypes resolve <version> [--json] [--offline] [--strict] [--allow-unsigned] [--trusted-keys <file>]
                                      the build and manifest each platform resolves to, verified; installs nothing
  chtypes prune [--line <line>] [--keep <n>] [--dry-run] [--strict]
                                      remove the builds of each line newer ones supersede, keeping the newest n (default 1)

  <version>   a ClickHouse version: 26.8, 26.8.15 or 26.8.15.10 (no "v", no channel suffix)
  --all       every line (two-part version) the registry publishes for the platform, or with --offline every one installed; with 'where', every directory searched (the cache root first)
  --json      with 'resolve': one JSON array on one line, one object per platform, instead of one line per platform
  --line      with 'prune': only this line, such as 26.8 (default: every line)
  --keep      with 'prune': how many of each line's newest builds stay, per platform (at least 1; default 1)
  --dry-run   with 'prune': print what would be removed, and remove nothing
  --frozen    fetch exactly what the lock file pins, by digest; refuse anything it does not (default lock: chtypes.lock)
  --offline   never touch the network: an installed, verified build is fine, anything else fails (or set CHTYPES_OFFLINE=1)
  --lock      record what was installed into this lock file
  --update    re-resolve every request the lock holds and rewrite it (requires --lock; not with --frozen or --offline)
  --platform  <os>-<arch>: linux-amd64, linux-arm64 or darwin-arm64 (default: this host, or CHTYPES_TARGET)
  --cache     a cache (default: CHTYPES_CACHE, else the user's own; the last paragraph names its directory)
  --strict    a cache that cannot be read is CHTYPES_CACHE_UNUSABLE, never not-installed (default: CHTYPES_CACHE_STRICT=1)
  --allow-revoked             use a revoked build anyway, with a warning (this call only; never a lock or an update)
  --require-revocation-check  a revocation status that cannot be read is an error, not a warning
  --allow-unsigned            with 'fetch' and 'resolve': use a build no trusted signature covers, with a warning (this call only; never one a lock pins)
  --trusted-keys <file>       with 'fetch', 'resolve' and 'verify': trust exactly the public keys this JSON file lists, instead of the default trust list
  -h, --help  this text;  --version  "chtypes <version>"

exit status: 0 ok, 2 usage; a fetch error exits with its code's status in spec/fetch-v1/constants.json
environment: CHTYPES_ARTIFACTS_URL, CHTYPES_CACHE, CHTYPES_DOWNLOAD_TOKEN, CHTYPES_TARGET, CHTYPES_CACHE_STRICT

`;

/** The usage text: its last paragraph is the active channel's. */
function usage(): string {
  return USAGE_HEAD + helpNotice();
}

/** What the commands write to: both outputs through `printed`, and `directory` for a directory alone on its line, for a script to read. */
interface PrintIo extends CliIo {
  readonly directory: (dir: string) => void;
}

/** One line of JSON. `JSON.stringify` writes U+007F to U+009F as they are, so they are escaped here. */
export function jsonLine(doc: unknown): string {
  return JSON.stringify(doc).replace(/\p{Cc}/gu, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`);
}

const defaultIo: CliIo = {
  stdout: (text) => process.stdout.write(text),
  stderr: (text) => process.stderr.write(text),
};

const CONFIG = {
  allowPositionals: true,
  strict: true,
  options: {
    all: { type: 'boolean' },
    frozen: { type: 'boolean' },
    offline: { type: 'boolean' },
    update: { type: 'boolean' },
    lock: { type: 'string' },
    platform: { type: 'string' },
    cache: { type: 'string' },
    strict: { type: 'boolean' },
    'allow-revoked': { type: 'boolean' },
    'require-revocation-check': { type: 'boolean' },
    'allow-unsigned': { type: 'boolean' },
    'trusted-keys': { type: 'string' },
    json: { type: 'boolean' },
    line: { type: 'string' },
    keep: { type: 'string' },
    'dry-run': { type: 'boolean' },
    help: { type: 'boolean', short: 'h' },
    version: { type: 'boolean' },
  },
} as const;

/** The options only `resolve` and `prune` take: every other command refuses them as a usage error, as it did before they existed. */
const RESOLVE_AND_PRUNE_OPTIONS = ['json', 'line', 'keep', 'dry-run'] as const;

/** The options only `fetch` takes (build-level revocation): every other command refuses them. */
const FETCH_ONLY_REVOCATION_OPTIONS = ['allow-revoked', 'require-revocation-check'] as const;

/** The option only `fetch`, `resolve` and `verify` take: every other command refuses it. */
const TRUST_OPTIONS = ['trusted-keys'] as const;

/** The option only `fetch` and `resolve` take, the commands that may answer with an unsigned build: every other command refuses it. */
const FETCH_AND_RESOLVE_OPTIONS = ['allow-unsigned'] as const;

type Parsed = ReturnType<typeof parseArgs<typeof CONFIG>>;
type Values = Parsed['values'];

/** A command-line mistake: exits with the usage status. */
class CliUsageError extends Error {}

/**
 * Run the command with `argv` (the arguments after the program name) and
 * return its exit status. Never throws for a user-facing failure: every error
 * is printed to stderr and mapped to its status.
 */
export async function runCli(argv: readonly string[], given: CliIo = defaultIo): Promise<number> {
  const io: PrintIo = {
    stdout: (text) => given.stdout(printed(text)),
    stderr: (text) => given.stderr(printed(text)),
    directory: (dir) => given.stdout(`${oneLine(dir)}\n`),
  };
  // -h and --help print the usage to stdout and exit 0 wherever they appear.
  const dashDash = argv.indexOf('--');
  if ((dashDash < 0 ? argv : argv.slice(0, dashDash)).some((a) => a === '-h' || a === '--help')) {
    io.stdout(usage());
    return EXIT_OK;
  }
  let parsed: Parsed;
  try {
    parsed = parseArgs({ ...CONFIG, args: [...argv] });
  } catch (err) {
    io.stderr(`chtypes: ${err instanceof Error ? err.message : String(err)}\n${usage()}`);
    return EXIT_USAGE;
  }
  const { values, positionals } = parsed;
  if (values.help) {
    io.stdout(usage());
    return EXIT_OK;
  }
  if (values.version) {
    if (argv[0] !== '--version') {
      io.stderr(`chtypes: --version is a top-level flag\n${usage()}`);
      return EXIT_USAGE;
    }
    io.stdout(`chtypes ${packageVersion()}\n`);
    return EXIT_OK;
  }
  const [command, ...rest] = positionals;
  if (command === undefined) {
    io.stderr(usage());
    return EXIT_USAGE;
  }
  try {
    switch (command) {
      case 'fetch':
        refuseOptions(command, values, RESOLVE_AND_PRUNE_OPTIONS);
        return await cmdFetch(rest, values, io);
      case 'verify':
        refuseOptions(command, values, [...RESOLVE_AND_PRUNE_OPTIONS, ...FETCH_ONLY_REVOCATION_OPTIONS, ...FETCH_AND_RESOLVE_OPTIONS]);
        return await cmdVerify(rest, values, io);
      case 'list':
        refuseOptions(command, values, [...RESOLVE_AND_PRUNE_OPTIONS, ...FETCH_ONLY_REVOCATION_OPTIONS, ...FETCH_AND_RESOLVE_OPTIONS, ...TRUST_OPTIONS]);
        return await cmdList(rest, values, io);
      case 'where':
        refuseOptions(command, values, [...RESOLVE_AND_PRUNE_OPTIONS, ...FETCH_ONLY_REVOCATION_OPTIONS, ...FETCH_AND_RESOLVE_OPTIONS, ...TRUST_OPTIONS]);
        return await cmdWhere(rest, values, io);
      case 'resolve':
        return await cmdResolve(rest, values, io);
      case 'prune':
        return await cmdPrune(rest, values, io);
      default:
        throw new CliUsageError(`unknown command ${JSON.stringify(command)}`);
    }
  } catch (err) {
    return report(err, io);
  }
}

function fetchOptions(values: Values, forFetch: boolean): FetchV1Options {
  // A 2.0.0-dev CLI refuses every pinning flag before anything else, the network above all (rule r6).
  if (!activeChannel().pinnable) {
    const requested = pinningRequested({
      frozen: values.frozen === true,
      update: values.update === true,
      ...(values.lock !== undefined ? { lockPath: values.lock } : {}),
    });
    if (requested.length > 0) throw new PinningRefusedError(requested);
  }
  if (!forFetch && values.platform !== undefined) throw new CliUsageError('--platform applies to fetch only');
  if (values.platform !== undefined && !isPlatformKey(values.platform)) {
    throw new CliUsageError(`--platform ${JSON.stringify(values.platform)} is not a platform: use linux-amd64, linux-arm64 or darwin-arm64`);
  }
  if (values.frozen && values.update) throw new CliUsageError('--frozen and --update contradict: one reads the lock, the other rewrites it');
  if (values.update && values.offline) throw new CliUsageError('--update and --offline contradict: an update must reach the registry');
  if (values.update && values.lock === undefined) throw new CliUsageError('--update requires --lock <file>');
  const lockPath = values.lock;
  return withEnvironment({
    ...(values.cache !== undefined ? { cacheDir: values.cache } : {}),
    ...(values.platform !== undefined ? { platform: values.platform as PlatformKey } : {}),
    ...(lockPath !== undefined ? { lockPath } : {}),
    ...(values.strict === true ? { strictCache: true } : {}),
    ...(values['allow-unsigned'] === true ? { allowUnsigned: true } : {}),
    ...trustedKeysOption(values['trusted-keys']),
    ...(forFetch
      ? {
          ...(values.offline === true ? { offline: true } : {}),
          frozen: values.frozen === true,
          update: values.update === true,
          lockWrite: lockPath !== undefined && values.frozen !== true && values.update !== true,
          ...(values['allow-revoked'] === true ? { allowRevoked: true } : {}),
          ...(values['require-revocation-check'] === true ? { requireRevocationCheck: true } : {}),
        }
      : {}),
  });
}

/** `--trusted-keys <file>` as the call's trust list. A channel that honors none ignores the option with its one warning, and the file is not opened. */
function trustedKeysOption(file: string | undefined): Pick<FetchV1Options, 'trustedKeys' | 'trustedKeysFrom'> {
  if (file === undefined) return {};
  return { trustedKeys: activeChannel().overridable ? readTrustedKeysFile(file) : [], trustedKeysFrom: TEXT_TRUST_LIST_FILE };
}

function say(io: PrintIo, _values: Values, message: string): void {
  io.stderr(`==> ${message}\n`);
}

async function cmdFetch(requests: readonly string[], values: Values, io: PrintIo): Promise<number> {
  let options = fetchOptions(values, true);
  let todo: readonly string[] = requests;
  if (values.all) {
    if (requests.length > 0) throw new CliUsageError(`--all fetches every published line; drop the version argument (${requests.join(', ')})`);
    if (values.frozen) throw new CliUsageError('--all and --frozen contradict: a frozen fetch makes no discovery, so it fetches only what you name');
    options = await prepareCall(options); // before the tag list is asked for
    todo = await allLines(options);
    if (todo.length === 0 && offlineMode(options.offline)) {
      const platform = options.platform ?? hostPlatformKey(os.platform(), os.arch()) ?? `${os.platform()}-${os.arch()}`;
      throw new ArtifactMissingError(withNotes(`chtypes: no build is installed for ${platform}; offline`, await missingNotes(options)));
    }
    if (todo.length === 0) throw new ArtifactUnpublishedError('chtypes: the registry publishes no line to fetch');
  } else if (requests.length === 0) {
    throw new CliUsageError('a version is required (or --all)');
  }
  for (const request of requests) checkSpelling(request); // every one before the first is fetched
  options = await prepareCall(options); // once for every request of the command
  let installed = 0;
  let skipped = 0;
  /** The exit status of the lines that had only entries this call does not trust. */
  let untrusted: number | undefined;
  for (const request of todo) {
    try {
      say(io, values, request);
      const r = await ensure(request, options);
      io.directory(r.dir);
      printWarnings(io, r.warnings);
      installed += 1;
    } catch (err) {
      // `--all` walks every line; a line this platform has no build for is a note, not a failure.
      if (values.all && err instanceof ArtifactUnpublishedError) {
        say(io, values, `${request}: no build for this platform (${err.message})`);
        skipped += 1;
        continue;
      }
      // Offline, a line with only entries this call does not trust fails, and
      // so does the command, but never before the lines after it are tried.
      if (values.all && err instanceof ArtifactUntrustedError && offlineMode(options.offline)) {
        untrusted = report(err, io);
        continue;
      }
      throw err;
    }
  }
  if (values.all) {
    if (untrusted !== undefined) return untrusted;
    if (installed === 0) throw new ArtifactUnpublishedError('chtypes: no published line has a build for this platform');
    say(io, values, `${installed} line(s) installed, ${skipped} without a build for this platform`);
  }
  return EXIT_OK;
}

/** Every line, in numeric order: the two-part spellings the registry publishes (or, offline, the lines of every build installed for the platform, with no request). */
async function allLines(options: FetchV1Options): Promise<readonly string[]> {
  if (offlineMode(options.offline)) {
    const platform = options.platform ?? hostPlatformKey(os.platform(), os.arch());
    const lines = new Set<string>();
    for (const r of await listInstalled(options)) if (r.platform === platform) lines.add(lineOf(r.version));
    return [...lines].sort(compareSpellings);
  }
  return listTags(options);
}

async function cmdVerify(rest: readonly string[], values: Values, io: PrintIo): Promise<number> {
  noArguments('verify', rest);
  const options = fetchOptions(values, false);
  const root = cacheRoot(options.cacheDir);
  const results = await verifyInstalled(options);
  if (results.length === 0) {
    // An empty pass must never look like a good one (public issue #486): say
    // that nothing was verified, and why when the cache says why. In strict
    // mode it is a failure, so a mounted cache can be health-checked.
    io.stderr(`chtypes: verified 0 builds under ${root}\n`);
    await sayNotes(io, options);
    if (strictMode(options.strictCache)) {
      throw new ArtifactMissingError(`chtypes: no build is installed under ${root}, and strict mode needs one`);
    }
    return EXIT_OK;
  }
  await sayNotes(io, options);
  let bad = 0;
  let revoked = 0;
  for (const r of results) {
    if (r.revocation !== undefined) {
      // A build a stored revocation refuses (fetch-v1.md, "Build-level revocation"); it is reported whatever its bytes say.
      revoked += 1;
      io.stderr(`REVOKED ${r.version} ${r.platform} ${r.dir}: ${r.detail}\n`);
    } else if (!r.ok) {
      bad += 1;
      io.stderr(`BAD  ${r.platform}  ${r.dir}  ${r.detail}\n`);
    }
  }
  if (revoked > 0) {
    // Exit 11 wins over a mismatch's 1: a revocation is the more specific finding.
    io.stderr(`chtypes: ${revoked} of ${results.length} installed build(s) under ${root} are revoked [${CODE_ARTIFACT_REVOKED}]\n`);
    return ERROR_EXIT_CODES[CODE_ARTIFACT_REVOKED] ?? EXIT_OTHER;
  }
  if (bad > 0) io.stderr(`${bad} of ${results.length} build(s) FAILED verification in ${root}\n`);
  return bad === 0 ? EXIT_OK : (ERROR_EXIT_CODES[CODE_ARTIFACT_CORRUPT] ?? EXIT_OTHER);
}

async function cmdList(rest: readonly string[], values: Values, io: PrintIo): Promise<number> {
  noArguments('list', rest);
  const options = fetchOptions(values, false);
  const installed = await listInstalled(options);
  for (const r of installed) io.stdout(`installed ${r.version} ${r.platform} ${oneLine(r.dir)}\n`);
  await sayNotes(io, options);
  if (offlineMode(values.offline === true ? true : undefined)) return EXIT_OK;
  for (const t of await listTags(options)) io.stdout(`published ${t} support unknown\n`);
  return EXIT_OK;
}

async function cmdWhere(rest: readonly string[], values: Values, io: PrintIo): Promise<number> {
  noArguments('where', rest);
  const options = fetchOptions(values, false);
  // Strict mode checks the root before naming it.
  if (strictMode(options.strictCache)) await probeCache(options);
  // --all: every directory searched (the cache root first), one per line (public issue #530).
  if (values.all) {
    for (const dir of searchDirs(options)) io.directory(dir);
    return EXIT_OK;
  }
  io.directory(cacheRoot(options.cacheDir));
  return EXIT_OK;
}

/** The warnings a library call returned, a line each under one prefix: the text's own `chtypes: ` and `WARNING: ` are left out. */
function printWarnings(io: CliIo, warnings: readonly string[]): void {
  for (const w of warnings) io.stderr(`chtypes: warning: ${w.replace(/^chtypes: /, '').replace(/^WARNING: /, '')}\n`);
}

/** `chtypes resolve` (public issue #493): what one spelling resolves to on every platform, verified, and nothing installed. */
async function cmdResolve(rest: readonly string[], values: Values, io: PrintIo): Promise<number> {
  refuseOptions('resolve', values, ['all', 'frozen', 'update', 'lock', 'platform', 'line', 'keep', 'dry-run', ...FETCH_ONLY_REVOCATION_OPTIONS]);
  const [spelling] = rest;
  if (spelling === undefined || rest.length !== 1) throw new CliUsageError(`resolve takes exactly one version spelling (got ${rest.length})`);
  const options: FetchV1Options = { ...fetchOptions(values, false), ...(values.offline === true ? { offline: true } : {}) };
  const { resolutions, warnings } = await resolveBuilds(spelling, options);
  printWarnings(io, warnings);
  if (values.json === true) {
    // One line, the members in this order, as every binding's CLI prints them.
    const doc = resolutions.map((r) => ({ platform: r.platform, version: r.version, build: r.build, manifest: r.manifest }));
    io.stdout(`${jsonLine(doc)}\n`);
    return EXIT_OK;
  }
  for (const r of resolutions) io.stdout(`resolved ${r.version} ${r.platform} ${r.build} ${r.manifest}\n`);
  return EXIT_OK;
}

/** `chtypes prune` (public issue #494): remove the builds of each line newer installed builds supersede, keeping the newest n per platform, never one in use. */
async function cmdPrune(rest: readonly string[], values: Values, io: PrintIo): Promise<number> {
  refuseOptions('prune', values, ['all', 'frozen', 'update', 'lock', 'platform', 'offline', 'json', ...FETCH_ONLY_REVOCATION_OPTIONS, ...FETCH_AND_RESOLVE_OPTIONS, ...TRUST_OPTIONS]);
  if (rest.length > 0) throw new CliUsageError(`prune takes no positional arguments (${rest.join(' ')}); a line is --line <line>`);
  const keepText = values.keep ?? '1';
  if (!/^[+-]?[0-9]+$/.test(keepText)) throw new CliUsageError(`--keep takes a number of builds, at least 1, not ${JSON.stringify(keepText)}`);
  const keep = Number(keepText);
  if (keep < 1) throw new CliUsageError(`--keep is at least 1, not ${keep}`);
  const line = values.line ?? '';
  if (line !== '' && !isLine(line)) throw new CliUsageError(`--line takes a two-part line such as 26.8, not ${JSON.stringify(line)}`);
  const dryRun = values['dry-run'] === true;
  const options = fetchOptions(values, false);
  const results = await prune(options, { line, keep, dryRun });
  let removed = 0;
  for (const r of results) {
    const word = r.inUse ? 'in-use' : dryRun ? 'would-prune' : 'pruned';
    if (!r.inUse) removed += 1;
    io.stdout(`${word} ${r.version} ${r.platform} ${oneLine(r.dir)}\n`);
  }
  await sayNotes(io, options);
  const root = cacheRoot(options.cacheDir);
  io.stderr(dryRun ? `chtypes: would prune ${removed} build(s) under ${root}\n` : `chtypes: pruned ${removed} build(s) under ${root}\n`);
  return EXIT_OK;
}

/** A usage error naming the first option in `names` the command was given: an option another command takes. */
function refuseOptions(command: string, values: Values, names: readonly string[]): void {
  for (const [name, value] of Object.entries(values)) {
    if (value !== undefined && names.includes(name)) throw new CliUsageError(`${command} does not take --${name}`);
  }
}

/** What the cache says about itself in the default mode: a warning per root or entry it could not read, and the 0.x hint. */
async function sayNotes(io: PrintIo, options: FetchV1Options): Promise<void> {
  for (const note of await missingNotes(options)) io.stderr(`chtypes: ${note}\n`);
}

function noArguments(command: string, rest: readonly string[]): void {
  if (rest.length > 0) throw new CliUsageError(`${command} takes no positional arguments (${rest.join(', ')})`);
}

/** Print an error and return its exit status. */
function report(err: unknown, io: PrintIo): number {
  if (err instanceof CliUsageError) {
    io.stderr(`chtypes: ${err.message}\n${usage()}`);
    return EXIT_USAGE;
  }
  if (err instanceof PinningRefusedError || err instanceof SpellingRefusedError || err instanceof TrustConfigurationError) {
    // The caller's misuse, never an artifact failure: the usage status.
    io.stderr(`${err.message}\n`);
    return EXIT_USAGE;
  }
  if (err instanceof FetchV1Error) {
    io.stderr(`${err.message} [${err.code}]\n`);
    return exitStatusOf(err.code);
  }
  if (err instanceof UsageError) {
    io.stderr(`${err.message}\n`);
    return EXIT_USAGE;
  }
  if (err instanceof ChtypesError) {
    io.stderr(`${err.message}\n`);
    return EXIT_OTHER;
  }
  if (isFilesystemError(err)) {
    // An unwritable or full cache: the usage status, as the Go CLI gives it,
    // never a raw Node error and stack (public issue #482).
    io.stderr(`chtypes: the cache could not be read or written: ${err.message}\n`);
    return EXIT_USAGE;
  }
  io.stderr(`chtypes: ${err instanceof Error ? (err.stack ?? err.message) : String(err)}\n`);
  return EXIT_OTHER;
}

function packageVersion(): string {
  try {
    const pkg = createRequire(import.meta.url)('../package.json') as { version?: string };
    return pkg.version ?? '0.0.0-dev';
  } catch {
    return '0.0.0-dev';
  }
}

function invokedDirectly(): boolean {
  const entry = process.argv[1];
  if (entry === undefined) return false;
  try {
    return realpathSync(entry) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
}

if (invokedDirectly()) {
  runCli(process.argv.slice(2)).then(
    (code) => {
      process.exitCode = code;
    },
    (err: unknown) => {
      process.stderr.write(printed(`chtypes: ${err instanceof Error ? (err.stack ?? err.message) : String(err)}\n`));
      process.exitCode = EXIT_OTHER;
    },
  );
}
