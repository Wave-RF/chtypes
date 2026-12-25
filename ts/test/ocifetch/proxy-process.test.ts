/**
 * A program behind an https proxy that does not build its tunnel
 * (`docs/guides/fetch-v1.md` §7): every limit holds, and the process then ends by
 * itself. Each run is a real Node process with this package's sources, whose
 * limits and waits are shortened as it loads them.
 */

import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import * as net from 'node:net';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

const TS_ROOT = fileURLToPath(new URL('../..', import.meta.url));
/** The program's loader. A deadline or a cancel comes well before `connect`, the limit of an attempt in seconds. */
const loader = (connect: number): string => `
import { loadConfigFromFile, runnerImport } from 'vite';
const loaded = await loadConfigFromFile({ command: 'serve', mode: 'test' }, 'vitest.config.ts', process.cwd(), 'silent');
const short = {
  name: 'short-limits',
  transform(code, id) {
    if (!id.includes('constants.gen')) return null;
    for (const [name, value] of [['CONNECT_TIMEOUT_S', ${connect}], ['RETRY_FIRST_WAIT_S', 0.01]]) {
      const changed = code.replace(new RegExp('(\\\\b' + name + ' = )[0-9.]+'), '$1' + value);
      if (changed === code) throw new Error(name + ' was not shortened');
      code = changed;
    }
    return { code, map: null };
  },
};
await runnerImport('./test/support/proxy-process.ts', { root: process.cwd(), logLevel: 'silent', plugins: [...loaded.config.plugins, short] });
`;

let tmp: string;
let proxy: net.Server;
let asked: string[];
let answer: string;
let onAsked: () => void;
const sockets = new Set<net.Socket>();

beforeEach(async () => {
  tmp = mkdtempSync(path.join(tmpdir(), 'proxy-process-'));
  asked = [];
  onAsked = () => {};
  proxy = net.createServer((s) => {
    sockets.add(s);
    s.on('error', () => {});
    s.on('close', () => sockets.delete(s));
    s.once('data', (head) => {
      asked.push(head.toString('latin1').split('\r\n')[0]!);
      s.write(answer);
      onAsked();
    });
  });
  await new Promise<void>((resolve) => proxy.listen(0, '127.0.0.1', resolve));
});

afterEach(async () => {
  for (const s of sockets) s.destroy();
  await new Promise((resolve) => proxy.close(resolve));
  rmSync(tmp, { recursive: true, force: true });
});

/**
 * The program's exit status and all it wrote; a process that does not end is killed, and its status is `null`.
 * Its standard input ends when the proxy has read what it was asked.
 */
function run(call: string): Promise<{ readonly status: number | null; readonly stdout: string; readonly stderr: string }> {
  const env: NodeJS.ProcessEnv = {
    PROXY_PROCESS_CALL: call,
    CHTYPES_ARTIFACTS_URL: 'https://a.test/r',
    CHTYPES_CACHE: path.join(tmp, 'cache'),
    HTTPS_PROXY: `http://127.0.0.1:${(proxy.address() as net.AddressInfo).port}`,
  };
  for (const [k, v] of Object.entries(process.env)) if (!/^(CHTYPES_|VITEST|NODE_)|proxy$/i.test(k)) env[k] = v;
  return new Promise((resolve, reject) => {
    const connect = call === 'deadline' || call === 'cancel' ? 5 : 0.5;
    const child = spawn(process.execPath, ['--input-type=module', '-e', loader(connect)], { cwd: TS_ROOT, env, stdio: ['pipe', 'pipe', 'pipe'], timeout: 30_000, killSignal: 'SIGKILL' });
    onAsked = () => void child.stdin.end();
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk: Buffer) => (stdout += chunk.toString('latin1')));
    child.stderr.on('data', (chunk: Buffer) => (stderr += chunk.toString('latin1')));
    child.once('error', reject);
    child.once('close', (status) => resolve({ status, stdout, stderr }));
  });
}

const NO_CONNECTION = 'chtypes: GET https://a.test/r/x failed: ';

describe.each([
  ['never answers', ''],
  ['opens the tunnel and says nothing more', 'HTTP/1.1 200 Connection established\r\n\r\n'],
])('a process whose proxy %s ends by itself', (_what, raw) => {
  beforeEach(() => {
    answer = raw;
  });

  it.each(['deadline', 'cancel'])('after a %s', async (call) => {
    expect(await run(call)).toEqual({ status: 0, stdout: `${NO_CONNECTION}the answer did not arrive in time (after 1 attempt)\n`, stderr: '' });
    expect(asked).toEqual(['CONNECT a.test:443 HTTP/1.1']);
  }, 60_000);

  it('after the limit of each attempt', async () => {
    const failed = 'chtypes: GET https://a.test/v2/r/manifests/26.8 failed: no connection was made in time (after 5 attempts)';
    expect(await run('fetch')).toEqual({ status: 0, stdout: `${failed}\n`, stderr: '' });
    expect(asked).toHaveLength(5);
    expect(await run('command')).toEqual({ status: 3, stdout: '', stderr: `==> 26.8\n${failed} [CHTYPES_SOURCE_UNREACHABLE]\n` });
  }, 90_000);
});
