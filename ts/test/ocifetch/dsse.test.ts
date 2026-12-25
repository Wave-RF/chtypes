/**
 * Trust (`docs/guides/fetch-v1.md` §4): DSSE PAE against the published test
 * vector, ed25519 verify/refuse, the statement content checks, and the
 * duplicate-key refusal `../../src/json.ts`'s reader makes possible. None of
 * this needs the fixtures tree (`CHTYPES_V1_CONFORMANCE`) — it exercises the
 * hand-written verifier directly, the same primitive the conformance suite
 * will drive end to end once lane 0B's fixtures exist.
 */

import type { KeyObject } from 'node:crypto';
import { generateKeyPairSync, sign as cryptoSign } from 'node:crypto';
import { describe, expect, it } from 'vitest';
import {
  checkArtifactStatement,
  checkGenericStatement,
  dssePAE,
  isReadableBundle,
  parseJsonNoDuplicates,
  parseStatement,
  requireBundleLayer,
  skippedDetail,
  verifyBundleSignature,
  versionWithinRequest,
} from '../../src/ocifetch/dsse.js';
import { verifyEd25519 } from '../../src/ocifetch/ed25519.js';
import { ArtifactCorruptError } from '../../src/ocifetch/errors.js';
import { DSSE_MAX_SIGNATURES, DSSE_PAYLOAD_TYPE, MEDIA_TYPE_BUNDLE } from '../../src/ocifetch/constants.gen.js';
import type { TrustedKey } from '../../src/ocifetch/types.js';
import { useFetchV1ForTests } from '../support/active.js';

// This file tests the v1 fetch contract that the ABI v2 dev channel narrows
// (src/ocifetch/channel.ts): its fixtures name their own registry and key, and
// write schema-1 records, abi-1 predicates and locks. The dev channel's own
// rules (spec/abi-v2/docs.md r5, r6) are test/ocifetch/devchannel.test.ts and
// test/cli-devchannel.test.ts.
useFetchV1ForTests();

function freshKey(): { trusted: TrustedKey; privateKey: KeyObject } {
  const { publicKey, privateKey }: { publicKey: KeyObject; privateKey: KeyObject } = generateKeyPairSync('ed25519');
  const jwk = publicKey.export({ format: 'jwk' }) as { x: string };
  const hex = Buffer.from(jwk.x, 'base64url').toString('hex');
  return { trusted: { keyid: hex.slice(0, 16), algorithm: 'Ed25519', publicKeyHex: hex }, privateKey };
}

function bundleFor(statement: unknown, privateKey: KeyObject, keyid: string): Buffer {
  const payload = Buffer.from(JSON.stringify(statement), 'utf8');
  const pae = dssePAE(DSSE_PAYLOAD_TYPE, payload);
  const sig = cryptoSign(null, pae, privateKey);
  const bundle = {
    mediaType: 'application/vnd.dev.sigstore.bundle.v0.3+json',
    verificationMaterial: { publicKey: { hint: keyid } },
    dsseEnvelope: {
      payload: payload.toString('base64'),
      payloadType: DSSE_PAYLOAD_TYPE,
      signatures: [{ sig: sig.toString('base64'), keyid }],
    },
  };
  return Buffer.from(JSON.stringify(bundle), 'utf8');
}

const SUBJECT_DIGEST = 'a'.repeat(64);

function statementFor(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    _type: 'https://in-toto.io/Statement/v1',
    subject: [{ name: 'chtypes-26.8.15.10-linux-arm64.tar.zst', digest: { sha256: SUBJECT_DIGEST } }],
    predicateType: 'https://artifacts.wavehouse.dev/spec/artifact/v1',
    predicate: {
      abi: 1,
      abi_fingerprint: `sha256:${'b'.repeat(64)}`,
      clickhouse_version: '26.8.15.10',
      channel: 'lts',
      clickhouse_minor: '26.8',
      clickhouse_commit: 'c'.repeat(40),
      os: 'linux',
      arch: 'arm64',
      build: '20261001.183455',
      core_commit: 'd'.repeat(40),
      inputs_sha256: 'e'.repeat(64),
      library: 'libchtypes.so',
      library_sha256: 'f'.repeat(64),
      library_bytes: 241000000,
      ...overrides,
    },
  };
}

