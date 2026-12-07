import React, { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { ChatPane } from "../components/ChatPane";
import {
  DocumentContextModal,
  type DocumentContextTarget,
} from "../components/DocumentContextModal";
import {
  AlertTriangleIcon,
  CheckIcon,
  CloseIcon,
  FileTextIcon,
  FolderIcon,
  UploadIcon,
} from "../components/Icons";
import { RoomLeftRail } from "../components/RoomLeftRail";
import { RoomSettingsDrawer } from "../components/RoomSettingsDrawer";
import { useWorkbench } from "../context/WorkbenchContext";
import { ingestUploadedFile } from "../storage/mediaPipeline";
import type {
  Artifact,
  Chat,
  Citation,
  PdfIngestionProgress,
  PinnedDoc,
  Room,
} from "../types/contracts";
import { ArtifactViewerPane } from "../viewers/ArtifactViewerPane";

interface LocationState {
  initialPrompt?: string;
  openArtifactId?: string;
}

function dataTransferHasFiles(dt: DataTransfer | null): boolean {
  if (!dt) return false;
  if (dt.types && Array.from(dt.types).includes("Files")) return true;
  return Boolean(dt.files && dt.files.length > 0);
}

export function RoomWorkspacePage() {
  const { roomId, chatId } = useParams<{ roomId: string; chatId?: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const locationState = location.state as LocationState | null;
  const initialPrompt = locationState?.initialPrompt;
  const requestedOpenArtifactId = locationState?.openArtifactId;

  const { repo, searchManager, workspaceVersion, selectedModelId } = useWorkbench();

  const [room, setRoom] = useState<Room | null>(null);
  const [chats, setChats] = useState<Chat[]>([]);
  const [artifacts, setArtifacts] = useState<Artifact[]>([]);
  const [pins, setPins] = useState<PinnedDoc[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [attachedArtifactIds, setAttachedArtifactIds] = useState<string[]>([]);
  const [selectedArtifact, setSelectedArtifact] = useState<Artifact | null>(null);
  const [viewerPage, setViewerPage] = useState(1);
  const [viewerLineStart, setViewerLineStart] = useState<number | undefined>(undefined);
  const [viewerLineEnd, setViewerLineEnd] = useState<number | undefined>(undefined);
  const [jumpNonce, setJumpNonce] = useState(0);
  const [viewerOpen, setViewerOpen] = useState(false);
  const [mobileRailOpen, setMobileRailOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [docContextTarget, setDocContextTarget] = useState<DocumentContextTarget | null>(null);

  // Full-room drag-and-drop upload state
  const dragDepthRef = useRef(0);
  const [isDraggingFiles, setIsDraggingFiles] = useState(false);
  const [dropUploadingFile, setDropUploadingFile] = useState<string | null>(null);
  const [dropProgress, setDropProgress] = useState<PdfIngestionProgress | null>(null);
  const [dropNotice, setDropNotice] = useState<string | null>(null);
  const [dropError, setDropError] = useState<string | null>(null);
  const consumedOpenArtifactRef = useRef<string | undefined>(undefined);

  const refreshChats = useCallback(async () => {
    if (!roomId) return;
    const list = await repo.listChats(roomId);
    list.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
    setChats(list);
  }, [repo, roomId]);

  const refreshArtifacts = useCallback(async () => {
    if (!roomId) return;
    const list = await repo.listArtifacts(roomId);
    list.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
    setArtifacts(list);
    setSelectedArtifact((prev) =>
      prev ? list.find((a) => a.id === prev.id) ?? null : null
    );
  }, [repo, roomId]);

  const refreshPins = useCallback(async () => {
    if (!roomId) return;
    const list = await repo.listPinnedDocs(roomId);
    setPins(list);
  }, [repo, roomId]);

  useEffect(() => {
    if (!roomId) return;
    setLoading(true);
    setError(null);

    Promise.all([
      repo.getRoom(roomId),
      repo.listChats(roomId),
      repo.listArtifacts(roomId),
      repo.listPinnedDocs(roomId),
    ])
      .then(([roomDetail, chatList, artList, pinList]) => {
        if (!roomDetail) {
          setError("Room not found in local storage.");
          setRoom(null);
          return;
        }
        setRoom(roomDetail);
        chatList.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
        artList.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
        setChats(chatList);
        setArtifacts(artList);
        setPins(pinList);

        if (!chatId && chatList.length > 0) {
          navigate(`/rooms/${roomId}/chats/${chatList[0].id}`, { replace: true });
        }
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Failed to load room workspace.");
      })
      .finally(() => setLoading(false));
  }, [roomId, repo]);

  // Cross-tab updates
  useEffect(() => {
    if (!roomId || workspaceVersion === 0) return;
    void Promise.all([
      repo.getRoom(roomId).then((r) => {
        if (r) setRoom(r);
      }),
      refreshChats(),
      refreshArtifacts(),
      refreshPins(),
    ]).catch(() => {});
  }, [workspaceVersion, roomId, repo, refreshChats, refreshArtifacts, refreshPins]);

  const activeChat = chats.find((c) => c.id === chatId) ?? null;

  useEffect(() => {
    setAttachedArtifactIds(activeChat?.attachedArtifactIds ?? []);
  }, [activeChat?.id]);

  // Open artifact automatically when jumped to from Global Command Palette (Cmd/Ctrl+K)
  useEffect(() => {
    if (
      !requestedOpenArtifactId ||
      consumedOpenArtifactRef.current === requestedOpenArtifactId ||
      artifacts.length === 0
    ) {
      return;
    }
    const found = artifacts.find((a) => a.id === requestedOpenArtifactId);
    if (found) {
      consumedOpenArtifactRef.current = requestedOpenArtifactId;
      setSelectedArtifact(found);
      setViewerPage(1);
      setViewerLineStart(undefined);
      setViewerLineEnd(undefined);
      setJumpNonce((n) => n + 1);
      setViewerOpen(true);
    }
  }, [artifacts, requestedOpenArtifactId]);

  const handleAttachArtifact = useCallback(
    (artifactId: string) => {
      setAttachedArtifactIds((prev) => {
        if (prev.includes(artifactId)) return prev;
        const next = [...prev, artifactId];
        if (activeChat) {
          void repo.updateChat(activeChat.id, { attachedArtifactIds: next }).catch(() => {});
        }
        return next;
      });
    },
    [activeChat, repo]
  );

  function handleRoomDragEnter(e: React.DragEvent<HTMLDivElement>) {
    if (!dataTransferHasFiles(e.dataTransfer)) return;
    e.preventDefault();
    dragDepthRef.current += 1;
    setIsDraggingFiles(true);
  }

  function handleRoomDragOver(e: React.DragEvent<HTMLDivElement>) {
    if (!dataTransferHasFiles(e.dataTransfer)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
    if (!isDraggingFiles) {
      setIsDraggingFiles(true);
    }
  }

  function handleRoomDragLeave(e: React.DragEvent<HTMLDivElement>) {
    if (!dataTransferHasFiles(e.dataTransfer) && dragDepthRef.current === 0) return;
    e.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setIsDraggingFiles(false);
    }
  }

  async function handleRoomDrop(e: React.DragEvent<HTMLDivElement>) {
    e.preventDefault();
    e.stopPropagation();
    dragDepthRef.current = 0;
    setIsDraggingFiles(false);

    if (!room) return;
    const files = e.dataTransfer?.files ? Array.from(e.dataTransfer.files) : [];
    if (files.length === 0) return;

    setDropError(null);
    setDropNotice(null);

    const addedArtifacts: Artifact[] = [];
    const failedMessages: string[] = [];

    for (const file of files) {
      setDropUploadingFile(file.name);
      setDropProgress({ stage: "reading", currentPage: 0, totalPages: 0 });
      try {
        const created = await ingestUploadedFile(repo, searchManager, {
          roomId: room.id,
          file,
          onProgress: (p) => setDropProgress(p),
        });
        addedArtifacts.push(created);
      } catch (err) {
        failedMessages.push(
          err instanceof Error ? `${file.name}: ${err.message}` : `Failed to upload ${file.name}`
        );
      }
    }

    setDropUploadingFile(null);
    setDropProgress(null);

    if (addedArtifacts.length > 0) {
      await refreshArtifacts();
      const addedIds = addedArtifacts.map((a) => a.id);
      setAttachedArtifactIds((prev) => {
        const next = Array.from(new Set([...prev, ...addedIds]));
        if (activeChat) {
          void repo.updateChat(activeChat.id, { attachedArtifactIds: next }).catch(() => {});
        }
        return next;
      });
      setDropNotice(
        `Added & attached ${addedArtifacts.map((a) => a.name).join(", ")} to this chat.`
      );
      window.setTimeout(() => setDropNotice(null), 4000);
    }

    if (failedMessages.length > 0) {
      setDropError(failedMessages.join(" · "));
    }
  }

  function handleChatForked(forked: Chat) {
    if (!room) return;
    void refreshChats();
    navigate(`/rooms/${room.id}/chats/${forked.id}`);
  }

  async function handleNewChat(title = "New Chat"): Promise<Chat | null> {
    if (!roomId) return null;
    try {
      const created = await repo.createChat(roomId, title, selectedModelId);
      await refreshChats();
      navigate(`/rooms/${roomId}/chats/${created.id}`);
      return created;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create chat.");
      return null;
    }
  }

  function handleToggleAttachArtifact(artifactId: string) {
    setAttachedArtifactIds((prev) => {
      const next = prev.includes(artifactId)
        ? prev.filter((id) => id !== artifactId)
        : [...prev, artifactId];
      if (activeChat) {
        void repo.updateChat(activeChat.id, { attachedArtifactIds: next }).catch(() => {});
      }
      return next;
    });
  }

  function handleClearAttachments() {
    setAttachedArtifactIds([]);
    if (activeChat) {
      void repo.updateChat(activeChat.id, { attachedArtifactIds: [] }).catch(() => {});
    }
  }

  function handleCitationClick(citation: Citation) {
    if (citation.kind === "artifact") {
      const target =
        artifacts.find((a) => a.id === citation.externalDocId) ??
        artifacts.find((a) => a.name === citation.title);
      if (target) {
        setSelectedArtifact(target);
        setViewerPage(citation.pageNumber ?? 1);
        setViewerLineStart(citation.lineStart);
        setViewerLineEnd(citation.lineEnd);
        setJumpNonce((n) => n + 1);
        setViewerOpen(true);
      } else {
        void refreshArtifacts();
      }
      return;
    }

    setDocContextTarget({
      externalDocId: citation.externalDocId,
      chunkIndex: citation.chunkIndex ?? 0,
      title: citation.title,
      sourceType: citation.sourceType,
      canonicalUrl: citation.canonicalUrl,
      excerptSnapshot: citation.excerptSnapshot,
      provider: citation.provider,
    });
  }

  function handleOpenArtifactById(artifactId: string) {
    const found = artifacts.find((a) => a.id === artifactId);
    if (found) {
      setSelectedArtifact(found);
      setViewerPage(1);
      setViewerLineStart(undefined);
      setViewerLineEnd(undefined);
      setJumpNonce((n) => n + 1);
      setViewerOpen(true);
    } else {
      void refreshArtifacts();
    }
  }

  function handleArtifactProduced(artifact: Artifact) {
    void refreshArtifacts();
    setSelectedArtifact(artifact);
    setViewerPage(1);
    setViewerLineStart(undefined);
    setViewerLineEnd(undefined);
    setJumpNonce((n) => n + 1);
    setViewerOpen(true);
  }

  async function handleAttachPdfPageAsImage(
    pdfArtifact: Artifact,
    pageNumber: number,
    pngBlob: Blob
  ) {
    if (!roomId) return;
    const baseName = pdfArtifact.name.replace(/\.pdf$/i, "");
    const imageName = `${baseName}-page-${pageNumber}.png`;
    const saved = await repo.saveArtifactVersion({
      roomId,
      name: imageName,
      mimeType: "image/png",
      kind: "image",
      data: pngBlob,
      changeSummary: `Rendered page ${pageNumber} of ${pdfArtifact.name} for Vision chat`,
      createdBy: "user",
    });
    await refreshArtifacts();
    setAttachedArtifactIds((prev) => {
      const next = prev.includes(saved.artifact.id) ? prev : [...prev, saved.artifact.id];
      if (activeChat) {
        void repo.updateChat(activeChat.id, { attachedArtifactIds: next }).catch(() => {});
      }
      return next;
    });
  }

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center p-10 text-sm text-slate-500">
        Loading local room workspace...
      </div>
    );
  }

  if (error || !room) {
    return (
      <div className="mx-auto max-w-xl p-8">
        <div className="rounded-xl border border-rose-200 bg-rose-50 p-5 text-sm text-rose-700">
          <p>{error || "Room not found."}</p>
          <button
            type="button"
            onClick={() => navigate("/rooms")}
            className="mt-3 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
          >
            Back to Rooms
          </button>
        </div>
      </div>
    );
  }

  const leftRailElement = (
    <RoomLeftRail
      room={room}
      chats={chats}
      activeChatId={chatId ?? null}
      artifacts={artifacts}
      selectedArtifactId={selectedArtifact?.id ?? null}
      attachedArtifactIds={attachedArtifactIds}
      pins={pins}
      onSelectChat={(cid) => {
        setMobileRailOpen(false);
        navigate(`/rooms/${room.id}/chats/${cid}`);
      }}
      onNewChat={() => void handleNewChat()}
      onChatsChanged={() => void refreshChats()}
      onSelectArtifact={(art) => {
        setSelectedArtifact(art);
        setViewerPage(1);
        setViewerLineStart(undefined);
        setViewerLineEnd(undefined);
        setJumpNonce((n) => n + 1);
        setViewerOpen(true);
        setMobileRailOpen(false);
      }}
      onToggleAttachArtifact={handleToggleAttachArtifact}
      onArtifactsChanged={() => void refreshArtifacts()}
      onOpenPin={(pin) =>
        setDocContextTarget({
          externalDocId: pin.externalDocId,
          chunkIndex: 0,
          title: pin.title,
          sourceType: pin.sourceType,
          canonicalUrl: pin.canonicalUrl,
          excerptSnapshot: pin.excerptSnapshot,
          provider: pin.provider,
        })
      }
      onPinsChanged={() => void refreshPins()}
      onOpenSettings={() => setSettingsOpen(true)}
    />
  );

  return (
    <div
      className="relative flex h-[calc(100vh-3.5rem)] flex-col overflow-hidden"
      onDragEnter={handleRoomDragEnter}
      onDragOver={handleRoomDragOver}
      onDragLeave={handleRoomDragLeave}
      onDrop={(e) => void handleRoomDrop(e)}
    >
      {/* Full-Room Drag-and-Drop Overlay */}
      {isDraggingFiles && (
        <div
          data-testid="room-drop-overlay"
          className="pointer-events-none absolute inset-0 z-50 flex items-center justify-center bg-indigo-950/55 p-6 backdrop-blur-xs"
        >
          <div className="flex max-w-md flex-col items-center rounded-2xl border-2 border-dashed border-indigo-300 bg-white/95 px-8 py-7 text-center shadow-2xl">
            <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl bg-indigo-50 text-indigo-600">
              <UploadIcon className="h-6 w-6" />
            </div>
            <p className="text-sm font-bold text-slate-900">
              Drop files to add as Room Artifacts &amp; attach to this chat
            </p>
            <p className="mt-1 text-xs text-slate-600">
              PDF, Markdown, HTML, CSV, JSON, Code, Logs, and Images — stored locally in OPFS &amp;
              indexed for room search.
            </p>
          </div>
        </div>
      )}

      {/* Non-blocking Drop Upload Status Banner */}
      {(dropUploadingFile || dropNotice || dropError) && (
        <div className="border-b border-slate-200 bg-white px-4 py-1.5 text-xs">
          {dropUploadingFile && (
            <div className="flex items-center gap-2 text-indigo-700">
              <span className="h-2 w-2 animate-pulse rounded-full bg-indigo-600" />
              <span>
                Ingesting <strong>{dropUploadingFile}</strong>
                {dropProgress && dropProgress.totalPages > 0
                  ? ` (${dropProgress.stage} p.${dropProgress.currentPage}/${dropProgress.totalPages})`
                  : "..."}
              </span>
            </div>
          )}
          {dropNotice && !dropUploadingFile && (
            <div className="flex items-center justify-between gap-2 text-emerald-700">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <CheckIcon className="h-3.5 w-3.5" />
                <span>{dropNotice}</span>
              </span>
              <button
                type="button"
                onClick={() => setDropNotice(null)}
                className="rounded p-0.5 hover:bg-emerald-50"
                aria-label="Dismiss upload notice"
              >
                <CloseIcon className="h-3 w-3" />
              </button>
            </div>
          )}
          {dropError && (
            <div className="flex items-center justify-between gap-2 text-rose-700">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <AlertTriangleIcon className="h-3.5 w-3.5" />
                <span>{dropError}</span>
              </span>
              <button
                type="button"
                onClick={() => setDropError(null)}
                className="rounded p-0.5 hover:bg-rose-50"
                aria-label="Dismiss upload error"
              >
                <CloseIcon className="h-3 w-3" />
              </button>
            </div>
          )}
        </div>
      )}
      {/* Compact mobile bar for drawers */}
      <div className="flex items-center justify-between border-b border-slate-200 bg-white px-3 py-2 text-xs lg:hidden">
        <button
          type="button"
          onClick={() => setMobileRailOpen(true)}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 py-1 font-semibold text-slate-700"
        >
          <FolderIcon className="h-3.5 w-3.5 text-indigo-600" />
          <span>Chats &amp; Artifacts ({artifacts.length})</span>
        </button>
        {selectedArtifact && (
          <button
            type="button"
            onClick={() => setViewerOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-200 bg-indigo-50 px-2.5 py-1 font-semibold text-indigo-700"
          >
            <FileTextIcon className="h-3.5 w-3.5" />
            <span className="max-w-[140px] truncate">{selectedArtifact.name}</span>
          </button>
        )}
      </div>

      {/* 3-Pane Workspace Layout */}
      <div className="grid flex-1 grid-cols-1 overflow-hidden lg:grid-cols-[290px_minmax(0,1fr)] xl:grid-cols-[290px_minmax(0,1fr)_500px]">
        {/* Left Rail */}
        <div className="hidden h-full overflow-hidden lg:block">{leftRailElement}</div>

        {/* Center Chat Pane */}
        <div className="h-full min-w-0 overflow-hidden">
          <ChatPane
            room={room}
            chat={activeChat}
            artifacts={artifacts}
            pins={pins}
            attachedArtifactIds={attachedArtifactIds}
            initialPrompt={initialPrompt}
            onToggleAttachArtifact={handleToggleAttachArtifact}
            onAttachArtifact={handleAttachArtifact}
            onArtifactsChanged={() => void refreshArtifacts()}
            onClearAttachments={handleClearAttachments}
            onCreateFirstChat={handleNewChat}
            onChatForked={handleChatForked}
            onNewChat={() => void handleNewChat()}
            onRoomUpdated={(updated) => setRoom(updated)}
            onCitationClick={handleCitationClick}
            onArtifactProduced={handleArtifactProduced}
            onOpenArtifactById={handleOpenArtifactById}
          />
        </div>

        {/* Right Artifact Viewer Pane (always visible on xl) */}
        <div className="hidden h-full overflow-hidden xl:block">
          <ArtifactViewerPane
            artifact={selectedArtifact}
            targetPage={viewerPage}
            targetLineStart={viewerLineStart}
            targetLineEnd={viewerLineEnd}
            jumpNonce={jumpNonce}
            onClose={() => {
              setSelectedArtifact(null);
              setViewerOpen(false);
            }}
            onArtifactChanged={() => void refreshArtifacts()}
            onAttachPageAsImage={handleAttachPdfPageAsImage}
          />
        </div>
      </div>

      {/* Mobile Left Rail Drawer */}
      {mobileRailOpen && (
        <div
          className="fixed inset-0 z-40 flex bg-slate-900/45 backdrop-blur-sm lg:hidden"
          onClick={() => setMobileRailOpen(false)}
        >
          <div className="h-full w-80 max-w-[85vw] bg-white shadow-2xl" onClick={(e) => e.stopPropagation()}>
            {leftRailElement}
          </div>
        </div>
      )}

      {/* Responsive Artifact Viewer Drawer for screens < xl */}
      {viewerOpen && selectedArtifact && (
        <div
          className="fixed inset-0 z-40 flex justify-end bg-slate-900/45 backdrop-blur-sm xl:hidden"
          onClick={() => setViewerOpen(false)}
        >
          <div
            className="h-full w-full max-w-xl bg-white shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <ArtifactViewerPane
              artifact={selectedArtifact}
              targetPage={viewerPage}
              targetLineStart={viewerLineStart}
              targetLineEnd={viewerLineEnd}
              jumpNonce={jumpNonce}
              onClose={() => setViewerOpen(false)}
              onArtifactChanged={() => void refreshArtifacts()}
              onAttachPageAsImage={handleAttachPdfPageAsImage}
            />
          </div>
        </div>
      )}

      <RoomSettingsDrawer
        open={settingsOpen}
        room={room}
        onClose={() => setSettingsOpen(false)}
        onRoomUpdated={(updated) => setRoom(updated)}
        onRoomDeleted={() => navigate("/rooms")}
      />

      <DocumentContextModal
        target={docContextTarget}
        onClose={() => setDocContextTarget(null)}
      />
    </div>
  );
}
