import React, { useEffect, useRef, useState } from "react";
import * as pdfjsLib from "pdfjs-dist";
import { AlertTriangleIcon, ExternalLinkIcon } from "../components/Icons";
import { isSafeHttpUrl } from "../utils/format";

// Configure pdf.js web worker bundled cleanly by Vite
pdfjsLib.GlobalWorkerOptions.workerSrc = new URL(
  "pdfjs-dist/build/pdf.worker.min.mjs",
  import.meta.url
).toString();

interface PdfViewerProps {
  url: string;
  initialPage?: number;
  title: string;
}

export function PdfViewer({ url, initialPage = 1, title }: PdfViewerProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [pdfDoc, setPdfDoc] = useState<pdfjsLib.PDFDocumentProxy | null>(null);
  const [pageNumber, setPageNumber] = useState(Math.max(1, initialPage));
  const [pageInput, setPageInput] = useState(String(Math.max(1, initialPage)));
  const [numPages, setNumPages] = useState(0);
  const [scale, setScale] = useState(1.15);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Sync external citation page-jump requests
  useEffect(() => {
    const safePage = Math.max(1, initialPage);
    setPageNumber((prev) => {
      const clamped = numPages > 0 ? Math.min(safePage, numPages) : safePage;
      setPageInput(String(clamped));
      return clamped !== prev ? clamped : prev;
    });
  }, [initialPage, numPages]);

  // Load PDF document via pdf.js with scripting & eval disabled (TRD §5.3)
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    setPdfDoc(null);

    const loadingTask = pdfjsLib.getDocument({
      url,
      isEvalSupported: false,
      enableXfa: false,
    });

    loadingTask.promise
      .then((doc) => {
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
      void loadingTask.destroy();
    };
  }, [url]);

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
          setError(err instanceof Error ? err.message : "Failed to render page.");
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

  return (
    <div className="flex h-full flex-col gap-3">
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

        <div className="flex items-center gap-1.5">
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
          {isSafeHttpUrl(url) && (
            <a
              href={`${url}#page=${pageNumber}`}
              target="_blank"
              rel="noreferrer noopener"
              className="ml-1 inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 font-medium text-indigo-600 hover:bg-indigo-50"
              title={`Open ${title} in new tab`}
            >
              <ExternalLinkIcon className="h-3 w-3" />
              <span>Open</span>
            </a>
          )}
        </div>
      </div>

      {error && (
        <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
          <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div className="space-y-1">
            <p className="font-semibold">PDF canvas preview failed</p>
            <p>{error}</p>
            {isSafeHttpUrl(url) && (
              <a
                href={`${url}#page=${pageNumber}`}
                target="_blank"
                rel="noreferrer noopener"
                className="inline-flex items-center gap-1 font-semibold text-indigo-700 underline"
              >
                Open presigned PDF directly (page {pageNumber})
              </a>
            )}
          </div>
        </div>
      )}

      <div className="flex flex-1 items-start justify-center overflow-auto rounded-lg border border-slate-200 bg-slate-200/70 p-4">
        {loading ? (
          <div className="my-12 flex flex-col items-center gap-2 text-xs text-slate-500">
            <div className="h-8 w-8 animate-spin rounded-full border-2 border-indigo-600 border-t-transparent" />
            <span>Rendering PDF safely (scripting disabled)...</span>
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
