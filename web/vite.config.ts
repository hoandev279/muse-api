import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// "npm run dev": trang chạy ở :5173, mọi lời gọi tới server Python (:8331).
const backend = "http://127.0.0.1:8331";
const proxied = ["/ui-api", "/media", "/asset-preview", "/asset-thumb", "/reference-preview", "/login", "/logout", "/setup"];

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "dist",
    // Không dùng "assets/": trùng đường dẫn của tab Assets (/assets).
    assetsDir: "static",
    emptyOutDir: true,
    chunkSizeWarningLimit: 900,
  },
  server: {
    proxy: Object.fromEntries(
      proxied.map((path) => [path, { target: backend, ws: path === "/ui-api" }]),
    ),
  },
});
