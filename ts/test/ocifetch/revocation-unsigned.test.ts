/**
 * Build-level revocation of a build the call takes unsigned
 * (`docs/guides/fetch-v1.md`, "Build-level revocation"): the check a signed
 * build gets, in the same place and at the same cost, by the build's two
 * digests alone, since no signature this call trusts says anything else of it.
 */

import { existsSync } from 'node:fs';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { TEXT_WARNING_UNSIGNED } from '../../src/ocifetch/constants.gen.js';
import { checkInstalled, ensure, resolveInstalled, verifyInstalled } from '../../src/ocifetch/ensure.js';
import { ArtifactRevokedError } from '../../src/ocifetch/errors.js';
import { type RevocationSubject, revokedText, verifyRevocation } from '../../src/ocifetch/revocation.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { resetRevocationMemoForTests, useProdV2ForTests } from '../support/active.js';
import { entryDir, FakeRegistry, install, newBuild, newSigner, noWait, PLATFORM, revocationOf } from '../support/trust-fixtures.js';

const trusted = newSigner();
const unknown = newSigner();
const BUILD = newBuild('26.8.1.1', '20260801.000001');
const NEWER = newBuild('26.8.2.1', '20260802.000001');
/** What the revocation says the build is: nothing the build's own, unsigned, document says. */
const SIGNED_AS = { abi: 7, abi_fingerprint: 'sha256:other', os: 'another-os', arch: 'another-arch', clickhouse_version: '26.8.9.9', build: '20260809.000009' };
const REVOKED = `chtypes: 26.8.9.9 ${PLATFORM} build 20260809.000009 (manifest ${BUILD.manifest.digest}) is revoked: `;

let tmp: string;
let cache: string;
let registry: FakeRegistry;
let restore: () => void;

beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  tmp = await mkdtemp(path.join(os.tmpdir(), 'revocation-unsigned-'));
  cache = path.join(tmp, 'v2');
  registry = await FakeRegistry.start();
  registry.publish('26.8', BUILD);
});

