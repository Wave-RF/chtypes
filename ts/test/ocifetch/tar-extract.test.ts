/**
 * The tar rules `extractTarStream` adds for v1: refusing a duplicate entry name and capping total
 * unpacked bytes, both off unless asked for. Builds tiny ustar archives by hand; no zstd involved,
 * since `extractTarStream` takes an already-decompressed stream.
 */

import { createHash } from 'node:crypto';
import { chmod, mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { Readable } from 'node:stream';
import { inspect } from 'node:util';
import { zstdCompressSync } from 'node:zlib';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { extractTarStream } from '../../src/tar.js';
import { MAX_UNPACKED_BYTES } from '../../src/ocifetch/constants.gen.js';
import { ArtifactCorruptError, CacheUnusableError } from '../../src/ocifetch/errors.js';
import { unwritable } from '../../src/ocifetch/faults.js';
import { verifyAndUnpackLayerBytes } from '../../src/ocifetch/unpack.js';

const BLOCK = 512;

function ustarHeader(name: string, size: number, typeflag: string): Buffer {
  const header = Buffer.alloc(BLOCK);
  header.write(name, 0, 'utf8');
  header.write('0000644\0', 100, 'ascii');
  header.write('0000000\0', 108, 'ascii');
  header.write('0000000\0', 116, 'ascii');
  header.write(`${size.toString(8).padStart(11, '0')}\0`, 124, 'ascii');
  header.write('00000000000\0', 136, 'ascii');
  header.write('        ', 148, 'ascii'); // checksum placeholder (spaces)
  header.write(typeflag, 156, 'ascii');
  header.write('ustar\0', 257, 'ascii');
  header.write('00', 263, 'ascii');
  let sum = 0;
  for (let i = 0; i < BLOCK; i++) sum += header[i]!;
  header.write(`${sum.toString(8).padStart(6, '0')}\0 `, 148, 'ascii');
  return header;
}

function padTo(buf: Buffer): Buffer {
  const rem = buf.length % BLOCK;
  if (rem === 0) return buf;
  return Buffer.concat([buf, Buffer.alloc(BLOCK - rem)]);
}

function fileEntry(name: string, content: string): Buffer {
  const data = Buffer.from(content, 'utf8');
  return Buffer.concat([ustarHeader(name, data.length, '0'), padTo(data)]);
}

function tarOf(...entries: Buffer[]): Buffer {
  return Buffer.concat([...entries, Buffer.alloc(BLOCK * 2)]);
}

let tmp: string | undefined;

afterEach(async () => {
  if (tmp !== undefined) await rm(tmp, { recursive: true, force: true });
  tmp = undefined;
});

async function freshDir(): Promise<string> {
  tmp = await mkdtemp(path.join(tmpdir(), 'ocifetch-v1-tar-'));
  return tmp;
}

describe('extractTarStream', () => {
  it('unpacks regular files, permissively by default', async () => {
    const dest = await freshDir();
    const tar = tarOf(fileEntry('manifest.json', '{}'), fileEntry('libchtypes.so', 'binary-stand-in'));
    const entries = await extractTarStream(Readable.from(tar), dest);
    expect(entries.map((e) => e.name).sort()).toEqual(['libchtypes.so', 'manifest.json']);
    expect(await readFile(path.join(dest, 'libchtypes.so'), 'utf8')).toBe('binary-stand-in');
  });

  it('refuses a duplicate entry name only when asked to (CORRUPT)', async () => {
    const dest = await freshDir();
    const tar = tarOf(fileEntry('libchtypes.so', 'first'), fileEntry('libchtypes.so', 'second'));
    // Off by default — last one wins, the stream extractor's default.
    const entries = await extractTarStream(Readable.from(tar), dest);
    expect(entries).toHaveLength(2);
    expect(await readFile(path.join(dest, 'libchtypes.so'), 'utf8')).toBe('second');
  });

  it('refuses a duplicate entry name when refuseDuplicateNames is set', async () => {
    const dest = await freshDir();
    const tar = tarOf(fileEntry('libchtypes.so', 'first'), fileEntry('libchtypes.so', 'second'));
    await expect(extractTarStream(Readable.from(tar), dest, { refuseDuplicateNames: true })).rejects.toThrow(ArtifactCorruptError);
  });

  it('enforces a total-bytes cap as the stream is written', async () => {
    const dest = await freshDir();
    const tar = tarOf(fileEntry('a.txt', 'x'.repeat(100)), fileEntry('b.txt', 'y'.repeat(100)));
    await expect(extractTarStream(Readable.from(tar), dest, { maxTotalBytes: 150 })).rejects.toThrow(ArtifactCorruptError);
  });

  it('a cap large enough for the whole archive succeeds', async () => {
    const dest = await freshDir();
    const tar = tarOf(fileEntry('a.txt', 'x'.repeat(100)), fileEntry('b.txt', 'y'.repeat(100)));
    const entries = await extractTarStream(Readable.from(tar), dest, { maxTotalBytes: 1000 });
    expect(entries).toHaveLength(2);
  });

  it('still refuses a symlink/device entry with the options tightened', async () => {
    const dest = await freshDir();
    const bad = Buffer.concat([ustarHeader('evil', 0, '2'), Buffer.alloc(BLOCK * 2)]);
    await expect(extractTarStream(Readable.from(bad), dest, { refuseDuplicateNames: true, maxTotalBytes: 1000 })).rejects.toThrow(
      ArtifactCorruptError,
    );
  });

  it('propagates an error from an upstream pipeline stage (array form), not just the extractor', async () => {
    const dest = await freshDir();
    async function* bad(): AsyncGenerator<Buffer> {
      yield Buffer.from('not a tar header at all, too short');
      throw new Error('upstream decompressor failed');
    }
    await expect(extractTarStream([Readable.from(bad())], dest)).rejects.toThrow();
  });
});

describe('an entry whose name a message must not show', () => {
  const NAME = 'Zq7Marker\u001b[2J';
  /** Unpacks a layer of `entries` into `dest`, and answers its refusal. */
  const refusal = async (dest: string, ...entries: Buffer[]): Promise<{ readonly err: Error; readonly digest: string }> => {
    const bytes = zstdCompressSync(tarOf(...entries));
    const digest = `sha256:${createHash('sha256').update(bytes).digest('hex')}`;
    const err = await verifyAndUnpackLayerBytes(bytes, { mediaType: 'x', digest, size: bytes.length }, dest).then(
      () => new Error('it was unpacked'),
      (e: Error) => e,
    );
    for (let e: unknown = err; e !== undefined; e = (e as Error).cause) expect(`${inspect(e, { depth: 9, showHidden: true })} ${JSON.stringify({ ...(e as object) })} ${(e as Error).message}`).not.toContain('Zq7');
    return { err, digest };
  };
  const longName = (name: string): Buffer => {
    const data = Buffer.from(`${name}\0`);
    return Buffer.concat([ustarHeader('././@LongLink', data.length, 'L'), padTo(data)]);
  };

  it.each([
    ['a file, and an entry below it', [fileEntry(NAME, 'x'), fileEntry(`${NAME}/b`, 'x')]],
    ['a file, and a directory below it', [fileEntry(NAME, 'x'), ustarHeader(`${NAME}/b/`, 0, '5')]],
    ['a file, and a directory of its name', [fileEntry(NAME, 'x'), ustarHeader(`${NAME}/`, 0, '5')]],
    ['a directory, and a file of its name', [ustarHeader(`${NAME}/`, 0, '5'), fileEntry(NAME, 'x')]],
  ] as const)('is one of a corrupt layer: %s', async (_what, entries) => {
    const { err, digest } = await refusal(await freshDir(), ...entries);
    expect(err).toBeInstanceOf(ArtifactCorruptError);
    expect(err.message).toBe(`chtypes: layer ${digest} could not be unpacked`);
  });

  it('is one the disk refuses: the message names the directory alone', async () => {
    const dest = await freshDir();
    const long = await refusal(dest, longName(NAME.repeat(30)), fileEntry('x', 'x'));
    expect(long.err).toBeInstanceOf(CacheUnusableError);
    expect(long.err.message).toBe(`chtypes: ${dest} is unusable as a cache: unwritable (ENAMETOOLONG)`);
    await chmod(dest, 0o500);
    const denied = await refusal(dest, fileEntry(NAME, 'x'));
    await chmod(dest, 0o700);
    expect(denied.err).toBeInstanceOf(CacheUnusableError);
    expect(denied.err.message).toBe(`chtypes: ${dest} is unusable as a cache: unwritable (EACCES)`);
  });

  it('is not in the error of a later step on the unpacked files', async () => {
    const root = await freshDir();
    const staging = path.join(root, 'unpacked', 'sha256', '.staging-1-ab');
    const file = path.join(staging, NAME, 'b');
    const err = (await unwritable(Object.assign(new Error(`EIO: '${file}'`), { code: 'EIO', errno: -5, syscall: 'open', path: file }), root)) as CacheUnusableError;
    expect(err).toBeInstanceOf(CacheUnusableError);
    expect(err.message).toBe(`chtypes: ${staging} is unusable as a cache: unwritable (EIO)`);
    expect(inspect(err, { depth: 9, showHidden: true })).not.toContain('Zq7');
  });
});

describe("a layer's own limits", () => {
  /** Unpacks `layer`, whose descriptor is its own. */
  async function unpack(layer: Buffer, unpackLayer = verifyAndUnpackLayerBytes): Promise<readonly string[]> {
    tmp = await mkdtemp(path.join(tmpdir(), 'layer-limits-'));
    const digest = `sha256:${createHash('sha256').update(layer).digest('hex')}`;
    return (await unpackLayer(layer, { mediaType: '', digest, size: layer.length }, tmp)).map((e) => e.name);
  }

  it('refuse one that unpacks to more than the limit, all its files together', async () => {
    expect(MAX_UNPACKED_BYTES).toBe(4 * 1024 ** 3);
    vi.resetModules();
    vi.doMock('../../src/ocifetch/constants.gen.js', async (original) => ({ ...(await original<object>()), MAX_UNPACKED_BYTES: 2000 }));
    try {
      const { verifyAndUnpackLayerBytes: limited } = await import('../../src/ocifetch/unpack.js');
      const layer = (last: number): Buffer => zstdCompressSync(tarOf(fileEntry('a', 'x'.repeat(1000)), fileEntry('b', 'x'.repeat(last))));
      expect(await unpack(layer(1000), limited)).toEqual(['a', 'b']);
      await expect(unpack(layer(1001), limited)).rejects.toMatchObject({ code: 'CHTYPES_ARTIFACT_CORRUPT', message: "chtypes: tarball's unpacked size exceeds the 2000-byte limit" });
    } finally {
      vi.doUnmock('../../src/ocifetch/constants.gen.js');
      vi.resetModules();
    }
  });

  it('refuse a zstd frame whose window is over 128 MiB', async () => {
    const tar = tarOf(fileEntry('a', 'a'));
    /** One frame that holds `tar` as it is, in one block, and asks for a window of 2^`log` bytes. */
    const frame = (log: number): Buffer => {
      const block = Buffer.alloc(3);
      block.writeUIntLE((tar.length << 3) | 1, 0, 3);
      return Buffer.concat([Buffer.from([0x28, 0xb5, 0x2f, 0xfd, 0, (log - 10) << 3]), block, tar]);
    };
    expect(await unpack(frame(27))).toEqual(['a']);
    await expect(unpack(frame(28))).rejects.toBeInstanceOf(ArtifactCorruptError);
  });
});
