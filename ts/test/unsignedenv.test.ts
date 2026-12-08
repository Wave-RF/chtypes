/**
 * `--allow-unsigned` on `fetch` and `resolve`, and `CHTYPES_ALLOW_UNSIGNED` by channel (`docs/guides/fetch-v1.md`,
 * "Generation 2 after the lock"). The v1 contract reads the variable, exactly `1`; the production generation-2
 * channel does not, and names it once with the shared warning; the option and the flag allow unsigned artifacts on
 * both. A message about an artifact no trusted signature covers names the flag and the option where they get past the
 * check, never the variable, and on the dev channel suggests nothing. Driven in-process (`runCli`) against the shared
 * fetch fixtures' `file://` trees; without them the fixture tests skip, loudly.
 */

import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EXIT_OK, runCli } from '../src/cli.js';
import { withEnvironment } from '../src/env.js';
import type { FetchV1Options } from '../src/ocifetch/index.js';
import {
  captureIgnoredForTests,
  noteIgnoredOverrides,
  untrustedHint,
  useDevChannelForTests,
  useFetchV1ForTests,
  useProdV2ForTests,
} from '../src/ocifetch/channel.js';
import {
  ENV_ALLOW_UNSIGNED_NAME,
  ERROR_EXIT_CODES,
  HINT_ALLOW_UNSIGNED,
  WARNING_NAME_SLOT,
  WARNING_UNSIGNED,
  WARNING_VARIABLE_NOT_READ,
} from '../src/ocifetch/constants.gen.js';

useFetchV1ForTests();

const SPELLING = 't-no-bundle-allow-unsigned';
const UNTRUSTED = ERROR_EXIT_CODES.CHTYPES_ARTIFACT_UNTRUSTED;
const NOT_READ = WARNING_VARIABLE_NOT_READ.replace(WARNING_NAME_SLOT, ENV_ALLOW_UNSIGNED_NAME);
const FIXTURES = path.resolve(import.meta.dirname, '../../tests/fixtures');
const RUNS = [
  { name: 'v1', corpus: 'fetch-v1', use: undefined },
  { name: 'v2', corpus: 'fetch-v2', use: useProdV2ForTests },
] as const;
const missing = RUNS.some((r) => !existsSync(path.join(FIXTURES, r.corpus, 'trees', 'trust')));

let tmp: string;

beforeEach(() => {
  tmp = mkdtempSync(path.join(tmpdir(), 'unsignedenv-test-'));
});

afterEach(() => {
  vi.unstubAllEnvs();
  rmSync(tmp, { recursive: true, force: true });
});

async function run(...argv: string[]): Promise<{ code: number; out: string; err: string }> {
  let out = '';
  let err = '';
  const code = await runCli(argv, { stdout: (t) => (out += t), stderr: (t) => (err += t) });
  return { code, out, err };
}

/** Runs `body` under `run`'s channel against its corpus's `trust` tree, with the test key trusted and a fresh cache. */
async function underRun(r: (typeof RUNS)[number], body: (warnings: string[]) => Promise<void>): Promise<void> {
  const restore = r.use?.();
  const warnings: string[] = [];
  const release = captureIgnoredForTests((t) => warnings.push(t));
  try {
    for (const k of ['CHTYPES_ARTIFACTS_URL', 'CHTYPES_CACHE', 'CHTYPES_TRUSTED_KEYS', ENV_ALLOW_UNSIGNED_NAME, 'CHTYPES_TARGET', 'CHTYPES_CACHE_STRICT', 'CHTYPES_OFFLINE']) {
      vi.stubEnv(k, '');
    }
    const fixtures = path.join(FIXTURES, r.corpus);
    vi.stubEnv('CHTYPES_ARTIFACTS_URL', pathToFileURL(path.join(fixtures, 'trees', 'trust', 'v2', 'chtypes', 'v1')).href);
    vi.stubEnv('CHTYPES_TRUSTED_KEYS', readFileSync(path.join(fixtures, 'test-key', 'public.hex'), 'utf8').trim());
    vi.stubEnv('CHTYPES_CACHE', path.join(tmp, `cache-${r.name}`));
    vi.stubEnv('CHTYPES_TARGET', 'linux-arm64');
    await body(warnings);
  } finally {
    release();
    restore?.();
  }
}

