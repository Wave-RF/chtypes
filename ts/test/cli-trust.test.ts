/**
 * The command over installed entries a call does not trust: `fetch --all
 * --offline`, an offline `resolve` and `fetch`, and `--lock`. Driven in-process
 * (`runCli`) over caches and a registry the cases build themselves
 * (`./support/trust-fixtures.ts`).
 */

import { existsSync } from 'node:fs';
import { chmod, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EXIT_OK, runCli } from '../src/cli.js';
import { ERROR_EXIT_CODES } from '../src/ocifetch/constants.gen.js';
import { WARN_UNSIGNED_REFERRER } from '../src/ocifetch/ensure.js';
import { resetRevocationMemoForTests, useProdV2ForTests } from './support/active.js';
import { FakeRegistry, install, newBuild, newSigner, PLATFORM, revocationOf, type TestBuild } from './support/trust-fixtures.js';

const trusted = newSigner();
const unknown = newSigner();
const build = (version: string): TestBuild => newBuild(version, '20260801.000001');

let tmp: string;
let cache: string;
let registry: FakeRegistry;
let restore: () => void;

beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  tmp = await mkdtemp(path.join(os.tmpdir(), 'cli-trust-'));
  cache = path.join(tmp, 'v2');
  registry = await FakeRegistry.start();
  vi.stubEnv('CHTYPES_ARTIFACTS_URL', registry.base);
  vi.stubEnv('CHTYPES_TRUSTED_KEYS', trusted.key.ed25519Hex);
  vi.stubEnv('CHTYPES_ALLOW_UNSIGNED', '');
});

