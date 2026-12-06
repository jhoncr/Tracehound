/**
 * Client-Side Local Media Ingestion Pipeline (`mediaPipeline.ts`).
 *
 * Enforces exact TRD §5.2 limits:
 *  - Text / Markdown / Code / JSON / CSV / Log <= 10 MB
 *  - HTML / SVG <= 10 MB (raw markup saved; tags stripped for BM25)
 *  - PDF <= 50 MB & text extraction capped at <= 500 pages with progress & AbortSignal
 *    cancellation + scanned PDF detection (`avgCharsPerPage < 20`)
 *  - Images (`png/jpg/webp/gif`) <= 15 MB with OffscreenCanvas Web Worker `thumb.webp`
 *    generation and graceful fallback when OffscreenCanvas is unavailable.
 */

import type {
  Artifact,
  ArtifactKind,
  IngestFileOptions,
  PdfIngestionProgress,
  WorkspaceRepository,
} from "../types/contracts";
import type { ImageWorkerResponse } from "../workers/image.worker";
import type { PdfWorkerResponse } from "../workers/pdf.worker";
import { detectArtifactKind, MEDIA_LIMITS, stripHtmlTags } from "./artifactKind";
import { toUint8Array } from "./cryptoUtils";
import type { RoomSearchManager } from "./roomBm25";

export { detectArtifactKind, MEDIA_LIMITS, stripHtmlTags };

const textDecoder = new TextDecoder("utf-8");

const ALLOWED_IMAGE_MIME_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/jpg",
  "image/webp",
  "image/gif",
]);

const ALLOWED_IMAGE_EXTENSIONS = new Set(["png", "jpg", "jpeg", "webp", "gif"]);

function assertNotAborted(signal?: AbortSignal): void {
  if (signal?.aborted) {
    throw new DOMException("File ingestion aborted.", "AbortError");
  }
}

function formatMb(bytes: number): string {
  return `${(bytes / (1024 * 1024)).toFixed(0)} MB`;
}

function validateFileLimits(file: File, kind: ArtifactKind): void {
  const size = file.size;
  switch (kind) {
    case "pdf":
      if (size > MEDIA_LIMITS.PDF_MAX_BYTES) {
        throw new Error(
          `PDF '${file.name}' exceeds the ${formatMb(MEDIA_LIMITS.PDF_MAX_BYTES)} limit.`
        );
      }
      break;
    case "image": {
      if (size > MEDIA_LIMITS.IMAGE_MAX_BYTES) {
        throw new Error(
          `Image '${file.name}' exceeds the ${formatMb(MEDIA_LIMITS.IMAGE_MAX_BYTES)} limit.`
        );
      }
      const ext = file.name.toLowerCase().split(".").pop() ?? "";
      const mime = (file.type || "").toLowerCase().split(";")[0].trim();
      if (
        !ALLOWED_IMAGE_EXTENSIONS.has(ext) &&
        (!mime || !ALLOWED_IMAGE_MIME_TYPES.has(mime))
      ) {
        throw new Error(
          `Unsupported image format for '${file.name}'. Allowed formats: png, jpg, webp, gif.`
        );
      }
      break;
    }
    case "html":
    case "svg":
      if (size > MEDIA_LIMITS.HTML_MAX_BYTES) {
        throw new Error(
          `File '${file.name}' exceeds the ${formatMb(MEDIA_LIMITS.HTML_MAX_BYTES)} HTML/SVG limit.`
        );
      }
      break;
    default:
      if (size > MEDIA_LIMITS.TEXT_MAX_BYTES) {
        throw new Error(
          `File '${file.name}' exceeds the ${formatMb(MEDIA_LIMITS.TEXT_MAX_BYTES)} text/code limit.`
        );
      }
      break;
  }
}

interface PdfExtractionResult {
  pageCount: number;
  pages: string[];
  avgCharsPerPage: number;
  isScannedPdf: boolean;
}

