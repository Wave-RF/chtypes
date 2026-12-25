/**
 * A `file://` registry stays in its folder (`docs/guides/fetch-v1.md` §3): no
 * file is read through a link that leads out of it, and one that would be ends
 * the call at every step of it. The folder is a copy of what this file's own
 * registry serves on loopback.
 */

import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, readFile, rename, rm, symlink, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PREDICATE_TYPE_GOLDENS } from '../../src/ocifetch/constants.gen.js';
import { ensure, fetchSigned, listTags } from '../../src/ocifetch/ensure.js';
import type { FetchV1Options } from '../../src/ocifetch/types.js';
import { resetRevocationMemoForTests, useProdV2ForTests } from '../support/active.js';
import { FakeRegistry, newBuild, newSigner, noWait, PLATFORM } from '../support/trust-fixtures.js';

const trusted = newSigner();
const unknown = newSigner();
const HERE = newBuild('26.8.1.1', '20260801.000001');
const THERE = newBuild('26.8.1.1', '20260801.000001', { platform: 'linux-arm64' });
const GOLDENS = '{"doc":1}';
let tmp: string;
let folder: string;
let registry: FakeRegistry;
let restore: () => void;

const options = (extra: FetchV1Options = {}): FetchV1Options => ({
  bases: [`file://${folder}`, registry.base],
  cacheDir: path.join(tmp, 'cache'),
  systemDirs: [],
  trustedKeys: [trusted.key],
  platform: PLATFORM,
  clock: noWait,
  lockPath: path.join(tmp, 'chtypes.lock'),
  ...extra,
});
const goldens = (base: string, extra: FetchV1Options = {}): Promise<unknown> => fetchSigned(base, HERE.manifest.digest, PREDICATE_TYPE_GOLDENS, options(extra));

/** Writes what a lock's write and a goldens fetch read into `folder`; `asked` is the names of what they asked for, in order. */
let asked: string[];
beforeEach(async () => {
  restore = useProdV2ForTests();
  resetRevocationMemoForTests();
  for (const name of ['HTTP_PROXY', 'http_proxy', 'NO_PROXY', 'no_proxy']) vi.stubEnv(name, undefined);
  tmp = await mkdtemp(path.join(os.tmpdir(), 'folder-'));
  folder = path.join(tmp, 'v1');
  registry = await FakeRegistry.start();
  registry.publish('26.8', HERE, THERE);
  registry.sign(HERE, trusted);
  registry.revoke(HERE, unknown); // passed over, once it was read
  registry.sign(THERE, trusted);
  registry.goldens(HERE, GOLDENS, [{ signer: trusted }]);
  await ensure('26.8', options({ bases: [registry.base], lockWrite: true }));
  await goldens(registry.base);
  asked = [...new Set(registry.requests)];
  for (const name of asked) {
    const file = path.join(folder, name);
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, Buffer.from(await (await fetch(`${registry.base.replace('/chtypes', '/v2/chtypes')}/${name}`)).arrayBuffer()));
  }
  await rm(path.join(tmp, 'cache'), { recursive: true });
  await rm(path.join(tmp, 'chtypes.lock'));
  registry.requests.length = 0;
  resetRevocationMemoForTests();
});
afterEach(async () => {
  restore();
  vi.unstubAllEnvs();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

const REFUSED = { code: 'CHTYPES_SOURCE_INCOMPATIBLE', message: expect.stringMatching(/ is a link that leads out of its registry's folder$/) as string };

/** Moves `name` of the folder beside it, and leaves a link to it there. */
async function moveOut(name: string): Promise<void> {
  const beside = path.join(tmp, 'v1-other', name);
  await mkdir(path.dirname(beside), { recursive: true });
  await rename(path.join(folder, name), beside);
  await symlink(beside, path.join(folder, name));
}

describe('a link out of the folder of a file:// base', () => {
  it('ends the call at every file that a fetch, a written lock and a goldens document read, and no other base is asked', async () => {
    for (const name of asked) {
      await moveOut(name);
      for (const allowUnsigned of [false, true]) {
        const results = await Promise.allSettled([ensure('26.8', options({ lockWrite: true, allowUnsigned })), goldens(`file://${folder}`, { allowUnsigned })]);
        const refused = results.filter((r) => r.status === 'rejected');
        expect(refused.length, name).toBeGreaterThan(0); // each file is read by one of the two calls at least
        for (const r of refused) expect(r.reason, name).toMatchObject(REFUSED);
        await rm(path.join(tmp, 'cache'), { recursive: true, force: true });
        await rm(path.join(tmp, 'chtypes.lock'), { force: true });
        resetRevocationMemoForTests();
      }
      await rm(path.join(folder, name));
      await rename(path.join(tmp, 'v1-other', name), path.join(folder, name));
    }
    expect(asked.length).toBeGreaterThan(12);
    expect(registry.requests).toEqual([]);
  });

  it('is one of a folder on the way too', async () => {
    await moveOut('manifests');
    await expect(ensure('26.8', options())).rejects.toMatchObject(REFUSED);
    await expect(goldens(`file://${folder}`)).rejects.toMatchObject(REFUSED);
    expect(registry.requests).toEqual([]);
  });

  it('writes no lock without the other platform', async () => {
    await moveOut(`manifests/${THERE.manifest.digest}`);
    await expect(ensure('26.8', options({ lockWrite: true }))).rejects.toMatchObject(REFUSED);
    expect(existsSync(path.join(tmp, 'chtypes.lock'))).toBe(false);
  });
});

describe('a file:// base', () => {
  it('may lie behind a link and hold links within itself', async () => {
    await symlink(folder, path.join(tmp, 'link'));
    await rename(path.join(folder, 'manifests', '26.8'), path.join(folder, 'blobs', 'index'));
    await symlink(path.join('..', 'blobs', 'index'), path.join(folder, 'manifests', '26.8'));
    const got = await ensure('26.8', options({ bases: [`file://${tmp}/link`] }));
    expect((await readFile(got.libraryPath)).toString()).toBe(HERE.library.toString());
  });

  it('has no file where a link leads to nothing, and the next base is asked', async () => {
    await rm(path.join(folder, 'manifests', '26.8'));
    await symlink(path.join(tmp, 'nothing'), path.join(folder, 'manifests', '26.8'));
    await mkdir(path.join(folder, 'tags'));
    await symlink(path.join(tmp, 'nothing'), path.join(folder, 'tags', 'list'));
    expect((await ensure('26.8', options())).version).toBe(HERE.version);
    expect(registry.count('manifests/26.8')).toBe(1);
    await expect(listTags(options({ bases: [`file://${folder}`] }))).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_UNPUBLISHED' });
  });
});
