import { useEffect, useRef, useState } from "react";
import * as pdfjsLib from "pdfjs-dist";
import { AlertTriangleIcon, CheckIcon, ImageIcon } from "../components/Icons";

// Configure self-hosted pdf.js web worker bundled cleanly by Vite (zero external CDN calls)
pdfjsLib.GlobalWorkerOptions.workerSrc = new URL(
  "pdfjs-dist/build/pdf.worker.min.mjs",
  import.meta.url
).toString();

export const SELF_HOSTED_PDFJS_CMAP_URL = "/assets/pdfjs/cmaps/";
export const SELF_HOSTED_PDFJS_STANDARD_FONT_URL = "/assets/pdfjs/standard_fonts/";

interface PdfViewerProps {
  blob: Blob | null;
  initialPage?: number;
  jumpNonce?: number;
  title: string;
  isScannedPdf?: boolean;
  onAttachPageAsImage?: (pageNumber: number, pngBlob: Blob) => Promise<void> | void;
}

/**
 * Pure `pdf.js` canvas PDF viewer — NEVER uses a native browser PDF iframe.
 * Self-hosts CMaps and standard fonts from `/assets/pdfjs/` with scripting & eval disabled.
 */
export function PdfViewer({
  blob,
  initialPage = 1,
  jumpNonce = 0,
  title,
  isScannedPdf = false,
  onAttachPageAsImage,
}: PdfViewerProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [pdfDoc, setPdfDoc] = useState<pdfjsLib.PDFDocumentProxy | null>(null);
  const [pageNumber, setPageNumber] = useState(Math.max(1, initialPage));
  const [pageInput, setPageInput] = useState(String(Math.max(1, initialPage)));
  const [numPages, setNumPages] = useState(0);
  const [scale, setScale] = useState(1.15);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [attachingPage, setAttachingPage] = useState(false);
  const [attachedNotice, setAttachedNotice] = useState<string | null>(null);

  // Sync external citation jump-to-page requests
  useEffect(() => {
    const safePage = Math.max(1, initialPage);
    setPageNumber((prev) => {
      const clamped = numPages > 0 ? Math.min(safePage, numPages) : safePage;
      setPageInput(String(clamped));
      return clamped !== prev ? clamped : prev;
    });
  }, [initialPage, jumpNonce, numPages]);

  // Load PDF bytes into pdf.js with self-hosted CMaps/fonts and scripting/eval disabled
  useEffect(() => {
    if (!blob) {
      setPdfDoc(null);
      setNumPages(0);
      setLoading(false);
      return;
    }

    let cancelled = false;
    let loadingTask: pdfjsLib.PDFDocumentLoadingTask | null = null;
    setLoading(true);
    setError(null);
    setPdfDoc(null);

    blob
      .arrayBuffer()
      .then((buffer) => {
        if (cancelled) return null;
        loadingTask = pdfjsLib.getDocument({
          data: new Uint8Array(buffer),
          cMapUrl: SELF_HOSTED_PDFJS_CMAP_URL,
          cMapPacked: true,
          standardFontDataUrl: SELF_HOSTED_PDFJS_STANDARD_FONT_URL,
          isEvalSupported: false,
          enableXfa: false,
        });
        return loadingTask.promise;
      })
      .then((doc) => {
        if (!doc) return;
        if (cancelled) {
          void doc.destroy();
          return;
        }
        setPdfDoc(doc);
        setNumPages(doc.numPages);
        const startPage = Math.min(Math.max(1, initialPage), doc.numPages);
        setPageNumber(startPage);
        setPageInput(String(startPage));
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to render PDF document.");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
      void loadingTask?.destroy();
    };
  }, [blob]);

  // Render active page onto canvas
  useEffect(() => {
    if (!pdfDoc || !canvasRef.current) return;
    let renderTask: pdfjsLib.RenderTask | null = null;
    let cancelled = false;

    pdfDoc
      .getPage(pageNumber)
      .then((page) => {
        if (cancelled || !canvasRef.current) return;
        const viewport = page.getViewport({ scale });
        const canvas = canvasRef.current;
        const ctx = canvas.getContext("2d");
        if (!ctx) return;

        const dpr = window.devicePixelRatio || 1;
        canvas.width = Math.floor(viewport.width * dpr);
        canvas.height = Math.floor(viewport.height * dpr);
        canvas.style.width = `${Math.floor(viewport.width)}px`;
        canvas.style.height = `${Math.floor(viewport.height)}px`;

        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        renderTask = page.render({ canvasContext: ctx, viewport });
        return renderTask.promise;
      })
      .catch((err) => {
        if (!cancelled && err?.name !== "RenderingCancelledException") {
          setError(err instanceof Error ? err.message : "Failed to render PDF page.");
        }
      });

    return () => {
      cancelled = true;
      renderTask?.cancel();
    };
  }, [pdfDoc, pageNumber, scale]);

  function goToPage(target: number) {
    if (numPages <= 0) return;
    const clamped = Math.min(Math.max(1, target), numPages);
    setPageNumber(clamped);
    setPageInput(String(clamped));
  }

  async function handleAttachPageAsImage() {
    if (!onAttachPageAsImage || !canvasRef.current) return;
    setAttachingPage(true);
    setAttachedNotice(null);
    setError(null);
    try {
      const canvas = canvasRef.current;
      const pngBlob = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob((b) => resolve(b), "image/png")
      );
      if (!pngBlob) {
        throw new Error("Unable to export rendered PDF page to PNG.");
      }
      await onAttachPageAsImage(pageNumber, pngBlob);
      setAttachedNotice(`Page ${pageNumber} attached as PNG image for Vision chat.`);
      window.setTimeout(() => setAttachedNotice(null), 3500);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to attach PDF page as image.");
    } finally {
      setAttachingPage(false);
    }
  }

  return (
    <div className="flex h-full flex-col gap-3">
      {/* Scanned PDF Vision Helper Banner */}
      {isScannedPdf && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2.5 text-xs text-amber-950">
          <div className="flex items-start gap-2">
            <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
            <div>
              <p className="font-semibold">Scanned PDF detected (minimal selectable text)</p>
              <p className="text-[11px] text-amber-800">
                Render the active page as a PNG and attach it directly to chat for a Vision LLM.
              </p>
            </div>
          </div>
          {onAttachPageAsImage && (
            <button
              type="button"
              disabled={loading || attachingPage || !pdfDoc}
              onClick={() => void handleAttachPageAsImage()}
              className="inline-flex items-center gap-1.5 rounded-lg bg-amber-600 px-3 py-1.5 text-xs font-semibold text-white shadow-sm transition hover:bg-amber-700 disabled:opacity-50"
            >
              <ImageIcon className="h-3.5 w-3.5" />
              <span>
                {attachingPage ? "Rendering PNG..." : `Attach Page ${pageNumber} as Image`}
              </span>
            </button>
          )}
        </div>
      )}

      {/* PDF Navigation Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs">
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            disabled={pageNumber <= 1 || loading}
            onClick={() => goToPage(pageNumber - 1)}
            className="rounded border border-slate-300 bg-white px-2 py-1 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
          >
            Prev
          </button>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const parsed = Number.parseInt(pageInput, 10);
              if (!Number.isNaN(parsed)) goToPage(parsed);
            }}
            className="inline-flex items-center gap-1"
          >
            <span className="text-slate-500">Page</span>
            <input
              type="text"
              inputMode="numeric"
              value={pageInput}
              onChange={(e) => setPageInput(e.target.value)}
              aria-label="PDF page number"
              className="w-12 rounded border border-slate-300 bg-white px-1.5 py-0.5 text-center font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
            <span className="text-slate-500">/ {numPages || "?"}</span>
          </form>
          <button
            type="button"
            disabled={numPages === 0 || pageNumber >= numPages || loading}
            onClick={() => goToPage(pageNumber + 1)}
            className="rounded border border-slate-300 bg-white px-2 py-1 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
          >
            Next
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => setScale((s) => Math.max(0.6, Number((s - 0.15).toFixed(2))))}
            className="rounded border border-slate-300 bg-white px-2 py-1 font-mono text-slate-700 hover:bg-slate-50"
            title="Zoom out"
          >
            -
          </button>
          <span className="w-11 text-center font-mono text-[11px] text-slate-600">
            {Math.round(scale * 100)}%
          </span>
          <button
            type="button"
            onClick={() => setScale((s) => Math.min(2.5, Number((s + 0.15).toFixed(2))))}
            className="rounded border border-slate-300 bg-white px-2 py-1 font-mono text-slate-700 hover:bg-slate-50"
            title="Zoom in"
          >
            +
          </button>

          {!isScannedPdf && onAttachPageAsImage && (
            <button
              type="button"
              disabled={loading || attachingPage || !pdfDoc}
              onClick={() => void handleAttachPageAsImage()}
              className="ml-1 inline-flex items-center gap-1 rounded border border-indigo-200 bg-indigo-50 px-2 py-1 font-medium text-indigo-700 hover:bg-indigo-100 disabled:opacity-50"
              title="Render current PDF page as PNG and attach to chat for Vision models"
            >
              <ImageIcon className="h-3.5 w-3.5" />
              <span>Attach Page {pageNumber} as Image</span>
            </button>
          )}
        </div>
      </div>

      {attachedNotice && (
        <div className="flex items-center gap-1.5 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-medium text-emerald-800">
          <CheckIcon className="h-3.5 w-3.5 text-emerald-600" />
          <span>{attachedNotice}</span>
        </div>
      )}

      {error && (
        <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
          <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div className="space-y-0.5">
            <p className="font-semibold">PDF canvas preview failed</p>
            <p>{error}</p>
          </div>
        </div>
      )}

      <div className="flex flex-1 items-start justify-center overflow-auto rounded-lg border border-slate-200 bg-slate-200/70 p-4">
        {loading ? (
          <div className="my-12 flex flex-col items-center gap-2 text-xs text-slate-500">
            <div className="h-8 w-8 animate-spin rounded-full border-2 border-indigo-600 border-t-transparent" />
            <span>Rendering PDF safely on canvas (scripting disabled)...</span>
          </div>
        ) : (
          <canvas
            ref={canvasRef}
            className="max-w-full rounded bg-white shadow-md"
            aria-label={`PDF page ${pageNumber} of ${title}`}
          />
        )}
      </div>
    </div>
  );
}
