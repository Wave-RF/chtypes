/**
 * The probe the setup-file plant in seams.test.ts runs in a child vitest: a
 * test that uses no channel selector, so it passes on its own, swap or no
 * swap. Only the setup file can turn a run of it red.
 */

import { expect, it } from 'vitest';

it('passes on its own', () => {
  expect(1 + 1).toBe(2);
});
