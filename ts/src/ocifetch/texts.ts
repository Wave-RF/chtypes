/**
 * The shared texts with places in them (`spec/fetch-v1/constants.json`,
 * `texts`), filled in. The texts themselves are generated
 * (`constants.gen.ts`), so every binding prints the same words.
 */

import { TEXT_ALGORITHM_UNAVAILABLE } from './constants.gen.js';

/**
 * `text` with each `{name}` that `values` holds replaced by its value. One pass:
 * a value that itself reads like a place, or holds a `$`, is put in as it is.
 */
export function fillText(text: string, values: Readonly<Record<string, string>>): string {
  return text.replace(/\{([a-z]+)\}/g, (place, name: string) => (Object.hasOwn(values, name) ? values[name]! : place));
}

/** That this installation cannot verify `algorithm`: what it lacks, and what puts it right. */
export function algorithmUnavailable(algorithm: string, missing: string): string {
  return fillText(TEXT_ALGORITHM_UNAVAILABLE, { algorithm, missing, fix: 'reinstall @wavehouse/chtypes with the exact @noble/post-quantum version it names' });
}