async function extractPdfViaWorker(
  bytes: Uint8Array,
  onProgress?: (progress: PdfIngestionProgress) => void,
  signal?: AbortSignal
): Promise<PdfExtractionResult> {
  assertNotAborted(signal);

  const worker = new Worker(new URL("../workers/pdf.worker.ts", import.meta.url), {
    type: "module",
  });
  const reqId = Date.now() + Math.floor(Math.random() * 10000);

  return new Promise<PdfExtractionResult>((resolve, reject) => {
    const cleanup = () => {
      signal?.removeEventListener("abort", handleAbort);
      try {
        worker.terminate();
      } catch {
        // Ignore terminate error.
      }
    };

    const handleAbort = () => {
      try {
        worker.postMessage({ id: reqId, op: "cancel" });
      } catch {
        // Ignore postMessage failure.
      }
      cleanup();
      reject(new DOMException("PDF extraction aborted.", "AbortError"));
    };

    signal?.addEventListener("abort", handleAbort, { once: true });

    worker.onmessage = (event: MessageEvent<PdfWorkerResponse>) => {
      const msg = event.data;
      if (!msg || msg.id !== reqId) {
        return;
      }
      switch (msg.type) {
        case "progress":
          onProgress?.({
            stage: "extracting",
            currentPage: msg.currentPage,
            totalPages: msg.totalPages,
          });
          break;
        case "done":
          cleanup();
          resolve({
            pageCount: msg.pageCount,
            pages: msg.pages,
            avgCharsPerPage: msg.avgCharsPerPage,
            isScannedPdf: msg.isScannedPdf,
          });
          break;
        case "cancelled":
          cleanup();
          reject(new DOMException("PDF extraction cancelled.", "AbortError"));
          break;
        case "error":
          cleanup();
          reject(new Error(msg.error));
          break;
      }
    };

    worker.onerror = (err) => {
      cleanup();
      reject(new Error(err.message || "PDF worker failed."));
    };

    const copy = new Uint8Array(bytes.byteLength);
    copy.set(bytes);
    worker.postMessage(
      {
        id: reqId,
        op: "extract",
        data: copy.buffer,
        maxPages: MEDIA_LIMITS.PDF_MAX_PAGES,
        scannedThreshold: MEDIA_LIMITS.SCANNED_PDF_AVG_CHARS,
      },
      [copy.buffer]
    );
  });
}

async function extractPdfFallbackInThread(
  bytes: Uint8Array,
  onProgress?: (progress: PdfIngestionProgress) => void,
  signal?: AbortSignal
): Promise<PdfExtractionResult> {
  assertNotAborted(signal);
  const pdfjsLib = await import("pdfjs-dist");
  try {
    const workerModule = await import("pdfjs-dist/build/pdf.worker.mjs");
    (globalThis as unknown as { pdfjsWorker?: unknown }).pdfjsWorker = workerModule;
  } catch {
    // Ignore if unavailable in test environment.
  }

  const loadingTask = pdfjsLib.getDocument({
    data: new Uint8Array(bytes),
    cMapUrl: "/assets/pdfjs/cmaps/",
    cMapPacked: true,
    standardFontDataUrl: "/assets/pdfjs/standard_fonts/",
    isEvalSupported: false,
    enableXfa: false,
    useSystemFonts: false,
  });

  const pdfDoc = await loadingTask.promise;
  const totalPages = pdfDoc.numPages;
  const pagesToExtract = Math.min(totalPages, MEDIA_LIMITS.PDF_MAX_PAGES);
  const pages: string[] = [];
  let totalNonWsChars = 0;

  try {
    for (let pageNum = 1; pageNum <= pagesToExtract; pageNum += 1) {
      assertNotAborted(signal);
      const page = await pdfDoc.getPage(pageNum);
      const textContent = await page.getTextContent();
      const parts: string[] = [];
      for (const item of textContent.items as Array<{ str?: string; hasEOL?: boolean }>) {
        if (typeof item.str === "string") {
          parts.push(item.str);
          parts.push(item.hasEOL ? "\n" : " ");
        }
      }
      const pageText = parts
        .join("")
        .replace(/[ \t]+\n/g, "\n")
        .replace(/[ \t]{2,}/g, " ")
        .trim();

      pages.push(pageText);
      totalNonWsChars += pageText.replace(/\s+/g, "").length;
      page.cleanup();

      onProgress?.({
        stage: "extracting",
        currentPage: pageNum,
        totalPages: pagesToExtract,
      });
    }
  } finally {
    await pdfDoc.destroy();
  }

  const avgCharsPerPage = pages.length > 0 ? totalNonWsChars / pages.length : 0;
  return {
    pageCount: totalPages,
    pages,
    avgCharsPerPage,
    isScannedPdf: pages.length > 0 && avgCharsPerPage < MEDIA_LIMITS.SCANNED_PDF_AVG_CHARS,
  };
}

