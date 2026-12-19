/// <reference types="vitest" />
import { availableParallelism } from "node:os";

import { defineConfig } from "vitest/config";
import tsconfigPaths from "vite-tsconfig-paths";

/**
 * Component-test config, deliberately separate from `vite.config.ts`.
 *
 * The app config loads `@react-router/dev`, which wants to build the whole
 * route tree from `app/routes.ts`. A component test renders one page against
 * fixture payloads, so it needs the `~/*` path alias and nothing else.
 */
export default defineConfig({
  plugins: [tsconfigPaths()],
  test: {
    environment: "jsdom",
    setupFiles: ["./app/test/setup.ts"],
    include: ["app/**/*.test.{ts,tsx}"],
    css: false,
    restoreMocks: true,
    // A page rendered in jsdom takes a second or two alone and several when
    // every file runs at once (a worker per core): page tests failed on the
    // default 5 s in full runs and passed alone.
    testTimeout: 20_000,
    // At most 8 workers, and one fewer than the machine's threads. A worker
    // per thread (63 on a 64-thread machine) ran out of time in full runs that
    // pass with 8; CI's 4-core runner keeps its 3.
    maxWorkers: Math.max(1, Math.min(8, availableParallelism() - 1)),
  },
});
