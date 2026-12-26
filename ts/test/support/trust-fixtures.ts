/**
 * What the installed-entry trust tests install, publish and sign: builds with
 * small text "libraries", signers whose keys are generated for the run, and a
 * registry served from this process over loopback. No key file is read, and
 * every request the registry answers is logged.
 */

import { createHash, generateKeyPairSync, type KeyObject, randomBytes, sign } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { zstdCompressSync } from 'node:zlib';
import { ml_dsa65 } from '@noble/post-quantum/ml-dsa.js';
import {
  ARTIFACT_TYPE,
  DSSE_PAYLOAD_TYPE,
  GOLDENS_ARTIFACT_TYPE,
  MEDIA_TYPE_BUNDLE,
  MEDIA_TYPE_CONFIG,
  MEDIA_TYPE_EMPTY_CONFIG,
  MEDIA_TYPE_INDEX,
  MEDIA_TYPE_LAYER,
  MEDIA_TYPE_MANIFEST,
  PREDICATE_TYPE_ARTIFACT,
  PREDICATE_TYPE_FIXTURES,
  PREDICATE_TYPE_GOLDENS,
  PREDICATE_TYPE_REVOCATION,
  PROD_V2_SIGNATURE_ALGORITHM,
  REVOCATION_ARTIFACT_TYPE,
  type SignatureAlgorithmName,
  STATEMENT_TYPE,
} from '../../src/ocifetch/constants.gen.js';
import { keyIdOfRawKey } from '../../src/ocifetch/ed25519.js';
import { encodeRecord, unpackedDir, type VerifiedRecord } from '../../src/ocifetch/layout.js';
import { type ArtifactPredicate, type Clock, hexOfDigest, hostPlatformKey, type PlatformKey, type TrustedKey } from '../../src/ocifetch/types.js';

export const PLATFORM: PlatformKey = 'linux-amd64';
/** This machine's platform, the only one a registry and a command without --platform ask for. */
export const HOST: PlatformKey = hostPlatformKey(os.platform(), os.arch()) ?? PLATFORM;
export const LIBRARY = 'libchtypes.so';

/** A clock whose waits are over at once. */
export const noWait: Clock = { now: () => Date.now(), sleep: async () => {} };

const sha256 = (b: Uint8Array): string => createHash('sha256').update(b).digest('hex');

// ------------------------------------------------------------------- signers

export interface TestSigner {
  readonly key: TrustedKey;
  readonly sign: (message: Buffer) => Buffer;
}

const raw = (key: KeyObject): Buffer => Buffer.from(key.export({ format: 'jwk' }).x as string, 'base64url');

/** The two halves of a composite key, generated now. */
export interface CompositeHalves {
  readonly mldsa: ReturnType<typeof ml_dsa65.keygen>;
  readonly ed25519: { readonly publicKey: KeyObject; readonly privateKey: KeyObject };
}

export function newComposite(): CompositeHalves {
  return { mldsa: ml_dsa65.keygen(randomBytes(32)), ed25519: generateKeyPairSync('ed25519') };
}

/** The raw public key of `halves`, ML-DSA-65 first. */
export function compositePublicKey(halves: CompositeHalves): Buffer {
  return Buffer.concat([halves.mldsa.publicKey, raw(halves.ed25519.publicKey)]);
}

/** Both halves' signatures of `message`, ML-DSA-65 first: the inverse of the check in `src/ocifetch/composite.ts`, over the same framing. The same signature every time, as Ed25519's is. */
export function signComposite(halves: CompositeHalves, message: Buffer): Buffer {
  const label = Buffer.from('COMPSIG-MLDSA65-Ed25519-SHA512');
  const framed = Buffer.concat([Buffer.from('CompositeAlgorithmSignatures2025'), label, Buffer.from([0]), createHash('sha512').update(message).digest()]);
  return Buffer.concat([ml_dsa65.sign(framed, halves.mldsa.secretKey, { context: label, extraEntropy: false }), sign(null, framed, halves.ed25519.privateKey)]);
}

/** A signer with a key of its own, generated now, of `algorithm`: the production channel's unless given. */
export function newSigner(algorithm: SignatureAlgorithmName = PROD_V2_SIGNATURE_ALGORITHM): TestSigner {
  if (algorithm === 'MLDSA65-Ed25519-SHA512') {
    const halves = newComposite();
    const publicKeyHex = compositePublicKey(halves).toString('hex');
    return { key: { keyid: keyIdOfRawKey(publicKeyHex), algorithm, publicKeyHex }, sign: (message) => signComposite(halves, message) };
  }
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const hex = raw(publicKey).toString('hex');
  return { key: { keyid: keyIdOfRawKey(hex), algorithm, publicKeyHex: hex }, sign: (message) => sign(null, message, privateKey) };
}