/**
 * Pure-TS header parser extracting width/height for PNG/GIF/JPEG/WebP when
 * `createImageBitmap` / `OffscreenCanvas` is unavailable (e.g. jsdom).
 */
export function parseImageDimensionsFromHeader(
  bytes: Uint8Array
): { width: number; height: number } | null {
  if (bytes.byteLength < 24) {
    return null;
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);

  // PNG: 89 50 4E 47 0D 0A 1A 0A, IHDR width at 16, height at 20 (big-endian)
  if (
    bytes[0] === 0x89 &&
    bytes[1] === 0x50 &&
    bytes[2] === 0x4e &&
    bytes[3] === 0x47
  ) {
    return {
      width: view.getUint32(16, false),
      height: view.getUint32(20, false),
    };
  }

  // GIF: "GIF87a" or "GIF89a", width at 6, height at 8 (little-endian)
  if (bytes[0] === 0x47 && bytes[1] === 0x49 && bytes[2] === 0x46) {
    return {
      width: view.getUint16(6, true),
      height: view.getUint16(8, true),
    };
  }

  // WebP: "RIFF"...."WEBP"
  if (
    bytes[0] === 0x52 &&
    bytes[1] === 0x49 &&
    bytes[2] === 0x46 &&
    bytes[3] === 0x46 &&
    bytes[8] === 0x57 &&
    bytes[9] === 0x45 &&
    bytes[10] === 0x42 &&
    bytes[11] === 0x50 &&
    bytes.byteLength >= 30
  ) {
    // VP8X extended format
    if (bytes[12] === 0x56 && bytes[13] === 0x50 && bytes[14] === 0x38 && bytes[15] === 0x58) {
      const width = 1 + (bytes[24] | (bytes[25] << 8) | (bytes[26] << 16));
      const height = 1 + (bytes[27] | (bytes[28] << 8) | (bytes[29] << 16));
      return { width, height };
    }
  }

  // JPEG: FF D8 ... SOF0 (FF C0) / SOF2 (FF C2)
  if (bytes[0] === 0xff && bytes[1] === 0xd8) {
    let offset = 2;
    while (offset + 8 < bytes.byteLength) {
      if (bytes[offset] !== 0xff) {
        break;
      }
      const marker = bytes[offset + 1];
      if (marker === 0xc0 || marker === 0xc2) {
        return {
          height: view.getUint16(offset + 5, false),
          width: view.getUint16(offset + 7, false),
        };
      }
      const segmentLength = view.getUint16(offset + 2, false);
      if (segmentLength < 2) {
        break;
      }
      offset += 2 + segmentLength;
    }
  }

  return null;
}

interface ImageProcessingResult {
  width?: number;
  height?: number;
  thumbnailBlob: Blob | null;
}