afterEach(async () => {
  restore();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

const unsigned = (extra: FetchV1Options = {}): FetchV1Options => ({
  bases: [registry.base],
  cacheDir: tmp,
  systemDirs: [],
  trustedKeys: [trusted.key],
  platform: PLATFORM,
  clock: noWait,
  allowUnsigned: true,
  ...extra,
});

async function refusal(call: Promise<unknown>): Promise<ArtifactRevokedError> {
  const err = await call.then(
    () => undefined,
    (e: unknown) => e,
  );
  if (!(err instanceof ArtifactRevokedError)) throw new Error(`not refused as revoked: ${String(err)}`);
  return err;
}

describe('a fetch of an unsigned build', () => {
  const LISTING = `referrers/${BUILD.manifest.digest}`;
  const LAYER = `blobs/${BUILD.layer.digest}`;

  it('is refused by its revocation before the layer is requested, from the one listing the signature lookup read, in the revocation\'s own words', async () => {
    registry.sign(BUILD, unknown);
    registry.revoke(BUILD, trusted, SIGNED_AS);
    const err = await refusal(ensure('26.8', unsigned()));
    expect(err.message.startsWith(REVOKED), err.message).toBe(true);
    expect(err.revocation).toMatchObject({ signed: true, manifest: BUILD.manifest.digest, advisories: [{ build: '20260809.000009' }] });
    expect(registry.count(LISTING)).toBe(1);
    expect(registry.count(LAYER)).toBe(0);
    expect(existsSync(entryDir(cache, BUILD))).toBe(false);
  });

  it('is refused even where a newer build is installed', async () => {
    registry.sign(BUILD, unknown);
    registry.revoke(BUILD, trusted, SIGNED_AS);
    await install(cache, NEWER, { signedBy: trusted });
    await refusal(ensure('26.8', unsigned()));
  });

  it('goes on past it under the override, with one warning of each kind, and keeps it beside the build', async () => {
    registry.sign(BUILD, unknown);
    const { bundle } = registry.revoke(BUILD, trusted, SIGNED_AS);
    const got = await ensure('26.8', unsigned({ allowRevoked: true }));
    expect(got.warnings).toHaveLength(2);
    expect(got.warnings[0]).toBe(TEXT_WARNING_UNSIGNED);
    expect(got.warnings[1]).toContain('allowing a revoked build: 26.8.9.9');
    expect((await readFile(path.join(got.dir, 'revocation.json'))).equals(bundle.bytes)).toBe(true);
    expect((await refusal(ensure('26.8', unsigned({ offline: true })))).message.startsWith(REVOKED)).toBe(true);
  });

  it('whose listing names no signature has an unread status: one warning, or a refusal in strict mode with no layer requested', async () => {
    const strict = await ensure('26.8', unsigned({ requireRevocationCheck: true })).then(
      () => '',
      (e: unknown) => String(e),
    );
    expect(strict).toContain('revocation status not checked');
    expect(registry.count(LAYER)).toBe(0);
    const got = await ensure('26.8', unsigned());
    expect(got.warnings).toHaveLength(2);
    expect(got.warnings[0]).toBe(TEXT_WARNING_UNSIGNED);
    expect(got.warnings[1]).toContain(`revocation status not checked for manifest ${BUILD.manifest.digest}`);
  });
});

describe('an installed build this call does not trust', () => {
  for (const [name, signedBy] of [
    ['no signer', undefined],
    ['a signer the call does not trust', unknown],
  ] as const) {
    it(`(${name}) is refused by a stored revocation its own record disagrees with: offline, on open, and in verify`, async () => {
      const dir = await install(cache, BUILD, { signedBy, revocation: revocationOf(BUILD, trusted, SIGNED_AS) });
      expect((await refusal(ensure('26.8', unsigned({ offline: true })))).message.startsWith(REVOKED)).toBe(true);
      const found = (await resolveInstalled('26.8', PLATFORM, unsigned()))!;
      expect((await checkInstalled(found, unsigned())).error).toBeInstanceOf(ArtifactRevokedError);
      // verify reports the record as it stands, and asks the trust list, not the record, whether the build is signed.
      const [reported] = await verifyInstalled(unsigned());
      expect({ dir: reported?.dir, detail: `chtypes: ${reported?.detail}`.slice(0, REVOKED.length) }).toEqual({ dir, detail: REVOKED });
    });
  }

  it('is refused by a revocation the registry lists', async () => {
    registry.sign(BUILD, unknown);
    const { bundle } = registry.revoke(BUILD, trusted, SIGNED_AS);
    const dir = await install(cache, BUILD);
    expect((await refusal(ensure('26.8', unsigned()))).message.startsWith(REVOKED)).toBe(true);
    expect(registry.count(`blobs/${BUILD.layer.digest}`)).toBe(0);
    // Stored in the entry, so a call that asks nothing refuses it too.
    expect((await readFile(path.join(dir, 'revocation.json'))).equals(bundle.bytes)).toBe(true);
    resetRevocationMemoForTests();
    expect((await refusal(ensure('26.8', unsigned({ offline: true })))).message.startsWith(REVOKED)).toBe(true);
  });

  it('that the call does trust is still compared whole: such a revocation is ignored', async () => {
    await install(cache, BUILD, { signedBy: trusted, revocation: revocationOf(BUILD, trusted, SIGNED_AS) });
    const got = await ensure('26.8', unsigned({ offline: true }));
    expect(got.warnings).toHaveLength(1);
    expect(got.warnings[0]).toContain('does not verify and is ignored');
    expect((await verifyInstalled(unsigned()))[0]).toMatchObject({ ok: true, detail: '' });
  });
});

describe('two calls of one process that judge one installed build differently', () => {
  // The entry's signer is trusted by the first call's list and not by the second's, and both trust the revocation's.
  const signedCall = (): FetchV1Options => unsigned({ trustedKeys: [trusted.key, unknown.key] });
  const outcome = async (options: FetchV1Options): Promise<string> => {
    const found = (await resolveInstalled('26.8', PLATFORM, options))!;
    const { error } = await checkInstalled(found, options);
    return error === undefined ? 'used' : error instanceof ArtifactRevokedError ? 'revoked' : String(error);
  };

  it.each([
    { first: 'signed', want: ['used', 'revoked', 'used', 'revoked'] },
    { first: 'unsigned', want: ['revoked', 'used', 'revoked', 'used'] },
  ])('each get their own answer, asked for once each ($first first)', async ({ first, want }) => {
    registry.sign(BUILD, unknown);
    registry.revoke(BUILD, trusted, SIGNED_AS);
    const dir = await install(cache, BUILD, { signedBy: unknown });
    const calls = first === 'signed' ? [signedCall(), unsigned()] : [unsigned(), signedCall()];
    const got: string[] = [];
    for (const options of [...calls, ...calls]) {
      got.push(await outcome(options));
      // The refusal stores its revocation in the entry; without it, only the kept answers are left to tell the calls apart.
      await rm(path.join(dir, 'revocation.json'), { force: true });
    }
    expect(got).toEqual(want);
    expect(registry.count(`referrers/${BUILD.manifest.digest}`)).toBe(2);
  });
});

describe('the revocation of an unsigned build', () => {
  const sub: RevocationSubject = {
    unsigned: true,
    manifest: BUILD.manifest.digest,
    layer: BUILD.layer.digest,
    predicate: {},
    version: '',
    platform: PLATFORM,
    build: '',
    request: '26.8',
    dir: '',
    writable: false,
  };
  const read = (members: Readonly<Record<string, unknown>>, signer = trusted, of = BUILD): ReturnType<typeof verifyRevocation> =>
    verifyRevocation(revocationOf(of, signer, members), [trusted.key], sub);

  it('names the build itself, made safe to print', () => {
    const got = read({ clickhouse_version: '26.8\u001b[31m.1', build: 'b\nuild' });
    if (!('revocation' in got)) throw new Error(got.reason);
    const said = [got.version, got.revocation.advisories[0]!.build, revokedText(sub, got)];
    // biome-ignore lint/suspicious/noControlCharactersInRegex: control characters are what must not be there
    for (const text of said) expect(text).not.toMatch(/[\u0000-\u001f\u007f]/);
    expect(said[2]).toContain(`${said[0]} ${PLATFORM} build ${said[1]} (manifest `);
  });

  it('must still be signed, be of these two digests, and have members of the right kinds', () => {
    expect(read({})).toHaveProperty('revocation');
    const wrong: [string, ReturnType<typeof verifyRevocation>][] = [
      ['another signer', read({}, unknown)],
      ['another layer', read({ manifest: BUILD.manifest.digest }, trusted, NEWER)],
      ['another manifest', read({ manifest: NEWER.manifest.digest })],
      ['an advisory with no id', read({ advisory: { url: 'https://example.com/advisory' } })],
      ...['2', 2.5, null].map((abi): [string, ReturnType<typeof verifyRevocation>] => [`abi ${JSON.stringify(abi)}`, read({ abi })]),
      ...['abi_fingerprint', 'os', 'arch', 'clickhouse_version', 'build'].map((f): [string, ReturnType<typeof verifyRevocation>] => [f, read({ [f]: 1 })]),
    ];
    for (const [what, got] of wrong) expect(got, what).toHaveProperty('reason');
  });
});
