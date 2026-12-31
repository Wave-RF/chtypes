/**
 * The fetch contract of a build of this version. The version decides which one
 * is right, so the same test holds in a development version (x.y.z-dev.N) and in
 * a released one (x.y.z), fails in a released version that still speaks the dev
 * channel, and fails on any other version. Go's
 * `go/internal/ocifetch/defaultchannel_test.go` is the same test.
 */

import { readFileSync } from 'node:fs';
import { afterEach, expect, it, vi } from 'vitest';
import { activeChannel } from '../../src/ocifetch/channel.js';
import { DEV_V2_KEYS, PROD_V2_KEYS } from '../../src/ocifetch/constants.gen.js';
import { effectiveFetchOptions } from '../../src/ocifetch/ensure.js';
import type { TrustedKey } from '../../src/ocifetch/types.js';
import { useDevChannelForTests, useProdV2ForTests } from '../support/active.js';

afterEach(() => {
  vi.unstubAllEnvs();
});

it('the default channel is the one of this version', () => {
  const { version } = JSON.parse(readFileSync(new URL('../../package.json', import.meta.url), 'utf8')) as { version: string };
  const found = /^\d+\.\d+\.\d+(-dev\.\d+)?$/.exec(version);
  expect(found, `${version} is neither a released nor a development version`).not.toBeNull();
  const dev = found?.[1] !== undefined;
  // Under vitest test/support/active.ts stands in for this module (vitest.config.ts), so the shipped one is read as text.
  const shipped = readFileSync(new URL('../../src/ocifetch/active.ts', import.meta.url), 'utf8');
  const returned = [...shipped.matchAll(/\breturn\b\s*([^;]*);/g)].map((m) => m[1]);
  expect(returned, `what src/ocifetch/active.ts returns in version ${version}`).toEqual([dev ? 'DEV_CHANNEL' : 'PROD_V2_CHANNEL']);

  const own: readonly TrustedKey[] = dev ? DEV_V2_KEYS : PROD_V2_KEYS;
  const other: readonly TrustedKey[] = dev ? PROD_V2_KEYS : DEV_V2_KEYS;
  expect(own.length, `keys of the channel version ${version} fetches from`).toBeGreaterThan(0);
  for (const k of ['CHTYPES_ARTIFACTS_URL', 'CHTYPES_TRUSTED_KEYS', 'CHTYPES_ALLOW_UNSIGNED']) vi.stubEnv(k, '');
  const restore = dev ? useDevChannelForTests() : useProdV2ForTests();
  try {
    const c = activeChannel();
    expect([c.name, c.overridable, c.pinnable, c.ownFingerprint !== '']).toEqual(dev ? ['v2-dev', false, false, true] : ['v2', true, true, false]);
    const { bases, trustedKeys } = effectiveFetchOptions({});
    expect(bases).toEqual([dev ? 'https://registry-staging.wavehouse.dev/chtypes/v2-dev' : 'https://registry.wavehouse.dev/chtypes/v2']);
    expect(trustedKeys).toEqual(own);
    for (const key of trustedKeys) expect(key.algorithm).toBe(c.signatureAlgorithm);
    for (const key of other) expect(trustedKeys.map((k) => k.publicKeyHex)).not.toContain(key.publicKeyHex);
  } finally {
    restore();
  }
});
