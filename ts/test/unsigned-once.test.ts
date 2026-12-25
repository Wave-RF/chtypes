/**
 * What a program that has `CHTYPES_ALLOW_UNSIGNED` set gets on its own standard
 * streams: a real Node process, the public `Registry.fetch`, and every byte the
 * process wrote. The other tests read the notice through a test seam that
 * stands in for the package's own printer and keeps a record of its own of what
 * was named; nothing here does.
 */

import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, expect, it } from 'vitest';
import { DEV_CHANNEL_BASE, DEV_KEY_ID } from '../src/ocifetch/channel.js';

const TS_ROOT = fileURLToPath(new URL('..', import.meta.url));
/** Loads the program as the test runner loads a test: this package's sources, with the channel selectors in place. */
const LOADER = `
import { loadConfigFromFile, runnerImport } from 'vite';
const loaded = await loadConfigFromFile({ command: 'serve', mode: 'test' }, 'vitest.config.ts', process.cwd(), 'silent');
await runnerImport('./test/support/unsigned-process.ts', { root: process.cwd(), logLevel: 'silent', plugins: loaded.config.plugins });
`;

let tmp: string;

beforeEach(() => {
  tmp = mkdtempSync(path.join(tmpdir(), 'unsigned-once-'));
});

afterEach(() => {
  rmSync(tmp, { recursive: true, force: true });
});

/** The program's exit status and all it wrote, with `value` in the variable, or without the variable. */
function runProcess(channel: 'v2' | 'v2-dev', value: string | undefined): { status: number | null; stdout: string; stderr: string } {
  const env: NodeJS.ProcessEnv = { UNSIGNED_PROCESS_CHANNEL: channel, UNSIGNED_PROCESS_CACHE: path.join(tmp, 'cache') };
  for (const [k, v] of Object.entries(process.env)) if (!/^(CHTYPES_|VITEST|NODE_)/.test(k)) env[k] = v;
  if (value !== undefined) env['CHTYPES_ALLOW_UNSIGNED'] = value;
  const r = spawnSync(process.execPath, ['--input-type=module', '-e', LOADER], { cwd: TS_ROOT, env });
  return { status: r.status, stdout: r.stdout.toString('latin1'), stderr: r.stderr.toString('latin1') };
}

const NOT_READ = 'chtypes: WARNING: CHTYPES_ALLOW_UNSIGNED is set, and this channel does not read it; it is ignored\n';
const IGNORED =
  `chtypes: WARNING: CHTYPES_ALLOW_UNSIGNED is set and IGNORED: this is a 2.0.0-dev SDK, which fetches only from ${DEV_CHANNEL_BASE} ` +
  `and trusts only the staging key ${DEV_KEY_ID} (spec/abi-v2/docs.md, rule r6)\n`;

it.each([
  { channel: 'v2', value: '1', stderr: NOT_READ },
  { channel: 'v2', value: ' ', stderr: NOT_READ },
  { channel: 'v2', value: undefined, stderr: '' },
  { channel: 'v2-dev', value: '1', stderr: IGNORED },
] as const)('a process that fetches three times on $channel with the variable $value writes this and nothing else', ({ channel, value, stderr }) => {
  expect(runProcess(channel, value)).toEqual({ status: 0, stdout: '', stderr });
}, 60_000);