afterEach(async () => {
  restore();
  vi.unstubAllEnvs();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

async function run(...argv: string[]): Promise<{ code: number; out: string[]; err: string[] }> {
  let out = '';
  let err = '';
  const code = await runCli(argv, { stdout: (t) => (out += t), stderr: (t) => (err += t) });
  const lines = (text: string): string[] => text.split('\n').filter((l) => l !== '');
  return { code, out: lines(out), err: lines(err) };
}

const notUsed = (line: string, why = 'an entry installed without a signature was not used'): string =>
  `chtypes: ${why}, and no other installed artifact satisfies ${line} for ${PLATFORM} [CHTYPES_ARTIFACT_UNTRUSTED]`;

describe('fetch --all --offline', () => {
  const all = (...more: string[]): ReturnType<typeof run> => run('fetch', '--all', '--offline', '--platform', PLATFORM, '--cache', tmp, ...more);

  it('answers every installed line in numeric order, trusted or not, with no request', async () => {
    const dirs: string[] = [];
    for (const v of ['26.10.1.1', '26.3.1.1', '25.12.1.1', '26.9.1.1']) dirs.push(await install(cache, build(v), { signedBy: trusted }));
    const got = await all();
    expect(got.code).toBe(EXIT_OK);
    expect(got.out).toEqual([dirs[2], dirs[1], dirs[3], dirs[0]]);
    expect(got.err).toEqual(['==> 25.12', '==> 26.3', '==> 26.9', '==> 26.10', '==> 4 line(s) installed, 0 without a build for this platform']);
    expect(registry.requests).toEqual([]);
  });

  it('prints the failure of each line that has only untrusted entries, tries every other line, and exits with that failure', async () => {
    await install(cache, build('26.3.1.1'));
    const signed = await install(cache, build('26.8.1.1'), { signedBy: trusted });
    await install(cache, build('26.10.1.1'), { signedBy: unknown });
    const got = await all();
    expect(got.code).toBe(ERROR_EXIT_CODES.CHTYPES_ARTIFACT_UNTRUSTED);
    expect(got.out).toEqual([signed]);
    expect(got.err).toEqual(['==> 26.3', notUsed('26.3'), '==> 26.8', '==> 26.10', notUsed('26.10', 'an entry whose signer this call does not trust was not used')]);
    expect(registry.requests).toEqual([]);
  });

  it('stops at any other error, with the untrusted line before it already printed', async () => {
    await install(cache, build('26.3.1.1'));
    const revoked = build('26.8.1.1');
    await install(cache, revoked, { signedBy: trusted, revocation: revocationOf(revoked, trusted) });
    await install(cache, build('26.10.1.1'), { signedBy: trusted });
    const got = await all();
    expect(got.code).toBe(ERROR_EXIT_CODES.CHTYPES_ARTIFACT_REVOKED);
    expect(got.out).toEqual([]);
    expect(got.err.slice(0, 3)).toEqual(['==> 26.3', notUsed('26.3'), '==> 26.8']);
    expect(got.err.join('\n')).not.toContain('26.10');
  });

  it('answers an untrusted line, with the warning, when unsigned artifacts are allowed', async () => {
    const dir = await install(cache, build('26.3.1.1'));
    vi.stubEnv('CHTYPES_ALLOW_UNSIGNED', '1');
    const got = await all();
    expect({ code: got.code, out: got.out }).toEqual({ code: EXIT_OK, out: [dir] });
    expect(got.err.filter((l) => l.includes(WARN_UNSIGNED_REFERRER))).toHaveLength(1);
  });

  it('with nothing installed for the platform is MISSING, with no request', async () => {
    await install(cache, newBuild('26.3.1.1', '20260801.000001', { platform: 'linux-arm64' }), { signedBy: trusted });
    const got = await all();
    expect(got).toEqual({
      code: ERROR_EXIT_CODES.CHTYPES_ARTIFACT_MISSING,
      out: [],
      err: [`chtypes: no build is installed for ${PLATFORM}; offline [CHTYPES_ARTIFACT_MISSING]`],
    });
    expect(registry.requests).toEqual([]);
  });

  it.skipIf(process.getuid?.() === 0)('never reports a cache it cannot read as an empty one: the usual notes follow', async () => {
    const entries = path.join(cache, 'unpacked', 'sha256');
    await mkdir(entries, { recursive: true });
    await chmod(entries, 0o000);
    try {
      const got = await all();
      expect(got.code).toBe(ERROR_EXIT_CODES.CHTYPES_ARTIFACT_MISSING);
      expect(got.err.join('\n')).toContain(`chtypes: no build is installed for ${PLATFORM}; offline`);
      expect(got.err.join('\n')).toContain(entries);
    } finally {
      await chmod(entries, 0o755);
    }
  });
});

describe('fetch and resolve offline', () => {
  it('refuse a request only untrusted entries satisfy', async () => {
    await install(cache, build('26.8.1.1'));
    for (const argv of [
      ['fetch', '26.8', '--offline', '--platform', PLATFORM, '--cache', tmp],
      ['resolve', '26.8', '--offline', '--cache', tmp],
    ]) {
      const got = await run(...argv);
      expect({ code: got.code, out: got.out }).toEqual({ code: ERROR_EXIT_CODES.CHTYPES_ARTIFACT_UNTRUSTED, out: [] });
      expect(got.err.at(-1)).toBe(notUsed('26.8'));
    }
  });
});

describe('fetch --lock', () => {
  it('writes no lock for a build no trusted signature covers, and leaves one that is there as it was', async () => {
    registry.publish('26.8', build('26.8.1.1'));
    vi.stubEnv('CHTYPES_ALLOW_UNSIGNED', '1');
    const lock = path.join(tmp, 'chtypes.lock');
    const argv = ['fetch', '26.8', '--lock', lock, '--platform', PLATFORM, '--cache', tmp];
    const text = `chtypes: --lock: no trusted signature covers the build for ${PLATFORM}, and a lock never pins an unsigned build [CHTYPES_ARTIFACT_UNTRUSTED]`;
    const first = await run(...argv);
    expect({ code: first.code, out: first.out, last: first.err.at(-1) }).toEqual({ code: ERROR_EXIT_CODES.CHTYPES_ARTIFACT_UNTRUSTED, out: [], last: text });
    expect(existsSync(lock)).toBe(false);

    registry.sign(build('26.8.1.1'), trusted);
    expect((await run(...argv)).code).toBe(EXIT_OK);
    const written = await readFile(lock);
    registry.publish('26.9', build('26.9.1.1'));
    const second = await run('fetch', '26.9', '--lock', lock, '--platform', PLATFORM, '--cache', tmp);
    expect(second.err.at(-1)).toBe(text);
    expect((await readFile(lock)).equals(written)).toBe(true);
  });
});

describe('list and verify', () => {
  it('show an untrusted entry as its record stands', async () => {
    const dir = await install(cache, build('26.8.1.1'), { signedBy: unknown });
    const listed = await run('list', '--offline', '--cache', tmp);
    expect(listed.code).toBe(EXIT_OK);
    expect(listed.out.join('\n')).toContain('26.8.1.1');
    const verified = await run('verify', '--cache', tmp);
    expect(verified.code).toBe(EXIT_OK);
    await writeFile(path.join(dir, 'libchtypes.so'), 'changed');
    expect((await run('verify', '--cache', tmp)).code).toBe(ERROR_EXIT_CODES.CHTYPES_ARTIFACT_CORRUPT);
  });
});
