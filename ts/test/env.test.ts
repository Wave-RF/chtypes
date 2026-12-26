/**
 * The fetch layer's environment: the variables `docs/guides/fetch-v1.md` §2 and §4 name, read once
 * into options, with an explicit option always winning. The key id is derived here the way the
 * constants define it (sha256-first16hex over the raw key) and compared with the generated release
 * key's own id, so a change to the derivation fails a test that did not hand-set the answer.
 */

import { createHash } from 'node:crypto';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { UsageError } from '../src/abi2/errors.js';
import { withEnvironment } from '../src/env.js';
import { RELEASE_KEYS } from '../src/ocifetch/constants.gen.js';
import type { FetchV1Options } from '../src/ocifetch/index.js';
import { useDevChannelForTests, useFetchV1ForTests, useProdV2ForTests } from './support/active.js';
import { ed25519Entry } from './support/keys.js';

// This file tests the v1 fetch contract that the ABI v2 dev channel narrows
// (src/ocifetch/channel.ts): its fixtures name their own registry and key, and
// write schema-1 records, abi-1 predicates and locks. The dev channel's own
// rules (spec/abi-v2/docs.md r5, r6) are test/ocifetch/devchannel.test.ts and
// test/cli-devchannel.test.ts.
useFetchV1ForTests();

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('withEnvironment', () => {
  it('leaves options alone when no variable is set', () => {
    for (const k of ['CHTYPES_DOWNLOAD_TOKEN', 'CHTYPES_TRUSTED_KEYS', 'CHTYPES_ALLOW_UNSIGNED', 'CHTYPES_TARGET', 'CHTYPES_REGISTRY']) {
      vi.stubEnv(k, '');
    }
    expect(withEnvironment({})).toEqual({});
  });

  it('never reads CHTYPES_ALLOW_UNSIGNED, whatever it holds, on any channel; an option passes through', () => {
    for (const use of [useFetchV1ForTests, useProdV2ForTests, useDevChannelForTests]) {
      const restore = use();
      try {
        for (const v of ['1', 'true', 'yes', 'on', ' 1', '0', '']) {
          vi.stubEnv('CHTYPES_ALLOW_UNSIGNED', v);
          expect(withEnvironment<FetchV1Options>({}).allowUnsigned, `CHTYPES_ALLOW_UNSIGNED=${JSON.stringify(v)}`).toBeUndefined();
          expect(withEnvironment({ allowUnsigned: true }).allowUnsigned).toBe(true);
          expect(withEnvironment({ allowUnsigned: false }).allowUnsigned).toBe(false);
        }
      } finally {
        restore();
      }
    }
  });

  it('reads the token and the target platform', () => {
    vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', 'tok');
    vi.stubEnv('CHTYPES_TARGET', 'linux-arm64');
    expect(withEnvironment({})).toMatchObject({ token: 'tok', platform: 'linux-arm64' });
  });

  it('an explicit option wins over its variable', () => {
    vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', 'from-env');
    vi.stubEnv('CHTYPES_TARGET', 'linux-arm64');
    const out = withEnvironment({ token: 'explicit', platform: 'darwin-arm64' });
    expect(out).toMatchObject({ token: 'explicit', platform: 'darwin-arm64' });
  });

  it('CHTYPES_TRUSTED_KEYS replaces the list, and each key id is sha256-first16hex of the raw key', () => {
    const release = RELEASE_KEYS[0];
    vi.stubEnv('CHTYPES_TRUSTED_KEYS', ` ${release.ed25519Hex.toUpperCase()} , `);
    const out = withEnvironment<FetchV1Options>({});
    expect(out.trustedKeys).toEqual([ed25519Entry(release)]);
    const derived = createHash('sha256').update(Buffer.from(release.ed25519Hex, 'hex')).digest('hex').slice(0, 16);
    expect(derived).toBe(release.keyid);
  });

  it('refuses a malformed key and an unknown platform as a UsageError', () => {
    vi.stubEnv('CHTYPES_TRUSTED_KEYS', 'not-hex');
    expect(() => withEnvironment({})).toThrow(UsageError);
    vi.stubEnv('CHTYPES_TRUSTED_KEYS', '');
    vi.stubEnv('CHTYPES_TARGET', 'windows-amd64');
    expect(() => withEnvironment({})).toThrow(UsageError);
  });
});

describe('withEnvironment on the ABI v2 dev channel (rule r6: no override)', () => {
  it('reads neither CHTYPES_TRUSTED_KEYS nor CHTYPES_ALLOW_UNSIGNED into options, and refuses no malformed key it ignores', () => {
    const restore = useDevChannelForTests();
    try {
      vi.stubEnv('CHTYPES_TRUSTED_KEYS', RELEASE_KEYS[0].ed25519Hex);
      vi.stubEnv('CHTYPES_ALLOW_UNSIGNED', '1');
      vi.stubEnv('CHTYPES_DOWNLOAD_TOKEN', 'tok');
      const out = withEnvironment<FetchV1Options>({});
      expect(out.trustedKeys).toBeUndefined();
      expect(out.allowUnsigned).toBeUndefined();
      // Everything else is read as on the v1 contract.
      expect(out.token).toBe('tok');
      vi.stubEnv('CHTYPES_TRUSTED_KEYS', 'not-hex');
      expect(() => withEnvironment({})).not.toThrow();
    } finally {
      restore();
    }
  });
});
