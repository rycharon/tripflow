import { defineConfig } from "vite";

export default defineConfig({
  server: { proxy: { "/api": "http://127.0.0.1:8014", "/_AMapService": "http://127.0.0.1:8014" } },
  build: { outDir: "dist", emptyOutDir: true, chunkSizeWarningLimit: 1600 },
});
