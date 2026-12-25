/**
 * Bytes and unpack (`docs/guides/fetch-v1.md` §5): download the layer to a
 * temp file **while hashing**, verify size and sha256 against the manifest's
 * own layer descriptor **before any decompression**, zstd-decode (multi-frame
 * accepted, a window log past the limit refused before a frame's decoder
 * commits to it), unpack with the tightened v1 tar rules (`../tar.ts`'s
 * `extractTarStream`: regular files and directories only, no duplicate entry
 * names, a hard cap on total unpacked bytes), then re-hash the installed
 * library against the signed predicate.
 *
 * **Multi-frame zstd needs its own loop here — measured, not assumed.**
 * Node's built-in `zlib.createZstdDecompress()` (and `zstdDecompressSync`)
 * decode only the **first** frame of a concatenated multi-frame stream and
 * then stop silently (no error, no second frame): verified on this Mac
 * (Node 22.23.2) by concatenating two independently-produced zstd frames and
 * observing the decoder emit only the first frame's content, with
 * `bytesWritten` on the stream reporting exactly the first frame's
 * compressed length. `bytesWritten` is therefore how many input bytes one
 * frame consumed, so `decompressAllFrames` below runs one `createZstdDecompress`
 * per frame, each capped at `ZSTD_d_windowLogMax`, advancing through the
 * buffer by exactly that many bytes each time — the same "loop over frames"
 * the plan already calls out for Rust's `ruzstd`, just also true here.
 *
 * Every check below runs in the order the guide names, and a failure at any
 * step leaves nothing a later `--offline` read could mistake for a verified
 * install: the temp layer file and a partially-unpacked destination are both
 * the caller's (`ensure.ts`'s) to remove, since only it knows whether the
 * destination is a fresh temp directory or an existing one being replaced.
 */

import { createHash } from 'node:crypto';
import { closeSync, createReadStream, ftruncateSync, openSync, writeSync } from 'node:fs';
import { Readable } from 'node:stream';
import * as zlib from 'node:zlib';
import { extractTarStream, type ExtractedEntry } from '../tar.js';
import { MAX_UNPACKED_BYTES, ZSTD_WINDOW_LOG_MAX } from './constants.gen.js';
import { ArtifactCorruptError } from './errors.js';
import { cacheError, REASON_UNWRITABLE } from './faults.js';
import type { BodySink, RequestOptions } from './http.js';
import { isFilesystemError } from './layout.js';
import { type Descriptor, fetchBlobToSink, verifyDigestAndSize } from './oci.js';
import { printOf, WHAT_SIGNED } from './printed.js';

/**
 * Streams into a file on disk while hashing, synchronously: `requestToSink`
 * (`http.ts`) calls `write` from inside a plain callback with no backpressure
 * of its own, so a sync write keeps every chunk in order with no risk of two
 * writes racing. `reset()` is called once before the first attempt and again
 * before every retry — a retried download restarts the file from empty,
 * exactly as it restarts the hash. Also keeps an in-memory copy: the
 * decompressor needs the whole compressed buffer anyway (see this module's
 * header), so a second disk read would buy nothing.
 */
class HashingFileSink implements BodySink {
  private fd: number;
  private hash = createHash('sha256');
  private bytesWritten = 0;
  private chunks: Buffer[] = [];

  constructor(path: string) {
    this.fd = openSync(path, 'w');
  }

  reset(): void {
    this.hash = createHash('sha256');
    this.bytesWritten = 0;
    this.chunks = [];
    ftruncateSync(this.fd, 0);
  }

  write(chunk: Buffer): void {
    writeSync(this.fd, chunk);
    this.hash.update(chunk);
    this.chunks.push(chunk);
    this.bytesWritten += chunk.length;
  }

  /** Closes the file and returns what was actually written — never call `write` after this. */
  finish(): { readonly sha256: string; readonly size: number; readonly bytes: Buffer } {
    const sha256 = this.hash.digest('hex');
    const bytes = Buffer.concat(this.chunks);
    closeSync(this.fd);
    return { sha256, size: this.bytesWritten, bytes };
  }

  /** For an error path: close without finalizing the hash (which `digest()` would do anyway, uselessly). */
  abort(): void {
    try {
      closeSync(this.fd);
    } catch {
      // Already closed, or never fully opened — nothing left to release.
    }
  }
}

/** What an archive that cannot be read is, without its decoder's own words. */
const NOT_A_LAYER = 'the layer is not a readable zstd-compressed tar stream';

/**
 * Decodes every zstd frame in `compressed`, one `createZstdDecompress`
 * instance per frame (see this module's header for why), each capped at
 * `windowLogMax`. Yields decompressed chunks in order. Throws
 * `ArtifactCorruptError` on a decode error (including a window log past the
 * cap) or on a frame that consumes zero input bytes (would loop forever
 * otherwise).
 */