/** A signature bundle of one statement. */
export function bundleOf(signer: TestSigner, predicateType: string, subjectDigest: string, predicate: unknown): Buffer {
  const statement = Buffer.from(
    JSON.stringify({ _type: STATEMENT_TYPE, subject: [{ name: 'subject', digest: { sha256: hexOfDigest(subjectDigest) } }], predicateType, predicate }),
  );
  const pae = Buffer.concat([Buffer.from(`DSSEv1 ${DSSE_PAYLOAD_TYPE.length} ${DSSE_PAYLOAD_TYPE} ${statement.length} `, 'ascii'), statement]);
  return Buffer.from(
    JSON.stringify({
      mediaType: MEDIA_TYPE_BUNDLE,
      verificationMaterial: { publicKey: { hint: signer.key.keyid } },
      dsseEnvelope: { payload: statement.toString('base64'), payloadType: DSSE_PAYLOAD_TYPE, signatures: [{ sig: signer.sign(pae).toString('base64') }] },
    }),
  );
}

// -------------------------------------------------------------------- builds

/** One content-addressed object: its descriptor and its bytes. */
export interface Content {
  readonly mediaType: string;
  readonly digest: string;
  readonly size: number;
  readonly bytes: Buffer;
}

function content(mediaType: string, bytes: Buffer): Content {
  return { mediaType, digest: `sha256:${sha256(bytes)}`, size: bytes.length, bytes };
}

function descriptorOf(c: Content): { mediaType: string; digest: string; size: number } {
  return { mediaType: c.mediaType, digest: c.digest, size: c.size };
}

function manifestOf(doc: unknown): Content {
  return content(MEDIA_TYPE_MANIFEST, Buffer.from(JSON.stringify(doc)));
}

const EMPTY = content(MEDIA_TYPE_EMPTY_CONFIG, Buffer.from('{}'));

const BLOCK = 512;

function tarOfOneFile(name: string, body: Buffer): Buffer {
  const header = Buffer.alloc(BLOCK);
  header.write(name, 0, 'utf8');
  header.write('0000755\0', 100, 'ascii');
  header.write('0000000\0', 108, 'ascii');
  header.write('0000000\0', 116, 'ascii');
  header.write(`${body.length.toString(8).padStart(11, '0')}\0`, 124, 'ascii');
  header.write('00000000000\0', 136, 'ascii');
  header.write('        ', 148, 'ascii');
  header.write('0', 156, 'ascii');
  header.write('ustar\0', 257, 'ascii');
  header.write('00', 263, 'ascii');
  let sum = 0;
  for (const b of header) sum += b;
  header.write(`${sum.toString(8).padStart(6, '0')}\0 `, 148, 'ascii');
  const rem = body.length % BLOCK;
  return Buffer.concat([header, body, Buffer.alloc((rem === 0 ? 0 : BLOCK - rem) + BLOCK * 2)]);
}

export interface TestBuild {
  readonly platform: PlatformKey;
  readonly version: string;
  readonly build: string;
  readonly library: Buffer;
  readonly predicate: ArtifactPredicate;
  readonly layer: Content;
  readonly config: Content;
  readonly manifest: Content;
}

export interface BuildOptions {
  readonly platform?: PlatformKey;
  readonly library?: Buffer;
  readonly libraryName?: string;
  /** Members laid over the predicate. */
  readonly predicate?: Readonly<Record<string, unknown>>;
  /** Members laid over the platform manifest's config descriptor; `size: undefined` leaves the size out. */
  readonly configDescriptor?: Readonly<Record<string, unknown>>;
}

/** A build of `version`: a one-file layer, the config blob, and the platform manifest over them. */
export function newBuild(version: string, build: string, options: BuildOptions = {}): TestBuild {
  const platform = options.platform ?? PLATFORM;
  const library = options.library ?? Buffer.from(`the library of ${version} build ${build} for ${platform}`);
  const name = options.libraryName ?? LIBRARY;
  const [os, arch] = platform.split('-');
  const predicate = {
    abi: 2,
    abi_fingerprint: `sha256:${'f'.repeat(64)}`,
    clickhouse_version: version,
    channel: 'lts',
    clickhouse_minor: version.split('.').slice(0, 2).join('.'),
    clickhouse_commit: '0'.repeat(40),
    os,
    arch,
    build,
    core_commit: '0'.repeat(40),
    inputs_sha256: 'e'.repeat(64),
    ...options.predicate,
    library: name,
    library_sha256: sha256(library),
    library_bytes: library.length,
  } as unknown as ArtifactPredicate;
  const layer = content(MEDIA_TYPE_LAYER, zstdCompressSync(tarOfOneFile(name, library)));
  const config = content(MEDIA_TYPE_CONFIG, Buffer.from(JSON.stringify(predicate)));
  const manifest = manifestOf({
    schemaVersion: 2,
    mediaType: MEDIA_TYPE_MANIFEST,
    artifactType: ARTIFACT_TYPE,
    config: { ...descriptorOf(config), ...options.configDescriptor },
    layers: [descriptorOf(layer)],
  });
  return { platform, version, build, library, predicate, layer, config, manifest };
}

