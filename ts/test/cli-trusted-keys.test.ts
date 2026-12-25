/**
 * `--trusted-keys <file>` through the command's own argument parser (`runCli`):
 * the commands that take it, the file's form, and what is said of it, under a
 * channel of each signature algorithm. The shared list of files
 * (`tests/fixtures/fetch-v2/trusted-keys/cases.json`) is read when it is beside
 * this checkout.
 */

import { spawn, spawnSync } from 'node:child_process';
import { once } from 'node:events';
import { existsSync, readFileSync } from 'node:fs';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EXIT_OK, EXIT_USAGE, runCli } from '../src/cli.js';
import { ERROR_EXIT_CODES, type SignatureAlgorithmName, TEXT_TRUST_NO_DEFAULT } from '../src/ocifetch/constants.gen.js';
import type { TrustedKey } from '../src/ocifetch/types.js';
import { captureIgnoredForTests, resetRevocationMemoForTests, useDevChannelForTests, useProdV2ForTests, useSignatureAlgorithmForTests } from './support/active.js';
import { entryDir, FakeRegistry, install, newBuild, newSigner, PLATFORM, type TestSigner } from './support/trust-fixtures.js';

const ED25519 = 'Ed25519';
const HYBRID = 'MLDSA65-Ed25519-SHA512';
const SIGNERS: Record<SignatureAlgorithmName, TestSigner> = { Ed25519: newSigner(ED25519), 'MLDSA65-Ed25519-SHA512': newSigner(HYBRID) };
const BUILD = newBuild('26.8.1.1', '20260801.000001');
const OTHER = newBuild('26.9.1.1', '20260901.000001');

const entry = (k: TrustedKey): Record<string, unknown> => ({ keyid: k.keyid, algorithm: k.algorithm, public_key_hex: k.publicKeyHex });
const list = (...keys: readonly Record<string, unknown>[]): string => JSON.stringify({ schema: 1, keys });

let tmp: string;
let cache: string;
let file: string;
let registry: FakeRegistry;
let undo: (() => void)[];
let printed: string;

beforeEach(async () => {
  printed = '';
  undo = [useProdV2ForTests(), captureIgnoredForTests((text) => (printed += text))];
  resetRevocationMemoForTests();
  tmp = await mkdtemp(path.join(os.tmpdir(), 'cli-trusted-keys-'));
  cache = path.join(tmp, 'cache');
  file = path.join(tmp, 'Zq7Path.json');
  registry = await FakeRegistry.start();
  for (const k of ['CHTYPES_ALLOW_UNSIGNED', 'CHTYPES_TRUSTED_KEYS', 'CHTYPES_CACHE_STRICT', 'CHTYPES_OFFLINE', 'CHTYPES_DOWNLOAD_TOKEN', 'CHTYPES_TARGET']) vi.stubEnv(k, '');
  vi.stubEnv('CHTYPES_ARTIFACTS_URL', registry.base);
  vi.stubEnv('CHTYPES_CACHE', cache);
  for (const b of [BUILD, OTHER]) registry.publish(b.version.slice(0, 4), b);
});

afterEach(async () => {
  for (const f of undo.reverse()) f();
  vi.unstubAllEnvs();
  await registry.stop();
  await rm(tmp, { recursive: true, force: true });
});

async function run(...argv: string[]): Promise<{ code: number; out: string; err: string }> {
  let out = '';
  let err = '';
  const code = await runCli(argv, { stdout: (t) => (out += t), stderr: (t) => (err += t) });
  return { code, out, err };
}

const replaced = (k: TrustedKey): string => `chtypes: WARNING: trusting 1 key(s) from the --trusted-keys file instead of the default trust list: ${k.keyid}\n`;

describe.each([ED25519, HYBRID] as const)('on a channel that verifies %s', (algorithm) => {
  const signer = SIGNERS[algorithm];
  beforeEach(async () => {
    undo.push(useSignatureAlgorithmForTests(algorithm));
    for (const b of [BUILD, OTHER]) registry.sign(b, signer);
    await writeFile(file, list(entry(signer.key)));
  });

  it('a fetch, a resolve and a verify trust the keys of the file, and each command says so once', async () => {
    const both = await run('fetch', '26.8', '26.9', '--platform', PLATFORM, '--trusted-keys', file);
    expect({ code: both.code, out: both.out }).toEqual({ code: EXIT_OK, out: `${[BUILD, OTHER].map((b) => entryDir(path.join(cache, 'v2'), b)).join('\n')}\n` });
    expect(printed).toBe(replaced(signer.key));
    const resolved = await run('resolve', '26.8', '--json', '--trusted-keys', file);
    expect(resolved.code).toBe(EXIT_OK);
    expect(resolved.out).toContain(BUILD.manifest.digest);
    expect(printed).toBe(replaced(signer.key).repeat(2));
    const verified = await run('verify', '--trusted-keys', file);
    expect(verified).toEqual({ code: EXIT_OK, out: '', err: '' }); // it says so when it verified none
    expect(printed).toBe(replaced(signer.key).repeat(3));
  });

  it('the keys of the file are the only ones trusted', async () => {
    await writeFile(file, list(entry(newSigner(algorithm).key)));
    const got = await run('fetch', '26.8', '--platform', PLATFORM, '--trusted-keys', file);
    expect({ code: got.code, out: got.out }).toEqual({ code: ERROR_EXIT_CODES.CHTYPES_ARTIFACT_UNTRUSTED, out: '' });
  });

  it('a key of the other algorithm is refused by its place', async () => {
    const other = SIGNERS[algorithm === HYBRID ? ED25519 : HYBRID].key;
    await writeFile(file, list(entry(signer.key), entry(other)));
    expect(await run('fetch', '26.8', '--trusted-keys', file)).toEqual({
      code: EXIT_USAGE,
      out: '',
      err: `chtypes: the --trusted-keys file: entry 2 is of algorithm ${other.algorithm}; this channel requires ${algorithm}\n`,
    });
    expect(registry.requests).toEqual([]);
  });
});

