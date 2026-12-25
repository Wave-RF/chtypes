/** What `vitest` is in test/support/piped-child.mjs: declaring a suite or a test does nothing. */
const declare = (): (() => void) => () => {};
const nothing = Object.assign(() => {}, { skipIf: declare, runIf: declare, each: declare });

export const describe = nothing;
export const it = nothing;
export const afterAll = nothing;
export const expect = nothing;
/** A value made before the imports is still made; a module is never replaced, so the case runs on the real ones. */
export const vi = Object.assign(() => {}, { hoisted: <T>(make: () => T): T => make(), mock: () => {} });