/** A signed object that is not a build: one layer, and the manifest over it. */
export interface TestObject {
  readonly layer: Content;
  readonly manifest: Content;
}

/** An object whose one layer is `text`. */
export function newObject(text: string): TestObject {
  const layer = content('application/octet-stream', Buffer.from(text));
  const manifest = manifestOf({ schemaVersion: 2, mediaType: MEDIA_TYPE_MANIFEST, config: descriptorOf(EMPTY), layers: [descriptorOf(layer)] });
  return { layer, manifest };
}

function referrerOf(artifactType: string, layer: Content, subject: Content): Content {
  return manifestOf({
    schemaVersion: 2,
    mediaType: MEDIA_TYPE_MANIFEST,
    artifactType,
    config: descriptorOf(EMPTY),
    layers: [descriptorOf(layer)],
    subject: descriptorOf(subject),
  });
}

/** The signature referrer of `b`: its bundle, padded with spaces to `size` bytes, and the manifest that names `b`'s as its subject. */
export function signatureOf(b: TestBuild, signer: TestSigner, size = 0): { readonly bundle: Content; readonly referrer: Content } {
  const bytes = bundleOf(signer, PREDICATE_TYPE_ARTIFACT, b.layer.digest, b.predicate);
  const bundle = content(MEDIA_TYPE_BUNDLE, Buffer.concat([bytes, Buffer.alloc(Math.max(0, size - bytes.length), ' ')]));
  return { bundle, referrer: referrerOf(MEDIA_TYPE_BUNDLE, bundle, b.manifest) };
}

export const ADVISORY = 'test-advisory-1';

/** A signed revocation of `b`, with `members` laid over its predicate. */
export function revocationOf(b: TestBuild, signer: TestSigner, members: Readonly<Record<string, unknown>> = {}): Buffer {
  const p = b.predicate as unknown as Record<string, unknown>;
  return bundleOf(signer, PREDICATE_TYPE_REVOCATION, b.layer.digest, {
    manifest: b.manifest.digest,
    abi: p['abi'],
    abi_fingerprint: p['abi_fingerprint'],
    os: p['os'],
    arch: p['arch'],
    clickhouse_version: b.version,
    build: b.build,
    advisory: { id: ADVISORY, url: 'https://example.com/advisory' },
    class: 'wrong-answer',
    summary: 'a test revocation',
    superseded_by: '',
    revoked_at: '2026-01-01T00:00:00Z',
    ...members,
  });
}

// --------------------------------------------------------- installed entries

export interface InstallOptions {
  /** The signer the record names, with its bundle's digests; none when absent. */
  readonly signedBy?: TestSigner | undefined;
  /** The library's bytes, when the entry holds other than the build's own. The record measures what is there. */
  readonly library?: Buffer;
  /** Members laid over the record. */
  readonly record?: Partial<VerifiedRecord>;
  /** A stored revocation to lie beside the record. */
  readonly revocation?: Buffer;
}

/** The record an installer writes for `b`. */
export function recordOf(b: TestBuild, options: InstallOptions = {}): VerifiedRecord {
  const library = options.library ?? b.library;
  const signed = options.signedBy === undefined ? undefined : signatureOf(b, options.signedBy);
  return {
    platform: b.platform,
    version: b.version,
    channel: 'lts',
    build: b.build,
    library: (b.predicate as unknown as { library: string }).library,
    librarySha256: sha256(library),
    libraryBytes: library.length,
    indexDigest: null,
    manifestDigest: b.manifest.digest,
    layerDigest: b.layer.digest,
    bundleDigest: signed === undefined ? null : signed.bundle.digest,
    bundleManifestDigest: signed === undefined ? null : signed.referrer.digest,
    signedBy: options.signedBy?.key.keyid ?? null,
    predicate: b.predicate,
    ...options.record,
  };
}

