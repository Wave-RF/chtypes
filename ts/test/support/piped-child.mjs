/**
 * One conformance case in a process of its own (`runPiped` in
 * test/ocifetch/conformance.test.ts): that file loaded by Vite with
 * vitest.config.ts, so its channel selectors are in effect as they are under
 * vitest, but with nothing of vitest's around the process's streams or console.
 * It writes nothing to either stream itself.
 */
import path from 'node:path';
import { createServer } from 'vite';

const ts = path.resolve(import.meta.dirname, '../..');
const server = await createServer({
  root: ts,
  configFile: path.join(ts, 'vitest.config.ts'),
  logLevel: 'silent',
  appType: 'custom',
  server: { middlewareMode: true, hmr: false, ws: false, watch: null },
  optimizeDeps: { noDiscovery: true },
  // The file declares its tests as it loads; here nothing runs them.
  resolve: { alias: { vitest: path.join(ts, 'test/support/no-vitest.ts') } },
  ssr: { noExternal: ['vitest'] },
});
await server.ssrLoadModule('/test/ocifetch/conformance.test.ts');
const { piped } = await server.ssrLoadModule('/test/support/piped.ts');
await piped.runCase(process.argv[2]);
await server.close();