async function processImageWithWorker(
  bytes: Uint8Array,
  mimeType: string,
  signal?: AbortSignal
): Promise<ImageProcessingResult> {
  assertNotAborted(signal);

  if (typeof Worker === "undefined" || typeof OffscreenCanvas === "undefined") {
    const dims = parseImageDimensionsFromHeader(bytes);
    return {
      width: dims?.width,
      height: dims?.height,
      thumbnailBlob: null,
    };
  }

  try {
    const worker = new Worker(new URL("../workers/image.worker.ts", import.meta.url), {
      type: "module",
    });
    const reqId = Date.now() + Math.floor(Math.random() * 10000);

    return await new Promise<ImageProcessingResult>((resolve) => {
      const cleanup = () => {
        signal?.removeEventListener("abort", handleAbort);
        try {
          worker.terminate();
        } catch {
          // Ignore terminate failure.
        }
      };

      const handleAbort = () => {
        cleanup();
        const dims = parseImageDimensionsFromHeader(bytes);
        resolve({ width: dims?.width, height: dims?.height, thumbnailBlob: null });
      };

      signal?.addEventListener("abort", handleAbort, { once: true });

      worker.onmessage = (event: MessageEvent<ImageWorkerResponse>) => {
        const msg = event.data;
        if (!msg || msg.id !== reqId) {
          return;
        }
        cleanup();
        if (msg.ok) {
          const thumbBlob = msg.thumbnailBuffer
            ? new Blob([msg.thumbnailBuffer], { type: msg.thumbnailMimeType || "image/webp" })
            : null;
          const fallbackDims =
            msg.width === undefined ? parseImageDimensionsFromHeader(bytes) : null;
          resolve({
            width: msg.width ?? fallbackDims?.width,
            height: msg.height ?? fallbackDims?.height,
            thumbnailBlob: thumbBlob,
          });
        } else {
          const dims = parseImageDimensionsFromHeader(bytes);
          resolve({ width: dims?.width, height: dims?.height, thumbnailBlob: null });
        }
      };

      worker.onerror = () => {
        cleanup();
        const dims = parseImageDimensionsFromHeader(bytes);
        resolve({ width: dims?.width, height: dims?.height, thumbnailBlob: null });
      };

      const copy = new Uint8Array(bytes.byteLength);
      copy.set(bytes);
      worker.postMessage(
        {
          id: reqId,
          op: "thumbnail",
          data: copy.buffer,
          mimeType,
          maxDimension: 320,
        },
        [copy.buffer]
      );
    });
  } catch {
    const dims = parseImageDimensionsFromHeader(bytes);
    return {
      width: dims?.width,
      height: dims?.height,
      thumbnailBlob: null,
    };
  }
}

export async function ingestUploadedFile(
  repo: WorkspaceRepository,
  searchManager: RoomSearchManager,
  opts: IngestFileOptions
): Promise<Artifact> {
  const { roomId, file, onProgress, signal } = opts;
  assertNotAborted(signal);

  const mimeType = file.type || "application/octet-stream";
  const kind = detectArtifactKind(file.name, mimeType);
  validateFileLimits(file, kind);

  if (kind === "pdf") {
    onProgress?.({ stage: "reading", currentPage: 0, totalPages: 0 });
  }

  const bytes = await toUint8Array(file);
  assertNotAborted(signal);

  if (kind === "pdf") {
    let extracted: PdfExtractionResult;
    if (typeof Worker !== "undefined") {
      try {
        extracted = await extractPdfViaWorker(bytes, onProgress, signal);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") {
          throw err;
        }
        extracted = await extractPdfFallbackInThread(bytes, onProgress, signal);
      }
    } else {
      extracted = await extractPdfFallbackInThread(bytes, onProgress, signal);
    }

    assertNotAborted(signal);

    const { artifact } = await repo.saveArtifactVersion({
      roomId,
      name: file.name,
      mimeType: "application/pdf",
      kind: "pdf",
      data: bytes,
      changeSummary: `Uploaded PDF (${extracted.pageCount} pages)`,
      createdBy: "user",
      pageCount: extracted.pageCount,
      isScannedPdf: extracted.isScannedPdf,
    });

    onProgress?.({
      stage: "indexing",
      currentPage: extracted.pages.length,
      totalPages: extracted.pageCount,
    });

    await searchManager.indexArtifact(roomId, artifact, extracted.pages);

    onProgress?.({
      stage: "done",
      currentPage: extracted.pages.length,
      totalPages: extracted.pageCount,
    });

    return artifact;
  }

  if (kind === "image") {
    const processed = await processImageWithWorker(bytes, mimeType, signal);
    assertNotAborted(signal);

    const { artifact } = await repo.saveArtifactVersion({
      roomId,
      name: file.name,
      mimeType,
      kind: "image",
      data: bytes,
      changeSummary: "Uploaded image",
      createdBy: "user",
      width: processed.width,
      height: processed.height,
      thumbnailBlob: processed.thumbnailBlob,
    });

    return artifact;
  }

  // Text / Markdown / Code / JSON / CSV / Log / HTML / SVG
  const text = textDecoder.decode(bytes);
  const { artifact } = await repo.saveArtifactVersion({
    roomId,
    name: file.name,
    mimeType: mimeType === "application/octet-stream" ? "text/plain" : mimeType,
    kind,
    data: bytes,
    changeSummary: "Uploaded file",
    createdBy: "user",
  });

  const indexText = kind === "html" || kind === "svg" ? stripHtmlTags(text) : text;
  await searchManager.indexArtifact(roomId, artifact, indexText);

  return artifact;
}