/** Writes an entry's files into `dir`. */
export async function writeEntry(dir: string, b: TestBuild, options: InstallOptions = {}): Promise<void> {
  const record = recordOf(b, options);
  await mkdir(dir, { recursive: true });
  await writeFile(path.join(dir, record.library), options.library ?? b.library);
  await writeFile(path.join(dir, 'verified.json'), encodeRecord(record));
  if (options.revocation !== undefined) await writeFile(path.join(dir, 'revocation.json'), options.revocation);
}

/** The entry directory of `b` under the layout `root`. */
export function entryDir(root: string, b: TestBuild): string {
  return unpackedDir(root, hexOfDigest(b.manifest.digest));
}

/** Leaves `b` installed under the layout `root`, and returns its entry directory. */
export async function install(root: string, b: TestBuild, options: InstallOptions = {}): Promise<string> {
  const dir = entryDir(root, b);
  await writeEntry(dir, b, options);
  return dir;
}

/** What an entry holds: its library's bytes as text, and its record's signer. */
export async function entryAt(dir: string): Promise<{ readonly library: string; readonly signedBy: string | null }> {
  const record = JSON.parse(await readFile(path.join(dir, 'verified.json'), 'utf8')) as { library: string; signed_by: string | null };
  return { library: (await readFile(path.join(dir, record.library))).toString('utf8'), signedBy: record.signed_by };
}

/** Leaves `b` pre-seeded under the layout `root`: its blobs, its signature's, and its `index.json` entry, with nothing unpacked. */
export async function preseed(root: string, b: TestBuild, signer: TestSigner): Promise<void> {
  const blobs = path.join(root, 'blobs', 'sha256');
  await mkdir(blobs, { recursive: true });
  const { bundle, referrer } = signatureOf(b, signer);
  for (const c of [b.manifest, b.config, b.layer, EMPTY, bundle, referrer]) await writeFile(path.join(blobs, hexOfDigest(c.digest)), c.bytes);
  await writeFile(path.join(root, 'oci-layout'), JSON.stringify({ imageLayoutVersion: '1.0.0' }));
  const index = path.join(root, 'index.json');
  const before = await readFile(index, 'utf8').then(
    (text) => (JSON.parse(text) as { manifests: unknown[] }).manifests,
    () => [],
  );
  const [os, architecture] = b.platform.split('-');
  await writeFile(
    index,
    JSON.stringify({ schemaVersion: 2, mediaType: MEDIA_TYPE_INDEX, manifests: [...before, { ...descriptorOf(b.manifest), platform: { os, architecture } }] }),
  );
}

// -------------------------------------------------------------- the registry

/** One OCI repository over loopback HTTP, served from this process. */
export class FakeRegistry {
  /** Every request answered, as `<kind>/<name>`, in order. */
  readonly requests: string[] = [];
  readonly #served = new Map<string, Buffer>();
  readonly #referrers = new Map<string, object[]>();
  readonly #answers = new Map<string, { readonly status: number; readonly body: Buffer | undefined }>();
  readonly #before = new Map<string, () => Promise<void>>();
  readonly #server: Server;

