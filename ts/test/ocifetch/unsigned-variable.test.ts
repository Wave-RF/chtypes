/**
 * `CHTYPES_ALLOW_UNSIGNED` allows nothing (`docs/guides/fetch-v1.md` §4): a
 * channel that honors the overrides names it once per process and goes on, and
 * the dev channel ignores it with the line every override gets there, as it
 * does the option. Every entry point names it, and none of the calls below
 * reaches the network.
 */

import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { noteIgnoredOverrides } from '../../src/ocifetch/channel.js';
import { effectiveFetchOptions, ensure, fetchSigned, listInstalled, listTags, resolveInstalled, verifyInstalled } from '../../src/ocifetch/ensure.js';
import { prune } from '../../src/ocifetch/prune.js';
import { resolveBuilds } from '../../src/ocifetch/resolve.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { captureIgnoredForTests, useDevChannelForTests, useFetchV1ForTests, useProdV2ForTests } from '../support/active.js';

const VARIABLE = 'CHTYPES_ALLOW_UNSIGNED';
const NOT_READ = 'chtypes: WARNING: CHTYPES_ALLOW_UNSIGNED is set, and this channel does not read it; it is ignored\n';
const OTHERS = ['CHTYPES_ARTIFACTS_URL', 'CHTYPES_TRUSTED_KEYS', 'CHTYPES_CACHE', 'CHTYPES_CACHE_STRICT', 'CHTYPES_OFFLINE'];

let tmp: string;
let printed: string[];
let undo: (() => void)[];

beforeEach(async () => {
  tmp = await mkdtemp(path.join(os.tmpdir(), 'unsigned-variable-'));
  printed = [];
  undo = [];
  for (const k of OTHERS) vi.stubEnv(k, '');
});

afterEach(async () => {
  for (const f of undo.reverse()) f();
  vi.unstubAllEnvs();
  await rm(tmp, { recursive: true, force: true });
});

/** Speaks `use`'s channel as a new process would: nothing warned about yet. */
function on(use: () => () => void): void {
  undo.push(use(), captureIgnoredForTests((text) => printed.push(text)));
}

for (const [name, use] of [
  ['the v1 contract', useFetchV1ForTests],
  ['the production channel', useProdV2ForTests],
] as const) {
  describe(`${VARIABLE} on ${name}`, () => {
    beforeEach(() => on(use));

    it('is named once per process for any value but the empty one, not trimmed, and allows nothing', () => {
      for (const v of ['1', '0', 'true', ' ']) {
        printed = [];
        undo.push(captureIgnoredForTests((text) => printed.push(text)));
        vi.stubEnv(VARIABLE, v);
        noteIgnoredOverrides({});
        noteIgnoredOverrides({ allowUnsigned: true });
        expect(printed, JSON.stringify(v)).toEqual([NOT_READ]);
        expect(effectiveFetchOptions({}).allowUnsigned).toBe(false);
        expect(effectiveFetchOptions({ allowUnsigned: true }).allowUnsigned).toBe(true);
      }
    });

    it('says nothing when it is empty or unset, option on or off', () => {
      for (const v of ['', undefined]) {
        vi.stubEnv(VARIABLE, v);
        noteIgnoredOverrides({});
        noteIgnoredOverrides({ allowUnsigned: true });
      }
      expect(printed).toEqual([]);
    });
  });
}

it('every entry point names the variable', async () => {
  const options: FetchV1Options = { bases: [`file://${tmp}/none`], cacheDir: path.join(tmp, 'cache'), systemDirs: [], platform: 'linux-amd64', trustedKeys: [] };
  const calls: Readonly<Record<string, () => Promise<unknown>>> = {
    ensure: () => ensure('26.8', options),
    resolveInstalled: () => resolveInstalled('26.8', 'linux-amd64', options),
    resolveBuilds: () => resolveBuilds('26.8', options),
    listInstalled: () => listInstalled(options),
    verifyInstalled: () => verifyInstalled(options),
    listTags: () => listTags(options),
    prune: () => prune(options, { keep: 1 }),
    fetchSigned: () => fetchSigned(`file://${tmp}/none`, `sha256:${'0'.repeat(64)}`, 'a type', options),
  };
  undo.push(useProdV2ForTests());
  vi.stubEnv(VARIABLE, '1');
  for (const [name, call] of Object.entries(calls)) {
    printed = [];
    undo.push(captureIgnoredForTests((text) => printed.push(text)));
    await call().catch(() => {});
    expect(printed, name).toEqual([NOT_READ]);
  }
});

describe(`the dev channel`, () => {
  beforeEach(() => on(useDevChannelForTests));

  it('gives the variable and the option each its own line, once, and never the other text', () => {
    vi.stubEnv(VARIABLE, '1');
    for (let i = 0; i < 2; i++) noteIgnoredOverrides({ allowUnsigned: true });
    expect(printed).toHaveLength(2);
    for (const [i, what] of ['the allowUnsigned option', VARIABLE].entries()) {
      expect(printed[i]).toMatch(new RegExp(`^chtypes: WARNING: ${what} is set and IGNORED: `));
    }
    expect(effectiveFetchOptions({ allowUnsigned: true }).allowUnsigned).toBe(false);
  });
});
