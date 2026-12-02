/* The website's doc reader (npm run build:web): src/web/main.tsx built into dist-web/ for
   pawdelta-web to vendor. Hashed JS and CSS under assets/, with relative URLs between them so the
   site can serve the folder from any path, and one manifest.json (Vite's manifest) naming the entry's
   script and stylesheet: manifest["src/web/main.tsx"].file and .css. Nothing of it ships in the app. */
import { resolve } from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

const app = resolve(import.meta.dirname, "..");

export default defineConfig({
  root: app,
  base: "./",
  plugins: [react(), tailwindcss()],
  // loro-crdt's browser build, as the app's (vite.config.ts): the live review reads a frozen version's snapshot.
  resolve: { alias: [{ find: /^loro-crdt$/, replacement: "loro-crdt/browser" }] },
  optimizeDeps: { exclude: ["loro-crdt"] },
  build: {
    outDir: resolve(app, "dist-web"),
    emptyOutDir: true,
    manifest: "manifest.json",
    // The browsers the website supports: the app's webviews' floor.
    target: "safari15",
    chunkSizeWarningLimit: 4000,
    rolldownOptions: { input: resolve(app, "src/web/main.tsx") },
  },
});
