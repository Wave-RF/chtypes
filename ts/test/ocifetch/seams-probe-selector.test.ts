/**
 * The second probe of the plant in seams.test.ts: one channel selector,
 * selected and restored. Green whenever the swap took; in a child vitest with
 * no swap the selector itself refuses to run.
 */

import { expect, it } from 'vitest';
import { useDevChannelForTests } from '../support/active.js';

it('selects and restores the dev channel', () => {
  const restore = useDevChannelForTests();
  restore();
  expect(typeof restore).toBe('function');
});
