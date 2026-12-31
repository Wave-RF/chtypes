import { realpathSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import type { Plugin } from 'vite';
import { defineConfig } from 'vitest/config';

const here = path.dirname(fileURLToPath(import.meta.url));

/** The module that picks the fetch contract in the package: it always returns the version's own channel. */
export const SHIPPED_ACTIVE = realpathSync(path.join(here, 'src/ocifetch/active.ts'));
/** The test suite's channel selectors (test/support/active.ts), never in the package. */
export const TEST_ACTIVE = realpathSync(path.join(here, 'test/support/active.ts'));
/** The setup file that fails the run when the swap below did not take. */
export const SEAMS_SETUP = 'test/support/seams-setup.ts';
export const SWAP_PLUGIN = 'test-channel-selectors';

function withoutQuery(id: string): string {
  const q = id.search(/[?#]/);
  return q === -1 ? id : id.slice(0, q);
}

/**
 * Resolves every import of src/ocifetch/active.ts to test/support/active.ts,
 * for every importer but test/support/active.ts itself, so under vitest the
 * whole of `src/` asks the test suite which contract to speak. The package
 * never contains the test module: tsc builds `dist/` from `src/` alone.
 */
function testChannelSelectors(): Plugin {
  return {
    name: SWAP_PLUGIN,
    enforce: 'pre',
    async resolveId(source, importer, options) {
      // Only a specifier naming a file called active can resolve to it.
      if (importer === undefined || !source.includes('active')) return null;
      if (withoutQuery(importer) === TEST_ACTIVE) return null;
      const resolved = await this.resolve(source, importer, { ...options, skipSelf: true });
      if (resolved === null || withoutQuery(resolved.id) !== SHIPPED_ACTIVE) return null;
      return TEST_ACTIVE;
    },
  };
}

// The FinalizationRegistry backstop test (test/finalization-registry.test.ts,
// issue #302) needs `global.gc()` to force a collection deterministically
// rather than hoping one happens inside the test's timeout — Node only
// exposes that function under `--expose-gc`, and vitest runs each test file
// in its own worker (fork or thread), which does NOT inherit the CLI
// process's own V8 flags unless told to via `execArgv`.
export default defineConfig({
  plugins: [testChannelSelectors()],
  test: {
    execArgv: ['--expose-gc'],
    setupFiles: [SEAMS_SETUP],
    // A test.each title keeps each interpolated value whole. vitest's default
    // cuts a value at 40 characters, so 35 conformance cases whose ids share
    // their first 40 had duplicate names, and a dropped case could not be
    // named. scripts/abi-v1/stub_census.py pins every test by its name
    // (public issue #727). Any case id is far shorter than this.
    taskTitleValueFormatTruncate: 1000,
  },
});
