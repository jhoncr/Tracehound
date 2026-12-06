import React, { useEffect, useState } from "react";
import { listRooms, pinDocToRoom } from "../api/client";
import type { RoomSummary, SearchHitGroup } from "../api/types";
import { formatSourceLabel, getRoleBadgeClass, getSourceBadgeClass } from "../utils/format";
import { CheckIcon, CloseIcon, PinIcon } from "./Icons";

interface PinToRoomModalProps {
  hit: SearchHitGroup | null;
  onClose: () => void;
}

export function PinToRoomModal({ hit, onClose }: PinToRoomModalProps) {
  const [rooms, setRooms] = useState<RoomSummary[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedRoomId, setSelectedRoomId] = useState<string>("");
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [successRoomName, setSuccessRoomName] = useState<string | null>(null);

  useEffect(() => {
    if (!hit) return;
    setError(null);
    setSuccessRoomName(null);
    setNote("");
    setLoading(true);

    Promise.all([listRooms({ scope: "mine", limit: 50 }), listRooms({ scope: "shared", limit: 50 })])
      .then(([mine, shared]) => {
        const merged = new Map<string, RoomSummary>();
        for (const r of [...(mine.items ?? []), ...(shared.items ?? [])]) {
          if (r.effective_role === "owner" || r.effective_role === "editor") {
            merged.set(r.id, r);
          }
        }
        const writable = Array.from(merged.values());
        setRooms(writable);
        if (writable.length > 0) {
          setSelectedRoomId(writable[0].id);
        }
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Failed to load writable rooms.");
      })
      .finally(() => setLoading(false));
  }, [hit]);

  if (!hit) return null;

  async function handlePin(e: React.FormEvent) {
    e.preventDefault();
    if (!hit || !selectedRoomId) return;
    setSubmitting(true);
    setError(null);
    try {
      await pinDocToRoom(selectedRoomId, {
        parent_doc_id: hit.parent_doc_id,
        title: hit.title,
        source_type: hit.source_type,
        url: hit.url,
        note: note.trim() || undefined,
      });
      const room = rooms.find((r) => r.id === selectedRoomId);
      setSuccessRoomName(room?.name ?? "selected room");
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
              Pin Tracehound Document to Room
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
                {hit.parent_doc_id}
              </span>
            </div>
            <p className="text-sm font-semibold text-slate-900">{hit.title}</p>
          </div>

          {successRoomName ? (
            <div className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-3.5 py-3 text-xs font-medium text-emerald-800">
              <CheckIcon className="h-4 w-4 text-emerald-600" />
              <span>Pinned to &ldquo;{successRoomName}&rdquo; successfully.</span>
            </div>
          ) : (
            <>
              <div>
                <label className="mb-1.5 block text-xs font-semibold text-slate-700">
                  Target Room (Editor or Owner access)
                </label>
                {loading ? (
                  <div className="h-10 animate-pulse rounded-lg bg-slate-100" />
                ) : rooms.length === 0 ? (
                  <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
                    No writable rooms found. Create a room in the Rooms tab first.
                  </p>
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
                        <span
                          className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${getRoleBadgeClass(
                            room.effective_role
                          )}`}
                        >
                          {room.effective_role}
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
              {successRoomName ? "Done" : "Cancel"}
            </button>
            {!successRoomName && (
              <button
                type="submit"
                disabled={submitting || !selectedRoomId}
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
