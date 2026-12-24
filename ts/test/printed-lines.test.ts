/**
 * The lines an open writes on standard error itself hold no control character: the shared cases of
 * `tests/fixtures/cli/printed-text.json`.
 */

import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { openUnverified } from '../src/abi2/loader.js';
import { printWarnings } from '../src/printed.js';

const FIXTURE = path.resolve(import.meta.dirname, '../../tests/fixtures/cli/printed-text.json');

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

describe.skipIf(!existsSync(FIXTURE) && process.env.CHTYPES_REQUIRE_FIXTURES !== '1')('a line an open writes', () => {
  function cases(): readonly { id: string; text: string; printed: string }[] {
    const found = (JSON.parse(readFileSync(FIXTURE, 'utf8')) as { cases: { id: string; text: string; printed: string }[] }).cases;
    expect(found.length).toBeGreaterThanOrEqual(8);
    return found;
  }

  it('is a warning with its control characters escaped', () => {
    const write = vi.spyOn(process.stderr, 'write').mockReturnValue(true);
    for (const c of cases()) {
      printWarnings([`chtypes: ${c.text}`]);
      expect(write.mock.lastCall?.[0], c.id).toBe(`chtypes: ${c.printed}\n`);
    }
  });

  it('names the path of an unverified open the same way', () => {
    vi.stubEnv('CHTYPES_ALLOW_UNVERIFIED_LIBRARY', '1');
    const warn = vi.spyOn(console, 'warn').mockReturnValue(undefined);
    for (const c of cases()) {
      expect(() => openUnverified(`/no/such/${c.text}`, { allow: true }), c.id).toThrow();
      expect(warn.mock.lastCall?.[0], c.id).toContain(`/no/such/${c.printed} was opened UNVERIFIED`);
    }
  });
});
