/**
 * The swap that puts the test suite's channel selectors in place of
 * `src/ocifetch/active.ts` (vitest.config.ts's resolver plugin), and the setup
 * file that guards it (test/support/seams-setup.ts). The package itself has no
 * selector: its `active.ts` always returns the version's own channel.
 */

import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import * as resolved from '../../src/ocifetch/active.js';
import { activeChannel, channelName, DEV_CACHE_DIR } from '../../src/ocifetch/channel.js';
import config, { SEAMS_SETUP, SWAP_PLUGIN } from '../../vitest.config.js';
import * as seams from '../support/active.js';

const TS_ROOT = fileURLToPath(new URL('../..', import.meta.url));
const PROBE = 'test/ocifetch/seams-probe.test.ts';
const PROBE_SELECTOR = 'test/ocifetch/seams-probe-selector.test.ts';
const SENTINEL = 'chtypes test setup: src/ocifetch/active.ts was not replaced by test/support/active.ts';
const NO_EFFECT = 'chtypes test seams: useDevChannelForTests would have no effect';

interface Run {
  readonly status: number | null;
  readonly text: string;
}

/** A child vitest over `files`, with `configFile`, or with ts/vitest.config.ts when it is undefined. */
function runProbe(configFile: string | undefined, files: readonly string[]): Run {
  const vitestBin = path.join(path.dirname(createRequire(import.meta.url).resolve('vitest/package.json')), 'vitest.mjs');
  const env: NodeJS.ProcessEnv = {};
  for (const [k, v] of Object.entries(process.env)) if (!k.startsWith('VITEST')) env[k] = v;
  const args = [vitestBin, 'run', ...files, '--reporter=default', ...(configFile === undefined ? [] : ['--config', configFile])];
  const r = spawnSync(process.execPath, args, { cwd: TS_ROOT, env, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
  return { status: r.status, text: `${r.stdout}\n${r.stderr}` };
}

/** The names of a config's plugins, nested lists flattened. */
function pluginNames(plugins: unknown): string[] {
  const out: string[] = [];
  for (const p of [plugins].flat(Number.POSITIVE_INFINITY)) {
    if (typeof p === 'object' && p !== null && typeof (p as { name?: unknown }).name === 'string') out.push((p as { name: string }).name);
  }
  return out;
}

describe('the test channel selectors', () => {
  it('reach src/ in this run, and the default of the suite is the dev channel', () => {
    const got = resolved as Record<string, unknown>;
    expect(got['SEAMS']).toBe(true);
    expect(got['activeChannel']).toBe(seams.activeChannel);
    expect(activeChannel).toBe(seams.activeChannel);
    expect(channelName()).toBe(DEV_CACHE_DIR);
    const restore = seams.useFetchV1ForTests();
    try {
      expect(channelName()).toBe('v1');
    } finally {
      restore();
    }
    expect(channelName()).toBe(DEV_CACHE_DIR);
  });

  it('a run without the resolver plugin fails at setup, and without the setup file a selector refuses', () => {
    // The real config carries the plugin and the setup file.
    const realPlugins = pluginNames(config.plugins);
    expect(realPlugins).toContain(SWAP_PLUGIN);
    const setupFiles = config.test?.setupFiles;
    expect(setupFiles).toEqual([SEAMS_SETUP]);

    const work = mkdtempSync(path.join(tmpdir(), 'ts-seams-plant-'));
    try {
      const write = (name: string, test: object): string => {
        const file = path.join(work, name);
        writeFileSync(file, `export default ${JSON.stringify({ root: TS_ROOT, test })};\n`);
        return file;
      };

      // The control: ts/vitest.config.ts runs both probes green.
      const control = runProbe(undefined, [PROBE, PROBE_SELECTOR]);
      expect(control.status, control.text).toBe(0);
      expect(control.text).not.toContain(SENTINEL);
      expect(control.text).not.toContain(NO_EFFECT);

      // The plant: the same setup files, no plugin. It must differ from the
      // control in the plugin alone, and turn the run red at setup.
      const plantConfig = { include: [PROBE], setupFiles };
      expect(pluginNames((plantConfig as { plugins?: unknown }).plugins)).not.toContain(SWAP_PLUGIN);
      const plant = runProbe(write('plant.config.mjs', plantConfig), [PROBE]);
      expect(plant.status, plant.text).toBe(1);
      expect(plant.text).toContain(SENTINEL);

      // Its deletion mutant: no plugin and no setup file. The probe passes,
      // so the setup file alone turned the plant red.
      const mutantFile = write('mutant.config.mjs', { include: [PROBE, PROBE_SELECTOR] });
      const mutant = runProbe(mutantFile, [PROBE]);
      expect(mutant.status, mutant.text).toBe(0);
      expect(mutant.text).not.toContain(SENTINEL);

      // With no setup file, the next guard is the selector's own: it refuses
      // to select what src/ would never read.
      const selector = runProbe(mutantFile, [PROBE_SELECTOR]);
      expect(selector.status, selector.text).toBe(1);
      expect(selector.text).toContain(NO_EFFECT);
    } finally {
      rmSync(work, { recursive: true, force: true });
    }
  }, 180_000);
});
