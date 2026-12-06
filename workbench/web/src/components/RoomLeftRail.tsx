import React, { useEffect, useRef, useState } from "react";
import { useWorkbench } from "../context/WorkbenchContext";
import { isSafeLinkUrl } from "../security/safeMarkdown";
import { ingestUploadedFile } from "../storage/mediaPipeline";
import { exportRoomZip } from "../storage/zipArchive";
import type {
  Artifact,
  ArtifactKind,
  Chat,
  PdfIngestionProgress,
  PinnedDoc,
  Room,
} from "../types/contracts";
import { downloadBlob } from "../utils/exportCopy";
import { defaultMimeForKind, formatSourceLabel, slugifyName } from "../utils/format";
import {
  ArchiveIcon,
  ChatIcon,
  CloseIcon,
  CodeIcon,
  ExternalLinkIcon,
  FileTextIcon,
  ImageIcon,
  PaperclipIcon,
  PinIcon,
  PlusIcon,
  SettingsIcon,
  TrashIcon,
  UploadIcon,
} from "./Icons";

interface RoomLeftRailProps {
  room: Room;
  chats: Chat[];
  activeChatId: string | null;
  artifacts: Artifact[];
  selectedArtifactId: string | null;
  attachedArtifactIds: string[];
  pins: PinnedDoc[];
  onSelectChat: (chatId: string) => void;
  onNewChat: () => void;
  onChatsChanged: () => void;
  onSelectArtifact: (artifact: Artifact) => void;
  onToggleAttachArtifact: (artifactId: string) => void;
  onArtifactsChanged: () => void;
  onOpenPin: (pin: PinnedDoc) => void;
  onPinsChanged: () => void;
  onOpenSettings: () => void;
}

function ArtifactThumbnail({ artifact }: { artifact: Artifact }) {
  const { repo } = useWorkbench();
  const [thumbUrl, setThumbUrl] = useState<string | null>(null);

  useEffect(() => {
    if (artifact.kind !== "image") {
      setThumbUrl(null);
      return;
    }
    let cancelled = false;
    let createdUrl: string | null = null;

    const loadThumb = async () => {
      try {
        const blob =
          (await repo.readArtifactThumbnail(artifact.id)) ??
          (await repo.readArtifactBlob(artifact.id, artifact.currentVersion));
        if (!cancelled && blob) {
          createdUrl = URL.createObjectURL(blob);
          setThumbUrl(createdUrl);
        }
      } catch {
        // Fallback to icon
      }
    };

    void loadThumb();
    return () => {
      cancelled = true;
      if (createdUrl) URL.revokeObjectURL(createdUrl);
    };
  }, [artifact.id, artifact.kind, artifact.currentVersion, repo]);

  if (artifact.kind === "image" && thumbUrl) {
    return (
      <img
        src={thumbUrl}
        alt={artifact.name}
        className="h-8 w-8 shrink-0 rounded-md border border-slate-200 object-cover"
      />
    );
  }

  const Icon =
    artifact.kind === "image"
      ? ImageIcon
      : artifact.kind === "code" || artifact.kind === "html" || artifact.kind === "svg"
      ? CodeIcon
      : FileTextIcon;

  return (
    <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-slate-100 text-slate-500">
      <Icon className="h-4 w-4" />
    </div>
  );
}

const NEW_ARTIFACT_KINDS: Array<{ kind: ArtifactKind; label: string; defaultName: string; placeholder: string }> = [
  { kind: "markdown", label: "Markdown (.md)", defaultName: "notes.md", placeholder: "# Notes\n\n" },
  { kind: "html", label: "HTML (.html)", defaultName: "dashboard.html", placeholder: "<h1>Report</h1>\n<p>Draft content</p>" },
  { kind: "code", label: "Code (.py/.ts)", defaultName: "analysis.py", placeholder: "# Python script\n" },
  { kind: "json", label: "JSON (.json)", defaultName: "config.json", placeholder: "{\n  \"key\": \"value\"\n}" },
  { kind: "csv", label: "CSV (.csv)", defaultName: "metrics.csv", placeholder: "timestamp,latency_ms\n" },
  { kind: "text", label: "Plain Text (.txt)", defaultName: "scratch.txt", placeholder: "" },
];

