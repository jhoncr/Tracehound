import React, { useEffect, useRef, useState } from "react";
import {
  deleteChat,
  getArtifactPresignView,
  unpinDocFromRoom,
  uploadArtifactDirectToS3,
} from "../api/client";
import type {
  ArtifactSummary,
  ChatSummary,
  PinnedDoc,
  RoomDetail,
} from "../api/types";
import {
  ChatIcon,
  CodeIcon,
  FileTextIcon,
  ImageIcon,
  PinIcon,
  PlusIcon,
  SettingsIcon,
  TrashIcon,
  UploadIcon,
} from "./Icons";
import {
  classifyFileForUpload,
  formatBytes,
  formatSourceLabel,
  getProcessingStatusBadge,
  getRoleBadgeClass,
} from "../utils/format";

interface RoomLeftRailProps {
  room: RoomDetail;
  chats: ChatSummary[];
  activeChatId: string | null;
  artifacts: ArtifactSummary[];
  selectedArtifactId: string | null;
  pins: PinnedDoc[];
  onSelectChat: (chatId: string) => void;
  onNewChat: () => void;
  onChatsChanged: () => void;
  onSelectArtifact: (artifact: ArtifactSummary) => void;
  onArtifactsChanged: () => void;
  onOpenPin: (pin: PinnedDoc) => void;
  onPinsChanged: () => void;
  onOpenSettings: () => void;
}