describe('without a trust list, on a channel that has no default one', () => {
  it('the commands that judge a signature or an installed build end before any request, and the others do their work', async () => {
    const dir = await install(path.join(cache, 'v2'), BUILD, { signedBy: SIGNERS[ED25519] });
    registry.answer('tags/list', 200, JSON.stringify({ name: 'x', tags: ['26.8'] }));
    for (const argv of [['fetch', '26.8'], ['fetch', '26.8', '26.9'], ['fetch', '--all'], ['fetch', '--offline', '26.8'], ['resolve', '26.8'], ['resolve', '--offline', '26.8'], ['verify'], ['verify', '--strict'], ['prune'], ['prune', '--dry-run']]) {
      expect({ argv, ...(await run(...argv)) }).toEqual({ argv, code: EXIT_USAGE, out: '', err: `${TEXT_TRUST_NO_DEFAULT}\n` });
    }
    expect(registry.requests).toEqual([]);
    expect(existsSync(dir)).toBe(true);
    for (const argv of [['where'], ['where', '--strict'], ['list'], ['list', '--offline']]) expect({ argv, code: (await run(...argv)).code }).toEqual({ argv, code: EXIT_OK });
  });
});

describe('the option', () => {
  it.each([['list'], ['where'], ['prune']])('is refused by %s', async (command) => {
    const got = await run(command, '--trusted-keys', file);
    expect({ code: got.code, out: got.out }).toEqual({ code: EXIT_USAGE, out: '' });
    expect(got.err).toContain(`${command} does not take --trusted-keys`);
  });

  it('is ignored on the dev channel with its one warning, and the file is not opened', async () => {
    undo.push(useDevChannelForTests());
    const got = await run('verify', '--trusted-keys', path.join(tmp, 'no such file'));
    expect(got.code).toBe(EXIT_OK);
    expect(printed.match(/WARNING: the trustedKeys option is set and IGNORED/g)).toHaveLength(1);
  });
});

const NOT_READ = 'it cannot be read';
const MALFORMED = 'it is not one JSON document in UTF-8 that names each member once';
const SHAPE =
  'it does not hold exactly schema (the integer, written 1) and keys, a list whose entries hold exactly keyid, algorithm and public_key_hex, in lowercase hex';
const key = SIGNERS[ED25519].key;
const good = entry(key);
const text = JSON.stringify(good);
const badKey = { ...good, algorithm: HYBRID };

