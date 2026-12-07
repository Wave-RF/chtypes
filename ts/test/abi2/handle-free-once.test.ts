// A handle's native free runs at most once, whatever order close, a failing
// free, a lease and a collection arrive in. A second free of an address the
// library has reused would release another call's live handle.
import type { JsExternal } from 'ffi-rs';
import { describe, expect, it } from 'vitest';
import { HANDLE_INFO } from '../../src/abi2/decls.gen.js';
import { HANDLE_CLASSES } from '../../src/abi2/handles.js';
import type { RawApi } from '../../src/abi2/raw.js';

const KIND = 'chs_schema';
const FREE = HANDLE_INFO[KIND]?.free as string;

type Freed = { calls: unknown[]; raw: RawApi };

/** A fake image whose only function is the kind's free; it records each call, then throws if asked to. */
function recorder(throwAfter = false): Freed {
  const calls: unknown[] = [];
  const raw: RawApi = {
    [FREE]: (args: unknown[]) => {
      calls.push(args[0]);
      if (throwAfter) throw new Error('free failed after releasing');
      return undefined;
    },
  };
  return { calls, raw };
}

function make(raw: RawApi, tag: string) {
  const Class = HANDLE_CLASSES[KIND];
  if (Class === undefined) throw new Error('no class');
  return new Class(raw, { tag } as unknown as JsExternal);
}

async function collect(): Promise<void> {
  const gc = (globalThis as { gc?: () => void }).gc;
  expect(typeof gc, 'run under --expose-gc (vitest.config.ts passes it)').toBe('function');
  // Let the registry's cleanup callbacks run: a collection, then a macrotask turn, a few times.
  for (let i = 0; i < 5; i++) {
    gc?.();
    await new Promise((r) => setImmediate(r));
  }
}

describe('a handle is freed exactly once', () => {
  it('close, then close again', () => {
    const { calls, raw } = recorder();
    const h = make(raw, 'a');
    h.close();
    h.close();
    expect(calls).toHaveLength(1);
  });

  it('close, then a forced collection', async () => {
    const { calls, raw } = recorder();
    (() => make(raw, 'b').close())();
    await collect();
    expect(calls).toHaveLength(1);
  });

  it('a free that records and then throws: close throws, and a collection frees nothing more', async () => {
    const { calls, raw } = recorder(true);
    (() => {
      const h = make(raw, 'c');
      expect(() => h.close()).toThrow('free failed after releasing');
      expect(h.isFreed).toBe(true);
      expect(() => h.close()).not.toThrow();
    })();
    await collect();
    expect(calls).toHaveLength(1);
  });

  it('close while a lease is in flight: the last release frees, once', async () => {
    const { calls, raw } = recorder();
    (() => {
      const h = make(raw, 'd');
      h.lease();
      h.lease();
      h.close();
      expect(calls).toHaveLength(0);
      h.release();
      expect(calls).toHaveLength(0);
      h.release();
      expect(calls).toHaveLength(1);
      h.close();
    })();
    await collect();
    expect(calls).toHaveLength(1);
  });

  it('an abandoned handle is still freed by the finalizer, once', async () => {
    const { calls, raw } = recorder();
    (() => make(raw, 'e'))();
    await collect();
    expect(calls).toHaveLength(1);
  });
});