function ArtifactThumbnail({ artifact }: { artifact: ArtifactSummary }) {
  const [thumbUrl, setThumbUrl] = useState<string | null>(null);

  useEffect(() => {
    if (artifact.kind !== "image") return;
    let cancelled = false;
    getArtifactPresignView(artifact.id, "thumb", artifact.current_version)
      .then((res) => {
        if (!cancelled) setThumbUrl(res.url);
      })
      .catch(() => {
        // Fallback to icon if thumbnail not ready yet
      });
    return () => {
      cancelled = true;
    };
  }, [artifact.id, artifact.kind, artifact.current_version]);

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

export function RoomLeftRail({
  room,
  chats,
  activeChatId,
  artifacts,
  selectedArtifactId,
  pins,
  onSelectChat,
  onNewChat,
  onChatsChanged,
  onSelectArtifact,
  onArtifactsChanged,
  onOpenPin,
  onPinsChanged,
  onOpenSettings,
}: RoomLeftRailProps) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const [uploadStatus, setUploadStatus] = useState<string | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);

  const canEdit = room.effective_role === "owner" || room.effective_role === "editor";
  const usedPct =
    room.storage_quota_bytes > 0
      ? Math.min(100, Math.round((room.storage_used_bytes / room.storage_quota_bytes) * 100))
      : 0;

  async function handleFiles(fileList: FileList | null) {
    if (!fileList || fileList.length === 0 || !canEdit) return;
    setUploadError(null);
    for (const file of Array.from(fileList)) {
      const { kind, mimeType } = classifyFileForUpload(file);
      try {
        await uploadArtifactDirectToS3(
          room.id,
          file,
          { kind, mime_type: mimeType },
          (stage) => {
            if (stage === "init") setUploadStatus(`Reserving quota for ${file.name}...`);
            else if (stage === "uploading") setUploadStatus(`Uploading ${file.name} directly to S3...`);
            else setUploadStatus(`Verifying & indexing ${file.name}...`);
          }
        );
        onArtifactsChanged();
      } catch (err) {
        setUploadError(err instanceof Error ? err.message : `Upload failed for ${file.name}`);
      }
    }
    setUploadStatus(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
  }

  async function handleDeleteChat(e: React.MouseEvent, chat: ChatSummary) {
    e.stopPropagation();
    if (!window.confirm(`Delete chat "${chat.title}"?`)) return;
    try {
      await deleteChat(chat.id);
      onChatsChanged();
    } catch {
      // Ignore error
    }
  }

  async function handleUnpin(e: React.MouseEvent, pin: PinnedDoc) {
    e.stopPropagation();
    try {
      await unpinDocFromRoom(room.id, pin.id);
      onPinsChanged();
    } catch {
      // Ignore error
    }
  }

  return (
    <aside className="flex h-full flex-col border-r border-slate-200 bg-white">
      {/* Room Header */}
      <div className="border-b border-slate-200 px-4 py-3.5">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <h1 className="truncate text-sm font-bold text-slate-900" title={room.name}>
              {room.name}
            </h1>
            <div className="mt-1 flex items-center gap-1.5">
              <span
                className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${getRoleBadgeClass(
                  room.effective_role
                )}`}
              >
                {room.effective_role}
              </span>
              <span className="text-[11px] text-slate-400">
                {formatBytes(room.storage_used_bytes)} / {formatBytes(room.storage_quota_bytes)} (
                {usedPct}%)
              </span>
            </div>
          </div>

          <button
            type="button"
            onClick={onOpenSettings}
            className="rounded-lg border border-slate-200 p-1.5 text-slate-500 transition hover:bg-slate-50 hover:text-indigo-600"
            title="Room settings, members, skills & MCPs"
            aria-label="Room settings"
          >
            <SettingsIcon className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* Scrollable Sections */}
      <div className="flex-1 space-y-5 overflow-y-auto px-3 py-4">
        {/* Chats Section */}
        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
              Chats ({chats.length})
            </span>
            {canEdit && (
              <button
                type="button"
                onClick={onNewChat}
                className="inline-flex items-center gap-1 rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-semibold text-indigo-700 hover:bg-indigo-100"
              >
                <PlusIcon className="h-3 w-3" />
                <span>New Chat</span>
              </button>
            )}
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
                    {canEdit && (
                      <button
                        type="button"
                        onClick={(e) => void handleDeleteChat(e, chat)}
                        className="rounded p-0.5 text-slate-400 opacity-0 transition hover:bg-rose-50 hover:text-rose-600 group-hover:opacity-100"
                        aria-label={`Delete chat ${chat.title}`}
                      >
                        <TrashIcon className="h-3 w-3" />
                      </button>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </div>

        {/* Room Artifacts + Direct S3 Dropzone */}
        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
              Artifacts ({artifacts.length})
            </span>
          </div>

          {canEdit && (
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
                Drop files or click to upload
              </p>
              <p className="text-[10px] text-slate-400">
                Direct-to-S3: PDF, Images, MD, Code, HTML/SVG
              </p>
            </div>
          )}

          {uploadStatus && (
            <div className="mb-2 rounded-lg border border-indigo-200 bg-indigo-50 px-2.5 py-1.5 text-[11px] font-medium text-indigo-700">
              {uploadStatus}
            </div>
          )}
          {uploadError && (
            <div className="mb-2 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-[11px] text-rose-700">
              {uploadError}
            </div>
          )}

          <div className="space-y-1">
            {artifacts.length === 0 ? (
              <p className="px-2 py-1 text-xs text-slate-400">No artifacts uploaded yet.</p>
            ) : (
              artifacts.map((art) => {
                const selected = art.id === selectedArtifactId;
                const badge = getProcessingStatusBadge(art.processing_status ?? "ready");
                return (
                  <button
                    key={art.id}
                    type="button"
                    onClick={() => onSelectArtifact(art)}
                    className={`flex w-full items-center gap-2.5 rounded-lg p-2 text-left transition ${
                      selected
                        ? "bg-indigo-50 ring-1 ring-indigo-200"
                        : "hover:bg-slate-100"
                    }`}
                  >
                    <ArtifactThumbnail artifact={art} />
                    <div className="min-w-0 flex-1">
                      <p className="truncate text-xs font-semibold text-slate-800">{art.name}</p>
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500">
                        <span className="font-mono uppercase">{art.kind}</span>
                        <span>v{art.current_version}</span>
                        <span className={`rounded px-1 py-0.25 font-semibold ${badge.className}`}>
                          {badge.label}
                        </span>
                      </div>
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </div>

        {/* Pinned Tracehound Docs */}
        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
              Pinned Tracehound Docs ({pins.length})
            </span>
          </div>

          <div className="space-y-1">
            {pins.length === 0 ? (
              <p className="px-2 py-1 text-xs text-slate-400">
                Pin search results from the Search tab to ground this room.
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
                  className="group flex cursor-pointer items-start justify-between gap-2 rounded-lg p-2 text-left text-xs transition hover:bg-slate-100"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <PinIcon className="h-3 w-3 shrink-0 text-indigo-500" />
                      <span className="truncate font-semibold text-slate-800">{pin.title}</span>
                    </div>
                    <p className="mt-0.5 truncate text-[10px] text-slate-500">
                      {formatSourceLabel(pin.source_type)}
                      {pin.note ? ` · ${pin.note}` : ""}
                    </p>
                  </div>
                  {canEdit && (
                    <button
                      type="button"
                      onClick={(e) => void handleUnpin(e, pin)}
                      className="rounded p-0.5 text-slate-400 opacity-0 transition hover:bg-rose-50 hover:text-rose-600 group-hover:opacity-100"
                      aria-label={`Unpin ${pin.title}`}
                    >
                      <TrashIcon className="h-3 w-3" />
                    </button>
                  )}
                </div>
              ))
            )}
          </div>
        </div>
      </div>
    </aside>
  );
}
