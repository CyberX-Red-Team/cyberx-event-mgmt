import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// Plain Node unit tests (WebCrypto is global in Node >= 22). Runtime-only
// modules are aliased to small stubs; see test/stubs/.
export default defineConfig({
  resolve: {
    alias: {
      "cloudflare:workers": fileURLToPath(new URL("./test/stubs/cloudflare-workers.ts", import.meta.url)),
    },
  },
  test: {
    include: ["packages/**/*.test.ts", "workers/**/*.test.ts"],
    environment: "node",
  },
});