describe.skipIf(missing)(`the --allow-unsigned flag${missing ? ' (SKIPPED: the shared fetch fixtures are not beside this package)' : ''}`, () => {
  for (const r of RUNS) {
    for (const command of ['fetch', 'resolve']) {
      it(`${r.name}: ${command} --allow-unsigned reaches the option, and the refusal names the flag, never the variable`, async () => {
        await underRun(r, async () => {
          const refused = await run(command, SPELLING);
          expect(refused.code, refused.err).toBe(UNTRUSTED);
          expect(refused.err).toContain('CHTYPES_ARTIFACT_UNTRUSTED');
          expect(refused.err).toContain(HINT_ALLOW_UNSIGNED);
          expect(refused.err).not.toContain(`${ENV_ALLOW_UNSIGNED_NAME}=`);
          const allowed = await run(command, SPELLING, '--allow-unsigned');
          expect(allowed.code, allowed.err).toBe(EXIT_OK);
          expect(allowed.out.trim()).not.toBe('');
          expect(allowed.err).toContain(WARNING_UNSIGNED);
        });
      });

      it(`${r.name}: ${command} with ${ENV_ALLOW_UNSIGNED_NAME} set`, async () => {
        await underRun(r, async (warnings) => {
          vi.stubEnv(ENV_ALLOW_UNSIGNED_NAME, '1');
          const first = await run(command, SPELLING);
          if (r.name === 'v1') {
            expect(first.code, first.err).toBe(EXIT_OK);
            expect(warnings).toEqual([]);
            vi.stubEnv(ENV_ALLOW_UNSIGNED_NAME, 'true');
            const other = await run(command, SPELLING);
            expect(other.code, other.err).toBe(UNTRUSTED);
            return;
          }
          expect(first.code, first.err).toBe(UNTRUSTED);
          const second = await run(command, SPELLING);
          expect(second.code, second.err).toBe(UNTRUSTED);
          expect(warnings).toEqual([`${NOT_READ}\n`]);
        });
      });
    }
  }
});

describe('the variable and the hint by channel', () => {
  it('the v1 contract reads the variable as exactly 1; the production channel does not read it, and names it once', () => {
    for (const value of ['1', 'true', 'yes', 'on']) {
      vi.stubEnv(ENV_ALLOW_UNSIGNED_NAME, value);
      expect(withEnvironment<FetchV1Options>({}).allowUnsigned, value).toBe(value === '1' ? true : undefined);
    }
    const restore = useProdV2ForTests();
    const warnings: string[] = [];
    const release = captureIgnoredForTests((t) => warnings.push(t));
    try {
      vi.stubEnv(ENV_ALLOW_UNSIGNED_NAME, '1');
      expect(withEnvironment<FetchV1Options>({}).allowUnsigned).toBeUndefined();
      noteIgnoredOverrides({});
      noteIgnoredOverrides({});
      expect(warnings).toEqual([`${NOT_READ}\n`]);
      expect(withEnvironment({ allowUnsigned: true }).allowUnsigned).toBe(true);
    } finally {
      release();
      restore();
    }
  });

  it('names the flag and the option where they get past the check, and nothing on the dev channel', () => {
    expect(HINT_ALLOW_UNSIGNED).toContain('--allow-unsigned');
    expect(HINT_ALLOW_UNSIGNED).not.toContain(ENV_ALLOW_UNSIGNED_NAME);
    expect(untrustedHint()).toBe(` (${HINT_ALLOW_UNSIGNED})`);
    const prod = useProdV2ForTests();
    try {
      expect(untrustedHint()).toBe(` (${HINT_ALLOW_UNSIGNED})`);
    } finally {
      prod();
    }
    const dev = useDevChannelForTests();
    try {
      expect(untrustedHint()).toBe('');
    } finally {
      dev();
    }
  });
});
