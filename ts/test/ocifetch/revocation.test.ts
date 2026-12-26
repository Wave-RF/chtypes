/**
 * Build-level revocation (`docs/guides/fetch-v1.md`, "Build-level revocation";
 * public issue #625): the parts the conformance cases cannot reach. The 410 table
 * every binding reads, the v1 contract doing nothing, the override being dropped
 * for a lock and an update, and and the installed-build
 * check's 5 s deadline (shortened here).
 */

import { readFileSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { resetRevocationMemoForTests, setRevocationCheckDeadlineForTests, useFetchV1ForTests, useProdV2TrustingForTests } from '../support/active.js';
import { ANY_KEY } from '../support/keys.js';
import { newBuild, writeEntry } from '../support/trust-fixtures.js';
import { ERROR_EXIT_CODES, REVOCATION_CHECK_S } from '../../src/ocifetch/constants.gen.js';
import { activeChannel } from '../../src/ocifetch/channel.js';
import { checkInstalled, prepareCall, revocationContext } from '../../src/ocifetch/ensure.js';
import { ArtifactRevokedError, SourceRetiredError, SourceUnreachableError } from '../../src/ocifetch/errors.js';
import { goneError } from '../../src/ocifetch/retired.js';
import type { Clock, FetchV1Options, Resolved } from '../../src/ocifetch/types.js';

interface TableRow {
  readonly name: string;
  readonly body_text?: string;
  readonly body_hex?: string;
  readonly code: string;
  readonly revoked?: null | {
    readonly text: string;
    readonly advisories: readonly {
      readonly id: string;
      readonly url: string;
      readonly class: string;
      readonly summary: string;
      readonly build: string;
      readonly superseded_by: string;
    }[];
  };
}

const table = JSON.parse(readFileSync(new URL('../../../tests/fixtures/revoked-410/cases.json', import.meta.url), 'utf8')) as {
  cases: TableRow[];
};

const URL_410 = 'https://registry.example/v2/chtypes/v2/manifests/26.9.8.3';

function bodyOf(row: TableRow): Buffer {
  return row.body_text !== undefined ? Buffer.from(row.body_text, 'utf8') : Buffer.from(row.body_hex ?? '', 'hex');
}

describe('goneError: the shared table (tests/fixtures/revoked-410/cases.json)', () => {
  let restore: () => void;
  beforeEach(() => {
    restore = useProdV2TrustingForTests(ANY_KEY);
  });
  afterEach(() => restore());

  it('has rows', () => {
    expect(table.cases.length).toBeGreaterThan(0);
    expect(table.cases.some((c) => c.revoked != null)).toBe(true);
  });

  for (const row of table.cases) {
    it(row.name, () => {
      const err = goneError(URL_410, 410, bodyOf(row), true);
      expect(err.code).toBe(row.code);
      if (row.revoked == null) {
        expect(err).toBeInstanceOf(SourceRetiredError);
        return;
      }
      expect(err).toBeInstanceOf(ArtifactRevokedError);
      expect(err.message).toBe(`chtypes: ${URL_410} answered 410 Gone: ${row.revoked.text}`);
      const rev = (err as ArtifactRevokedError).revocation;
      expect(rev.signed).toBe(false);
      expect(rev.manifest).toBe('');
      expect(rev.advisories.map((a) => ({ id: a.id, url: a.url, class: a.class, summary: a.summary, build: a.build, superseded_by: a.supersededBy }))).toEqual(
        row.revoked.advisories,
      );
    });
  }

  it('is a retired repository for every row under the v1 contract, which has no revocation', () => {
    for (const row of table.cases) {
      const err = goneError(URL_410, 410, bodyOf(row), false);
      expect(err).toBeInstanceOf(SourceRetiredError);
      expect(err.code).toBe('CHTYPES_SOURCE_RETIRED');
    }
  });
});

describe('the exit status', () => {
  it('is 11 for a revoked build', () => {
    expect(ERROR_EXIT_CODES['CHTYPES_ARTIFACT_REVOKED']).toBe(11);
  });
});

describe('the override', () => {
  const ctx = async (options: FetchV1Options): Promise<ReturnType<typeof revocationContext>> => revocationContext(await prepareCall(options));

  it('is dropped for a lock and an update, and kept alone', async () => {
    const restore = useProdV2TrustingForTests(ANY_KEY);
    try {
      expect((await ctx({ allowRevoked: true, lockWrite: true })).allowRevoked).toBe(false);
      expect((await ctx({ allowRevoked: true, update: true })).allowRevoked).toBe(false);
      expect((await ctx({ allowRevoked: true })).allowRevoked).toBe(true);
      expect((await ctx({})).allowRevoked).toBe(false);
      expect((await ctx({ requireRevocationCheck: true })).requireRevocationCheck).toBe(true);
    } finally {
      restore();
    }
  });
});

const BUILD = newBuild('26.9.1.1', '20261001.000001');

/** `BUILD` installed under `dir`, with a signer the contract under test trusts, as the lookup of an open answers it. */
async function installed(dir: string): Promise<Resolved> {
  const signedBy = activeChannel().keys[0]!.keyid;
  await writeEntry(dir, BUILD, { record: { signedBy } });
  return {
    abiGeneration: 2,
    platform: BUILD.platform,
    request: '26.9',
    version: BUILD.version,
    build: BUILD.build,
    libraryPath: '',
    dir,
    digests: { manifest: BUILD.manifest.digest, layer: BUILD.layer.digest, bundle: '' },
    predicate: BUILD.predicate,
    signedBy,
    source: 'cache',
    alreadyInstalled: true,
    warnings: [],
  };
}

const clock: Clock = { now: () => Date.now(), sleep: async () => {} };

/** A registry that accepts every request and never answers it, and an installed build. */
async function withStalledRegistry(run: (base: string, requests: string[], build: Resolved) => Promise<void>): Promise<void> {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'revocation-'));
  const requests: string[] = [];
  const server = http.createServer((req) => {
    requests.push(req.url ?? '');
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  try {
    const { port } = server.address() as AddressInfo;
    await run(`http://127.0.0.1:${port}/chtypes/v2`, requests, await installed(path.join(tmp, 'entry')));
  } finally {
    await rm(tmp, { recursive: true, force: true });
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

describe('the installed-build check', () => {
  let restore: () => void;
  beforeEach(() => {
    restore = useProdV2TrustingForTests(ANY_KEY);
    resetRevocationMemoForTests();
    setRevocationCheckDeadlineForTests(0.3);
  });
  afterEach(() => {
    setRevocationCheckDeadlineForTests(undefined);
    resetRevocationMemoForTests();
    restore();
  });

  it('has the guide\'s 5 s deadline', () => {
    expect(REVOCATION_CHECK_S).toBe(5);
  });

  it('passes its deadline as a warning of every call, and for a while asks nothing more of those bases', async () => {
    await withStalledRegistry(async (base, requests, build) => {
      const options = { bases: [base], clock };
      const cause = async (): Promise<string> => {
        const { warnings, error } = await checkInstalled(build, options);
        expect(error).toBeUndefined();
        expect(warnings).toHaveLength(1);
        const before = `chtypes: revocation status not checked for manifest ${BUILD.manifest.digest} (bases: ${base}): `;
        expect(warnings[0]!.slice(0, before.length)).toBe(before);
        return warnings[0]!.slice(before.length);
      };
      expect(await cause()).toMatch(/^the check passed its 0\.3s deadline: /);
      for (let i = 0; i < 2; i++) expect(await cause()).toBe('the last check over these bases passed its 0.3s deadline, and for 30s after it they are not asked again');
      expect(requests).toHaveLength(1);
    });
  });

  it("is the transport's error in strict mode, which asks however the last check ended", async () => {
    await withStalledRegistry(async (base, requests, build) => {
      const options = { bases: [base], clock };
      expect((await checkInstalled(build, options)).error).toBeUndefined();
      expect(requests.length).toBe(1);

      const strict = await checkInstalled(build, { ...options, requireRevocationCheck: true });
      expect(strict.error).toBeInstanceOf(SourceUnreachableError);
      expect(strict.error?.code).toBe('CHTYPES_SOURCE_UNREACHABLE');
      expect(strict.error?.message).toContain('revocation status not checked for manifest');
      expect(requests.length).toBe(2);
    });
  });

  it('makes no request offline', async () => {
    await withStalledRegistry(async (base, requests, build) => {
      const checked = await checkInstalled(build, { bases: [base], clock, offline: true });
      expect(checked).toEqual({ warnings: [], error: undefined });
      expect(requests).toEqual([]);
    });
  });
});

describe('the v1 contract', () => {
  it('does nothing', async () => {
    const restore = useFetchV1ForTests();
    try {
      await withStalledRegistry(async (base, requests, build) => {
        const checked = await checkInstalled(build, { bases: [base], clock });
        expect(checked).toEqual({ warnings: [], error: undefined });
        expect(requests).toEqual([]);
      });
    } finally {
      restore();
    }
  });
});
