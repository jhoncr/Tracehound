/**
 * Dedicated PDF Extraction Web Worker (`pdf.worker.ts`).
 *
 * Uses `pdfjs-dist` strictly with self-hosted assets:
 *  - `cMapUrl: "/assets/pdfjs/cmaps/"`
 *  - `standardFontDataUrl: "/assets/pdfjs/standard_fonts/"`
 *  - `isEvalSupported: false`
 *  - `enableXfa: false`
 *
 * Enforces the 500-page extraction cap, reports per-page progress, supports
 * mid-extraction cancellation, and detects scanned PDFs (`avgCharsPerPage < 20`).
 */

import * as pdfjsLib from "pdfjs-dist";

export type PdfWorkerRequest =
  | {
      id: number;
      op: "extract";
      data: ArrayBuffer;
      maxPages: number;
      scannedThreshold: number;
    }
  | { id: number; op: "cancel" };

export type PdfWorkerResponse =
  | { id: number; type: "progress"; currentPage: number; totalPages: number }
  | {
      id: number;
      type: "done";
      pageCount: number;
      extractedPageCount: number;
      pages: string[];
      avgCharsPerPage: number;
      isScannedPdf: boolean;
    }
  | { id: number; type: "cancelled" }
  | { id: number; type: "error"; error: string };

interface WorkerGlobalLike {
  onmessage: ((ev: MessageEvent<PdfWorkerRequest>) => void) | null;
  postMessage(message: PdfWorkerResponse): void;
}

const workerScope = globalThis as unknown as WorkerGlobalLike;
const cancelledIds = new Set<number>();

let workerReadyPromise: Promise<void> | null = null;

async function ensurePdfJsWorkerReady(): Promise<void> {
  if (workerReadyPromise) {
    return workerReadyPromise;
  }
  workerReadyPromise = (async () => {
    try {
      // Load pdf.js worker message handler in-worker so zero nested workers or external CDNs are needed.
      const workerModule = await import("pdfjs-dist/build/pdf.worker.mjs");
      (globalThis as unknown as { pdfjsWorker?: unknown }).pdfjsWorker = workerModule;
    } catch {
      // Fallback: point GlobalWorkerOptions to bundled self-hosted worker URL.
      pdfjsLib.GlobalWorkerOptions.workerSrc = new URL(
        "pdfjs-dist/build/pdf.worker.min.mjs",
        import.meta.url
      ).toString();
    }
  })();
  return workerReadyPromise;
}

function extractTextFromItems(items: Array<{ str?: string; hasEOL?: boolean }>): string {
  const parts: string[] = [];
  for (const item of items) {
    if (typeof item.str === "string") {
      parts.push(item.str);
      parts.push(item.hasEOL ? "\n" : " ");
    }
  }
  return parts
    .join("")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/[ \t]{2,}/g, " ")
    .trim();
}

workerScope.onmessage = async (event: MessageEvent<PdfWorkerRequest>) => {
  const req = event.data;
  if (!req || typeof req.id !== "number") {
    return;
  }

  if (req.op === "cancel") {
    cancelledIds.add(req.id);
    return;
  }

  if (req.op !== "extract") {
    return;
  }

  const { id, data, maxPages, scannedThreshold } = req;

  try {
    await ensurePdfJsWorkerReady();

    if (cancelledIds.has(id)) {
      cancelledIds.delete(id);
      workerScope.postMessage({ id, type: "cancelled" });
      return;
    }

    const loadingTask = pdfjsLib.getDocument({
      data: new Uint8Array(data),
      cMapUrl: "/assets/pdfjs/cmaps/",
      cMapPacked: true,
      standardFontDataUrl: "/assets/pdfjs/standard_fonts/",
      isEvalSupported: false,
      enableXfa: false,
      useSystemFonts: false,
    });

    const pdfDoc = await loadingTask.promise;
    const totalPages = pdfDoc.numPages;
    const pagesToExtract = Math.min(totalPages, maxPages);
    const pages: string[] = [];
    let totalNonWsChars = 0;

    try {
      for (let pageNum = 1; pageNum <= pagesToExtract; pageNum += 1) {
        if (cancelledIds.has(id)) {
          cancelledIds.delete(id);
          await pdfDoc.destroy();
          workerScope.postMessage({ id, type: "cancelled" });
          return;
        }

        const page = await pdfDoc.getPage(pageNum);
        const textContent = await page.getTextContent();
        const pageText = extractTextFromItems(
          textContent.items as Array<{ str?: string; hasEOL?: boolean }>
        );
        pages.push(pageText);
        totalNonWsChars += pageText.replace(/\s+/g, "").length;
        page.cleanup();

        workerScope.postMessage({
          id,
          type: "progress",
          currentPage: pageNum,
          totalPages: pagesToExtract,
        });
      }
    } finally {
      await pdfDoc.destroy();
    }

    const avgCharsPerPage = pages.length > 0 ? totalNonWsChars / pages.length : 0;
    const isScannedPdf = pages.length > 0 && avgCharsPerPage < scannedThreshold;

    cancelledIds.delete(id);
    workerScope.postMessage({
      id,
      type: "done",
      pageCount: totalPages,
      extractedPageCount: pages.length,
      pages,
      avgCharsPerPage,
      isScannedPdf,
    });
  } catch (err) {
    cancelledIds.delete(id);
    const message = err instanceof Error ? err.message : String(err);
    workerScope.postMessage({ id, type: "error", error: message });
  }
};
