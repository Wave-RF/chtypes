/**
 * The v1 fetch layer's public surface: the seam (`docs/guides/fetch-v1.md`
 * §9) and the types a caller needs to use it. Nothing outside this module
 * imports from `./oci.js`, `./dsse.js`, `./http.js`, `./unpack.js`,
 * `./layout.js` or `./lock.js` directly — the FFI/loader lane (not yet
 * built) wires `resolve_installed` and `ensure` in through here once it
 * lands.
 */

export {
  activeChannel,
  type Channel,
  channelName,
  DEV_CACHE_DIR,
  DEV_CHANNEL_BASE,
  DEV_KEY_ID,
  ENV_OFFLINE_NAME,
  offlineMode,
  PINNING_REFUSED,
  PinningRefusedError,
  pinningRequested,
  refusePinning,
} from './channel.js';
export { helpNotice } from './help.js';
export { cacheRoot, isFilesystemError } from './layout.js';
export {
  checkInstalled,
  ensure,
  fetchSigned,
  listInstalled,
  listTags,
  missingNotes,
  prepareCall,
  probeCache,
  resolveInstalled,
  satisfiesRequest,
  searchDirs,
  verifyInstalled,
  withNotes,
} from './ensure.js';
export type { FetchSignedResult, InstalledCheck } from './ensure.js';
export { hold, type HoldState, removedWhileHeld } from './hold.js';
export { SpellingRefusedError } from './oci.js';
export { isLine, lineOf, prune, type PruneOptions, type Superseded } from './prune.js';
export { type Resolution, resolveBuilds, type ResolveBuildsResult } from './resolve.js';
export {
  ArtifactCorruptError,
  ArtifactMissingError,
  ArtifactPinnedError,
  ArtifactRevokedError,
  ArtifactUnpublishedError,
  ArtifactUntrustedError,
  CacheUnusableError,
  ChtypesError,
  CODE_ARTIFACT_CORRUPT,
  CODE_ARTIFACT_INCOMPATIBLE,
  CODE_ARTIFACT_MISSING,
  CODE_ARTIFACT_PINNED,
  CODE_ARTIFACT_REVOKED,
  CODE_ARTIFACT_UNPUBLISHED,
  CODE_ARTIFACT_UNTRUSTED,
  CODE_CACHE_UNUSABLE,
  CODE_SOURCE_FORBIDDEN,
  CODE_SOURCE_INCOMPATIBLE,
  CODE_SOURCE_RETIRED,
  CODE_SOURCE_UNAUTHORIZED,
  CODE_SOURCE_UNREACHABLE,
  exitStatusOf,
  FetchV1Error,
  SourceForbiddenError,
  SourceIncompatibleError,
  SourceRetiredError,
  SourceUnauthorizedError,
  SourceUnreachableError,
  TrustConfigurationError,
} from './errors.js';
export type { Advisory, CacheFault, ErrorCode, FetchV1ErrorCode, RefusalFields, Revocation } from './errors.js';
export type {
  ArtifactPredicate,
  Clock,
  FetchV1Options,
  PlatformKey,
  Resolved,
  ResolvedDigests,
  TrustedKey,
  VerifyResult,
} from './types.js';
export { readTrustedKeysFile, trustListOf } from './trust.js';
export { hostPlatformKey, isPlatformKey, realClock } from './types.js';
