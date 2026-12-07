// A non-NULL error object is freed exactly once on every non-OK path, including
// when reading its fields throws, and never on an OK status.
//
// `rawCall` marshals real ffi-rs pointer slots; the fake native function below
// stores a non-NULL pointer value into the error slot with libc `memcpy`, the
// way the library writes one. The pointer is never dereferenced: every accessor
// is itself a fake.
import { createPointer, DataType, type JsExternal, load, open } from 'ffi-rs';
import { beforeAll, describe, expect, it } from 'vitest';
import { SYMBOL } from '../../src/abi2/decls.gen.js';
import { checkStatus, NULL_EXTERNAL, type RawApi, rawCall } from '../../src/abi2/raw.js';
import { Status } from '../../src/abi2/vocab.gen.js';

const LIBC = 'error-free-once-libc';
const NON_NULL = 0x1000;

beforeAll(() => {
  open({ library: LIBC, path: '' });
});

/** Store `value` in the 8-byte cell `slot` points at. */
function poke(slot: JsExternal, value: number): void {
  const src = createPointer({ paramsType: [DataType.U64], paramsValue: [value] });
  load({
    library: LIBC,
    funcName: 'memcpy',
    retType: DataType.External,
    paramsType: [DataType.External, DataType.External, DataType.U64],
    paramsValue: [slot, src[0] as JsExternal, 8],
  });
}

interface Fake {
  raw: RawApi;
  frees: unknown[];
}

/**
 * A fake image for `chs_live_handles` (out_handle, out_error, status). It
 * answers `status`, writes a non-NULL error pointer when `setErr`, and throws
 * from the error's `throwIn` accessor when given.
 */
function fake(status: number, setErr: boolean, throwIn?: string): Fake {
  const frees: unknown[] = [];
  const accessor = (name: string, value: unknown) => (): unknown => {
    if (name === throwIn) throw new Error(`${name} failed`);
    return value;
  };
  const raw: RawApi = {
    [SYMBOL.LIVE_HANDLES]: (args: unknown[]) => {
      if (setErr) poke(args[1] as JsExternal, NON_NULL);
      return status;
    },
    [SYMBOL.ERROR_CH_CODE]: accessor('ch_code', 7),
    [SYMBOL.ERROR_CH_NAME]: accessor('ch_name', NULL_EXTERNAL),
    [SYMBOL.ERROR_MESSAGE]: accessor('message', NULL_EXTERNAL),
    [SYMBOL.ERROR_COLUMN]: accessor('column', NULL_EXTERNAL),
    [SYMBOL.ERROR_REASON]: accessor('reason', NULL_EXTERNAL),
    [SYMBOL.ERROR_FREE]: (args: unknown[]) => {
      frees.push(args[0]);
      return undefined;
    },
  };
  return { raw, frees };
}

describe('an error object is freed exactly once', () => {
  it('a non-OK status with an error: one free, fields copied', () => {
    const { raw, frees } = fake(Status.InvalidArgument, true);
    const result = rawCall(raw, SYMBOL.LIVE_HANDLES, []);
    expect(frees).toHaveLength(1);
    expect(result.outcome === 'status' && result.error?.chCode).toBe(7);
  });

  it.each(['ch_code', 'ch_name', 'message', 'column', 'reason'])('a read of %s that throws: it propagates, one free', (field) => {
    const { raw, frees } = fake(Status.InvalidArgument, true, field);
    expect(() => rawCall(raw, SYMBOL.LIVE_HANDLES, [])).toThrow(`${field} failed`);
    expect(frees).toHaveLength(1);
  });

  it('OK, even with a set error slot: no free', () => {
    const { raw, frees } = fake(Status.Ok, true);
    const result = rawCall(raw, SYMBOL.LIVE_HANDLES, []);
    expect(frees).toHaveLength(0);
    expect(result.outcome === 'status' && result.error).toBeNull();
  });

  it('a non-OK status with no error: no free, and an internal error from checkStatus', () => {
    const { raw, frees } = fake(Status.InvalidArgument, false);
    const result = rawCall(raw, SYMBOL.LIVE_HANDLES, []);
    expect(frees).toHaveLength(0);
    expect(() => checkStatus(result)).toThrow(/no error object/);
  });
});
