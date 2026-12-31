import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// Tauri serves the dev build from a fixed port and reads dist/ for a release
// (src-tauri/tauri.conf.json: devUrl, frontendDist).
const host = process.env.TAURI_DEV_HOST;

export default defineConfig({
  plugins: [react(), tailwindcss()],
  clearScreen: false,
  // loro-crdt (DocEditor's live text): its browser build in the app, dev server included (its
  // dev entry imports the .wasm as a module, which needs a plugin), kept out of the dependency
  // pre-bundle so the .wasm stays beside it. Tests run Node's build, as loro-codemirror does there.
  resolve: process.env.VITEST ? {} : { alias: [{ find: /^loro-crdt$/, replacement: "loro-crdt/browser" }] },
  optimizeDeps: { exclude: ["loro-crdt"] },
  worker: { format: "es" },
  server: {
    port: 1420,
    strictPort: true,
    host: host || false,
    hmr: host ? { protocol: "ws", host, port: 1421 } : undefined,
    watch: { ignored: ["**/src-tauri/**"] },
  },
  build: {
    // The webviews Tauri 2 runs on: WebKit on macOS / Linux, WebView2 on Windows.
    target: process.env.TAURI_ENV_PLATFORM === "windows" ? "chrome105" : "safari15",
    sourcemap: !!process.env.TAURI_ENV_DEBUG,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    // Concurrent local Brindle checks share the host. Keep each jsdom run bounded.
    ...(process.env.BRINDLE_BASE_BRANCH && !process.env.CI ? { maxWorkers: 2 } : {}),
    // Screen tests drive a fake engine through several renders; on a machine running many
    // agents at once some take 6-7s, so 5s made them fail at random.
    testTimeout: 15_000,
    include: ["src/**/*.test.{ts,tsx}", "scripts/**/*.test.{ts,mjs}"],
  },
});
