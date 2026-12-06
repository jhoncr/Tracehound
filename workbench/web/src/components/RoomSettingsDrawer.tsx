import React, { useEffect, useState } from "react";
import { useWorkbench } from "../context/WorkbenchContext";
import type { PersonalMcpServer, PersonalSkill, Room } from "../types/contracts";
import {
  BookOpenIcon,
  CloseIcon,
  PlugIcon,
  SettingsIcon,
  TrashIcon,
} from "./Icons";

interface RoomSettingsDrawerProps {
  open: boolean;
  room: Room;
  onClose: () => void;
  onRoomUpdated: (room: Room) => void;
  onRoomDeleted: () => void;
}

type SettingsTab = "general" | "skills_mcps";

export function RoomSettingsDrawer({
  open,
  room,
  onClose,
  onRoomUpdated,
  onRoomDeleted,
}: RoomSettingsDrawerProps) {
  const { repo, catalog, searchCapabilities } = useWorkbench();

  const [tab, setTab] = useState<SettingsTab>("general");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [name, setName] = useState(room.name);
  const [description, setDescription] = useState(room.description);
  const [instructions, setInstructions] = useState(room.systemInstructions);
  const [searchScopeText, setSearchScopeText] = useState(room.defaultSearchScope.join(", "));
  const [autoRunPython, setAutoRunPython] = useState(room.autoRunPython);
  const [savingGeneral, setSavingGeneral] = useState(false);

  const [personalSkills, setPersonalSkills] = useState<PersonalSkill[]>([]);
  const [personalMcps, setPersonalMcps] = useState<PersonalMcpServer[]>([]);
  const [selectedSkillIds, setSelectedSkillIds] = useState<string[]>(room.enabledSkillIds);
  const [selectedMcpIds, setSelectedMcpIds] = useState<string[]>(room.enabledMcpIds);
  const [savingTools, setSavingTools] = useState(false);

  useEffect(() => {
    setName(room.name);
    setDescription(room.description);
    setInstructions(room.systemInstructions);
    setSearchScopeText(room.defaultSearchScope.join(", "));
    setAutoRunPython(room.autoRunPython);
    setSelectedSkillIds(room.enabledSkillIds ?? []);
    setSelectedMcpIds(room.enabledMcpIds ?? []);
  }, [room]);

  useEffect(() => {
    if (!open) return;
    setError(null);
    setNotice(null);
    void repo
      .listPersonalSkills()
      .then(setPersonalSkills)
      .catch(() => setPersonalSkills([]));
    void repo
      .listPersonalMcpServers()
      .then(setPersonalMcps)
      .catch(() => setPersonalMcps([]));
  }, [open, repo]);

  if (!open) return null;

  async function handleSaveGeneral(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setSavingGeneral(true);
    setError(null);
    setNotice(null);
    try {
      const scopes = searchScopeText
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const updated = await repo.updateRoom(room.id, {
        name: name.trim(),
        description: description.trim(),
        systemInstructions: instructions,
        defaultSearchScope: scopes,
        autoRunPython,
      });
      onRoomUpdated(updated);
      setNotice("Room settings saved.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update room.");
    } finally {
      setSavingGeneral(false);
    }
  }

  async function handleSaveSkillsAndMcps() {
    setSavingTools(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await repo.updateRoom(room.id, {
        enabledSkillIds: selectedSkillIds,
        enabledMcpIds: selectedMcpIds,
      });
      onRoomUpdated(updated);
      setNotice("Enabled Skills and MCP Servers saved.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save skills & MCP settings.");
    } finally {
      setSavingTools(false);
    }
  }

  async function handleDeleteRoom() {
    if (!window.confirm(`Delete room "${room.name}" and all its local chats & artifacts?`)) return;
    try {
      await repo.deleteRoom(room.id);
      onRoomDeleted();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete room.");
    }
  }

  function toggleSkill(idOrSlug: string) {
    setSelectedSkillIds((prev) =>
      prev.includes(idOrSlug) ? prev.filter((x) => x !== idOrSlug) : [...prev, idOrSlug]
    );
  }

  function toggleMcp(id: string) {
    setSelectedMcpIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
    );
  }

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-slate-900/45 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-label="Room settings drawer"
      onClick={onClose}
    >
      <div
        className="flex h-full w-full max-w-xl flex-col bg-white shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
          <div className="flex items-center gap-2">
            <SettingsIcon className="h-4 w-4 text-indigo-600" />
            <h2 className="text-sm font-bold text-slate-900">Room Settings</h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
            aria-label="Close settings"
          >
            <CloseIcon className="h-4 w-4" />
          </button>
        </div>

        <div className="flex gap-1 border-b border-slate-200 bg-slate-50 px-5 py-2">
          {[
            { id: "general" as const, label: "General & Instructions", Icon: SettingsIcon },
            { id: "skills_mcps" as const, label: "Skills & MCPs", Icon: PlugIcon },
          ].map(({ id, label, Icon }) => (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                tab === id
                  ? "bg-white text-indigo-700 shadow-sm ring-1 ring-slate-200"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              <span>{label}</span>
            </button>
          ))}
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-5">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {error}
            </div>
          )}
          {notice && (
            <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700">
              {notice}
            </div>
          )}

          {tab === "general" && (
            <form onSubmit={(e) => void handleSaveGeneral(e)} className="space-y-4">
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Room Name
                </label>
                <input
                  type="text"
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-indigo-500 focus:outline-none"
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
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  System Instructions
                </label>
                <textarea
                  rows={5}
                  value={instructions}
                  onChange={(e) => setInstructions(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              </div>

              {searchCapabilities.enabled && (
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Default Enterprise Search Scopes (comma-separated)
                  </label>
                  <input
                    type="text"
                    value={searchScopeText}
                    onChange={(e) => setSearchScopeText(e.target.value)}
                    placeholder="jira, confluence, github"
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                  />
                </div>
              )}

              <label className="flex cursor-pointer items-start gap-2.5 rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs">
                <input
                  type="checkbox"
                  checked={autoRunPython}
                  onChange={(e) => setAutoRunPython(e.target.checked)}
                  className="mt-0.5 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                />
                <span>
                  <span className="font-semibold text-slate-900">
                    Auto-run Python in Pyodide sandbox
                  </span>
                  <span className="mt-0.5 block text-[11px] text-slate-500">
                    When disabled, the agent pauses with an inline Approve/Deny card before every{" "}
                    <code className="font-mono">run_python</code> call.
                  </span>
                </span>
              </label>

              <div className="flex items-center justify-between border-t border-slate-100 pt-4">
                <button
                  type="button"
                  onClick={() => void handleDeleteRoom()}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-100"
                >
                  <TrashIcon className="h-3.5 w-3.5" />
                  <span>Delete Room</span>
                </button>
                <button
                  type="submit"
                  disabled={savingGeneral}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {savingGeneral ? "Saving..." : "Save Changes"}
                </button>
              </div>
            </form>
          )}

          {tab === "skills_mcps" && (
            <div className="space-y-6">
              <div>
                <h3 className="mb-2 flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-slate-500">
                  <BookOpenIcon className="h-3.5 w-3.5" />
                  <span>Org Catalog Skills</span>
                </h3>
                <div className="space-y-1.5">
                  {catalog.skills.map((skill) => {
                    const checked = selectedSkillIds.includes(skill.slug);
                    return (
                      <label
                        key={skill.slug}
                        className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-200 p-2.5 text-xs hover:bg-slate-50"
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleSkill(skill.slug)}
                          className="mt-0.5 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                        />
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span className="font-mono font-semibold text-slate-900">
                              {skill.slug}
                            </span>
                            <span className="rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700">
                              Org
                            </span>
                          </div>
                          <p className="mt-0.5 text-[11px] text-slate-500">{skill.description}</p>
                        </div>
                      </label>
                    );
                  })}
                  {catalog.skills.length === 0 && (
                    <p className="text-xs text-slate-400">No org catalog skills configured.</p>
                  )}
                </div>
              </div>

              <div>
                <h3 className="mb-2 flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-slate-500">
                  <BookOpenIcon className="h-3.5 w-3.5" />
                  <span>Personal Skills</span>
                </h3>
                <div className="space-y-1.5">
                  {personalSkills.map((skill) => {
                    const checked =
                      selectedSkillIds.includes(skill.id) || selectedSkillIds.includes(skill.slug);
                    return (
                      <label
                        key={skill.id}
                        className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-200 p-2.5 text-xs hover:bg-slate-50"
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleSkill(skill.slug)}
                          className="mt-0.5 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                        />
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span className="font-mono font-semibold text-slate-900">
                              {skill.slug}
                            </span>
                            <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold text-slate-600">
                              Personal
                            </span>
                          </div>
                          <p className="mt-0.5 text-[11px] text-slate-500">{skill.description}</p>
                        </div>
                      </label>
                    );
                  })}
                  {personalSkills.length === 0 && (
                    <p className="text-xs text-slate-400">
                      No personal skills yet. Create one in the Skills &amp; MCP tab.
                    </p>
                  )}
                </div>
              </div>

              <div>
                <h3 className="mb-2 flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-slate-500">
                  <PlugIcon className="h-3.5 w-3.5" />
                  <span>Enabled MCP Servers</span>
                </h3>
                <div className="space-y-1.5">
                  {catalog.mcp_servers.map((srv) => {
                    const checked = selectedMcpIds.includes(srv.id);
                    return (
                      <label
                        key={srv.id}
                        className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-200 p-2.5 text-xs hover:bg-slate-50"
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleMcp(srv.id)}
                          className="mt-0.5 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                        />
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-semibold text-slate-900">{srv.name}</span>
                            <span className="rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700">
                              Approved Org MCP
                            </span>
                          </div>
                          <p className="mt-0.5 text-[11px] text-slate-500">{srv.description}</p>
                        </div>
                      </label>
                    );
                  })}

                  {personalMcps.map((srv) => {
                    const checked = selectedMcpIds.includes(srv.id);
                    const disabled = !catalog.mcp_policy.allow_custom_urls;
                    return (
                      <label
                        key={srv.id}
                        className={`flex items-start gap-2.5 rounded-lg border border-slate-200 p-2.5 text-xs ${
                          disabled ? "opacity-55" : "cursor-pointer hover:bg-slate-50"
                        }`}
                      >
                        <input
                          type="checkbox"
                          disabled={disabled}
                          checked={checked && !disabled}
                          onChange={() => toggleMcp(srv.id)}
                          className="mt-0.5 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                        />
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-semibold text-slate-900">{srv.name}</span>
                            <span className="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">
                              Custom (HITL Required)
                            </span>
                            {disabled && (
                              <span className="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-semibold text-rose-700">
                                Disabled by Policy
                              </span>
                            )}
                          </div>
                          <p className="truncate font-mono text-[10px] text-slate-400">{srv.url}</p>
                        </div>
                      </label>
                    );
                  })}
                </div>
              </div>

              <div className="flex justify-end border-t border-slate-100 pt-3">
                <button
                  type="button"
                  disabled={savingTools}
                  onClick={() => void handleSaveSkillsAndMcps()}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {savingTools ? "Saving..." : "Save Tools Configuration"}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
