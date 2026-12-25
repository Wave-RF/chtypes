/**
 * The one way this package reaches the native handle of one of its own
 * objects (`Server`, `Schema`, `Filter`, `Block`), whether the object is the
 * receiver of a method, an argument, or an option.
 *
 * NULL has a meaning of its own where a handle is optional: as a filter it is
 * "no filter", and as a server it is "the image's own server". So the object a
 * caller gives must never cross as NULL: `of` returns its handle or raises a
 * `UsageError`, before any call, and a closed handle refuses the call itself
 * (`Abi2Handle.ptr` and `lease`). `of` reads the handle from a `WeakMap` that only
 * an object's own constructor writes, so an object made any other way (from its
 * prototype, a copy, a `Proxy`) has none and is refused.
 */

import { Abi2Handle, usageError } from './abi2/index.js';
import { HANDLE_INFO } from './abi2/decls.gen.js';

export class Objects<H extends Abi2Handle> {
  readonly #className: string;
  readonly #handles = new WeakMap<object, H>();

  constructor(className: string) {
    this.#className = className;
  }

  /** Record a new object's handle, as its constructor does. Anything but a handle of this kind that this package made records nothing, so the object is refused wherever it is used. */
  made(object: object, handle: H): void {
    if (handle instanceof Abi2Handle && HANDLE_INFO[handle.kind]?.className === this.#className) this.#handles.set(object, handle);
  }

  /** The object's handle. An object with none, and any other value, is a `UsageError`. */
  of(object: unknown): H {
    const handle = typeof object === 'object' && object !== null ? this.#handles.get(object) : undefined;
    if (handle === undefined) throw usageError(`${kindOf(object)} is not a ${this.#className} made by this package`);
    return handle;
  }

  /** Close the object's handle; idempotent. An object with no handle is a `UsageError`. */
  close(object: object): void {
    this.of(object).close();
  }
}

function kindOf(v: unknown): string {
  if (v === null) return 'null';
  return typeof v === 'object' ? 'this object' : `a ${typeof v}`;
}

/** Start an asynchronous call: a refusal before it is a rejection, never a throw. */
export function asRejection<T>(start: () => Promise<T>): Promise<T> {
  try {
    return start();
  } catch (err) {
    return Promise.reject(err);
  }
}
