import React, { useEffect, useMemo, useState } from "react";
import {
  deleteArtifact,
  getArtifactDownloadUrl,
  getArtifactPresignView,
  getArtifactPreview,
  listArtifactVersions,
  revertArtifactVersion,
} from "../api/client";
import type {
  ArtifactSummary,
  ArtifactVersion,
  RoomRole,
} from "../api/types";
import {
  CloseIcon,
  DownloadIcon,
  HistoryIcon,
  RefreshIcon,
  TrashIcon,
} from "../components/Icons";
import { LogSnippetViewer } from "../components/LogSnippetViewer";
import { SafeMarkdown } from "../components/SafeMarkdown";
import {
  formatBytes,
  formatDateTime,
  getProcessingStatusBadge,
} from "../utils/format";
import { ArtifactDiffViewer } from "./ArtifactDiffViewer";
import { CsvTableViewer } from "./CsvTableViewer";
import { ImageLightbox } from "./ImageLightbox";
import { PdfViewer } from "./PdfViewer";
import { SandboxedHtmlViewer } from "./SandboxedHtmlViewer";

interface ArtifactViewerPaneProps {
  artifact: ArtifactSummary | null;
  targetPage?: number;
  effectiveRole: RoomRole;
  onClose: () => void;
  onArtifactChanged: () => void;
}

const TEXT_KINDS = new Set(["text", "markdown", "code", "json", "csv", "log", "html", "svg"]);