async function* decompressAllZstdFrames(compressed: Buffer, windowLogMax: number): AsyncGenerator<Buffer> {
  let offset = 0;
  while (offset < compressed.length) {
    const remaining = compressed.subarray(offset);
    const decoder = zlib.createZstdDecompress({ params: { [zlib.constants.ZSTD_d_windowLogMax]: windowLogMax } });
    const chunks: Buffer[] = [];
    let consumed = 0;
    try {
      await new Promise<void>((resolve, reject) => {
        decoder.on('data', (chunk: Buffer) => chunks.push(chunk));
        decoder.on('end', () => {
          consumed = decoder.bytesWritten;
          resolve();
        });
        decoder.on('error', reject);
        decoder.end(remaining);
      });
    } catch {
      throw new ArtifactCorruptError(`chtypes: ${NOT_A_LAYER}`);
    }
    if (consumed <= 0) {
      throw new ArtifactCorruptError('chtypes: zstd stream made no forward progress (a malformed or empty frame)');
    }
    for (const chunk of chunks) yield chunk;
    offset += consumed;
  }
}

/** What writing into a fresh directory fails with when the archive has a file where it needs a directory, or the reverse. */
const SHAPE_CODES: ReadonlySet<string> = new Set(['EEXIST', 'ENOTDIR', 'EISDIR', 'ENOTEMPTY']);

/**
 * Verifies already-in-memory layer bytes against their own descriptor, then
 * zstd-decodes and unpacks into `destDir` (guide §5, steps 1-4) — the shared
 * core both `ensure.ts` (downloaded bytes) and
 * `localverify.ts` (bytes read straight from a local `blobs/sha256/<hex>`,
 * for a pre-seeded cache entry) build on.
 */
export async function verifyAndUnpackLayerBytes(layerBytes: Buffer, layer: Descriptor, destDir: string): Promise<readonly ExtractedEntry[]> {
  const sha256 = createHash('sha256').update(layerBytes).digest('hex');
  // Size and sha256 against the descriptor, BEFORE any decompression
  // (guide §5 step 1) — `tampered-layer` must show no unpack attempted.
  verifyDigestAndSize(layer, sha256, layerBytes.length, `layer ${layer.digest}`);

  const decompressed = Readable.from(decompressAllZstdFrames(layerBytes, ZSTD_WINDOW_LOG_MAX));
  try {
    return await extractTarStream([decompressed], destDir, {
      refuseDuplicateNames: true,
      maxTotalBytes: MAX_UNPACKED_BYTES,
    });
  } catch (err) {
    if (err instanceof ArtifactCorruptError) throw err;
    // Node's own error names the entry's path, so nothing but its code is kept, and
    // a disk's failure names the directory unpacked into.
    if (isFilesystemError(err) && !SHAPE_CODES.has(err.code ?? '')) throw await cacheError(destDir, REASON_UNWRITABLE, err.code ?? '');
    throw new ArtifactCorruptError(`chtypes: layer ${layer.digest} could not be unpacked`);
  }
}

/**
 * Downloads `layer` and returns its compressed bytes, which the caller unpacks
 * with `verifyAndUnpackLayerBytes`. `tempLayerPath` is a caller-owned scratch
 * file for them (removed by the caller, success or failure).
 */
export async function fetchLayer(bases: readonly string[], layer: Descriptor, tempLayerPath: string, options: RequestOptions): Promise<Buffer> {
  const sink = new HashingFileSink(tempLayerPath);
  try {
    await fetchBlobToSink(bases, layer, options, sink);
    return sink.finish().bytes;
  } catch (err) {
    sink.abort();
    throw err;
  }
}

/** The sha256 (lowercase hex) and byte length of the unpacked library, as the canonical `verified.json` records them. */
export async function measureLibrary(libraryPath: string): Promise<{ readonly sha256: string; readonly bytes: number }> {
  const hash = createHash('sha256');
  let size = 0;
  await new Promise<void>((resolve, reject) => {
    const s = createReadStream(libraryPath);
    s.on('data', (chunk: Buffer) => {
      size += chunk.length;
      hash.update(chunk);
    });
    s.on('end', resolve);
    s.on('error', reject);
  });
  return { sha256: hash.digest('hex'), bytes: size };
}

/**
 * Re-hashes the installed library against `library_sha256`/`library_bytes` of
 * the signed predicate, or under allow-unsigned of the config blob (`what`
 * names which; guide §5 step 5).
 */
export async function verifyInstalledLibrary(
  libraryPath: string,
  expectedSha256Hex: string,
  expectedBytes: number,
  what = WHAT_SIGNED,
): Promise<void> {
  const hash = createHash('sha256');
  let size = 0;
  await new Promise<void>((resolve, reject) => {
    const s = createReadStream(libraryPath);
    s.on('data', (chunk: Buffer) => {
      size += chunk.length;
      hash.update(chunk);
    });
    s.on('end', resolve);
    s.on('error', reject);
  });
  const actual = hash.digest('hex');
  if (actual !== expectedSha256Hex) {
    throw new ArtifactCorruptError(`library sha256 ${actual} disagreed with the ${what}'s ${printOf(what, 'library_sha256', expectedSha256Hex)}`);
  }
  if (size !== expectedBytes) {
    throw new ArtifactCorruptError(`library size ${size} disagreed with the ${what}'s ${expectedBytes}`);
  }
}
