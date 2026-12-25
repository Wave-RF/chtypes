/**
 * The config blob that stands in for the signed predicate under allow-unsigned:
 * every refusal text pinned character for character (the conformance corpus
 * matches by substring, so only a full-literal comparison catches a suffix or
 * a different value format), the value-printing rule, and the transport
 * failures that must reach the caller as themselves, never as a fallback.
 */

import { createHash } from 'node:crypto';
import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import { describe, expect, it } from 'vitest';
import { activeChannel } from '../../src/ocifetch/channel.js';
import { MEDIA_TYPE_EMPTY_CONFIG } from '../../src/ocifetch/constants.gen.js';
import { ArtifactCorruptError, SourceRetiredError, SourceUnreachableError } from '../../src/ocifetch/errors.js';
import type { Clock } from '../../src/ocifetch/types.js';
import {
  checkSignedPredicateFields,
  checkUnsignedConfigBytes,
  pinDisagreement,
  readUnsignedConfig,
} from '../../src/ocifetch/unsignedconfig.js';
import { printServerValue } from '../../src/ocifetch/printed.js';

const ABI = activeChannel().abi;

function config(edit: (c: Record<string, unknown>) => void = () => {}): Buffer {
  const c: Record<string, unknown> = {
    abi: ABI,
    clickhouse_version: '26.9.1.8',
    os: 'linux',
    arch: 'arm64',
    build: '20260901.000008',
    library: 'libchtypes.so',
    library_sha256: 'a'.repeat(64),
    library_bytes: 12,
  };
  edit(c);
  return Buffer.from(JSON.stringify(c), 'utf8');
}

function refusal(bytes: Buffer, request = '26.9.1.8'): string {
  try {
    checkUnsignedConfigBytes(bytes, 'linux-arm64', request);
  } catch (err) {
    expect(err).toBeInstanceOf(ArtifactCorruptError);
    return (err as Error).message;
  }
  throw new Error('expected a refusal');
}

describe('config blob refusal texts', () => {
  it('accepts a config that matches', () => {
    const p = checkUnsignedConfigBytes(config(), 'linux-arm64', '26.9.1');
    expect(p.build).toBe('20260901.000008');
    expect(p.library_bytes).toBe(12);
  });

  it('pins every text', () => {
    expect(refusal(Buffer.from('not json\n'))).toBe('config blob is not valid JSON: syntax error');
    expect(refusal(Buffer.from('[{"abi":2}]'))).toBe('config blob is not a JSON object');
    expect(refusal(Buffer.from('null'))).toBe('config blob is not a JSON object');
    expect(refusal(Buffer.from('{"build":"a","build":"b"}'))).toBe('config blob is not valid JSON: duplicate key');
    expect(refusal(config((c) => (c['abi'] = ABI + 1)))).toBe(`config blob abi=${ABI + 1}, want ${ABI}`);
    expect(refusal(config((c) => delete c['abi']))).toBe('config blob abi is not an integer');
    expect(refusal(config((c) => (c['os'] = 'darwin')))).toBe('config blob platform darwin-arm64 disagreed with requested linux-arm64');
    expect(refusal(config((c) => delete c['arch']))).toBe('config blob platform linux-null disagreed with requested linux-arm64');
    expect(refusal(config((c) => (c['clickhouse_version'] = '26.7.1.1')))).toBe(
      'config blob version 26.7.1.1 does not lie within requested 26.9.1.8',
    );
    expect(refusal(config((c) => (c['clickhouse_version'] = 5)))).toBe('config blob version 5 does not lie within requested 26.9.1.8');
    expect(refusal(config((c) => delete c['build']))).toBe('config blob missing string field build');
    expect(refusal(config((c) => delete c['library']))).toBe('config blob missing string field library');
    expect(refusal(config((c) => (c['library_sha256'] = 7)))).toBe('config blob missing string field library_sha256');
    expect(refusal(config((c) => delete c['library_bytes']))).toBe('config blob missing integer field library_bytes');
    expect(refusal(config((c) => (c['build'] = '')))).toBe('config blob missing string field build');
    expect(refusal(config((c) => (c['library'] = '')))).toBe('config blob missing string field library');
    expect(refusal(config((c) => (c['library_sha256'] = '')))).toBe('config blob missing string field library_sha256');
  });

  it('refuses an abi or a library_bytes of the wrong JSON type', () => {
    expect(refusal(Buffer.from(config().toString().replace(`"abi":${ABI}`, '"abi":true')))).toBe('config blob abi is not an integer');
    expect(refusal(Buffer.from(config().toString().replace(`"abi":${ABI}`, `"abi":${ABI}.0`)))).toBe('config blob abi is not an integer');
    expect(refusal(Buffer.from(config().toString().replace(`"abi":${ABI}`, '"abi":"2"')))).toBe('config blob abi is not an integer');
    for (const bad of ['-1', 'true', '1.5', '"3"', '1e2']) {
      const bytes = Buffer.from(config().toString().replace('"library_bytes":12', `"library_bytes":${bad}`));
      expect(refusal(bytes)).toBe('config blob missing integer field library_bytes');
    }
  });

  it('prints a hostile value as its length and checksum only', () => {
    const build = '20260902.000021\u001b[31m';
    const text = `abc${build}`;
    expect(text).toContain('\u001b');
    const msg = refusal(config((c) => (c['clickhouse_version'] = build)));
    const bytes = Buffer.from(build, 'utf8');
    const sum = createHash('sha256').update(bytes).digest('hex').slice(0, 16);
    expect(msg).toBe(`config blob version (${bytes.length} bytes, sha256 ${sum}) does not lie within requested 26.9.1.8`);
    expect(msg).not.toContain('\u001b');
  });
});

