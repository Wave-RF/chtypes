/**
 * What `piped-child.mjs` calls in the process of its own.
 * test/ocifetch/conformance.test.ts puts its function here as it loads: a test
 * file exports nothing itself.
 */
export const piped: { runCase?: (spec: string) => Promise<void> } = {};
