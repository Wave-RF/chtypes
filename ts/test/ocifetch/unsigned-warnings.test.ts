/**
 * The shared texts about unsigned artifacts, pinned character for character:
 * the same in every binding, with nothing appended. Every other test compares
 * with the generated constant, and the conformance corpus matches warnings by
 * substring, so only a full literal catches a changed word or a suffix.
 */

import { describe, expect, it } from 'vitest';
import {
  TEXT_ENTRY_BOTH_SIGNERS,
  TEXT_ENTRY_NO_SIGNER,
  TEXT_ENTRY_NOT_USED,
  TEXT_ENTRY_UNKNOWN_SIGNER,
  TEXT_HINT_ALLOW_UNSIGNED,
  TEXT_PINNED_BUNDLE_NOT_VERIFIED,
  TEXT_WARNING_UNSIGNED,
  TEXT_WARNING_VARIABLE_NOT_READ,
} from '../../src/ocifetch/constants.gen.js';
import { PassedOver, passedOverError } from '../../src/ocifetch/entrypolicy.js';
import { fillText } from '../../src/ocifetch/texts.js';

describe('the texts about unsigned artifacts', () => {
  it('read exactly as they do in every binding', () => {
    expect(TEXT_WARNING_UNSIGNED).toBe(
      'chtypes: WARNING: no signature verified under a trusted key; this artifact is used unsigned because the call allows unsigned artifacts',
    );
    expect(TEXT_WARNING_VARIABLE_NOT_READ).toBe('chtypes: WARNING: {name} is set, and this channel does not read it; it is ignored');
    expect(TEXT_HINT_ALLOW_UNSIGNED).toBe('to use it unsigned anyway, pass --allow-unsigned or set the allow-unsigned option of the call');
    expect(TEXT_PINNED_BUNDLE_NOT_VERIFIED).toBe('the bundle the lock pins does not verify under a trusted key; re-lock with fetch --lock');
    expect(TEXT_ENTRY_NO_SIGNER).toBe('an entry installed without a signature was not used');
    expect(TEXT_ENTRY_UNKNOWN_SIGNER).toBe('an entry whose signer this call does not trust was not used');
    expect(TEXT_ENTRY_BOTH_SIGNERS).toBe('an entry installed without a signature and an entry whose signer this call does not trust were not used');
    expect(TEXT_ENTRY_NOT_USED).toBe('{entry}, and no other installed artifact satisfies {request} for {platform}');
  });

  it('refuse an entry by what its record names, and both kinds together', () => {
    const tail = ', and no other installed artifact satisfies 26.8 for linux-amd64';
    expect(passedOverError(null, '26.8', 'linux-amd64').message).toBe(`chtypes: an entry installed without a signature was not used${tail}`);
    expect(passedOverError('0123456789abcdef', '26.8', 'linux-amd64').message).toBe(`chtypes: an entry whose signer this call does not trust was not used${tail}`);
    const both = new PassedOver();
    both.note('');
    both.note('0123456789abcdef');
    expect(both.error('26.8', 'linux-amd64').message).toBe(
      `chtypes: an entry installed without a signature and an entry whose signer this call does not trust were not used${tail}`,
    );
  });

  it('take a value as it is, whatever it looks like', () => {
    expect(fillText('{a} then {b}', { a: '{b}', b: '$&' })).toBe('{b} then $&');
    expect(fillText('{a} then {toString}', { a: '' })).toBe(' then {toString}');
  });
});
