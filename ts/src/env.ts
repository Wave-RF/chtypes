/**
 * The fetch layer's environment (`docs/guides/fetch-v1.md` §2 and §4): the
 * variables that configure a fetch without code. `CHTYPES_ARTIFACTS_URL` and
 * `CHTYPES_CACHE` are read by the fetch layer itself; the rest are read here,
 * once, and an option the caller passed always wins over its variable.
 *
 *   CHTYPES_DOWNLOAD_TOKEN   `token`
 *   CHTYPES_TRUSTED_KEYS     `trustedKeys`: comma-separated raw ed25519 keys, 64 hex characters each; REPLACES the default list
 *   CHTYPES_ALLOW_UNSIGNED   `allowUnsigned`: exactly `1` (as in every binding)
 *   CHTYPES_TARGET           `platform`: one of the three platform keys
 *   CHTYPES_REGISTRY         retired: one warning, otherwise ignored
 *
 * This is a 2.0.0-dev SDK: its fetch contract (`./ocifetch/channel.ts`, rule
 * r6) honors no trust or unsigned override, so `CHTYPES_TRUSTED_KEYS` and
 * `CHTYPES_ALLOW_UNSIGNED` are not read into options here; the fetch layer
 * names each one it ignores, once and loudly. A test that selected the v1
 * contract reads them as v1 does.
 */

import { usageError } from './abi2/index.js';
import {
  ENV_ALLOW_UNSIGNED_NAME,
  ENV_BASES_NAME,
  ENV_CACHE_NAME,
  ENV_RETIRED,
  ENV_TARGET_NAME,
  ENV_TOKEN_NAME,
  ENV_TRUSTED_KEYS_NAME,
  PLATFORMS,
} from './ocifetch/constants.gen.js';
import { activeChannel, type FetchV1Options, isPlatformKey, isSmallOrderKey, keyIdOfRawKey, type TrustedKey } from './ocifetch/index.js';

const RAW_KEY = /^[0-9a-fA-F]{64}$/;
let warnedRetired = false;

function flag(name: string): boolean {
  const v = process.env[name];
  return v === '1';
}

/**
 * Raw 32-byte ed25519 public keys, each as 64 hex characters (the
 * `CHTYPES_TRUSTED_KEYS` spelling, and the `trustedKeys` option's, as in every
 * binding), as trust-list records whose key id is derived (`sha256-first16hex`).
 * A key that is not 64 hex characters, or that has small order, is a
 * `UsageError` naming `where`.
 */
export function trustedKeysOfHex(keys: readonly string[], where: string): TrustedKey[] {
  const list: TrustedKey[] = [];
  for (const k of keys) {
    if (typeof k !== 'string' || !RAW_KEY.test(k)) {
      throw usageError(`${where}: ${JSON.stringify(k)} is not a raw ed25519 public key (64 hex characters)`);
    }
    if (isSmallOrderKey(Buffer.from(k, 'hex'))) {
      throw usageError(`${where}: ${JSON.stringify(k)} is an ed25519 public key of small order: anyone can sign for it`);
    }
    list.push({ keyid: keyIdOfRawKey(k), ed25519Hex: k.toLowerCase() });
  }
  return list;
}

/** Fills each option the caller left unset from its environment variable. Pure over `process.env`, except the one retired-variable warning. */
export function withEnvironment<T extends FetchV1Options>(options: T): T {
  const out: { -readonly [K in keyof FetchV1Options]: FetchV1Options[K] } = { ...options };
  for (const name of ENV_RETIRED) {
    const v = process.env[name];
    if (v !== undefined && v !== '' && !warnedRetired) {
      warnedRetired = true;
      process.emitWarning(`${name} is retired and ignored; ${ENV_BASES_NAME} and ${ENV_CACHE_NAME} replace it`, { code: 'CHTYPES_ENV_RETIRED' });
    }
  }
  const token = process.env[ENV_TOKEN_NAME];
  if (out.token === undefined && token !== undefined && token !== '') out.token = token;
  // The trust and unsigned overrides: read only where the fetch contract honors them.
  const overridable = activeChannel().overridable;
  if (overridable && out.allowUnsigned === undefined && flag(ENV_ALLOW_UNSIGNED_NAME)) out.allowUnsigned = true;
  const keys = process.env[ENV_TRUSTED_KEYS_NAME];
  if (overridable && out.trustedKeys === undefined && keys !== undefined && keys.trim() !== '') {
    out.trustedKeys = trustedKeysOfHex(
      keys.split(',').map((x) => x.trim()).filter((x) => x !== ''),
      ENV_TRUSTED_KEYS_NAME,
    );
  }
  const target = process.env[ENV_TARGET_NAME];
  if (out.platform === undefined && target !== undefined && target !== '') {
    if (!isPlatformKey(target)) {
      throw usageError(`${ENV_TARGET_NAME}: ${JSON.stringify(target)} is not a platform; use one of ${PLATFORMS.map((p) => p.key).join(', ')}`);
    }
    out.platform = target;
  }
  return out as T;
}
