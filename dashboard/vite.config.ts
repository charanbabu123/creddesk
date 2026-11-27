import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The API serves the production build at /dashboard (SPEC §26). In development, Vite proxies the
// API paths to the local FastAPI server so the browser only ever talks to localhost.
const api = "http://localhost:8000";

export default defineConfig({
  base: "/dashboard/",
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: true,
    host: "localhost",
    proxy: {
      "/metrics": api,
      "/reports": api,
      "/admin": api,
      "/assist": api,
      "/health": api,
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    chunkSizeWarningLimit: 600,
    rollupOptions: {
      output: { manualChunks: { charts: ["recharts"], react: ["react", "react-dom", "react-router"] } },
    },
  },
});
