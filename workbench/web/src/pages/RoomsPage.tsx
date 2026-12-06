import React, { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { createRoom, listRooms } from "../api/client";
import type { RoomScope, RoomSummary, RoomVisibility } from "../api/types";
import { CloseIcon, FolderIcon, PlusIcon, SearchIcon } from "../components/Icons";
import { formatBytes, formatRelativeTime, getRoleBadgeClass } from "../utils/format";

const SCOPE_TABS: { value: RoomScope; label: string; description: string }[] = [
  { value: "mine", label: "Mine", description: "Rooms you own" },
  { value: "shared", label: "Shared with Me", description: "Direct & Okta group grants" },
  { value: "org_wide", label: "Org-Wide", description: "Discoverable across the company" },
];

export function RoomsPage() {
  const navigate = useNavigate();
  const [scope, setScope] = useState<RoomScope>("mine");
  const [searchQuery, setSearchQuery] = useState("");
  const [rooms, setRooms] = useState<RoomSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [systemInstructions, setSystemInstructions] = useState("");
  const [visibility, setVisibility] = useState<RoomVisibility>("private");
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  const fetchRoomsList = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await listRooms({
        scope,
        q: searchQuery.trim() || undefined,
        archived: false,
        limit: 50,
      });
      setRooms(res.items ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load rooms.");
    } finally {
      setLoading(false);
    }
  }, [scope, searchQuery]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void fetchRoomsList();
    }, 120);
    return () => window.clearTimeout(timer);
  }, [fetchRoomsList]);

  async function handleCreateRoom(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setCreating(true);
    setCreateError(null);
    try {
      const created = await createRoom({
        name: name.trim(),
        description: description.trim() || undefined,
        system_instructions: systemInstructions.trim() || undefined,
        visibility,
      });
      setCreateOpen(false);
      setName("");
      setDescription("");
      setSystemInstructions("");
      setVisibility("private");
      navigate(`/rooms/${created.id}`);
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Failed to create room.");
    } finally {
      setCreating(false);
    }
  }

  return (
    <div className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-900">Project Rooms</h1>
          <p className="mt-0.5 text-sm text-slate-600">
            Collaborative AI workspaces with room-scoped PDFs, S3 artifacts, skills, MCP servers,
            and zero-credential sandboxes.
          </p>
        </div>

        <button
          type="button"
          onClick={() => setCreateOpen(true)}
          className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2.5 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700"
        >
          <PlusIcon className="h-4 w-4" />
          <span>Create Room</span>
        </button>
      </div>

      {/* Tabs + Filter */}
      <div className="mb-5 flex flex-wrap items-center justify-between gap-3">
        <div className="inline-flex rounded-xl border border-slate-200 bg-white p-1 shadow-sm">
          {SCOPE_TABS.map((tab) => (
            <button
              key={tab.value}
              type="button"
              onClick={() => setScope(tab.value)}
              className={`rounded-lg px-3.5 py-1.5 text-xs font-semibold transition ${
                scope === tab.value
                  ? "bg-indigo-600 text-white shadow-sm"
                  : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        <div className="relative w-full sm:w-72">
          <SearchIcon className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Filter rooms by name..."
            className="w-full rounded-xl border border-slate-300 bg-white py-2 pl-9 pr-3 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
          />
        </div>
      </div>

      {error && (
        <div className="mb-5 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error}
        </div>
      )}

      {loading ? (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
          {[1, 2, 3].map((k) => (
            <div
              key={k}
              className="h-44 animate-pulse rounded-xl border border-slate-200 bg-white p-5"
            />
          ))}
        </div>
      ) : rooms.length === 0 ? (
        <div className="rounded-xl border border-slate-200 bg-white p-10 text-center shadow-sm">
          <div className="mx-auto mb-3 flex h-11 w-11 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
            <FolderIcon className="h-5 w-5" />
          </div>
          <p className="text-sm font-semibold text-slate-900">No rooms found</p>
          <p className="mt-1 text-xs text-slate-500">
            {scope === "mine"
              ? "Create your first room to upload PDFs, pin Tracehound docs, and run agent chats."
              : "No rooms match this scope or search filter yet."}
          </p>
          {scope === "mine" && (
            <button
              type="button"
              onClick={() => setCreateOpen(true)}
              className="mt-4 inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
            >
              <PlusIcon className="h-3.5 w-3.5" />
              <span>Create Room</span>
            </button>
          )}
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
          {rooms.map((room) => {
            const usedPct =
              room.storage_quota_bytes > 0
                ? Math.min(100, Math.round((room.storage_used_bytes / room.storage_quota_bytes) * 100))
                : 0;
            return (
              <button
                key={room.id}
                type="button"
                onClick={() => navigate(`/rooms/${room.id}`)}
                className="group flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 text-left shadow-sm transition hover:border-indigo-300 hover:shadow-md"
              >
                <div>
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      <span
                        className={`rounded-md px-2 py-0.5 text-[10px] font-semibold uppercase ${getRoleBadgeClass(
                          room.effective_role
                        )}`}
                      >
                        {room.effective_role}
                      </span>
                      <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600">
                        {room.visibility === "org_wide" ? "Org-Wide" : "Private"}
                      </span>
                    </div>
                    <span className="text-[11px] text-slate-400">
                      {formatRelativeTime(room.updated_at)}
                    </span>
                  </div>

                  <h2 className="text-base font-bold text-slate-900 group-hover:text-indigo-700">
                    {room.name}
                  </h2>
                  <p className="mt-1 line-clamp-2 text-xs leading-relaxed text-slate-600">
                    {room.description || "No description provided."}
                  </p>
                </div>

                <div className="mt-4 border-t border-slate-100 pt-3">
                  <div className="mb-1 flex items-center justify-between text-[11px] text-slate-500">
                    <span>Storage Quota</span>
                    <span className="font-mono">
                      {formatBytes(room.storage_used_bytes)} / {formatBytes(room.storage_quota_bytes)}
                    </span>
                  </div>
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
                    <div
                      className={`h-full rounded-full transition-all ${
                        usedPct > 85 ? "bg-rose-500" : usedPct > 65 ? "bg-amber-500" : "bg-indigo-600"
                      }`}
                      style={{ width: `${usedPct}%` }}
                    />
                  </div>
                </div>
              </button>
            );
          })}
        </div>
      )}

      {/* Create Room Modal */}
      {createOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-sm"
          role="dialog"
          aria-modal="true"
          aria-labelledby="create-room-title"
          onClick={() => setCreateOpen(false)}
        >
          <div
            className="w-full max-w-lg rounded-xl border border-slate-200 bg-white shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
              <h2 id="create-room-title" className="text-sm font-bold text-slate-900">
                Create New Room
              </h2>
              <button
                type="button"
                onClick={() => setCreateOpen(false)}
                className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                aria-label="Close modal"
              >
                <CloseIcon className="h-4 w-4" />
              </button>
            </div>

            <form onSubmit={(e) => void handleCreateRoom(e)} className="space-y-4 p-5">
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Room Name *
                </label>
                <input
                  type="text"
                  required
                  maxLength={200}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. Q3 Incident Triage & SRE Runbooks"
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Description
                </label>
                <textarea
                  rows={2}
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Scope of investigation, team context, or goals..."
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  System Instructions (optional)
                </label>
                <textarea
                  rows={3}
                  value={systemInstructions}
                  onChange={(e) => setSystemInstructions(e.target.value)}
                  placeholder="Always cite Tracehound KBs and room PDFs with exact page numbers..."
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Visibility
                </label>
                <div className="grid grid-cols-2 gap-2">
                  {(
                    [
                      { value: "private", label: "Private", desc: "Only invited members & groups" },
                      { value: "org_wide", label: "Org-Wide", desc: "Read-only viewer for all staff" },
                    ] as const
                  ).map((opt) => (
                    <label
                      key={opt.value}
                      className={`flex cursor-pointer flex-col rounded-lg border p-2.5 text-xs transition ${
                        visibility === opt.value
                          ? "border-indigo-500 bg-indigo-50/70 ring-1 ring-indigo-300"
                          : "border-slate-200 hover:bg-slate-50"
                      }`}
                    >
                      <span className="flex items-center gap-1.5 font-semibold text-slate-900">
                        <input
                          type="radio"
                          name="room-visibility"
                          value={opt.value}
                          checked={visibility === opt.value}
                          onChange={() => setVisibility(opt.value)}
                          className="text-indigo-600 focus:ring-indigo-500"
                        />
                        {opt.label}
                      </span>
                      <span className="mt-0.5 text-[11px] text-slate-500">{opt.desc}</span>
                    </label>
                  ))}
                </div>
              </div>

              {createError && (
                <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                  {createError}
                </div>
              )}

              <div className="flex items-center justify-end gap-2 border-t border-slate-100 pt-3">
                <button
                  type="button"
                  onClick={() => setCreateOpen(false)}
                  className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={creating || !name.trim()}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 disabled:opacity-50"
                >
                  {creating ? "Creating..." : "Create Room"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
