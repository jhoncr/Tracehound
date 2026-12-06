import { useEffect, useMemo, useState } from "react";
import {
  CheckIcon,
  CloseIcon,
  CopyIcon,
  DownloadIcon,
  EditIcon,
  HistoryIcon,
  RefreshIcon,
  TrashIcon,
} from "../components/Icons";
import { LogSnippetViewer } from "../components/LogSnippetViewer";
import { SafeMarkdown } from "../components/SafeMarkdown";
import { useWorkbench } from "../context/WorkbenchContext";
import type { Artifact, ArtifactVersion } from "../types/contracts";
import { copyTextToClipboard, downloadBlob } from "../utils/exportCopy";
import { formatBytes, formatDateTime, isTextEditableKind } from "../utils/format";
import { ArtifactDiffViewer } from "./ArtifactDiffViewer";
import { CsvTableViewer } from "./CsvTableViewer";
import { ImageLightbox } from "./ImageLightbox";
import { PdfViewer } from "./PdfViewer";
import { SandboxedHtmlViewer } from "./SandboxedHtmlViewer";

interface ArtifactViewerPaneProps {
  artifact: Artifact | null;
  targetPage?: number;
  targetLineStart?: number;
  targetLineEnd?: number;
  jumpNonce?: number;
  onClose: () => void;
  onArtifactChanged: () => void;
  onAttachPageAsImage?: (
    artifact: Artifact,
    pageNumber: number,
    pngBlob: Blob
  ) => Promise<void>;
}

