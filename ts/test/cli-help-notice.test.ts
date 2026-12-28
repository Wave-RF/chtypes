/**
 * What `chtypes --help` says of the channel is what the package's own version is:
 * a development version says UNSTABLE and "staging only", and a released one
 * never does, so a released version whose command line still says it fails. Go's
 * `go/cmd/chtypes/helpnotice_test.go` is the same test. The notice itself is
 * `scripts/cli-parity/help-notice-dev.txt` and `help-notice-release.txt`:
 * `scripts/check-cli-parity.sh` holds the one of the package's own version, and
 * the in-process case holds both. Nothing here reaches the network.
 *
 * The real CLI needs a build (`pnpm build`); without `dist/cli.js` that case
 * SKIPS LOUDLY by name. CI's `ts` job builds before its suite, so it runs there.
 */

import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { EXIT_OK, EXIT_USAGE, runCli } from '../src/cli.js';
import { useDevChannelForTests, useProdV2ForTests } from './support/active.js';

/** Holds `help` to the notice of a development version (`dev`) or of a released one. */
function checkHelpNotice(help: string, dev: boolean): void {
  const [channel, other] = dev ? ['\nChannel v2-dev, ', '\nChannel v2, '] : ['\nChannel v2, ', '\nChannel v2-dev, '];
  expect(help.split(channel).length - 1, help).toBe(1);
  expect(help).not.toContain(other);
  for (const words of ['unstable', 'staging only', 'not for production']) expect(help.toLowerCase().includes(words), `${words}: ${help}`).toBe(dev);
}

async function run(...argv: string[]): Promise<{ code: number; out: string; err: string }> {
  let out = '';
  let err = '';
  const code = await runCli(argv, {
    stdout: (t) => {
      out += t;
    },
    stderr: (t) => {
      err += t;
    },
  });
  return { code, out, err };
}

const CLI = path.resolve(import.meta.dirname, '../dist/cli.js');
const built = existsSync(CLI);
if (!built) {
  console.warn(`what the real CLI's --help says of its version: SKIPPED. ${CLI} does not exist; run \`pnpm build\` in ts first.`);
}

describe.skipIf(!built)('the real built CLI, with no test seam', () => {
  it('--help says what the version is', () => {
    const { version } = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8')) as { version: string };
    const found = /^\d+\.\d+\.\d+(-dev\.\d+)?$/.exec(version);
    expect(found, `${version} is a released or a development version`).not.toBeNull();
    for (const args of [['--help'], ['fetch', '-h']]) {
      const r = spawnSync(process.execPath, [CLI, ...args], { encoding: 'utf8' });
      expect(r.status, r.stderr).toBe(EXIT_OK);
      checkHelpNotice(r.stdout, found?.[1] !== undefined);
    }
  });
});

describe('the CLI in process', () => {
  it.each([
    ['dev', useDevChannelForTests, true, 'help-notice-dev.txt'],
    ['production', useProdV2ForTests, false, 'help-notice-release.txt'],
  ] as const)('--help follows the channel: %s', async (_name, use, dev, file) => {
    const restore = use();
    try {
      const { code, out, err } = await run('--help');
      expect([code, err]).toEqual([EXIT_OK, '']);
      checkHelpNotice(out, dev);
      const notice = readFileSync(new URL(`../../scripts/cli-parity/${file}`, import.meta.url), 'utf8');
      expect(out.endsWith(`\n\n${notice}`), out).toBe(true);
      // A usage error prints the same text.
      const wrong = await run('frobnicate');
      expect(wrong.code).toBe(EXIT_USAGE);
      expect(wrong.err.endsWith(out)).toBe(true);
    } finally {
      restore();
    }
  });
});
