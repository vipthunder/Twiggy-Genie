import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  // Same-origin in development, so no CORS setup is needed to get started.
  server: { proxy: { "/api": "http://127.0.0.1:8000" } },
});
