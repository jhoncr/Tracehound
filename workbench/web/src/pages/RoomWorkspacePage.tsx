import React, { useCallback, useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  createRoomChat,
  getRoom,
  listRoomArtifacts,
  listRoomChats,
  listRoomPins,
} from "../api/client";
import type {
  ArtifactSummary,
  ChatCitation,
  ChatSummary,
  PinnedDoc,
  RoomDetail,
} from "../api/types";
import { ChatPane } from "../components/ChatPane";
import {
  DocumentContextModal,
  type DocumentContextTarget,
} from "../components/DocumentContextModal";
import { RoomLeftRail } from "../components/RoomLeftRail";
import { RoomSettingsDrawer } from "../components/RoomSettingsDrawer";
import { useAuth } from "../hooks/AuthContext";
import { ArtifactViewerPane } from "../viewers/ArtifactViewerPane";

export function RoomWorkspacePage() {
  const { roomId, chatId } = useParams<{ roomId: string; chatId?: string }>();
  const navigate = useNavigate();
  const { user } = useAuth();

  const [room, setRoom] = useState<RoomDetail | null>(null);
  const [chats, setChats] = useState<ChatSummary[]>([]);
  const [artifacts, setArtifacts] = useState<ArtifactSummary[]>([]);
  const [pins, setPins] = useState<PinnedDoc[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [selectedArtifact, setSelectedArtifact] = useState<ArtifactSummary | null>(null);
  const [viewerPage, setViewerPage] = useState(1);
  const [viewerOpen, setViewerOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [docContextTarget, setDocContextTarget] = useState<DocumentContextTarget | null>(null);

  const refreshChats = useCallback(async () => {
    if (!roomId) return;
    const res = await listRoomChats(roomId);
    setChats(res.items ?? []);
  }, [roomId]);

  const refreshArtifacts = useCallback(async () => {
    if (!roomId) return;
    const res = await listRoomArtifacts(roomId);
    const items = res.items ?? [];
    setArtifacts(items);
    setSelectedArtifact((prev) =>
      prev ? items.find((a) => a.id === prev.id) ?? prev : null
    );
  }, [roomId]);

  const refreshPins = useCallback(async () => {
    if (!roomId) return;
    const res = await listRoomPins(roomId);
    setPins(res.items ?? []);
  }, [roomId]);

  useEffect(() => {
    if (!roomId) return;
    setLoading(true);
    setError(null);

    Promise.all([
      getRoom(roomId),
      listRoomChats(roomId),
      listRoomArtifacts(roomId),
      listRoomPins(roomId),
    ])
      .then(([roomDetail, chatRes, artRes, pinRes]) => {
        setRoom(roomDetail);
        const chatList = chatRes.items ?? [];
        setChats(chatList);
        setArtifacts(artRes.items ?? []);
        setPins(pinRes.items ?? []);

        // Auto-select most recent chat when entering /rooms/:roomId without :chatId
        if (!chatId && chatList.length > 0) {
          navigate(`/rooms/${roomId}/chats/${chatList[0].id}`, { replace: true });
        }
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Failed to load room workspace.");
      })
      .finally(() => setLoading(false));
  }, [roomId]);

  async function handleNewChat(): Promise<string | null> {
    if (!roomId) return null;
    try {
      const created = await createRoomChat(roomId, "New Chat");
      await refreshChats();
      navigate(`/rooms/${roomId}/chats/${created.id}`);
      return created.id;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create chat.");
      return null;
    }
  }

  function handleCitationClick(citation: ChatCitation) {
    if (citation.source === "room_artifact" && citation.artifact_id) {
      const target = artifacts.find((a) => a.id === citation.artifact_id);
      if (target) {
        setSelectedArtifact(target);
        setViewerPage(citation.page_number ?? 1);
        setViewerOpen(true);
      } else {
        void refreshArtifacts();
      }
      return;
    }

    if (citation.parent_doc_id) {
      setDocContextTarget({
        parentDocId: citation.parent_doc_id,
        chunkIndex: 0,
        title: citation.title,
        url: citation.url ?? undefined,
      });
    }
  }

  function handleArtifactProduced(artifactId: string) {
    void listRoomArtifacts(roomId!).then((res) => {
      const items = res.items ?? [];
      setArtifacts(items);
      const created = items.find((a) => a.id === artifactId);
      if (created) {
        setSelectedArtifact(created);
        setViewerPage(1);
        setViewerOpen(true);
      }
    });
  }

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center p-10 text-sm text-slate-500">
        Loading room workspace...
      </div>
    );
  }

  if (error || !room) {
    return (
      <div className="mx-auto max-w-xl p-8">
        <div className="rounded-xl border border-rose-200 bg-rose-50 p-5 text-sm text-rose-700">
          {error || "Room not found or access denied."}
        </div>
      </div>
    );
  }

  const activeChat = chats.find((c) => c.id === chatId) ?? null;

  return (
    <div className="grid h-[calc(100vh-3.5rem)] grid-cols-1 overflow-hidden lg:grid-cols-[280px_minmax(0,1fr)] xl:grid-cols-[280px_minmax(0,1fr)_480px]">
      {/* Left Rail */}
      <div className="hidden h-full overflow-hidden lg:block">
        <RoomLeftRail
          room={room}
          chats={chats}
          activeChatId={chatId ?? null}
          artifacts={artifacts}
          selectedArtifactId={selectedArtifact?.id ?? null}
          pins={pins}
          onSelectChat={(cid) => navigate(`/rooms/${room.id}/chats/${cid}`)}
          onNewChat={() => void handleNewChat()}
          onChatsChanged={() => void refreshChats()}
          onSelectArtifact={(art) => {
            setSelectedArtifact(art);
            setViewerPage(1);
            setViewerOpen(true);
          }}
          onArtifactsChanged={() => void refreshArtifacts()}
          onOpenPin={(pin) =>
            setDocContextTarget({
              parentDocId: pin.parent_doc_id,
              chunkIndex: 0,
              title: pin.title,
              sourceType: pin.source_type,
              url: pin.url,
            })
          }
          onPinsChanged={() => void refreshPins()}
          onOpenSettings={() => setSettingsOpen(true)}
        />
      </div>

      {/* Center Chat Pane */}
      <div className="h-full min-w-0 overflow-hidden">
        <ChatPane
          roomId={room.id}
          chatId={chatId ?? null}
          chatTitle={activeChat?.title ?? "Room Chat"}
          effectiveRole={room.effective_role}
          artifacts={artifacts}
          sandboxEnabled={user?.features?.sandbox_enabled ?? true}
          onCreateFirstChat={handleNewChat}
          onCitationClick={handleCitationClick}
          onArtifactProduced={handleArtifactProduced}
        />
      </div>

      {/* Right Artifact Viewer Pane (always visible on xl, drawer on smaller screens when open) */}
      <div className="hidden h-full overflow-hidden xl:block">
        <ArtifactViewerPane
          artifact={selectedArtifact}
          targetPage={viewerPage}
          effectiveRole={room.effective_role}
          onClose={() => {
            setSelectedArtifact(null);
            setViewerOpen(false);
          }}
          onArtifactChanged={() => void refreshArtifacts()}
        />
      </div>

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
              effectiveRole={room.effective_role}
              onClose={() => setViewerOpen(false)}
              onArtifactChanged={() => void refreshArtifacts()}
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
