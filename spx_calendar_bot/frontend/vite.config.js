import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev server: http://localhost:5173, API calls (/api/*) are forwarded to the Python backend.
export default defineConfig({
  plugins: [react()],
  build: { chunkSizeWarningLimit: 900 },   // recharts is large; one bundle is fine for a local app
  server: {
    port: 5173,
    proxy: { "/api": "http://127.0.0.1:8000" },
  },
});
