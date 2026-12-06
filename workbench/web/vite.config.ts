import fs from "node:fs";
import path from "node:path";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

/**
 * Copies self-hosted pdf.js CMaps and standard fonts into `dist/assets/pdfjs/`
 * (and serves them in dev mode) so PDF rendering makes zero external CDN calls
 * on corporate VPN or air-gapped networks.
 */
function copyPdfJsAssetsPlugin(): Plugin {
  const pdfJsRoot = path.resolve(__dirname, "node_modules/pdfjs-dist");
  const cmapsSrc = path.join(pdfJsRoot, "cmaps");
  const fontsSrc = path.join(pdfJsRoot, "standard_fonts");

  return {
    name: "workbench-self-hosted-pdfjs-assets",
    configureServer(server) {
      server.middlewares.use("/assets/pdfjs", (req, res, next) => {
        const reqPath = (req.url || "").split("?")[0].replace(/^\/+/, "");
        if (!reqPath || reqPath.includes("..")) {
          next();
          return;
        }
        const candidate = path.resolve(pdfJsRoot, reqPath);
        if (!candidate.startsWith(pdfJsRoot + path.sep) || !fs.existsSync(candidate)) {
          next();
          return;
        }
        if (fs.statSync(candidate).isFile()) {
          res.setHeader("Cache-Control", "public, max-age=3600");
          fs.createReadStream(candidate).pipe(res);
          return;
        }
        next();
      });
    },
    closeBundle() {
      const outDir = path.resolve(__dirname, "dist/assets/pdfjs");
      if (fs.existsSync(cmapsSrc)) {
        fs.cpSync(cmapsSrc, path.join(outDir, "cmaps"), { recursive: true });
      }
      if (fs.existsSync(fontsSrc)) {
        fs.cpSync(fontsSrc, path.join(outDir, "standard_fonts"), { recursive: true });
      }
    },
  };
}

export default defineConfig({
  plugins: [react(), copyPdfJsAssetsPlugin()],
  worker: {
    format: "es",
  },
  server: {
    port: 5173,
    proxy: {
      "/gw": "http://127.0.0.1:8080",
      "/health": "http://127.0.0.1:8080",
      "/metrics": "http://127.0.0.1:8080",
    },
  },
  test: {
    environment: "jsdom",
    globals: false,
    include: ["src/__tests__/**/*.test.{ts,tsx}"],
  },
});
