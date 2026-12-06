import React, { useEffect, useState } from "react";
import { CloseIcon, DownloadIcon, ExpandIcon } from "../components/Icons";

interface ImageLightboxProps {
  url: string;
  alt: string;
  downloadUrl: string;
}

export function ImageLightbox({ url, alt, downloadUrl }: ImageLightboxProps) {
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    if (!expanded) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setExpanded(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [expanded]);

  return (
    <div className="flex flex-col gap-3">
      <div className="group relative flex items-center justify-center overflow-hidden rounded-xl border border-slate-200 bg-slate-100 p-4">
        <img
          src={url}
          alt={alt}
          onClick={() => setExpanded(true)}
          className="max-h-[480px] max-w-full cursor-zoom-in rounded-lg object-contain shadow-sm"
        />
        <button
          type="button"
          onClick={() => setExpanded(true)}
          className="absolute right-3 top-3 inline-flex items-center gap-1 rounded-lg bg-slate-900/75 px-2.5 py-1.5 text-xs font-medium text-white opacity-90 transition hover:bg-slate-900"
        >
          <ExpandIcon className="h-3.5 w-3.5" />
          <span>Full-Res Lightbox</span>
        </button>
      </div>

      {expanded && (
        <div
          className="fixed inset-0 z-50 flex flex-col bg-slate-950/90 p-4 backdrop-blur-sm"
          role="dialog"
          aria-modal="true"
          aria-label={`Full-resolution image: ${alt}`}
          onClick={() => setExpanded(false)}
        >
          <div
            className="mb-3 flex items-center justify-between text-white"
            onClick={(e) => e.stopPropagation()}
          >
            <span className="truncate text-sm font-medium">{alt}</span>
            <div className="flex items-center gap-2">
              <a
                href={downloadUrl}
                className="inline-flex items-center gap-1.5 rounded-lg bg-white/10 px-3 py-1.5 text-xs font-medium text-white hover:bg-white/20"
              >
                <DownloadIcon className="h-3.5 w-3.5" />
                <span>Download</span>
              </a>
              <button
                type="button"
                onClick={() => setExpanded(false)}
                className="rounded-lg bg-white/10 p-1.5 text-white hover:bg-white/20"
                aria-label="Close lightbox"
              >
                <CloseIcon className="h-4 w-4" />
              </button>
            </div>
          </div>

          <div className="flex flex-1 items-center justify-center overflow-auto">
            <img
              src={url}
              alt={alt}
              onClick={(e) => e.stopPropagation()}
              className="max-h-full max-w-full rounded-lg object-contain shadow-2xl"
            />
          </div>
        </div>
      )}
    </div>
  );
}
