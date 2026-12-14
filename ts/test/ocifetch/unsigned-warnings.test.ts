/**
 * The three allow-unsigned warnings, pinned character for character: the same
 * text in every binding, with nothing appended. The conformance corpus matches
 * warnings by substring, so only a full-literal comparison catches a suffix.
 */

import { describe, expect, it } from 'vitest';
import { WARN_UNSIGNED_LOCKED, WARN_UNSIGNED_REFERRER, WARN_UNSIGNED_SIGNED } from '../../src/ocifetch/ensure.js';

describe('allow-unsigned warnings', () => {
  it('a platform manifest with no verified signature', () => {
    expect(WARN_UNSIGNED_REFERRER).toBe(
      'chtypes: no referrer signature verified under a trusted key; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned',
    );
  });

  it('a locked bundle that does not verify', () => {
    expect(WARN_UNSIGNED_LOCKED).toBe('chtypes: the locked bundle is unsigned or untrusted; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned');
  });

  it('a signed-artifact fetch with no signature', () => {
    expect(WARN_UNSIGNED_SIGNED).toBe('chtypes: no signature found; CHTYPES_ALLOW_UNSIGNED is set, continuing unsigned');
  });
});
