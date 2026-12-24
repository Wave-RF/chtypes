/**
 * With an ML-DSA library that cannot verify, no signature gets an answer, only
 * the capability check's error. A file of its own, because the mock replaces the
 * library for every module it loads.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { CompositeUnavailableError, requireComposite, verifyComposite } from '../../src/ocifetch/composite.js';

const library = vi.hoisted(() => ({ verify: (): boolean => false }));
vi.mock('@noble/post-quantum/ml-dsa.js', () => ({ ml_dsa65: { verify: () => library.verify() } }));

const broken = {
  'refuses everything': (): boolean => false,
  'accepts everything': (): boolean => true,
  throws: (): boolean => {
    throw new Error('not supported here');
  },
};

describe.each(Object.entries(broken))('an ML-DSA library that %s', (_, verify) => {
  beforeEach(() => {
    library.verify = verify;
  });

  it('is a configuration error, from every call', () => {
    for (let i = 0; i < 2; i++) {
      expect(() => requireComposite()).toThrow(CompositeUnavailableError);
      // The first has a length no signature has, so only the check can refuse it.
      for (const signature of [Buffer.alloc(0), Buffer.alloc(3373)]) {
        expect(() => verifyComposite(Buffer.alloc(1984), Buffer.alloc(0), signature)).toThrow(CompositeUnavailableError);
      }
    }
  });
});
