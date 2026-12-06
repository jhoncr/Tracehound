import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useWorkbench } from "../context/WorkbenchContext";
import type { Room, SearchHit } from "../types/contracts";
import { formatSourceLabel, getSourceBadgeClass } from "../utils/format";
import { CheckIcon, CloseIcon, PinIcon, PlusIcon } from "./Icons";

interface PinToRoomModalProps {
  hit: SearchHit | null;
  onClose: () => void;
}

export function PinToRoomModal({ hit, onClose }: PinToRoomModalProps) {
  const navigate = useNavigate();
  const { repo } = useWorkbench();

  const [rooms, setRooms] = useState<Room[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedRoomId, setSelectedRoomId] = useState<string>("");
  const [createNewRoom, setCreateNewRoom] = useState(false);
  const [newRoomName, setNewRoomName] = useState("");
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pinnedRoom, setPinnedRoom] = useState<{ id: string; name: string } | null>(null);

  useEffect(() => {
    if (!hit) return;
    setError(null);
    setPinnedRoom(null);
    setNote("");
    setNewRoomName("");
    setCreateNewRoom(false);
    setLoading(true);

    repo
      .listRooms()
      .then((list) => {
        setRooms(list);
        if (list.length > 0) {
          setSelectedRoomId(list[0].id);
        } else {
          setCreateNewRoom(true);
          setNewRoomName(hit.title.slice(0, 60));
        }
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Failed to load local rooms.");
      })
      .finally(() => setLoading(false));
  }, [hit, repo]);

  if (!hit) return null;

  async function handlePin(e: React.FormEvent) {
    e.preventDefault();
    if (!hit) return;
    setSubmitting(true);
    setError(null);
    try {
      let targetRoomId = selectedRoomId;
      let targetRoomName = rooms.find((r) => r.id === selectedRoomId)?.name ?? "Room";

      if (createNewRoom) {
        const cleanedName = newRoomName.trim() || `Research: ${hit.title.slice(0, 48)}`;
        const created = await repo.createRoom({
          name: cleanedName,
          description: `Created while pinning "${hit.title}"`,
        });
        targetRoomId = created.id;
        targetRoomName = created.name;
      }

      if (!targetRoomId) {
        setError("Select an existing room or create a new one.");
        setSubmitting(false);
        return;
      }

      const excerptSnapshot =
        hit.excerpt_snapshot ||
        hit.snippets
          .map((s) => s.text)
          .join("\n\n")
          .slice(0, 1200);

      await repo.pinDoc({
        roomId: targetRoomId,
        provider: hit.provider,
        externalDocId: hit.external_doc_id,
        title: hit.title,
        sourceType: hit.source_type,
        canonicalUrl: hit.canonical_url,
        excerptSnapshot,
        note: note.trim(),
      });

      setPinnedRoom({ id: targetRoomId, name: targetRoomName });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to pin document.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-labelledby="pin-room-modal-title"
      onClick={onClose}
    >
      <div
        className="w-full max-w-lg rounded-xl border border-slate-200 bg-white shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
          <div className="flex items-center gap-2">
            <PinIcon className="h-4 w-4 text-indigo-600" />
            <h2 id="pin-room-modal-title" className="text-sm font-semibold text-slate-900">
              Pin Document to Local Room
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
            aria-label="Close modal"
          >
            <CloseIcon className="h-4 w-4" />
          </button>
        </div>

        <form onSubmit={(e) => void handlePin(e)} className="space-y-4 p-5">
          <div className="rounded-lg border border-slate-200 bg-slate-50 p-3">
            <div className="mb-1 flex items-center gap-2">
              <span
                className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${getSourceBadgeClass(
                  hit.source_type
                )}`}
              >
                {formatSourceLabel(hit.source_type)}
              </span>
              <span className="truncate font-mono text-[11px] text-slate-500">
                {hit.external_doc_id}
              </span>
            </div>
            <p className="text-sm font-semibold text-slate-900">{hit.title}</p>
            <p className="mt-1 line-clamp-2 text-[11px] text-slate-500">
              Saved with cached excerpt snapshot &amp; canonical URL so it stays readable offline.
            </p>
          </div>

          {pinnedRoom ? (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-3.5 py-3 text-xs font-medium text-emerald-800">
              <span className="inline-flex items-center gap-2">
                <CheckIcon className="h-4 w-4 text-emerald-600" />
                <span>Pinned to &ldquo;{pinnedRoom.name}&rdquo;.</span>
              </span>
              <button
                type="button"
                onClick={() => {
                  onClose();
                  navigate(`/rooms/${pinnedRoom.id}`);
                }}
                className="rounded-md bg-emerald-700 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-emerald-800"
              >
                Open Room &rarr;
              </button>
            </div>
          ) : (
            <>
              <div>
                <div className="mb-1.5 flex items-center justify-between">
                  <label className="text-xs font-semibold text-slate-700">Target Room</label>
                  {rooms.length > 0 && (
                    <button
                      type="button"
                      onClick={() => setCreateNewRoom((v) => !v)}
                      className="inline-flex items-center gap-1 text-[11px] font-semibold text-indigo-600 hover:text-indigo-800"
                    >
                      <PlusIcon className="h-3 w-3" />
                      <span>{createNewRoom ? "Pick existing room" : "New room"}</span>
                    </button>
                  )}
                </div>

                {loading ? (
                  <div className="h-10 animate-pulse rounded-lg bg-slate-100" />
                ) : createNewRoom ? (
                  <input
                    type="text"
                    value={newRoomName}
                    onChange={(e) => setNewRoomName(e.target.value)}
                    placeholder="New room name..."
                    required
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                  />
                ) : (
                  <div className="max-h-44 space-y-1.5 overflow-y-auto rounded-lg border border-slate-200 p-1.5">
                    {rooms.map((room) => (
                      <label
                        key={room.id}
                        className={`flex cursor-pointer items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-xs transition ${
                          selectedRoomId === room.id
                            ? "bg-indigo-50 ring-1 ring-indigo-300"
                            : "hover:bg-slate-50"
                        }`}
                      >
                        <span className="flex min-w-0 items-center gap-2">
                          <input
                            type="radio"
                            name="target-room"
                            value={room.id}
                            checked={selectedRoomId === room.id}
                            onChange={() => setSelectedRoomId(room.id)}
                            className="text-indigo-600 focus:ring-indigo-500"
                          />
                          <span className="truncate font-medium text-slate-900">{room.name}</span>
                        </span>
                      </label>
                    ))}
                  </div>
                )}
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Context Note (optional)
                </label>
                <input
                  type="text"
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="Why is this document relevant to the room?"
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                />
              </div>
            </>
          )}

          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {error}
            </div>
          )}

          <div className="flex items-center justify-end gap-2 border-t border-slate-100 pt-3">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              {pinnedRoom ? "Done" : "Cancel"}
            </button>
            {!pinnedRoom && (
              <button
                type="submit"
                disabled={submitting || (!createNewRoom && !selectedRoomId)}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700 disabled:opacity-50"
              >
                <PinIcon className="h-3.5 w-3.5" />
                <span>{submitting ? "Pinning..." : "Pin Document"}</span>
              </button>
            )}
          </div>
        </form>
      </div>
    </div>
  );
}