export function ArtifactViewerPane({
  artifact,
  targetPage = 1,
  effectiveRole,
  onClose,
  onArtifactChanged,
}: ArtifactViewerPaneProps) {
  const [versions, setVersions] = useState<ArtifactVersion[]>([]);
  const [selectedVersion, setSelectedVersion] = useState<number>(1);
  const [compareVersion, setCompareVersion] = useState<number | null>(null);
  const [diffMode, setDiffMode] = useState(false);

  const [textContent, setTextContent] = useState<string>("");
  const [compareText, setCompareText] = useState<string>("");
  const [textTruncated, setTextTruncated] = useState(false);
  const [presignedUrl, setPresignedUrl] = useState<string | null>(null);

  const [loading, setLoading] = useState(false);
  const [reverting, setReverting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const canEdit = effectiveRole === "owner" || effectiveRole === "editor";
  const isTextLike = artifact ? TEXT_KINDS.has(artifact.kind) : false;

  // Reset state whenever artifact changes
  useEffect(() => {
    if (!artifact) return;
    setSelectedVersion(artifact.current_version || 1);
    setCompareVersion(null);
    setDiffMode(false);
    setTextContent("");
    setCompareText("");
    setPresignedUrl(null);
    setError(null);

    listArtifactVersions(artifact.id)
      .then((res) => {
        const list = res.versions ?? [];
        setVersions(list);
        if (list.length >= 2) {
          const sorted = [...list].sort((a, b) => b.version - a.version);
          setCompareVersion(sorted[1].version);
        }
      })
      .catch(() => {
        setVersions([]);
      });
  }, [artifact?.id, artifact?.current_version]);

  // Fetch content preview or presigned GET URL
  useEffect(() => {
    if (!artifact) return;
    let cancelled = false;
    setLoading(true);
    setError(null);

    const load = async () => {
      try {
        if (TEXT_KINDS.has(artifact.kind)) {
          const preview = await getArtifactPreview(artifact.id, selectedVersion);
          if (cancelled) return;
          setTextContent(preview.content_text ?? "");
          setTextTruncated(Boolean(preview.truncated));
          setPresignedUrl(null);

          if (diffMode && compareVersion !== null && compareVersion !== selectedVersion) {
            const cmp = await getArtifactPreview(artifact.id, compareVersion);
            if (!cancelled) setCompareText(cmp.content_text ?? "");
          }
        } else {
          // PDF or raster image — short-lived presigned GET from distinct S3 origin
          const res = await getArtifactPresignView(artifact.id, "raw", selectedVersion);
          if (!cancelled) {
            setPresignedUrl(res.url);
            setTextContent("");
          }
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load artifact preview.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    void load();
    return () => {
      cancelled = true;
    };
  }, [artifact, selectedVersion, diffMode, compareVersion]);

  const formattedJson = useMemo(() => {
    if (artifact?.kind !== "json" || !textContent) return textContent;
    try {
      return JSON.stringify(JSON.parse(textContent), null, 2);
    } catch {
      return textContent;
    }
  }, [artifact?.kind, textContent]);

  if (!artifact) {
    return (
      <aside className="flex h-full flex-col items-center justify-center border-l border-slate-200 bg-white p-6 text-center">
        <p className="text-sm font-semibold text-slate-700">Artifact Viewer</p>
        <p className="mt-1 max-w-xs text-xs text-slate-500">
          Select an artifact from the left rail or click a PDF / document citation in chat to
          inspect it here.
        </p>
      </aside>
    );
  }

  const downloadUrl = getArtifactDownloadUrl(artifact.id, selectedVersion);
  const activeVersionMeta = versions.find((v) => v.version === selectedVersion);
  const statusBadge = getProcessingStatusBadge(
    activeVersionMeta?.processing_status ?? artifact.processing_status ?? "ready"
  );

  async function handleRevert() {
    if (!artifact || selectedVersion === artifact.current_version) return;
    setReverting(true);
    setError(null);
    try {
      await revertArtifactVersion(
        artifact.id,
        selectedVersion,
        `Reverted to v${selectedVersion}`
      );
      onArtifactChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to revert artifact version.");
    } finally {
      setReverting(false);
    }
  }

  async function handleDelete() {
    if (!artifact) return;
    if (!window.confirm(`Soft-delete "${artifact.name}" from this room?`)) return;
    setDeleting(true);
    setError(null);
    try {
      await deleteArtifact(artifact.id);
      onArtifactChanged();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete artifact.");
      setDeleting(false);
    }
  }

  return (
    <aside className="flex h-full flex-col border-l border-slate-200 bg-white">
      {/* Header */}
      <div className="border-b border-slate-200 px-4 py-3">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-slate-700">
                {artifact.kind}
              </span>
              <span className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${statusBadge.className}`}>
                {statusBadge.label}
              </span>
              <span className="text-[11px] text-slate-400">
                {formatBytes(activeVersionMeta?.size_bytes ?? artifact.size_bytes)}
              </span>
            </div>
            <h2 className="mt-1 truncate text-sm font-bold text-slate-900" title={artifact.name}>
              {artifact.name}
            </h2>
          </div>

          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
            aria-label="Close artifact viewer"
          >
            <CloseIcon className="h-4 w-4" />
          </button>
        </div>

        {/* Version Controls + Diff + Revert + Download */}
        <div className="mt-2.5 flex flex-wrap items-center gap-2">
          <div className="inline-flex items-center gap-1.5">
            <HistoryIcon className="h-3.5 w-3.5 text-slate-400" />
            <select
              value={selectedVersion}
              onChange={(e) => setSelectedVersion(Number(e.target.value))}
              aria-label="Artifact version"
              className="rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-xs text-slate-800 focus:border-indigo-500 focus:outline-none"
            >
              {(versions.length > 0
                ? [...versions].sort((a, b) => b.version - a.version)
                : [{ version: artifact.current_version || 1, created_at: artifact.updated_at }]
              ).map((v) => (
                <option key={v.version} value={v.version}>
                  v{v.version}
                  {v.version === artifact.current_version ? " (latest)" : ""}
                </option>
              ))}
            </select>
          </div>

          {isTextLike && versions.length >= 2 && (
            <button
              type="button"
              onClick={() => setDiffMode((d) => !d)}
              className={`rounded-md border px-2 py-1 text-xs font-medium transition ${
                diffMode
                  ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
              }`}
            >
              {diffMode ? "Exit Diff" : "Diff"}
            </button>
          )}

          {diffMode && versions.length >= 2 && (
            <select
              value={compareVersion ?? ""}
              onChange={(e) => setCompareVersion(Number(e.target.value))}
              aria-label="Compare against version"
              className="rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-xs text-slate-700"
            >
              {[...versions]
                .sort((a, b) => b.version - a.version)
                .filter((v) => v.version !== selectedVersion)
                .map((v) => (
                  <option key={v.version} value={v.version}>
                    vs v{v.version}
                  </option>
                ))}
            </select>
          )}

          {canEdit && selectedVersion !== artifact.current_version && (
            <button
              type="button"
              disabled={reverting}
              onClick={() => void handleRevert()}
              className="inline-flex items-center gap-1 rounded-md border border-amber-300 bg-amber-50 px-2 py-1 text-xs font-semibold text-amber-800 hover:bg-amber-100 disabled:opacity-50"
            >
              <RefreshIcon className="h-3 w-3" />
              <span>{reverting ? "Reverting..." : `Revert to v${selectedVersion}`}</span>
            </button>
          )}

          <div className="ml-auto flex items-center gap-1.5">
            <a
              href={downloadUrl}
              className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
              title="Download artifact"
            >
              <DownloadIcon className="h-3.5 w-3.5" />
              <span>Download</span>
            </a>
            {canEdit && (
              <button
                type="button"
                disabled={deleting}
                onClick={() => void handleDelete()}
                className="rounded-md border border-slate-200 p-1 text-slate-400 hover:border-rose-200 hover:bg-rose-50 hover:text-rose-600 disabled:opacity-50"
                title="Delete artifact"
                aria-label="Delete artifact"
              >
                <TrashIcon className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        {activeVersionMeta?.change_summary && (
          <p className="mt-1.5 text-[11px] text-slate-500">
            {activeVersionMeta.change_summary} &middot; {formatDateTime(activeVersionMeta.created_at)}
          </p>
        )}
      </div>

      {/* Viewer Body */}
      <div className="flex-1 overflow-y-auto p-4">
        {error && (
          <div className="mb-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2.5 text-xs text-rose-700">
            {error}
          </div>
        )}

        {textTruncated && (
          <div className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
            Preview truncated due to size. Use Download to inspect the full artifact.
          </div>
        )}

        {loading ? (
          <div className="space-y-3">
            <div className="h-6 w-1/3 animate-pulse rounded bg-slate-100" />
            <div className="h-48 animate-pulse rounded-xl bg-slate-100" />
          </div>
        ) : diffMode && isTextLike && compareVersion !== null ? (
          <ArtifactDiffViewer
            oldLabel={`v${compareVersion}`}
            newLabel={`v${selectedVersion}`}
            oldText={compareText}
            newText={textContent}
          />
        ) : artifact.kind === "html" || artifact.kind === "svg" ? (
          <SandboxedHtmlViewer markup={textContent} kind={artifact.kind} title={artifact.name} />
        ) : artifact.kind === "markdown" ? (
          <div className="rounded-xl border border-slate-200 bg-white p-4">
            <SafeMarkdown content={textContent} />
          </div>
        ) : artifact.kind === "csv" ? (
          <CsvTableViewer text={textContent} />
        ) : artifact.kind === "json" ? (
          <LogSnippetViewer text={formattedJson} label="JSON" maxHeightClass="max-h-[600px]" />
        ) : artifact.kind === "code" || artifact.kind === "log" || artifact.kind === "text" ? (
          <LogSnippetViewer
            text={textContent}
            label={artifact.kind.toUpperCase()}
            defaultWrapped={artifact.kind === "text"}
            maxHeightClass="max-h-[600px]"
          />
        ) : artifact.kind === "pdf" && presignedUrl ? (
          <PdfViewer url={presignedUrl} initialPage={targetPage} title={artifact.name} />
        ) : artifact.kind === "image" && presignedUrl ? (
          <ImageLightbox url={presignedUrl} alt={artifact.name} downloadUrl={downloadUrl} />
        ) : (
          <div className="rounded-xl border border-slate-200 bg-slate-50 p-6 text-center text-xs text-slate-500">
            Preview unavailable for this artifact version.
          </div>
        )}
      </div>
    </aside>
  );
}
