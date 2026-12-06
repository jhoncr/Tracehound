/**
 * Dedicated Image Validation & Thumbnail Web Worker (`image.worker.ts`).
 *
 * Validates image dimensions and renders a WebP thumbnail off the main thread
 * using `createImageBitmap` + `OffscreenCanvas`, degrading gracefully if either
 * API is unavailable.
 */

export interface ImageWorkerRequest {
  id: number;
  op: "thumbnail";
  data: ArrayBuffer;
  mimeType: string;
  maxDimension?: number;
}

export type ImageWorkerResponse =
  | {
      id: number;
      ok: true;
      width?: number;
      height?: number;
      thumbnailBuffer: ArrayBuffer | null;
      thumbnailMimeType?: string;
    }
  | { id: number; ok: false; error: string };

interface WorkerGlobalLike {
  onmessage: ((ev: MessageEvent<ImageWorkerRequest>) => void) | null;
  postMessage(message: ImageWorkerResponse, transfer?: Transferable[]): void;
}

const workerScope = globalThis as unknown as WorkerGlobalLike;
const DEFAULT_MAX_DIMENSION = 320;

workerScope.onmessage = async (event: MessageEvent<ImageWorkerRequest>) => {
  const req = event.data;
  if (!req || typeof req.id !== "number" || req.op !== "thumbnail") {
    return;
  }

  try {
    const maxDim = req.maxDimension ?? DEFAULT_MAX_DIMENSION;

    if (typeof createImageBitmap !== "function") {
      workerScope.postMessage({
        id: req.id,
        ok: true,
        thumbnailBuffer: null,
      });
      return;
    }

    const sourceBlob = new Blob([req.data], { type: req.mimeType || "image/png" });
    const bitmap = await createImageBitmap(sourceBlob);
    const width = bitmap.width;
    const height = bitmap.height;

    if (typeof OffscreenCanvas === "undefined") {
      bitmap.close();
      workerScope.postMessage({
        id: req.id,
        ok: true,
        width,
        height,
        thumbnailBuffer: null,
      });
      return;
    }

    const scale = Math.min(1, maxDim / Math.max(width, height, 1));
    const targetW = Math.max(1, Math.round(width * scale));
    const targetH = Math.max(1, Math.round(height * scale));

    const canvas = new OffscreenCanvas(targetW, targetH);
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      bitmap.close();
      workerScope.postMessage({
        id: req.id,
        ok: true,
        width,
        height,
        thumbnailBuffer: null,
      });
      return;
    }

    ctx.drawImage(bitmap, 0, 0, targetW, targetH);
    bitmap.close();

    let thumbBlob: Blob;
    let thumbMime = "image/webp";
    try {
      thumbBlob = await canvas.convertToBlob({ type: "image/webp", quality: 0.82 });
      thumbMime = thumbBlob.type || "image/webp";
    } catch {
      thumbBlob = await canvas.convertToBlob({ type: "image/png" });
      thumbMime = thumbBlob.type || "image/png";
    }

    const thumbBuf = await thumbBlob.arrayBuffer();
    workerScope.postMessage(
      {
        id: req.id,
        ok: true,
        width,
        height,
        thumbnailBuffer: thumbBuf,
        thumbnailMimeType: thumbMime,
      },
      [thumbBuf]
    );
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    workerScope.postMessage({ id: req.id, ok: false, error: message });
  }
};