describe('printServerValue', () => {
  it('prints 64 allowed characters bare and 65 as length plus checksum', () => {
    const at = 'a'.repeat(64);
    expect(printServerValue(at)).toBe(at);
    const over = 'a'.repeat(65);
    const sum = createHash('sha256').update(over).digest('hex').slice(0, 16);
    expect(printServerValue(over)).toBe(`(65 bytes, sha256 ${sum})`);
  });

  it('prints every allowed character class bare and anything else as a checksum', () => {
    expect(printServerValue('26.9.1.8+b-1_x')).toBe('26.9.1.8+b-1_x');
    expect(printServerValue('A.b-9+c')).toBe('A.b-9+c');
    expect(printServerValue('a b')).toMatch(/^\(3 bytes, sha256 [0-9a-f]{16}\)$/);
    expect(printServerValue('é')).toMatch(/^\(2 bytes, sha256 [0-9a-f]{16}\)$/);
    expect(printServerValue('')).toBe('');
  });
});

describe('pinDisagreement', () => {
  it('is the pin text, naming the source and every value', () => {
    expect(pinDisagreement('config blob', '26.9.2.20', '20260902.000020', '26.9.2.19', '20260902.000019')).toBe(
      "chtypes: --frozen: the config blob's version/build 26.9.2.20/20260902.000020 disagreed with the lock's 26.9.2.19/20260902.000019",
    );
    expect(pinDisagreement('signed predicate', '1', '2', '1', '3')).toBe(
      "chtypes: --frozen: the signed predicate's version/build 1/2 disagreed with the lock's 1/3",
    );
    expect(pinDisagreement('config blob', '1', '2', '1', '2')).toBeUndefined();
  });

  it('prints a build carrying a terminal escape as length and checksum only', () => {
    const build = '20260902.000021\u001b[31m';
    const bytes = Buffer.from(build, 'utf8');
    const sum = createHash('sha256').update(bytes).digest('hex').slice(0, 16);
    const msg = pinDisagreement('config blob', '26.9.2.21', build, '26.9.2.21', '20260902.000099');
    expect(msg).toBe(
      `chtypes: --frozen: the config blob's version/build 26.9.2.21/(${bytes.length} bytes, sha256 ${sum}) disagreed with the lock's 26.9.2.21/20260902.000099`,
    );
    expect(msg).not.toContain('\u001b');
  });
});

// ------------------------------------------------------------ the transport

const noSleep: Clock & { sleeps: number[] } = {
  sleeps: [],
  now: () => 0,
  sleep: async (s: number) => {
    noSleep.sleeps.push(s);
  },
};