export function ArtifactViewerPane({
  artifact,
  targetPage = 1,
  targetLineStart,
  targetLineEnd,
  jumpNonce = 0,
  onClose,
  onArtifactChanged,
  onAttachPageAsImage,
}: ArtifactViewerPaneProps) {
  const { repo, searchManager } = useWorkbench();

  const [versions, setVersions] = useState<ArtifactVersion[]>([]);
  const [selectedVersion, setSelectedVersion] = useState<number>(1);
  const [compareVersion, setCompareVersion] = useState<number | null>(null);
  const [diffMode, setDiffMode] = useState(false);
  const [editMode, setEditMode] = useState(false);

  const [textContent, setTextContent] = useState<string>("");
  const [editDraft, setEditDraft] = useState<string>("");
  const [editSummary, setEditSummary] = useState<string>("");
  const [compareText, setCompareText] = useState<string>("");
  const [binaryBlob, setBinaryBlob] = useState<Blob | null>(null);

  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [reverting, setReverting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const isTextLike = artifact ? isTextEditableKind(artifact.kind) : false;

  // Reset version list whenever active artifact or its latest version changes
  useEffect(() => {
    if (!artifact) return;
    setSelectedVersion(artifact.currentVersion || 1);
    setCompareVersion(null);
    setDiffMode(false);
    setEditMode(false);
    setTextContent("");
    setEditDraft("");
    setEditSummary("");
    setCompareText("");
    setBinaryBlob(null);
    setError(null);

    let cancelled = false;
    repo
      .listArtifactVersions(artifact.id)
      .then((list) => {
        if (cancelled) return;
        const sorted = [...list].sort((a, b) => b.version - a.version);
        setVersions(sorted);
        if (sorted.length >= 2) {
          setCompareVersion(sorted[1].version);
        }
      })
      .catch(() => {
        if (!cancelled) setVersions([]);
      });

    return () => {
      cancelled = true;
    };
  }, [artifact?.id, artifact?.currentVersion, repo]);

  // Load artifact content (text or opaque Blob via WorkspaceRepository — zero opfsPath)
  useEffect(() => {
    if (!artifact) return;
    let cancelled = false;
    setLoading(true);
    setError(null);

    const load = async () => {
      try {
        if (isTextEditableKind(artifact.kind)) {
          const txt = (await repo.readArtifactText(artifact.id, selectedVersion)) ?? "";
          if (cancelled) return;
          setTextContent(txt);
          setEditDraft(txt);
          setBinaryBlob(null);

          if (diffMode && compareVersion !== null && compareVersion !== selectedVersion) {
            const cmp = (await repo.readArtifactText(artifact.id, compareVersion)) ?? "";
            if (!cancelled) setCompareText(cmp);
          }
        } else {
          const blob = await repo.readArtifactBlob(artifact.id, selectedVersion);
          if (!cancelled) {
            setBinaryBlob(blob);
            setTextContent("");
          }
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to read artifact content.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    void load();
    return () => {
      cancelled = true;
    };
  }, [artifact, selectedVersion, diffMode, compareVersion, repo]);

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
        <p className="text-sm font-semibold text-slate-700">Artifact Viewer &amp; Editor</p>
        <p className="mt-1 max-w-xs text-xs leading-relaxed text-slate-500">
          Select an artifact from the left rail, create a new file, or click any PDF page / line
          citation in chat to inspect or edit it here.
        </p>
      </aside>
    );
  }

  const activeVersionMeta = versions.find((v) => v.version === selectedVersion);

  async function saveNewTextVersion(nextText: string, summary: string) {
    if (!artifact) return;
    setSaving(true);
    setError(null);
    try {
      const saved = await repo.saveArtifactVersion({
        roomId: artifact.roomId,
        artifactId: artifact.id,
        name: artifact.name,
        mimeType: artifact.mimeType,
        kind: artifact.kind,
        data: nextText,
        changeSummary: summary || `Edited v${artifact.currentVersion + 1}`,
        createdBy: "user",
      });
      await searchManager.indexArtifact(artifact.roomId, saved.artifact, nextText).catch(() => {});
      setTextContent(nextText);
      setEditDraft(nextText);
      setEditSummary("");
      setEditMode(false);
      onArtifactChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save artifact version.");
      throw err;
    } finally {
      setSaving(false);
    }
  }

  async function handleRevert() {
    if (!artifact || selectedVersion === artifact.currentVersion) return;
    setReverting(true);
    setError(null);
    try {
      const reverted = await repo.revertArtifactVersion(
        artifact.id,
        selectedVersion,
        `Reverted to v${selectedVersion}`
      );
      if (isTextEditableKind(artifact.kind)) {
        const text = (await repo.readArtifactText(artifact.id, reverted.version.version)) ?? "";
        await searchManager.indexArtifact(artifact.roomId, reverted.artifact, text).catch(() => {});
      }
      onArtifactChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to revert artifact version.");
    } finally {
      setReverting(false);
    }
  }

  async function handleCopy() {
    const ok = await copyTextToClipboard(textContent);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  }

  async function handleDownload() {
    if (!artifact) return;
    try {
      const blob = await repo.readArtifactBlob(artifact.id, selectedVersion);
      if (!blob) {
        setError("Artifact version blob is unavailable for download.");
        return;
      }
      const filename =
        selectedVersion === artifact.currentVersion
          ? artifact.name
          : artifact.name.includes(".")
          ? artifact.name.replace(/(\.[^.]+)$/, `-v${selectedVersion}$1`)
          : `${artifact.name}-v${selectedVersion}`;
      downloadBlob(blob, filename);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to download artifact.");
    }
  }

  async function handleDelete() {
    if (!artifact) return;
    if (!window.confirm(`Delete "${artifact.name}" and all its local versions from this room?`)) {
      return;
    }
    setDeleting(true);
    setError(null);
    try {
      await repo.deleteArtifact(artifact.id);
      await searchManager.removeArtifact(artifact.roomId, artifact.id).catch(() => {});
      onArtifactChanged();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete artifact.");
      setDeleting(false);
    }
  }

  const showTopEditButton =
    isTextLike &&
    artifact.kind !== "html" &&
    artifact.kind !== "svg" &&
    selectedVersion === artifact.currentVersion;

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
              {artifact.isScannedPdf && (
                <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">
                  Scanned PDF
                </span>
              )}
              {artifact.pageCount ? (
                <span className="text-[11px] text-slate-400">{artifact.pageCount} pp.</span>
              ) : null}
              <span className="text-[11px] text-slate-400">
                {formatBytes(activeVersionMeta?.sizeBytes ?? artifact.sizeBytes)}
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

        {/* Version Controls + Edit + Diff + Revert + Copy + Download */}
        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
          <div className="inline-flex items-center gap-1">
            <HistoryIcon className="h-3.5 w-3.5 text-slate-400" />
            <select
              value={selectedVersion}
              onChange={(e) => {
                setSelectedVersion(Number(e.target.value));
                setEditMode(false);
              }}
              aria-label="Artifact version"
              className="rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-xs text-slate-800 focus:border-indigo-500 focus:outline-none"
            >
              {(versions.length > 0
                ? versions
                : [{ version: artifact.currentVersion || 1, createdAt: artifact.updatedAt }]
              ).map((v) => (
                <option key={v.version} value={v.version}>
                  v{v.version}
                  {v.version === artifact.currentVersion ? " (latest)" : ""}
                </option>
              ))}
            </select>
          </div>

          {showTopEditButton && (
            <button
              type="button"
              onClick={() => {
                setDiffMode(false);
                setEditDraft(textContent);
                setEditMode((v) => !v);
              }}
              className={`inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs font-medium transition ${
                editMode
                  ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
              }`}
            >
              <EditIcon className="h-3 w-3" />
              <span>{editMode ? "Cancel Edit" : "Edit"}</span>
            </button>
          )}

          {isTextLike && versions.length >= 2 && (
            <button
              type="button"
              onClick={() => {
                setEditMode(false);
                setDiffMode((d) => !d);
              }}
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
              {versions
                .filter((v) => v.version !== selectedVersion)
                .map((v) => (
                  <option key={v.version} value={v.version}>
                    vs v{v.version}
                  </option>
                ))}
            </select>
          )}

          {selectedVersion !== artifact.currentVersion && (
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
            {isTextLike && (
              <button
                type="button"
                onClick={() => void handleCopy()}
                className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                title="Copy artifact text"
              >
                {copied ? (
                  <>
                    <CheckIcon className="h-3.5 w-3.5 text-emerald-600" />
                    <span className="text-emerald-700">Copied</span>
                  </>
                ) : (
                  <>
                    <CopyIcon className="h-3.5 w-3.5" />
                    <span>Copy</span>
                  </>
                )}
              </button>
            )}
            <button
              type="button"
              onClick={() => void handleDownload()}
              className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
              title={`Download v${selectedVersion}`}
            >
              <DownloadIcon className="h-3.5 w-3.5" />
              <span>Download</span>
            </button>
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
          </div>
        </div>

        {activeVersionMeta?.changeSummary && (
          <p className="mt-1.5 text-[11px] text-slate-500">
            {activeVersionMeta.changeSummary} &middot; {formatDateTime(activeVersionMeta.createdAt)}{" "}
            ({activeVersionMeta.createdBy})
          </p>
        )}
      </div>

      {/* Viewer / Editor Body */}
      <div className="flex-1 overflow-y-auto p-4">
        {error && (
          <div className="mb-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2.5 text-xs text-rose-700">
            {error}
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
        ) : editMode && isTextLike ? (
          <div className="flex h-full flex-col gap-3">
            <div className="flex flex-wrap items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-xs">
              <input
                type="text"
                value={editSummary}
                onChange={(e) => setEditSummary(e.target.value)}
                placeholder={`Change summary for v${artifact.currentVersion + 1} (optional)`}
                className="min-w-[160px] flex-1 rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
              />
              <button
                type="button"
                disabled={saving}
                onClick={() => void saveNewTextVersion(editDraft, editSummary)}
                className="inline-flex items-center gap-1 rounded-md bg-indigo-600 px-3 py-1.5 font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
              >
                <CheckIcon className="h-3.5 w-3.5" />
                <span>{saving ? "Saving..." : `Save v${artifact.currentVersion + 1}`}</span>
              </button>
            </div>
            <textarea
              value={editDraft}
              onChange={(e) => setEditDraft(e.target.value)}
              spellCheck={false}
              aria-label={`Edit ${artifact.name}`}
              className="log-scroll min-h-[460px] w-full flex-1 resize-none rounded-xl border border-slate-800 bg-slate-950 p-4 font-mono text-xs leading-relaxed text-slate-100 focus:border-indigo-500 focus:outline-none"
            />
          </div>
        ) : artifact.kind === "html" || artifact.kind === "svg" ? (
          <SandboxedHtmlViewer
            markup={textContent}
            kind={artifact.kind}
            title={artifact.name}
            onSave={
              selectedVersion === artifact.currentVersion
                ? (nextMarkup, summary) => saveNewTextVersion(nextMarkup, summary)
                : undefined
            }
          />
        ) : artifact.kind === "markdown" ? (
          <div className="rounded-xl border border-slate-200 bg-white p-4">
            <SafeMarkdown content={textContent} />
          </div>
        ) : artifact.kind === "csv" ? (
          <CsvTableViewer text={textContent} />
        ) : artifact.kind === "json" ? (
          <LogSnippetViewer
            text={formattedJson}
            label="JSON"
            showLineNumbers
            highlightLineStart={targetLineStart}
            highlightLineEnd={targetLineEnd}
            maxHeightClass="max-h-[600px]"
          />
        ) : artifact.kind === "code" || artifact.kind === "log" || artifact.kind === "text" ? (
          <LogSnippetViewer
            text={textContent}
            label={artifact.kind.toUpperCase()}
            showLineNumbers
            highlightLineStart={targetLineStart}
            highlightLineEnd={targetLineEnd}
            defaultWrapped={artifact.kind === "text"}
            maxHeightClass="max-h-[600px]"
          />
        ) : artifact.kind === "pdf" ? (
          <PdfViewer
            blob={binaryBlob}
            initialPage={targetPage}
            jumpNonce={jumpNonce}
            title={artifact.name}
            isScannedPdf={artifact.isScannedPdf}
            onAttachPageAsImage={
              onAttachPageAsImage
                ? (pageNum, pngBlob) => onAttachPageAsImage(artifact, pageNum, pngBlob)
                : undefined
            }
          />
        ) : artifact.kind === "image" ? (
          <ImageLightbox
            blob={binaryBlob}
            alt={artifact.name}
            width={artifact.width}
            height={artifact.height}
            onDownload={() => void handleDownload()}
          />
        ) : (
          <div className="rounded-xl border border-slate-200 bg-slate-50 p-6 text-center text-xs text-slate-500">
            Preview unavailable for this artifact version.
          </div>
        )}
      </div>
    </aside>
  );
}