  private constructor() {
    this.#server = createServer(async (req, res) => {
      const at = /\/(manifests|blobs|referrers|tags)\/([^?]+)/.exec(req.url ?? '');
      const name = at === null ? (req.url ?? '') : `${at[1]}/${decodeURIComponent(at[2] as string)}`;
      this.requests.push(name);
      await this.#before.get(name)?.();
      const fixed = this.#answers.get(name);
      const body = fixed === undefined ? this.#bodyOf(name) : fixed.body;
      res.statusCode = fixed?.status ?? (body === undefined ? 404 : 200);
      res.end(body);
    });
  }

  static async start(): Promise<FakeRegistry> {
    const registry = new FakeRegistry();
    await new Promise<void>((resolve) => registry.#server.listen(0, '127.0.0.1', resolve));
    return registry;
  }

  async stop(): Promise<void> {
    this.#server.closeAllConnections();
    await new Promise<void>((resolve) => this.#server.close(() => resolve()));
  }

  /** The base a fetch is configured with. */
  get base(): string {
    return `http://127.0.0.1:${(this.#server.address() as AddressInfo).port}/chtypes/v2`;
  }

  #bodyOf(name: string): Buffer | undefined {
    if (name.startsWith('referrers/')) {
      const manifests = this.#referrers.get(name.slice('referrers/'.length)) ?? [];
      return Buffer.from(JSON.stringify({ schemaVersion: 2, mediaType: MEDIA_TYPE_INDEX, manifests }));
    }
    return this.#served.get(name);
  }

  /** Answers `status` to every request for `name` (`manifests/26.8`, `blobs/sha256:…`), with `body` or nothing. */
  answer(name: string, status: number, body?: string): void {
    this.#answers.set(name, { status, body: body === undefined ? undefined : Buffer.from(body) });
  }

  /** Runs `step` before each answer to a request for `name`: what another process does while a fetch is under way. */
  before(name: string, step: () => Promise<void>): void {
    this.#before.set(name, step);
  }

  /** How many requests named `name`. */
  count(name: string): number {
    return this.requests.filter((r) => r === name).length;
  }

  #blob(c: Content): void {
    this.#served.set(`blobs/${c.digest}`, c.bytes);
  }

  #manifest(c: Content): void {
    this.#served.set(`manifests/${c.digest}`, c.bytes);
  }

  /** Publishes `tag` as the index of `builds`, one per platform, unsigned. */
  publish(tag: string, ...builds: readonly TestBuild[]): void {
    for (const b of builds) {
      this.#blob(b.layer);
      this.#blob(b.config);
      this.#manifest(b.manifest);
    }
    const manifests = builds.map((b) => {
      const [os, architecture] = b.platform.split('-');
      return { ...descriptorOf(b.manifest), artifactType: ARTIFACT_TYPE, platform: { os, architecture } };
    });
    this.#served.set(`manifests/${tag}`, Buffer.from(JSON.stringify({ schemaVersion: 2, mediaType: MEDIA_TYPE_INDEX, manifests })));
  }

  /** Serves `o`, unsigned. */
  serve(o: TestObject): void {
    this.#blob(o.layer);
    this.#manifest(o.manifest);
  }

  /** Lists `signer`'s signature of `o`, and returns its bundle and referrer manifest. `o` itself is served only by `serve`. */
  signObject(o: TestObject, signer: TestSigner): { readonly bundle: Content; readonly referrer: Content } {
    const bundle = content(MEDIA_TYPE_BUNDLE, bundleOf(signer, PREDICATE_TYPE_FIXTURES, o.layer.digest, {}));
    return { bundle, referrer: this.#refer(o.manifest, MEDIA_TYPE_BUNDLE, bundle) };
  }

  #refer(subject: Content, artifactType: string, layer: Content): Content {
    const referrer = referrerOf(artifactType, layer, subject);
    this.#blob(layer);
    this.#blob(EMPTY);
    this.#manifest(referrer);
    this.#referrers.set(subject.digest, [...(this.#referrers.get(subject.digest) ?? []), { ...descriptorOf(referrer), artifactType }]);
    return referrer;
  }

  /** Lists `signer`'s signature of `b`, and returns its bundle and referrer manifest. */
  sign(b: TestBuild, signer: TestSigner, size = 0): { readonly bundle: Content; readonly referrer: Content } {
    const signed = signatureOf(b, signer, size);
    this.#refer(b.manifest, MEDIA_TYPE_BUNDLE, signed.bundle);
    return signed;
  }

  /** Lists `signer`'s revocation of `b`, with `members` laid over its predicate, and returns its bundle and referrer manifest. */
  revoke(b: TestBuild, signer: TestSigner, members: Readonly<Record<string, unknown>> = {}): { readonly bundle: Content; readonly referrer: Content } {
    const bundle = content(MEDIA_TYPE_BUNDLE, revocationOf(b, signer, members));
    return { bundle, referrer: this.#refer(b.manifest, REVOCATION_ARTIFACT_TYPE, bundle) };
  }

  /** Lists a signature of `b` whose layer is no bundle. */
  signWithoutBundle(b: TestBuild): void {
    this.#refer(b.manifest, MEDIA_TYPE_BUNDLE, content('text/plain', Buffer.from('no bundle')));
  }

  /**
   * Lists a goldens document of `b` with a signature by each of `signatures`:
   * of the document itself, or, with `other`, of something else.
   */
  goldens(b: TestBuild, text: string, signatures: readonly { readonly signer: TestSigner; readonly revision?: number; readonly other?: boolean }[]): Content {
    const document = content('application/json', Buffer.from(text));
    const referrer = this.#refer(b.manifest, GOLDENS_ARTIFACT_TYPE, document);
    for (const s of signatures) {
      const subject = s.other === true ? `sha256:${'9'.repeat(64)}` : document.digest;
      this.#refer(referrer, MEDIA_TYPE_BUNDLE, content(MEDIA_TYPE_BUNDLE, bundleOf(s.signer, PREDICATE_TYPE_GOLDENS, subject, { revision: s.revision ?? 1 })));
    }
    return document;
  }
}
