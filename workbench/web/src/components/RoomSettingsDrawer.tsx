import React, { useEffect, useState } from "react";
import {
  addRoomGroupGrant,
  addRoomMember,
  deleteRoom,
  getRoomMembers,
  listMcpServers,
  listSkills,
  removeRoomGroupGrant,
  removeRoomMember,
  setRoomMcpServers,
  setRoomSkills,
  updateRoom,
  updateRoomMemberRole,
} from "../api/client";
import type {
  McpServer,
  RoomDetail,
  RoomGroupGrant,
  RoomMember,
  RoomRole,
  RoomVisibility,
  SkillSummary,
} from "../api/types";
import {
  BookOpenIcon,
  CloseIcon,
  PlugIcon,
  SettingsIcon,
  TrashIcon,
  UsersIcon,
} from "./Icons";
import { getRoleBadgeClass } from "../utils/format";

interface RoomSettingsDrawerProps {
  open: boolean;
  room: RoomDetail;
  onClose: () => void;
  onRoomUpdated: (room: RoomDetail) => void;
  onRoomDeleted: () => void;
}

type SettingsTab = "general" | "access" | "skills_mcps";

export function RoomSettingsDrawer({
  open,
  room,
  onClose,
  onRoomUpdated,
  onRoomDeleted,
}: RoomSettingsDrawerProps) {
  const [tab, setTab] = useState<SettingsTab>("general");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // General form
  const [name, setName] = useState(room.name);
  const [description, setDescription] = useState(room.description);
  const [instructions, setInstructions] = useState(room.system_instructions);
  const [visibility, setVisibility] = useState<RoomVisibility>(room.visibility);
  const [savingGeneral, setSavingGeneral] = useState(false);

  // Access (members + Okta groups)
  const [members, setMembers] = useState<RoomMember[]>([]);
  const [groupGrants, setGroupGrants] = useState<RoomGroupGrant[]>([]);
  const [newMember, setNewMember] = useState("");
  const [newMemberRole, setNewMemberRole] = useState<RoomRole>("editor");
  const [newGroup, setNewGroup] = useState("");
  const [newGroupRole, setNewGroupRole] = useState<"editor" | "viewer">("viewer");

  // Skills & MCPs
  const [allSkills, setAllSkills] = useState<SkillSummary[]>([]);
  const [allMcps, setAllMcps] = useState<McpServer[]>([]);
  const [selectedSkillIds, setSelectedSkillIds] = useState<string[]>(room.enabled_skill_ids ?? []);
  const [selectedMcpIds, setSelectedMcpIds] = useState<string[]>(
    room.enabled_mcp_server_ids ?? []
  );
  const [savingTools, setSavingTools] = useState(false);

  const isOwner = room.effective_role === "owner";
  const isEditorPlus = isOwner || room.effective_role === "editor";

  useEffect(() => {
    setName(room.name);
    setDescription(room.description);
    setInstructions(room.system_instructions);
    setVisibility(room.visibility);
    setSelectedSkillIds(room.enabled_skill_ids ?? []);
    setSelectedMcpIds(room.enabled_mcp_server_ids ?? []);
  }, [room]);

  useEffect(() => {
    if (!open) return;
    setError(null);
    setNotice(null);

    getRoomMembers(room.id)
      .then((res) => {
        setMembers(res.members ?? []);
        setGroupGrants(res.group_grants ?? []);
      })
      .catch(() => {});

    listSkills()
      .then((res) => setAllSkills(res.items ?? []))
      .catch(() => {});

    listMcpServers()
      .then((res) => setAllMcps(res.items ?? []))
      .catch(() => {});
  }, [open, room.id]);

  if (!open) return null;

  async function handleSaveGeneral(e: React.FormEvent) {
    e.preventDefault();
    if (!isOwner) return;
    setSavingGeneral(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await updateRoom(room.id, {
        name: name.trim(),
        description: description.trim(),
        system_instructions: instructions,
        visibility,
      });
      onRoomUpdated(updated);
      setNotice("Room settings saved.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update room.");
    } finally {
      setSavingGeneral(false);
    }
  }

  async function handleAddMember(e: React.FormEvent) {
    e.preventDefault();
    if (!isOwner || !newMember.trim()) return;
    setError(null);
    try {
      await addRoomMember(room.id, {
        email_or_subject: newMember.trim(),
        role: newMemberRole,
      });
      setNewMember("");
      const refreshed = await getRoomMembers(room.id);
      setMembers(refreshed.members ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to add member.");
    }
  }

  async function handleAddGroup(e: React.FormEvent) {
    e.preventDefault();
    if (!isOwner || !newGroup.trim()) return;
    setError(null);
    try {
      await addRoomGroupGrant(room.id, {
        okta_group: newGroup.trim(),
        role: newGroupRole,
      });
      setNewGroup("");
      const refreshed = await getRoomMembers(room.id);
      setGroupGrants(refreshed.group_grants ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to add Okta group grant.");
    }
  }

  async function handleSaveSkillsAndMcps() {
    if (!isEditorPlus) return;
    setSavingTools(true);
    setError(null);
    setNotice(null);
    try {
      await Promise.all([
        setRoomSkills(room.id, selectedSkillIds),
        setRoomMcpServers(room.id, selectedMcpIds),
      ]);
      onRoomUpdated({
        ...room,
        enabled_skill_ids: selectedSkillIds,
        enabled_mcp_server_ids: selectedMcpIds,
      });
      setNotice("Enabled Skills and MCP Servers updated.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update room tools.");
    } finally {
      setSavingTools(false);
    }
  }

  async function handleDeleteRoom() {
    if (!isOwner) return;
    if (!window.confirm(`Soft-delete room "${room.name}" and purge room vectors?`)) return;
    try {
      await deleteRoom(room.id);
      onRoomDeleted();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete room.");
    }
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
        {/* Header */}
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

        {/* Sub-tabs */}
        <div className="flex gap-1 border-b border-slate-200 bg-slate-50 px-5 py-2">
          {[
            { id: "general" as const, label: "General", Icon: SettingsIcon },
            { id: "access" as const, label: "Members & Okta Groups", Icon: UsersIcon },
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

        {/* Body */}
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
                <label className="mb-1 block text-xs font-semibold text-slate-700">Name</label>
                <input
                  type="text"
                  disabled={!isOwner}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-50"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Description
                </label>
                <textarea
                  rows={2}
                  disabled={!isOwner}
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 disabled:bg-slate-50"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  System Instructions
                </label>
                <textarea
                  rows={5}
                  disabled={!isOwner}
                  value={instructions}
                  onChange={(e) => setInstructions(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900 disabled:bg-slate-50"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Visibility
                </label>
                <select
                  disabled={!isOwner}
                  value={visibility}
                  onChange={(e) => setVisibility(e.target.value as RoomVisibility)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 disabled:bg-slate-50"
                >
                  <option value="private">Private (invited members &amp; Okta groups only)</option>
                  <option value="org_wide">Org-Wide (viewer access for all employees)</option>
                </select>
              </div>

              {isOwner && (
                <div className="flex items-center justify-between border-t border-slate-100 pt-4">
                  <button
                    type="button"
                    onClick={() => void handleDeleteRoom()}
                    className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-100"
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
              )}
            </form>
          )}

          {tab === "access" && (
            <div className="space-y-6">
              {/* Individual Members */}
              <div>
                <h3 className="mb-2 text-xs font-bold uppercase tracking-wide text-slate-500">
                  Direct Members ({members.length})
                </h3>
                {isOwner && (
                  <form onSubmit={(e) => void handleAddMember(e)} className="mb-3 flex gap-2">
                    <input
                      type="text"
                      value={newMember}
                      onChange={(e) => setNewMember(e.target.value)}
                      placeholder="Email or Okta subject"
                      className="flex-1 rounded-lg border border-slate-300 px-3 py-1.5 text-xs"
                    />
                    <select
                      value={newMemberRole}
                      onChange={(e) => setNewMemberRole(e.target.value as RoomRole)}
                      className="rounded-lg border border-slate-300 px-2 py-1.5 text-xs"
                    >
                      <option value="viewer">Viewer</option>
                      <option value="editor">Editor</option>
                      <option value="owner">Owner</option>
                    </select>
                    <button
                      type="submit"
                      className="rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
                    >
                      Add
                    </button>
                  </form>
                )}

                <div className="divide-y divide-slate-100 rounded-xl border border-slate-200">
                  {members.map((m) => (
                    <div
                      key={m.user_subject}
                      className="flex items-center justify-between gap-2 px-3 py-2 text-xs"
                    >
                      <div className="min-w-0">
                        <p className="truncate font-semibold text-slate-800">
                          {m.display_name || m.email || m.user_subject}
                        </p>
                        <p className="truncate font-mono text-[10px] text-slate-400">
                          {m.email || m.user_subject}
                        </p>
                      </div>
                      <div className="flex items-center gap-2">
                        {isOwner ? (
                          <select
                            value={m.role}
                            onChange={(e) =>
                              void updateRoomMemberRole(
                                room.id,
                                m.user_subject,
                                e.target.value as RoomRole
                              )
                                .then(() => getRoomMembers(room.id))
                                .then((res) => setMembers(res.members ?? []))
                                .catch((err) =>
                                  setError(
                                    err instanceof Error ? err.message : "Failed to update role."
                                  )
                                )
                            }
                            className="rounded border border-slate-200 px-1.5 py-0.5 text-[11px]"
                          >
                            <option value="viewer">viewer</option>
                            <option value="editor">editor</option>
                            <option value="owner">owner</option>
                          </select>
                        ) : (
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${getRoleBadgeClass(
                              m.role
                            )}`}
                          >
                            {m.role}
                          </span>
                        )}
                        {isOwner && (
                          <button
                            type="button"
                            onClick={() =>
                              void removeRoomMember(room.id, m.user_subject)
                                .then(() => getRoomMembers(room.id))
                                .then((res) => setMembers(res.members ?? []))
                                .catch((err) =>
                                  setError(
                                    err instanceof Error ? err.message : "Failed to remove member."
                                  )
                                )
                            }
                            className="rounded p-1 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                            aria-label="Remove member"
                          >
                            <TrashIcon className="h-3.5 w-3.5" />
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                  {members.length === 0 && (
                    <p className="p-3 text-xs text-slate-400">No direct members added.</p>
                  )}
                </div>
              </div>

              {/* Okta Group Grants */}
              <div>
                <h3 className="mb-1 text-xs font-bold uppercase tracking-wide text-slate-500">
                  Okta Group Grants ({groupGrants.length})
                </h3>
                <p className="mb-2 text-[11px] text-slate-500">
                  Group grants are capped at Editor or Viewer (never Owner).
                </p>
                {isOwner && (
                  <form onSubmit={(e) => void handleAddGroup(e)} className="mb-3 flex gap-2">
                    <input
                      type="text"
                      value={newGroup}
                      onChange={(e) => setNewGroup(e.target.value)}
                      placeholder="Okta group name (e.g. sre-oncall)"
                      className="flex-1 rounded-lg border border-slate-300 px-3 py-1.5 text-xs"
                    />
                    <select
                      value={newGroupRole}
                      onChange={(e) => setNewGroupRole(e.target.value as "editor" | "viewer")}
                      className="rounded-lg border border-slate-300 px-2 py-1.5 text-xs"
                    >
                      <option value="viewer">Viewer</option>
                      <option value="editor">Editor</option>
                    </select>
                    <button
                      type="submit"
                      className="rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
                    >
                      Grant
                    </button>
                  </form>
                )}

                <div className="divide-y divide-slate-100 rounded-xl border border-slate-200">
                  {groupGrants.map((g) => (
                    <div
                      key={g.okta_group}
                      className="flex items-center justify-between gap-2 px-3 py-2 text-xs"
                    >
                      <span className="font-mono font-medium text-slate-800">{g.okta_group}</span>
                      <div className="flex items-center gap-2">
                        <span
                          className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${getRoleBadgeClass(
                            g.role
                          )}`}
                        >
                          {g.role}
                        </span>
                        {isOwner && (
                          <button
                            type="button"
                            onClick={() =>
                              void removeRoomGroupGrant(room.id, g.okta_group)
                                .then(() => getRoomMembers(room.id))
                                .then((res) => setGroupGrants(res.group_grants ?? []))
                                .catch((err) =>
                                  setError(
                                    err instanceof Error ? err.message : "Failed to remove group."
                                  )
                                )
                            }
                            className="rounded p-1 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                            aria-label="Remove group grant"
                          >
                            <TrashIcon className="h-3.5 w-3.5" />
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                  {groupGrants.length === 0 && (
                    <p className="p-3 text-xs text-slate-400">No Okta group grants configured.</p>
                  )}
                </div>
              </div>
            </div>
          )}

          {tab === "skills_mcps" && (
            <div className="space-y-6">
              <div>
                <h3 className="mb-2 flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-slate-500">
                  <BookOpenIcon className="h-3.5 w-3.5" />
                  <span>Enabled Room Skills</span>
                </h3>
                <div className="space-y-1.5">
                  {allSkills.map((skill) => {
                    const checked = selectedSkillIds.includes(skill.id);
                    return (
                      <label
                        key={skill.id}
                        className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-200 p-2.5 text-xs hover:bg-slate-50"
                      >
                        <input
                          type="checkbox"
                          disabled={!isEditorPlus}
                          checked={checked}
                          onChange={() =>
                            setSelectedSkillIds((prev) =>
                              prev.includes(skill.id)
                                ? prev.filter((id) => id !== skill.id)
                                : [...prev, skill.id]
                            )
                          }
                          className="mt-0.5 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                        />
                        <div className="min-w-0">
                          <p className="font-mono font-semibold text-slate-900">{skill.slug}</p>
                          <p className="text-[11px] text-slate-500">{skill.description}</p>
                        </div>
                      </label>
                    );
                  })}
                  {allSkills.length === 0 && (
                    <p className="text-xs text-slate-400">No accessible skills available.</p>
                  )}
                </div>
              </div>

              <div>
                <h3 className="mb-2 flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-slate-500">
                  <PlugIcon className="h-3.5 w-3.5" />
                  <span>Enabled MCP Servers</span>
                </h3>
                <div className="space-y-1.5">
                  {allMcps.map((srv) => {
                    const checked = selectedMcpIds.includes(srv.id);
                    const disabled = !isEditorPlus || (!srv.is_org_catalog && !isOwner);
                    return (
                      <label
                        key={srv.id}
                        className={`flex items-start gap-2.5 rounded-lg border border-slate-200 p-2.5 text-xs ${
                          disabled ? "opacity-60" : "cursor-pointer hover:bg-slate-50"
                        }`}
                      >
                        <input
                          type="checkbox"
                          disabled={disabled}
                          checked={checked}
                          onChange={() =>
                            setSelectedMcpIds((prev) =>
                              prev.includes(srv.id)
                                ? prev.filter((id) => id !== srv.id)
                                : [...prev, srv.id]
                            )
                          }
                          className="mt-0.5 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                        />
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-semibold text-slate-900">{srv.name}</span>
                            {srv.is_org_catalog ? (
                              <span className="rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700">
                                Org Catalog
                              </span>
                            ) : (
                              <span className="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700">
                                Custom (Owner only)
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

              {isEditorPlus && (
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
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