async function withServer(status: number, body: Buffer, run: (origin: string, requests: string[]) => Promise<void>): Promise<void> {
  const requests: string[] = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url ?? '');
    res.writeHead(status);
    res.end(body);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  try {
    const { port } = server.address() as AddressInfo;
    await run(`http://127.0.0.1:${port}/chtypes`, requests);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

function descriptor(bytes: Buffer, mediaType = 'application/vnd.oci.image.config.v1+json') {
  return { mediaType, digest: `sha256:${createHash('sha256').update(bytes).digest('hex')}`, size: bytes.length };
}

async function outcome(p: Promise<unknown>): Promise<unknown> {
  return p.then(
    (v) => v,
    (e: unknown) => e,
  );
}

describe('readUnsignedConfig', () => {
  it('refuses a manifest with no config, an empty digest or the empty config, with the missing text', async () => {
    const text = 'no trusted signature and no config blob to identify the library';
    for (const manifest of [
      { config: undefined },
      { config: { mediaType: 'x', digest: '', size: 0 } },
      { config: descriptor(Buffer.from('{}'), MEDIA_TYPE_EMPTY_CONFIG) },
    ]) {
      const err = await outcome(readUnsignedConfig(['http://127.0.0.1:1/chtypes'], manifest, 'linux-arm64', '26.9.1.8', { clock: noSleep }));
      expect(err).toBeInstanceOf(ArtifactCorruptError);
      expect((err as Error).message).toBe(text);
    }
  });

  it('returns the config as published', async () => {
    const bytes = config();
    await withServer(200, bytes, async (origin) => {
      const p = await readUnsignedConfig([origin], { config: descriptor(bytes) }, 'linux-arm64', '26.9.1.8', { clock: noSleep });
      expect(p.clickhouse_version).toBe('26.9.1.8');
      expect(p.library_bytes).toBe(12);
    });
  });

  it('a 503 is retried, then unreachable; it never falls back', async () => {
    const bytes = config();
    noSleep.sleeps.length = 0;
    await withServer(503, Buffer.alloc(0), async (origin, requests) => {
      const err = await outcome(readUnsignedConfig([origin], { config: descriptor(bytes) }, 'linux-arm64', '26.9.1.8', { clock: noSleep }));
      expect(err).toBeInstanceOf(SourceUnreachableError);
      expect(requests.length).toBeGreaterThan(1);
      expect(noSleep.sleeps.length).toBeGreaterThan(0);
    });
  });

  it('a 410 is retired, after one request; it never falls back', async () => {
    const bytes = config();
    noSleep.sleeps.length = 0;
    await withServer(410, Buffer.alloc(0), async (origin, requests) => {
      const err = await outcome(readUnsignedConfig([origin], { config: descriptor(bytes) }, 'linux-arm64', '26.9.1.8', { clock: noSleep }));
      expect(err).toBeInstanceOf(SourceRetiredError);
      expect(requests.length).toBe(1);
    });
  });

  it('a config whose bytes do not match its digest is corrupt, not a fallback', async () => {
    const good = config();
    const served = Buffer.from(good.toString().replace('26.9.1.8', '26.9.1.9'));
    await withServer(200, served, async (origin) => {
      const err = await outcome(
        readUnsignedConfig([origin], { config: { ...descriptor(good), size: served.length } }, 'linux-arm64', '26.9.1.8', { clock: noSleep }),
      );
      expect(err).toBeInstanceOf(ArtifactCorruptError);
    });
  });

  it('reads library_bytes as a number', async () => {
    const bytes = config((c) => (c['library_bytes'] = 4096));
    await withServer(200, bytes, async (origin) => {
      const p = await readUnsignedConfig([origin], { config: descriptor(bytes) }, 'linux-arm64', '26.9.1.8', { clock: noSleep });
      expect(p.library_bytes).toBe(4096);
      expect(typeof p.library_bytes).toBe('number');
    });
  });
});

describe('signed predicate member check', () => {
  const base = {
    build: '20260901.000008',
    library: 'libchtypes.so',
    library_sha256: 'a'.repeat(64),
    library_bytes: 12,
  };
  const signedRefusal = (edit: (p: Record<string, unknown>) => void): string => {
    const p: Record<string, unknown> = { ...base };
    edit(p);
    try {
      checkSignedPredicateFields(p as never);
    } catch (err) {
      expect(err).toBeInstanceOf(ArtifactCorruptError);
      return (err as Error).message;
    }
    throw new Error('expected a refusal');
  };

  it('pins the texts, an empty string included', () => {
    expect(signedRefusal((p) => delete p['library_sha256'])).toBe('signed predicate missing string field library_sha256');
    expect(signedRefusal((p) => (p['build'] = ''))).toBe('signed predicate missing string field build');
    expect(signedRefusal((p) => delete p['library_bytes'])).toBe('signed predicate missing integer field library_bytes');
  });
});
