import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";
export default defineConfig({
  root: "web",
  base: "./",
  plugins: [react()],
  build: {
    outDir: "../dist",
    emptyOutDir: true,
    target: "es2022",
    rolldownOptions: {
      input: {
        match: fileURLToPath(new URL("./web/index.html", import.meta.url)),
        tournament: fileURLToPath(
          new URL("./web/tournament.html", import.meta.url),
        ),
      },
    },
  },
  server: {
    proxy: {
      "/client-sprites": "http://127.0.0.1:43127",
      "/health": "http://127.0.0.1:43127",
      "/v1": "http://127.0.0.1:43127",
    },
  },
});
