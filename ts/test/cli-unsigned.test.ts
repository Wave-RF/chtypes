/**
 * `--allow-unsigned` and `CHTYPES_ALLOW_UNSIGNED` through the command's own
 * argument parser (`runCli`), on the production generation-2 channel. The build
 * is the shared fixtures' unsigned one (`tests/fixtures/fetch-v2`, the `trust`
 * tree), read over `file://` with the fixtures' test key trusted. What the
 * command prints and what the fetch layer prints itself go to one buffer, as
 * both go to standard error. Without the fixtures these skip, loudly.
 */

import { existsSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EXIT_OK, EXIT_USAGE, runCli } from '../src/cli.js';
import { ERROR_EXIT_CODES, PROD_V2_SIGNATURE_ALGORITHM, TEXT_HINT_ALLOW_UNSIGNED, TEXT_WARNING_UNSIGNED, TEXT_WARNING_VARIABLE_NOT_READ } from '../src/ocifetch/constants.gen.js';
import { captureIgnoredForTests, resetRevocationMemoForTests, useProdV2TrustingForTests } from './support/active.js';
import { corpusKey } from './support/keys.js';

const SPELLING = 't-no-bundle-allow-unsigned';
const VARIABLE = 'CHTYPES_ALLOW_UNSIGNED';
const CORPUS = path.resolve(import.meta.dirname, '../../tests/fixtures/fetch-v2');
const TREE = path.join(CORPUS, 'trees/trust/v2/chtypes/v1');
const missing = !existsSync(TREE);

/** The unsigned warning as the command prints it, whole. */
const UNSIGNED_TEXT = 'no signature verified under a trusted key; this artifact is used unsigned because the call allows unsigned artifacts';
const UNSIGNED_LINE = `chtypes: warning: ${UNSIGNED_TEXT}`;
/** What the fetch layer prints itself when the variable is set. */
const NOT_READ = TEXT_WARNING_VARIABLE_NOT_READ.replace('{name}', VARIABLE);

let tmp: string;
let err: string;
let undo: (() => void)[];

beforeEach(() => {
  tmp = mkdtempSync(path.join(tmpdir(), 'cli-unsigned-'));
  err = '';
  undo = [
    useProdV2TrustingForTests([corpusKey(CORPUS, 'test-key', PROD_V2_SIGNATURE_ALGORITHM)]),
    captureIgnoredForTests((text) => {
      err += text;
    }),
  ];
  resetRevocationMemoForTests();
  for (const k of ['CHTYPES_CACHE_STRICT', 'CHTYPES_OFFLINE', 'CHTYPES_DOWNLOAD_TOKEN', VARIABLE]) vi.stubEnv(k, '');
  vi.stubEnv('CHTYPES_ARTIFACTS_URL', pathToFileURL(TREE).href);
  vi.stubEnv('CHTYPES_TRUSTED_KEYS', '');
  vi.stubEnv('CHTYPES_CACHE', tmp);
  vi.stubEnv('CHTYPES_TARGET', 'linux-arm64');
});

afterEach(() => {
  for (const f of undo.reverse()) f();
  vi.unstubAllEnvs();
  rmSync(tmp, { recursive: true, force: true });
});

async function run(...argv: string[]): Promise<{ code: number; out: string; err: string; lines: string[] }> {
  let out = '';
  err = '';
  const code = await runCli(argv, { stdout: (t) => (out += t), stderr: (t) => (err += t) });
  return { code, out, err, lines: err.split('\n') };
}

describe.skipIf(missing)(`--allow-unsigned on the production channel${missing ? ' (SKIPPED: the shared fetch fixtures are not beside this package)' : ''}`, () => {
  for (const command of ['fetch', 'resolve']) {
    it(`${command} without it refuses an unsigned build, and says how to use it anyway, never by a variable`, async () => {
      const got = await run(command, SPELLING);
      expect({ code: got.code, out: got.out }, got.err).toEqual({ code: 1, out: '' });
      expect(ERROR_EXIT_CODES.CHTYPES_ARTIFACT_UNTRUSTED).toBe(1);
      expect(got.err).toContain('[CHTYPES_ARTIFACT_UNTRUSTED]');
      expect(got.err).toContain(` (${TEXT_HINT_ALLOW_UNSIGNED})`);
      expect(got.err).not.toContain(VARIABLE);
      expect(got.err).not.toContain(UNSIGNED_TEXT);
    });

    it(`${command} with it uses the build, with the one warning`, async () => {
      const got = await run(command, SPELLING, '--allow-unsigned');
      expect(got.code, got.err).toBe(EXIT_OK);
      expect(got.out.trim()).not.toBe('');
      expect(got.lines.filter((l) => l === UNSIGNED_LINE)).toHaveLength(1);
      expect(got.lines.filter((l) => l.includes(UNSIGNED_TEXT))).toHaveLength(1);
      // Every warning has the one prefix, the revocation check's too.
      const warned = got.lines.filter((l) => /warning/i.test(l));
      expect(warned).toHaveLength(command === 'fetch' ? 2 : 1);
      for (const l of warned) expect(l).toMatch(/^chtypes: warning: (?!chtypes: |WARNING: )/);
      expect(got.err).not.toContain(VARIABLE);
    });
  }

  for (const command of ['fetch', 'resolve']) {
    it(`${command} is not allowed anything by ${VARIABLE}, which is named once in the process`, async () => {
      vi.stubEnv(VARIABLE, '1');
      const got = await run(command, SPELLING);
      expect(got.code, got.err).toBe(1);
      expect(got.err).toContain('[CHTYPES_ARTIFACT_UNTRUSTED]');
      expect(got.lines.filter((l) => l === NOT_READ)).toHaveLength(1);
      expect(got.lines.filter((l) => l.includes(VARIABLE))).toHaveLength(1);
      expect(got.err).not.toContain(UNSIGNED_TEXT);
      // The option works beside it, and the second call of the process says nothing more of the variable.
      const again = await run(command, SPELLING, '--allow-unsigned');
      expect(again.code, again.err).toBe(EXIT_OK);
      expect(again.lines.filter((l) => l === UNSIGNED_LINE)).toHaveLength(1);
      expect(again.err).not.toContain(VARIABLE);
    });
  }

  it('is refused by every other command, as a usage error, before anything is read', async () => {
    for (const command of ['list', 'verify', 'where', 'prune']) {
      const got = await run(command, '--allow-unsigned');
      expect({ command, code: got.code, out: got.out, first: got.lines[0] }).toEqual({
        command,
        code: EXIT_USAGE,
        out: '',
        first: `chtypes: ${command} does not take --allow-unsigned`,
      });
    }
  });

  it('is in the usage of the two commands that take it', async () => {
    const got = await run('--help');
    expect(got.out.match(/--allow-unsigned/g)).toHaveLength(4); // fetch, resolve, what it does, and that the dev channel ignores it
  });
});