describe('dssePAE', () => {
  it('matches the published DSSE test vector', () => {
    const pae = dssePAE('http://example.com/HelloWorld', Buffer.from('hello world', 'utf8'));
    expect(pae.toString('utf8')).toBe('DSSEv1 29 http://example.com/HelloWorld 11 hello world');
  });
});

describe('verifyEd25519', () => {
  it('verifies a real signature and refuses a tampered message or wrong key', () => {
    const { trusted, privateKey } = freshKey();
    const message = Buffer.from('chtypes trust check');
    const sig = cryptoSign(null, message, privateKey);
    expect(verifyEd25519(trusted.publicKeyHex, message, sig)).toBe(true);
    expect(verifyEd25519(trusted.publicKeyHex, Buffer.from('tampered'), sig)).toBe(false);
    const other = freshKey();
    expect(verifyEd25519(other.trusted.publicKeyHex, message, sig)).toBe(false);
  });
});

describe('verifyBundleSignature', () => {
  it('verifies against a trusted key and returns the payload', () => {
    const { trusted, privateKey } = freshKey();
    const statement = statementFor();
    const bundleBytes = bundleFor(statement, privateKey, trusted.keyid);
    const result = verifyBundleSignature(bundleBytes, [trusted]);
    expect(result).toBeDefined();
    expect(result?.signedBy).toBe(trusted.keyid);
    expect(JSON.parse(result?.payload.toString('utf8') ?? '{}')).toEqual(statement);
  });

  it('returns undefined (never throws) for a bundle no trusted key signed — the caller tries the next referrer', () => {
    const { privateKey } = freshKey();
    const untrusted = freshKey();
    const statement = statementFor();
    const bundleBytes = bundleFor(statement, privateKey, 'whoever');
    const result = verifyBundleSignature(bundleBytes, [untrusted.trusted]);
    expect(result).toBeUndefined();
  });

  it('returns undefined for unparseable bundle JSON rather than throwing', () => {
    const { trusted } = freshKey();
    const result = verifyBundleSignature(Buffer.from('not json'), [trusted]);
    expect(result).toBeUndefined();
  });

  it('returns undefined when the envelope payloadType is not the in-toto one', () => {
    const { trusted, privateKey } = freshKey();
    const payload = Buffer.from(JSON.stringify(statementFor()), 'utf8');
    const wrongType = 'application/something-else';
    const pae = dssePAE(wrongType, payload);
    const sig = cryptoSign(null, pae, privateKey);
    const bundle = {
      dsseEnvelope: {
        payload: payload.toString('base64'),
        payloadType: wrongType,
        signatures: [{ sig: sig.toString('base64'), keyid: trusted.keyid }],
      },
    };
    const result = verifyBundleSignature(Buffer.from(JSON.stringify(bundle)), [trusted]);
    expect(result).toBeUndefined();
  });
});

describe('isReadableBundle', () => {
  const { trusted, privateKey } = freshKey();
  const good = bundleFor(statementFor(), privateKey, trusted.keyid);
  const edit = (change: (envelope: Record<string, unknown>) => void): Buffer => {
    const doc = JSON.parse(good.toString('utf8')) as { dsseEnvelope: Record<string, unknown> };
    change(doc.dsseEnvelope);
    return Buffer.from(JSON.stringify(doc), 'utf8');
  };

  it('reads a bundle whether or not a trusted key signed it', () => {
    expect(isReadableBundle(good)).toBe(true);
    expect(verifyBundleSignature(good, [trusted])?.signedBy).toBe(trusted.keyid);
    expect(verifyBundleSignature(good, [freshKey().trusted])).toBeUndefined();
  });

  it.each([
    ['not JSON', Buffer.from('not json\n', 'utf8')],
    ['empty', Buffer.alloc(0)],
    ['a JSON array', Buffer.from('[]\n', 'utf8')],
    ['a JSON string', Buffer.from('"text"', 'utf8')],
    ['no envelope', Buffer.from('{"mediaType":"application/vnd.example.bundle+json"}', 'utf8')],
    ['another payloadType', edit((e) => { e['payloadType'] = 'application/vnd.example.payload+json'; })],
    ['a payload that is not base64', edit((e) => { e['payload'] = 'not base64 !'; })],
    ['a payload that is not a string', edit((e) => { e['payload'] = 7; })],
    ['no signatures', edit((e) => { e['signatures'] = []; })],
    ['a key twice in the bundle', Buffer.from(good.toString('utf8').replace('{', '{"mediaType":"application/vnd.example+json",'), 'utf8')],
    ['a key twice in the envelope', Buffer.from(good.toString('utf8').replace('"payloadType":', '"payloadType":"x","payloadType":'), 'utf8')],
    ['a key twice in a signature', Buffer.from(good.toString('utf8').replace('"sig":', '"sig":"AAAA","sig":'), 'utf8')],
    ['signatures that are not a list', edit((e) => { e['signatures'] = {}; })],
  ])('does not read %s, and it does not verify', (_name, bytes) => {
    expect(isReadableBundle(bytes)).toBe(false);
    expect(verifyBundleSignature(bytes, [trusted])).toBeUndefined();
  });

  it('reads an envelope at the signature cap, and not one over it', () => {
    const repeated = (n: number): Buffer =>
      edit((e) => {
        const [one] = e['signatures'] as unknown[];
        e['signatures'] = Array.from({ length: n }, () => one);
      });
    const atCap = repeated(DSSE_MAX_SIGNATURES);
    expect(isReadableBundle(atCap)).toBe(true);
    expect(verifyBundleSignature(atCap, [trusted])?.signedBy).toBe(trusted.keyid);
    const overCap = repeated(DSSE_MAX_SIGNATURES + 1);
    expect(isReadableBundle(overCap)).toBe(false);
    expect(verifyBundleSignature(overCap, [trusted])).toBeUndefined();
  });
});