describe('the file', () => {
  beforeEach(() => void undo.push(useSignatureAlgorithmForTests(ED25519)));

  it.each<readonly [string, string | Buffer, string]>([
    ['nothing in it', '', MALFORMED],
    ['no JSON', '{"schema":1,', MALFORMED],
    ['two documents', `${list(good)}${list(good)}`, MALFORMED],
    ['a member twice', `{"schema":1,"schema":1,"keys":[${text}]}`, MALFORMED],
    ['a member of an entry twice', `{"schema":1,"keys":[${text.replace('{', `{"keyid":"${key.keyid}",`)}]}`, MALFORMED],
    ['bytes that are not UTF-8', Buffer.from([...Buffer.from(`{"schema":1,"keys":[${text}],"x":"`), 0xff, 0x22, 0x7d]), MALFORMED],
    ['a list', `[${text}]`, SHAPE],
    ...['1.0', '1e0', '1E0', '10e-1', '2', '0', '-1', 'true', '"1"', 'null', '[1]'].map((n) => [`the schema ${n}`, `{"schema":${n},"keys":[${text}]}`, SHAPE] as const),
    ['no schema', `{"keys":[${text}]}`, SHAPE],
    ['no keys member', '{"schema":1}', SHAPE],
    ['a member more', `{"schema":1,"keys":[${text}],"note":""}`, SHAPE],
    ['keys that are no list', `{"schema":1,"keys":${text}}`, SHAPE],
    ['an entry that is a string', `{"schema":1,"keys":["${key.publicKeyHex}"]}`, SHAPE],
    ['an entry with a member more', list({ ...good, note: '' }), SHAPE],
    ['an entry without a key id', list({ algorithm: ED25519, public_key_hex: key.publicKeyHex }), SHAPE],
    ['a key id in upper case', list({ ...good, keyid: 'ABCDEF0123456789' }), SHAPE],
    ['a key id of another length', list({ ...good, keyid: key.keyid.slice(1) }), SHAPE],
    ['a key id with a line break after it', list({ ...good, keyid: `${key.keyid}\n` }), SHAPE],
    ['a key in upper case', list({ ...good, public_key_hex: `AB${key.publicKeyHex.slice(2)}` }), SHAPE],
    ['a key of an odd number of digits', list({ ...good, public_key_hex: key.publicKeyHex.slice(1) }), SHAPE],
    ['an empty key', list({ ...good, public_key_hex: '' }), SHAPE],
    ['the wrong shape after an entry of another algorithm', list(badKey, { keyid: 1 }), SHAPE],
    ['no key', list(), 'it lists no key'],
    ['an unknown algorithm', list({ ...good, algorithm: 'ed25519' }), `entry 1 names an algorithm that is not one of ${ED25519}, ${HYBRID}`],
    ['another algorithm, before its length', list(good, badKey), `entry 2 is of algorithm ${HYBRID}; this channel requires ${ED25519}`],
    ['a key of another length', list({ ...good, public_key_hex: 'abcd' }), `entry 1 is 2 bytes; an ${ED25519} public key is 32`],
    ['a key of small order, before its key id', list({ ...good, public_key_hex: `01${'0'.repeat(62)}` }), 'entry 1 holds an Ed25519 public key of small order: anyone can sign for it'],
    ['the key id of another key', list(good, { ...good, keyid: '0'.repeat(16) }), 'entry 2 has a keyid that is not the id of its key'],
    ['65537 bytes', list(good).padEnd(65_537), 'it is over 65536 bytes'],
  ])('with %s is a usage error of every command that takes it, before any request, and nothing of it or its path is shown', async (_what, content, why) => {
    await writeFile(file, content);
    for (const argv of [['fetch', '26.8'], ['fetch', '--all'], ['resolve', '26.8'], ['resolve', '26.8', '--json'], ['verify']]) {
      expect({ argv, ...(await run(...argv, '--trusted-keys', file)) }).toEqual({ argv, code: EXIT_USAGE, out: '', err: `chtypes: the --trusted-keys file: ${why}\n` });
    }
    expect(printed).toBe('');
    expect(registry.requests).toEqual([]);
  });

  it('may be 65536 bytes long', async () => {
    await writeFile(file, list(good).padEnd(65_536));
    expect((await run('verify', '--trusted-keys', file)).code).toBe(EXIT_OK);
  });

  it('that is missing or a directory cannot be read', async () => {
    const dir = path.join(tmp, 'Zq7Dir');
    await mkdir(dir);
    for (const at of [file, dir, '']) {
      expect(await run('verify', '--trusted-keys', at)).toEqual({ code: EXIT_USAGE, out: '', err: `chtypes: the --trusted-keys file: ${NOT_READ}\n` });
    }
  });

  it('may be a pipe, which is read to the limit and no further', async () => {
    const pipe = path.join(tmp, 'Zq7Pipe');
    expect(spawnSync('mkfifo', [pipe]).status).toBe(0);
    const written = path.join(tmp, 'written.json');
    await writeFile(written, list(good));
    // The second writer never ends by itself, so a reader that waited for the end would not come back.
    const rows = [
      ['cat "$1" > "$2"', { code: EXIT_OK }],
      ['exec yes > "$2"', { code: EXIT_USAGE, out: '', err: 'chtypes: the --trusted-keys file: it is over 65536 bytes\n' }],
    ] as const;
    for (const [writes, want] of rows) {
      const writer = spawn('sh', ['-c', writes, 'sh', written, pipe], { stdio: 'ignore', detached: true });
      const ended = once(writer, 'exit');
      try {
        expect(await run('verify', '--trusted-keys', pipe)).toMatchObject(want);
        await ended;
      } finally {
        if (writer.exitCode === null && writer.signalCode === null) process.kill(-writer.pid!, 'SIGKILL');
      }
    }
  }, 10_000);
});

interface SharedCase {
  readonly name: string;
  readonly file: string | null;
  readonly ok: boolean;
  readonly text: string;
}
const SHARED = path.resolve(import.meta.dirname, '../../tests/fixtures/fetch-v2/trusted-keys');
const shared = existsSync(path.join(SHARED, 'cases.json')) ? (JSON.parse(readFileSync(path.join(SHARED, 'cases.json'), 'utf8')) as { cases: SharedCase[] }).cases : [];
describe.skipIf(shared.length === 0)('the shared files (tests/fixtures/fetch-v2/trusted-keys)', () => {
  it.each(shared)('$name', async (c) => {
    const got = await run('verify', '--trusted-keys', c.file === null ? path.join(tmp, 'missing') : path.join(SHARED, c.file));
    if (c.ok) expect({ code: got.code, printed }).toEqual({ code: EXIT_OK, printed: `${c.text}\n` });
    else expect(got).toEqual({ code: EXIT_USAGE, out: '', err: `${c.text}\n` });
  });
});
