/**
 * The fetch layer's environment (`docs/guides/fetch-v1.md` §2 and §4): the
 * variables that configure a fetch without code. `CHTYPES_ARTIFACTS_URL` and
 * `CHTYPES_CACHE` are read by the fetch layer itself; the rest are read here,
 * once, and an option the caller passed always wins over its variable.
 *
 *   CHTYPES_DOWNLOAD_TOKEN   `token`
 *   CHTYPES_TRUSTED_KEYS     `trustedKeys`: comma-separated keys, each as the option's; REPLACES the default list. The v1 contract alone reads it
 *   CHTYPES_ALLOW_UNSIGNED   not read, on any channel: only the `allowUnsigned` option and `--allow-unsigned` allow an unsigned artifact
 *   CHTYPES_TARGET           `platform`: one of the three platform keys
 *   CHTYPES_REGISTRY         retired: one warning, otherwise ignored
 *
 * The fetch layer names each variable the active contract
 * (`./ocifetch/channel.ts`) ignores, once and loudly: `CHTYPES_ALLOW_UNSIGNED`
 * on every channel, and `CHTYPES_TRUSTED_KEYS` on both of generation 2.
 */

import { usageError, usageErrorAsWritten } from './abi2/index.js';
import {
  ENV_BASES_NAME,
  ENV_CACHE_NAME,
  ENV_RETIRED,
  ENV_TARGET_NAME,
  ENV_TOKEN_NAME,
  ENV_TRUSTED_KEYS_NAME,
  PLATFORMS,
} from './ocifetch/constants.gen.js';
import { activeChannel, type FetchV1Options, isPlatformKey, TrustConfigurationError, type TrustedKey, trustListOf } from './ocifetch/index.js';

let warnedRetired = false;

/**
 * The trust list a caller's strings spell (`trustListOf`): each a public key as
 * hex digits, `[<algorithm>:]<hex>`, its key id derived (`sha256-first16hex`).
 * One that is no key this channel can trust is a `UsageError` naming `where`
 * and the entry's place, never the entry.
 */
export function trustedKeysOfHex(keys: readonly string[], where: string): readonly TrustedKey[] {
  try {
    return trustListOf(keys, where);
  } catch (err) {
    if (err instanceof TrustConfigurationError) throw usageErrorAsWritten(err.message);
    throw err;
  }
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
  // The trust list: read only where the fetch contract takes it from the environment.
  const keys = process.env[ENV_TRUSTED_KEYS_NAME];
  if (activeChannel().trustVariable && out.trustedKeys === undefined && keys !== undefined && keys.trim() !== '') {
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
