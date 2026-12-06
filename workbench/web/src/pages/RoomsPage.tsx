import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  AlertTriangleIcon,
  ArchiveIcon,
  BarChartIcon,
  CloseIcon,
  DownloadIcon,
  FileTextIcon,
  FolderIcon,
  PlusIcon,
  SearchIcon,
  SparklesIcon,
  TrashIcon,
} from "../components/Icons";
import { useWorkbench } from "../context/WorkbenchContext";
import { exportRoomZip } from "../storage/zipArchive";
import type { Room, RoomTemplate } from "../types/contracts";
import { downloadBlob } from "../utils/exportCopy";
import { formatRelativeTime, slugifyName } from "../utils/format";

function TemplateIcon({ icon }: { icon?: string }) {
  switch (icon) {
    case "alert":
      return <AlertTriangleIcon className="h-4 w-4 text-rose-600" />;
    case "chart":
      return <BarChartIcon className="h-4 w-4 text-emerald-600" />;
    case "file":
      return <FileTextIcon className="h-4 w-4 text-sky-600" />;
    default:
      return <SparklesIcon className="h-4 w-4 text-indigo-600" />;
  }
}

export function RoomsPage() {
  const navigate = useNavigate();
  const { repo, catalog, workspaceVersion, openZipImport, markBackupCompleted } = useWorkbench();

  const [rooms, setRooms] = useState<Room[]>([]);
  const [searchQuery, setSearchQuery] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [systemInstructions, setSystemInstructions] = useState("");
  const [autoRunPython, setAutoRunPython] = useState(false);
  const [creating, setCreating] = useState(false);
  const [creatingTemplateId, setCreatingTemplateId] = useState<string | null>(null);
  const [exportingRoomId, setExportingRoomId] = useState<string | null>(null);

  const loadRooms = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await repo.listRooms();
      list.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
      setRooms(list);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load local rooms.");
    } finally {
      setLoading(false);
    }
  }, [repo]);

  useEffect(() => {
    void loadRooms();
  }, [loadRooms, workspaceVersion]);

  const filteredRooms = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return rooms;
    return rooms.filter(
      (r) => r.name.toLowerCase().includes(q) || r.description.toLowerCase().includes(q)
    );
  }, [rooms, searchQuery]);

  async function handleCreateBlankRoom(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setCreating(true);
    setError(null);
    try {
      const created = await repo.createRoom({
        name: name.trim(),
        description: description.trim(),
        systemInstructions: systemInstructions.trim(),
        autoRunPython,
      });
      setCreateOpen(false);
      setName("");
      setDescription("");
      setSystemInstructions("");
      setAutoRunPython(false);
      navigate(`/rooms/${created.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create room.");
    } finally {
      setCreating(false);
    }
  }

  async function handleCreateFromTemplate(tpl: RoomTemplate) {
    setCreatingTemplateId(tpl.id);
    setError(null);
    try {
      const created = await repo.createRoom({
        name: tpl.name,
        description: tpl.description,
        systemInstructions: tpl.system_instructions,
        defaultSearchScope: tpl.default_search_scope,
        enabledSkillIds: tpl.enabled_skill_slugs,
        autoRunPython: tpl.id === "log-csv-analysis",
      });
      navigate(`/rooms/${created.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create room from template.");
    } finally {
      setCreatingTemplateId(null);
    }
  }

  async function handleExportRoom(e: React.MouseEvent, room: Room) {
    e.stopPropagation();
    setExportingRoomId(room.id);
    try {
      const blob = await exportRoomZip(repo, room.id);
      downloadBlob(blob, `${slugifyName(room.name)}.zip`);
      await markBackupCompleted();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to export room .zip.");
    } finally {
      setExportingRoomId(null);
    }
  }

  async function handleDeleteRoom(e: React.MouseEvent, room: Room) {
    e.stopPropagation();
    if (!window.confirm(`Delete local room "${room.name}" and all its chats & artifacts?`)) {
      return;
    }
    try {
      await repo.deleteRoom(room.id);
      await loadRooms();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete room.");
    }
  }

  return (
    <div className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-900">Local Project Rooms</h1>
          <p className="mt-0.5 text-sm text-slate-600">
            Private, local-first workspaces stored in your browser (IndexedDB + OPFS) with versioned
            artifacts, PDF search, skills, MCP tools, isolated Python, and lossless `.zip` sharing.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => openZipImport(null)}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3.5 py-2.5 text-xs font-semibold text-slate-700 shadow-sm transition hover:border-indigo-300 hover:bg-slate-50"
          >
            <ArchiveIcon className="h-4 w-4 text-indigo-600" />
            <span>Import .zip Room</span>
          </button>
          <button
            type="button"
            onClick={() => setCreateOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2.5 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700"
          >
            <PlusIcon className="h-4 w-4" />
            <span>New Blank Room</span>
          </button>
        </div>
      </div>

      {error && (
        <div className="mb-5 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {/* Starter Room Templates from /gw/catalog */}
      {catalog.room_templates.length > 0 && (
        <section className="mb-7">
          <div className="mb-2.5 flex items-center justify-between">
            <h2 className="text-xs font-bold uppercase tracking-wider text-slate-500">
              Starter Room Templates
            </h2>
            <span className="text-[11px] text-slate-400">
              Pre-configured prompts, skills &amp; search scopes
            </span>
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            {catalog.room_templates.map((tpl) => {
              const busy = creatingTemplateId === tpl.id;
              return (
                <button
                  key={tpl.id}
                  type="button"
                  disabled={Boolean(creatingTemplateId)}
                  onClick={() => void handleCreateFromTemplate(tpl)}
                  className="group flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-4 text-left shadow-sm transition hover:border-indigo-300 hover:bg-indigo-50/30 hover:shadow-md disabled:opacity-60"
                >
                  <div>
                    <div className="mb-2 flex items-center justify-between gap-2">
                      <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-slate-100 group-hover:bg-white">
                        <TemplateIcon icon={tpl.icon} />
                      </div>
                      <span className="rounded-md bg-indigo-50 px-2 py-0.5 text-[10px] font-semibold text-indigo-700">
                        {busy ? "Creating..." : "+ Use Template"}
                      </span>
                    </div>
                    <h3 className="text-sm font-bold text-slate-900 group-hover:text-indigo-700">
                      {tpl.name}
                    </h3>
                    <p className="mt-1 line-clamp-2 text-xs leading-relaxed text-slate-600">
                      {tpl.description}
                    </p>
                  </div>
                  {tpl.enabled_skill_slugs.length > 0 && (
                    <div className="mt-3 flex flex-wrap gap-1">
                      {tpl.enabled_skill_slugs.map((slug) => (
                        <span
                          key={slug}
                          className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600"
                        >
                          {slug}
                        </span>
                      ))}
                    </div>
                  )}
                </button>
              );
            })}
          </div>
        </section>
      )}

      {/* Existing Rooms Filter Bar */}
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-xs font-bold uppercase tracking-wider text-slate-500">
          Your Rooms ({rooms.length})
        </h2>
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

      {loading ? (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
          {[1, 2, 3].map((k) => (
            <div
              key={k}
              className="h-40 animate-pulse rounded-xl border border-slate-200 bg-white p-5"
            />
          ))}
        </div>
      ) : filteredRooms.length === 0 ? (
        <div className="rounded-xl border border-slate-200 bg-white p-10 text-center shadow-sm">
          <div className="mx-auto mb-3 flex h-11 w-11 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
            <FolderIcon className="h-5 w-5" />
          </div>
          <p className="text-sm font-semibold text-slate-900">
            {rooms.length === 0 ? "No local rooms yet" : "No matching rooms"}
          </p>
          <p className="mt-1 text-xs text-slate-500">
            {rooms.length === 0
              ? "Pick a starter template above, create a blank room, or import a teammate's .zip archive."
              : "Try clearing your filter query."}
          </p>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
          {filteredRooms.map((room) => (
            <div
              key={room.id}
              role="button"
              tabIndex={0}
              onClick={() => navigate(`/rooms/${room.id}`)}
              onKeyDown={(e) => {
                if (e.key === "Enter") navigate(`/rooms/${room.id}`);
              }}
              className="group flex cursor-pointer flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 text-left shadow-sm transition hover:border-indigo-300 hover:shadow-md"
            >
              <div>
                <div className="mb-2 flex items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="rounded-md bg-indigo-50 px-2 py-0.5 text-[10px] font-semibold text-indigo-700">
                      Local Room
                    </span>
                    {room.autoRunPython && (
                      <span className="rounded-md bg-emerald-50 px-2 py-0.5 text-[10px] font-semibold text-emerald-700">
                        Auto-Python
                      </span>
                    )}
                  </div>
                  <span className="text-[11px] text-slate-400">
                    {formatRelativeTime(room.updatedAt)}
                  </span>
                </div>

                <h3 className="text-base font-bold text-slate-900 group-hover:text-indigo-700">
                  {room.name}
                </h3>
                <p className="mt-1 line-clamp-2 text-xs leading-relaxed text-slate-600">
                  {room.description || "No description provided."}
                </p>
              </div>

              <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3 text-[11px] text-slate-500">
                <div className="flex items-center gap-2">
                  <span>{room.enabledSkillIds.length} skills</span>
                  <span>&middot;</span>
                  <span>{room.enabledMcpIds.length} MCPs</span>
                </div>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    disabled={exportingRoomId === room.id}
                    onClick={(e) => void handleExportRoom(e, room)}
                    className="rounded-md p-1.5 text-slate-400 hover:bg-indigo-50 hover:text-indigo-700"
                    title="Export room as .zip"
                    aria-label={`Export ${room.name} as zip`}
                  >
                    <DownloadIcon className="h-3.5 w-3.5" />
                  </button>
                  <button
                    type="button"
                    onClick={(e) => void handleDeleteRoom(e, room)}
                    className="rounded-md p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                    title="Delete room"
                    aria-label={`Delete ${room.name}`}
                  >
                    <TrashIcon className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Create Blank Room Modal */}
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
                Create Blank Local Room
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

            <form onSubmit={(e) => void handleCreateBlankRoom(e)} className="space-y-4 p-5">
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
                  placeholder="Scope of investigation, artifacts, or goals..."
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
                  placeholder="Always ground claims in room PDFs and cite exact pages or log lines..."
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                />
              </div>

              <label className="flex cursor-pointer items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2.5 text-xs text-slate-700">
                <input
                  type="checkbox"
                  checked={autoRunPython}
                  onChange={(e) => setAutoRunPython(e.target.checked)}
                  className="rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                />
                <span>
                  Auto-run isolated Pyodide Python without asking for per-call approval
                </span>
              </label>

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