export function RoomLeftRail({
  room,
  chats,
  activeChatId,
  artifacts,
  selectedArtifactId,
  attachedArtifactIds,
  pins,
  onSelectChat,
  onNewChat,
  onChatsChanged,
  onSelectArtifact,
  onToggleAttachArtifact,
  onArtifactsChanged,
  onOpenPin,
  onPinsChanged,
  onOpenSettings,
}: RoomLeftRailProps) {
  const { repo, searchManager, markBackupCompleted } = useWorkbench();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const uploadAbortRef = useRef<AbortController | null>(null);

  const [dragging, setDragging] = useState(false);
  const [uploadingFileName, setUploadingFileName] = useState<string | null>(null);
  const [ingestProgress, setIngestProgress] = useState<PdfIngestionProgress | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);

  // + New Artifact modal state
  const [newArtifactOpen, setNewArtifactOpen] = useState(false);
  const [newArtKind, setNewArtKind] = useState<ArtifactKind>("markdown");
  const [newArtName, setNewArtName] = useState("notes.md");
  const [newArtContent, setNewArtContent] = useState("# Notes\n\n");
  const [creatingArt, setCreatingArt] = useState(false);

  useEffect(() => () => uploadAbortRef.current?.abort(), []);

  async function handleFiles(fileList: FileList | null) {
    if (!fileList || fileList.length === 0) return;
    setUploadError(null);
    const controller = new AbortController();
    uploadAbortRef.current = controller;

    for (const file of Array.from(fileList)) {
      if (controller.signal.aborted) break;
      setUploadingFileName(file.name);
      setIngestProgress({ stage: "reading", currentPage: 0, totalPages: 0 });
      try {
        await ingestUploadedFile(repo, searchManager, {
          roomId: room.id,
          file,
          signal: controller.signal,
          onProgress: (p) => setIngestProgress(p),
        });
        onArtifactsChanged();
      } catch (err) {
        if (controller.signal.aborted) {
          setUploadError(`Cancelled upload of ${file.name}.`);
          break;
        }
        setUploadError(err instanceof Error ? err.message : `Upload failed for ${file.name}`);
      }
    }

    setUploadingFileName(null);
    setIngestProgress(null);
    uploadAbortRef.current = null;
    if (fileInputRef.current) fileInputRef.current.value = "";
  }

  function handleCancelUpload() {
    uploadAbortRef.current?.abort();
  }

  async function handleCreateArtifact(e: React.FormEvent) {
    e.preventDefault();
    const trimmedName = newArtName.trim();
    if (!trimmedName) return;
    setCreatingArt(true);
    setUploadError(null);
    try {
      const saved = await repo.saveArtifactVersion({
        roomId: room.id,
        name: trimmedName,
        mimeType: defaultMimeForKind(newArtKind),
        kind: newArtKind,
        data: newArtContent,
        changeSummary: "Created blank artifact",
        createdBy: "user",
      });
      await searchManager.indexArtifact(room.id, saved.artifact, newArtContent).catch(() => {});
      setNewArtifactOpen(false);
      onArtifactsChanged();
      onSelectArtifact(saved.artifact);
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Failed to create artifact.");
    } finally {
      setCreatingArt(false);
    }
  }

  async function handleDeleteChat(e: React.MouseEvent, chat: Chat) {
    e.stopPropagation();
    if (!window.confirm(`Delete chat "${chat.title}"?`)) return;
    try {
      await repo.deleteChat(chat.id);
      onChatsChanged();
    } catch {
      // Ignore error
    }
  }

  async function handleUnpin(e: React.MouseEvent, pin: PinnedDoc) {
    e.stopPropagation();
    try {
      await repo.unpinDoc(pin.id);
      onPinsChanged();
    } catch {
      // Ignore error
    }
  }

  async function handleExportRoomZip() {
    setExporting(true);
    setUploadError(null);
    try {
      const blob = await exportRoomZip(repo, room.id);
      downloadBlob(blob, `${slugifyName(room.name)}.zip`);
      await markBackupCompleted();
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Failed to export room .zip.");
    } finally {
      setExporting(false);
    }
  }

  const progressPct =
    ingestProgress && ingestProgress.totalPages > 0
      ? Math.min(100, Math.round((ingestProgress.currentPage / ingestProgress.totalPages) * 100))
      : null;

  return (
    <aside className="flex h-full flex-col border-r border-slate-200 bg-white">
      {/* Room Header */}
      <div className="border-b border-slate-200 px-4 py-3">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <h1 className="truncate text-sm font-bold text-slate-900" title={room.name}>
              {room.name}
            </h1>
            <p className="mt-0.5 truncate text-[11px] text-slate-500">
              {room.enabledSkillIds.length} skills &middot; {room.enabledMcpIds.length} MCPs
            </p>
          </div>

          <button
            type="button"
            onClick={onOpenSettings}
            className="rounded-lg border border-slate-200 p-1.5 text-slate-500 transition hover:bg-slate-50 hover:text-indigo-600"
            title="Room instructions, skills & MCPs"
            aria-label="Room settings"
          >
            <SettingsIcon className="h-4 w-4" />
          </button>
        </div>

        <button
          type="button"
          disabled={exporting}
          onClick={() => void handleExportRoomZip()}
          className="mt-2.5 flex w-full items-center justify-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs font-semibold text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50/50 hover:text-indigo-700 disabled:opacity-50"
        >
          <ArchiveIcon className="h-3.5 w-3.5 text-indigo-600" />
          <span>{exporting ? "Exporting .zip..." : "Export Room .zip"}</span>
        </button>
      </div>

      {/* Scrollable Sections */}
      <div className="flex-1 space-y-5 overflow-y-auto px-3 py-4">
        {/* Chats Section */}
        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
              Chats ({chats.length})
            </span>
            <button
              type="button"
              onClick={onNewChat}
              className="inline-flex items-center gap-1 rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-semibold text-indigo-700 hover:bg-indigo-100"
            >
              <PlusIcon className="h-3 w-3" />
              <span>New Chat</span>
            </button>
          </div>

          <div className="space-y-1">
            {chats.length === 0 ? (
              <p className="px-2 py-1 text-xs text-slate-400">No chats yet.</p>
            ) : (
              chats.map((chat) => {
                const active = chat.id === activeChatId;
                return (
                  <div
                    key={chat.id}
                    onClick={() => onSelectChat(chat.id)}
                    role="button"
                    tabIndex={0}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") onSelectChat(chat.id);
                    }}
                    className={`group flex cursor-pointer items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-xs transition ${
                      active
                        ? "bg-indigo-50 font-semibold text-indigo-800 ring-1 ring-indigo-200"
                        : "text-slate-700 hover:bg-slate-100"
                    }`}
                  >
                    <span className="flex min-w-0 items-center gap-2">
                      <ChatIcon
                        className={`h-3.5 w-3.5 shrink-0 ${
                          active ? "text-indigo-600" : "text-slate-400"
                        }`}
                      />
                      <span className="truncate">{chat.title || "Untitled Chat"}</span>
                    </span>
                    <button
                      type="button"
                      onClick={(e) => void handleDeleteChat(e, chat)}
                      className="rounded p-0.5 text-slate-400 opacity-0 transition hover:bg-rose-50 hover:text-rose-600 group-hover:opacity-100"
                      aria-label={`Delete chat ${chat.title}`}
                    >
                      <TrashIcon className="h-3 w-3" />
                    </button>
                  </div>
                );
              })
            )}
          </div>
        </div>

        {/* Room Artifacts + Local Drag-and-Drop Ingestion */}
        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
              Artifacts ({artifacts.length})
            </span>
            <button
              type="button"
              onClick={() => {
                setNewArtKind("markdown");
                setNewArtName("notes.md");
                setNewArtContent("# Notes\n\n");
                setNewArtifactOpen(true);
              }}
              className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-700 hover:bg-indigo-50 hover:text-indigo-700"
            >
              <PlusIcon className="h-3 w-3" />
              <span>New Artifact</span>
            </button>
          </div>

          <div
            onDragOver={(e) => {
              e.preventDefault();
              setDragging(true);
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragging(false);
              void handleFiles(e.dataTransfer.files);
            }}
            onClick={() => fileInputRef.current?.click()}
            className={`mb-2.5 cursor-pointer rounded-xl border-2 border-dashed p-3 text-center transition ${
              dragging
                ? "border-indigo-500 bg-indigo-50"
                : "border-slate-200 bg-slate-50/70 hover:border-indigo-300 hover:bg-indigo-50/40"
            }`}
          >
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={(e) => void handleFiles(e.target.files)}
            />
            <UploadIcon className="mx-auto mb-1 h-4 w-4 text-indigo-600" />
            <p className="text-[11px] font-semibold text-slate-700">
              Drop files or click to add locally
            </p>
            <p className="text-[10px] text-slate-400">
              PDF (&le;50MB), Images, CSV, Logs, MD, Code, HTML/SVG
            </p>
          </div>

          {/* PDF / File Ingestion Progress + Cancel Button */}
          {uploadingFileName && (
            <div className="mb-2.5 rounded-lg border border-indigo-200 bg-indigo-50 p-2.5 text-[11px] text-indigo-900">
              <div className="flex items-center justify-between gap-2">
                <span className="truncate font-semibold">
                  {ingestProgress?.stage === "extracting"
                    ? `Extracting PDF (${ingestProgress.currentPage}/${ingestProgress.totalPages})`
                    : ingestProgress?.stage === "indexing"
                    ? "Indexing BM25..."
                    : `Ingesting ${uploadingFileName}...`}
                </span>
                <button
                  type="button"
                  onClick={handleCancelUpload}
                  className="shrink-0 rounded border border-rose-300 bg-white px-1.5 py-0.5 text-[10px] font-semibold text-rose-700 hover:bg-rose-50"
                >
                  Cancel
                </button>
              </div>
              {progressPct !== null && (
                <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-indigo-200">
                  <div
                    className="h-full rounded-full bg-indigo-600 transition-all"
                    style={{ width: `${progressPct}%` }}
                  />
                </div>
              )}
            </div>
          )}

          {uploadError && (
            <div className="mb-2 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-[11px] text-rose-700">
              {uploadError}
            </div>
          )}

          <div className="space-y-1">
            {artifacts.length === 0 ? (
              <p className="px-2 py-1 text-xs text-slate-400">No artifacts in this room yet.</p>
            ) : (
              artifacts.map((art) => {
                const selected = art.id === selectedArtifactId;
                const attached = attachedArtifactIds.includes(art.id);
                return (
                  <div
                    key={art.id}
                    className={`group flex items-center gap-2 rounded-lg p-1.5 transition ${
                      selected ? "bg-indigo-50 ring-1 ring-indigo-200" : "hover:bg-slate-100"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => onSelectArtifact(art)}
                      className="flex min-w-0 flex-1 items-center gap-2 text-left"
                    >
                      <ArtifactThumbnail artifact={art} />
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-xs font-semibold text-slate-800">{art.name}</p>
                        <div className="mt-0.5 flex flex-wrap items-center gap-1 text-[10px] text-slate-500">
                          <span className="font-mono uppercase">{art.kind}</span>
                          <span>v{art.currentVersion}</span>
                          {art.pageCount ? <span>&middot; {art.pageCount}p</span> : null}
                          {art.isScannedPdf && (
                            <span className="rounded bg-amber-100 px-1 font-semibold text-amber-800">
                              Scanned
                            </span>
                          )}
                        </div>
                      </div>
                    </button>

                    <button
                      type="button"
                      onClick={() => onToggleAttachArtifact(art.id)}
                      aria-pressed={attached}
                      title={attached ? "Attached to chat (click to detach)" : "Attach to chat"}
                      className={`shrink-0 rounded-md p-1.5 transition ${
                        attached
                          ? "bg-indigo-600 text-white shadow-sm"
                          : "text-slate-400 hover:bg-white hover:text-indigo-600"
                      }`}
                    >
                      <PaperclipIcon className="h-3.5 w-3.5" />
                    </button>
                  </div>
                );
              })
            )}
          </div>
        </div>

        {/* Provider-Neutral Pinned Docs (Always Readable Offline via excerptSnapshot) */}
        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
              Pinned Docs ({pins.length})
            </span>
          </div>

          <div className="space-y-1.5">
            {pins.length === 0 ? (
              <p className="px-2 py-1 text-xs text-slate-400">
                Pin results from Search to keep snapshots and canonical links grounded in this room.
              </p>
            ) : (
              pins.map((pin) => (
                <div
                  key={pin.id}
                  onClick={() => onOpenPin(pin)}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") onOpenPin(pin);
                  }}
                  className="group cursor-pointer rounded-lg border border-slate-200/80 bg-slate-50/70 p-2.5 text-left text-xs transition hover:border-indigo-200 hover:bg-indigo-50/40"
                >
                  <div className="flex items-start justify-between gap-1.5">
                    <div className="flex min-w-0 items-center gap-1.5">
                      <PinIcon className="h-3 w-3 shrink-0 text-indigo-500" />
                      <span className="truncate font-semibold text-slate-800">{pin.title}</span>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      {pin.canonicalUrl && isSafeLinkUrl(pin.canonicalUrl) && (
                        <a
                          href={pin.canonicalUrl}
                          target="_blank"
                          rel="noreferrer noopener"
                          onClick={(e) => e.stopPropagation()}
                          className="rounded p-0.5 text-slate-400 hover:text-indigo-600"
                          aria-label={`Open ${pin.title}`}
                        >
                          <ExternalLinkIcon className="h-3 w-3" />
                        </a>
                      )}
                      <button
                        type="button"
                        onClick={(e) => void handleUnpin(e, pin)}
                        className="rounded p-0.5 text-slate-400 opacity-0 transition hover:bg-rose-50 hover:text-rose-600 group-hover:opacity-100"
                        aria-label={`Unpin ${pin.title}`}
                      >
                        <TrashIcon className="h-3 w-3" />
                      </button>
                    </div>
                  </div>
                  <p className="mt-0.5 text-[10px] font-medium text-slate-500">
                    {formatSourceLabel(pin.sourceType)}
                    {pin.note ? ` · ${pin.note}` : ""}
                  </p>
                  {pin.excerptSnapshot && (
                    <p className="mt-1 line-clamp-2 text-[11px] leading-snug text-slate-600">
                      {pin.excerptSnapshot}
                    </p>
                  )}
                </div>
              ))
            )}
          </div>
        </div>
      </div>

      {/* + New Artifact Modal */}
      {newArtifactOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-sm"
          role="dialog"
          aria-modal="true"
          aria-labelledby="new-artifact-title"
          onClick={() => setNewArtifactOpen(false)}
        >
          <div
            className="w-full max-w-lg rounded-xl border border-slate-200 bg-white shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3.5">
              <h2 id="new-artifact-title" className="text-sm font-bold text-slate-900">
                Create New Room Artifact
              </h2>
              <button
                type="button"
                onClick={() => setNewArtifactOpen(false)}
                className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                aria-label="Close modal"
              >
                <CloseIcon className="h-4 w-4" />
              </button>
            </div>
            <form onSubmit={(e) => void handleCreateArtifact(e)} className="space-y-3.5 p-5">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">Type</label>
                  <select
                    value={newArtKind}
                    onChange={(e) => {
                      const nextKind = e.target.value as ArtifactKind;
                      setNewArtKind(nextKind);
                      const spec = NEW_ARTIFACT_KINDS.find((k) => k.kind === nextKind);
                      if (spec) {
                        setNewArtName(spec.defaultName);
                        setNewArtContent(spec.placeholder);
                      }
                    }}
                    className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                  >
                    {NEW_ARTIFACT_KINDS.map((k) => (
                      <option key={k.kind} value={k.kind}>
                        {k.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Filename *
                  </label>
                  <input
                    type="text"
                    required
                    value={newArtName}
                    onChange={(e) => setNewArtName(e.target.value)}
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                  />
                </div>
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Initial Content
                </label>
                <textarea
                  rows={8}
                  value={newArtContent}
                  onChange={(e) => setNewArtContent(e.target.value)}
                  spellCheck={false}
                  className="log-scroll w-full rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-xs text-slate-100 focus:border-indigo-500 focus:outline-none"
                />
              </div>

              <div className="flex justify-end gap-2 border-t border-slate-100 pt-3">
                <button
                  type="button"
                  onClick={() => setNewArtifactOpen(false)}
                  className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={creatingArt || !newArtName.trim()}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {creatingArt ? "Creating..." : "Create Artifact"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </aside>
  );
}