describe('requireBundleLayer', () => {
  const referrer = (mediaType: string) => ({
    digest: `sha256:${'a'.repeat(64)}`,
    bytes: Buffer.alloc(0),
    layer: { mediaType, digest: `sha256:${'b'.repeat(64)}`, size: 1 },
    config: undefined,
  });

  it('accepts a referrer whose layer is of the bundle media type', () => {
    expect(() => requireBundleLayer(referrer(MEDIA_TYPE_BUNDLE))).not.toThrow();
  });

  it('refuses a referrer whose layer is of another media type', () => {
    expect(() => requireBundleLayer(referrer('application/vnd.example.layer+json'))).toThrow(ArtifactCorruptError);
    expect(() => requireBundleLayer(referrer(''))).toThrow(ArtifactCorruptError);
  });
});

describe('skippedDetail', () => {
  it('is empty when nothing was skipped, and names the count otherwise', () => {
    expect(skippedDetail(0)).toBe('');
    expect(skippedDetail(1)).toBe('; unreadable referrers skipped: 1');
    expect(skippedDetail(3)).toBe('; unreadable referrers skipped: 3');
  });
});

describe('parseJsonNoDuplicates', () => {
  it('parses an ordinary object', () => {
    expect(parseJsonNoDuplicates(Buffer.from('{"a":1,"b":"two"}'))).toEqual({ a: 1, b: 'two' });
  });

  it('refuses a duplicate key at the top level', () => {
    expect(() => parseJsonNoDuplicates(Buffer.from('{"a":1,"a":2}'))).toThrow(ArtifactCorruptError);
  });

  it('refuses a duplicate key nested inside the predicate', () => {
    const bytes = JSON.stringify(statementFor()).replace('"abi":1,', '"abi":1,"abi":2,');
    expect(() => parseJsonNoDuplicates(Buffer.from(bytes))).toThrow(ArtifactCorruptError);
  });

  it('refuses bytes that are not a single JSON value', () => {
    expect(() => parseJsonNoDuplicates(Buffer.from('not json'))).toThrow(ArtifactCorruptError);
  });
});

function asBuffer(value: string): Buffer {
  return Buffer.from(value, 'utf8');
}

describe('parseStatement', () => {
  it('parses a well-formed statement', () => {
    const statement = parseStatement(asBuffer(JSON.stringify(statementFor())));
    expect(statement.predicateType).toBe('https://artifacts.wavehouse.dev/spec/artifact/v1');
    expect(statement.subject[0]?.digest.sha256).toBe(SUBJECT_DIGEST);
  });

  it('refuses a statement with no subject', () => {
    const bad = statementFor();
    delete (bad as Record<string, unknown>)['subject'];
    expect(() => parseStatement(asBuffer(JSON.stringify(bad)))).toThrow(ArtifactCorruptError);
  });
});

describe('versionWithinRequest', () => {
  it('an exact four-part request must equal exactly', () => {
    expect(versionWithinRequest('26.8.15.10', '26.8.15.10')).toBe(true);
    expect(versionWithinRequest('26.8.15.11', '26.8.15.10')).toBe(false);
  });

  it('a floating request is a component prefix', () => {
    expect(versionWithinRequest('26.8.15.10', '26.8')).toBe(true);
    expect(versionWithinRequest('26.8.15.10', '26.8.15')).toBe(true);
    expect(versionWithinRequest('26.7.15.10', '26.8')).toBe(false);
  });

  it('a request with more components than the actual version is never within it', () => {
    expect(versionWithinRequest('26.8', '26.8.15.10')).toBe(false);
  });
});

describe('checkArtifactStatement', () => {
  const layerDigest = `sha256:${SUBJECT_DIGEST}`;

  it('accepts a matching statement and returns the predicate', () => {
    const statement = parseStatement(asBuffer(JSON.stringify(statementFor())));
    const predicate = checkArtifactStatement(statement, 'https://artifacts.wavehouse.dev/spec/artifact/v1', layerDigest, {
      os: 'linux',
      arch: 'arm64',
      requestedSpelling: '26.8',
    });
    expect(predicate.clickhouse_version).toBe('26.8.15.10');
  });

  it('refuses predicateType mismatch', () => {
    const statement = parseStatement(asBuffer(JSON.stringify(statementFor())));
    expect(() =>
      checkArtifactStatement(statement, 'https://artifacts.wavehouse.dev/spec/goldens/v1', layerDigest, {
        os: 'linux',
        arch: 'arm64',
        requestedSpelling: '26.8',
      }),
    ).toThrow(ArtifactCorruptError);
  });

  it('refuses a subject digest that does not match the manifest layer', () => {
    const statement = parseStatement(asBuffer(JSON.stringify(statementFor())));
    expect(() =>
      checkArtifactStatement(statement, 'https://artifacts.wavehouse.dev/spec/artifact/v1', `sha256:${'0'.repeat(64)}`, {
        os: 'linux',
        arch: 'arm64',
        requestedSpelling: '26.8',
      }),
    ).toThrow(ArtifactCorruptError);
  });

  it('refuses a wrong platform', () => {
    const statement = parseStatement(asBuffer(JSON.stringify(statementFor())));
    expect(() =>
      checkArtifactStatement(statement, 'https://artifacts.wavehouse.dev/spec/artifact/v1', layerDigest, {
        os: 'darwin',
        arch: 'arm64',
        requestedSpelling: '26.8',
      }),
    ).toThrow(ArtifactCorruptError);
  });

  it('refuses a version outside the request', () => {
    const statement = parseStatement(asBuffer(JSON.stringify(statementFor())));
    expect(() =>
      checkArtifactStatement(statement, 'https://artifacts.wavehouse.dev/spec/artifact/v1', layerDigest, {
        os: 'linux',
        arch: 'arm64',
        requestedSpelling: '26.9',
      }),
    ).toThrow(ArtifactCorruptError);
  });

  it('refuses abi_revision in place of abi (never readable as v0 revision 1)', () => {
    const bad = statementFor({ abi: undefined, abi_revision: 1 });
    delete (bad['predicate'] as Record<string, unknown>)['abi'];
    const statement = parseStatement(asBuffer(JSON.stringify(bad)));
    expect(() =>
      checkArtifactStatement(statement, 'https://artifacts.wavehouse.dev/spec/artifact/v1', layerDigest, {
        os: 'linux',
        arch: 'arm64',
        requestedSpelling: '26.8',
      }),
    ).toThrow(ArtifactCorruptError);
  });
});

describe('checkGenericStatement', () => {
  it('checks only predicateType and subject digest', () => {
    const statement = parseStatement(asBuffer(JSON.stringify(statementFor({ library: undefined }))));
    expect(() =>
      checkGenericStatement(statement, 'https://artifacts.wavehouse.dev/spec/artifact/v1', `sha256:${SUBJECT_DIGEST}`),
    ).not.toThrow();
    expect(() => checkGenericStatement(statement, 'https://artifacts.wavehouse.dev/spec/goldens/v1', `sha256:${SUBJECT_DIGEST}`)).toThrow(
      ArtifactCorruptError,
    );
  });
});
