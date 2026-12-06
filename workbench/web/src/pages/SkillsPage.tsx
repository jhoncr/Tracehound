import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  createSkill,
  deleteSkill,
  getSkill,
  listSkills,
  updateSkill,
} from "../api/client";
import type {
  RoomScope,
  SkillDetail,
  SkillSummary,
  SkillVisibility,
} from "../api/types";
import {
  AlertTriangleIcon,
  BookOpenIcon,
  CheckIcon,
  HistoryIcon,
  PlusIcon,
  SearchIcon,
  TrashIcon,
} from "../components/Icons";
import { SafeMarkdown } from "../components/SafeMarkdown";
import { useAuth } from "../hooks/AuthContext";
import { formatDateTime } from "../utils/format";
import {
  SAMPLE_SKILL_TEMPLATE,
  validateSkillMarkdown,
} from "../utils/skillFrontmatter";

function buildRawMarkdownFromDetail(skill: SkillDetail): string {
  if (skill.raw_skill_markdown) return skill.raw_skill_markdown;
  const tagsLine = skill.tags?.length ? `tags: [${skill.tags.join(", ")}]` : "tags: []";
  const toolsLine = skill.allowed_tools?.length
    ? `allowed_tools: [${skill.allowed_tools.join(", ")}]`
    : "allowed_tools: []";
  return `---\nname: ${skill.name}\nslug: ${skill.slug}\ndescription: ${skill.description}\n${tagsLine}\n${toolsLine}\n---\n\n${skill.body_markdown ?? ""}`;
}

export function SkillsPage() {
  const { user } = useAuth();
  const [scope, setScope] = useState<RoomScope>("mine");
  const [search, setSearch] = useState("");
  const [skills, setSkills] = useState<SkillSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [selectedSkill, setSelectedSkill] = useState<SkillDetail | null>(null);
  const [creatingNew, setCreatingNew] = useState(false);

  // Editor state
  const [markdown, setMarkdown] = useState(SAMPLE_SKILL_TEMPLATE);
  const [visibility, setVisibility] = useState<SkillVisibility>("private");
  const [groupGrantsText, setGroupGrantsText] = useState("");
  const [changeSummary, setChangeSummary] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);
  const [previewTab, setPreviewTab] = useState<"edit" | "preview" | "versions">("edit");

  const validation = useMemo(() => validateSkillMarkdown(markdown), [markdown]);

  const fetchSkills = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await listSkills({ scope, q: search.trim() || undefined });
      setSkills(res.items ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load skills.");
    } finally {
      setLoading(false);
    }
  }, [scope, search]);

  useEffect(() => {
    const t = window.setTimeout(() => void fetchSkills(), 120);
    return () => window.clearTimeout(t);
  }, [fetchSkills]);

  async function handleSelectSkill(summary: SkillSummary) {
    setCreatingNew(false);
    setSaveNotice(null);
    setError(null);
    setPreviewTab("edit");
    try {
      const detail = await getSkill(summary.id);
      setSelectedSkill(detail);
      setMarkdown(buildRawMarkdownFromDetail(detail));
      setVisibility(detail.visibility);
      setGroupGrantsText((detail.group_grants ?? []).join(", "));
      setChangeSummary("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load skill details.");
    }
  }

  function handleStartNew() {
    setSelectedSkill(null);
    setCreatingNew(true);
    setMarkdown(SAMPLE_SKILL_TEMPLATE);
    setVisibility("private");
    setGroupGrantsText("");
    setChangeSummary("");
    setSaveNotice(null);
    setError(null);
    setPreviewTab("edit");
  }

  async function handleSave(e: React.FormEvent) {
    e.preventDefault();
    if (!validation.valid) return;
    setSaving(true);
    setError(null);
    setSaveNotice(null);

    const groupGrants =
      visibility === "group"
        ? groupGrantsText
            .split(",")
            .map((g) => g.trim())
            .filter(Boolean)
        : [];

    try {
      if (creatingNew || !selectedSkill) {
        const created = await createSkill({
          skill_markdown: markdown,
          visibility,
          group_grants: groupGrants,
        });
        setCreatingNew(false);
        setSelectedSkill(created);
        setSaveNotice(`Skill "${created.slug}" created (v${created.current_version}).`);
      } else {
        const updated = await updateSkill(selectedSkill.id, {
          skill_markdown: markdown,
          visibility,
          group_grants: groupGrants,
          change_summary: changeSummary.trim() || undefined,
        });
        setSelectedSkill(updated);
        setChangeSummary("");
        setSaveNotice(`Skill "${updated.slug}" saved as v${updated.current_version}.`);
      }
      await fetchSkills();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save skill.");
    } finally {
      setSaving(false);
    }
  }

  async function handleDelete() {
    if (!selectedSkill) return;
    if (!window.confirm(`Delete skill "${selectedSkill.slug}"?`)) return;
    try {
      await deleteSkill(selectedSkill.id);
      setSelectedSkill(null);
      setCreatingNew(false);
      await fetchSkills();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete skill.");
    }
  }

  const isOwner = creatingNew || !selectedSkill || selectedSkill.owner_subject === user?.subject;

  return (
    <div className="mx-auto flex w-full max-w-7xl flex-1 flex-col px-4 py-6 sm:px-6">
      <div className="mb-5 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-900">
            Skills Registry (<span className="font-mono text-indigo-700">SKILL.md</span>)
          </h1>
          <p className="mt-0.5 text-sm text-slate-600">
            Reusable, progressively disclosed agent playbooks with strict YAML frontmatter
            validation and version history.
          </p>
        </div>

        <button
          type="button"
          onClick={handleStartNew}
          className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2.5 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700"
        >
          <PlusIcon className="h-4 w-4" />
          <span>New SKILL.md</span>
        </button>
      </div>

      <div className="grid flex-1 grid-cols-1 gap-5 lg:grid-cols-[340px_minmax(0,1fr)]">
        {/* Left List */}
        <div className="flex flex-col rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <div className="mb-3 flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-xs">
            {(
              [
                { v: "mine", label: "Mine" },
                { v: "shared", label: "Group" },
                { v: "org_wide", label: "Org-Wide" },
              ] as const
            ).map((t) => (
              <button
                key={t.v}
                type="button"
                onClick={() => setScope(t.v)}
                className={`flex-1 rounded-md py-1 font-semibold transition ${
                  scope === t.v
                    ? "bg-white text-indigo-700 shadow-sm ring-1 ring-slate-200"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                {t.label}
              </button>
            ))}
          </div>

          <div className="relative mb-3">
            <SearchIcon className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search skills by slug or tag..."
              className="w-full rounded-lg border border-slate-300 py-1.5 pl-8 pr-3 text-xs focus:border-indigo-500 focus:outline-none"
            />
          </div>

          <div className="flex-1 space-y-1.5 overflow-y-auto">
            {loading ? (
              <div className="space-y-2">
                {[1, 2, 3].map((k) => (
                  <div key={k} className="h-16 animate-pulse rounded-lg bg-slate-100" />
                ))}
              </div>
            ) : skills.length === 0 ? (
              <p className="py-6 text-center text-xs text-slate-400">No skills found in this scope.</p>
            ) : (
              skills.map((skill) => {
                const active = !creatingNew && selectedSkill?.id === skill.id;
                return (
                  <button
                    key={skill.id}
                    type="button"
                    onClick={() => void handleSelectSkill(skill)}
                    className={`w-full rounded-lg border p-3 text-left transition ${
                      active
                        ? "border-indigo-300 bg-indigo-50/70 ring-1 ring-indigo-200"
                        : "border-slate-200 bg-white hover:border-indigo-200 hover:bg-slate-50"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-xs font-bold text-slate-900">
                        {skill.slug}
                      </span>
                      <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                        v{skill.current_version}
                      </span>
                    </div>
                    <p className="mt-1 line-clamp-2 text-[11px] text-slate-600">
                      {skill.description}
                    </p>
                    <div className="mt-2 flex flex-wrap gap-1">
                      <span className="rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-medium text-indigo-700">
                        {skill.visibility}
                      </span>
                      {(skill.tags ?? []).slice(0, 3).map((tag) => (
                        <span
                          key={tag}
                          className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600"
                        >
                          #{tag}
                        </span>
                      ))}
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </div>

        {/* Right Editor / Validator / Versions */}
        <div className="flex flex-col rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          {!creatingNew && !selectedSkill ? (
            <div className="flex flex-1 flex-col items-center justify-center py-16 text-center">
              <div className="mb-3 flex h-11 w-11 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
                <BookOpenIcon className="h-5 w-5" />
              </div>
              <p className="text-sm font-semibold text-slate-900">Select or Create a Skill</p>
              <p className="mt-1 max-w-sm text-xs text-slate-500">
                Inspect an existing skill, review its version history, or author a new SKILL.md
                playbook with real-time frontmatter validation.
              </p>
            </div>
          ) : (
            <form onSubmit={(e) => void handleSave(e)} className="flex flex-1 flex-col gap-4">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3">
                <div className="flex items-center gap-2">
                  <h2 className="text-sm font-bold text-slate-900">
                    {creatingNew ? "Create New Skill" : selectedSkill?.name}
                  </h2>
                  {selectedSkill && (
                    <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-600">
                      v{selectedSkill.current_version}
                    </span>
                  )}
                </div>

                <div className="flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-xs">
                  <button
                    type="button"
                    onClick={() => setPreviewTab("edit")}
                    className={`rounded-md px-2.5 py-1 font-semibold ${
                      previewTab === "edit" ? "bg-white text-indigo-700 shadow-sm" : "text-slate-600"
                    }`}
                  >
                    Editor
                  </button>
                  <button
                    type="button"
                    onClick={() => setPreviewTab("preview")}
                    className={`rounded-md px-2.5 py-1 font-semibold ${
                      previewTab === "preview"
                        ? "bg-white text-indigo-700 shadow-sm"
                        : "text-slate-600"
                    }`}
                  >
                    Preview
                  </button>
                  {selectedSkill && (
                    <button
                      type="button"
                      onClick={() => setPreviewTab("versions")}
                      className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-semibold ${
                        previewTab === "versions"
                          ? "bg-white text-indigo-700 shadow-sm"
                          : "text-slate-600"
                      }`}
                    >
                      <HistoryIcon className="h-3 w-3" />
                      <span>History ({selectedSkill.versions?.length ?? 1})</span>
                    </button>
                  )}
                </div>
              </div>

              {/* Live Frontmatter Validation Banner */}
              <div
                className={`rounded-xl border px-3.5 py-2.5 text-xs ${
                  validation.valid
                    ? "border-emerald-200 bg-emerald-50/70 text-emerald-900"
                    : "border-rose-200 bg-rose-50 text-rose-800"
                }`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2 font-semibold">
                  <span className="inline-flex items-center gap-1.5">
                    {validation.valid ? (
                      <>
                        <CheckIcon className="h-3.5 w-3.5 text-emerald-600" />
                        <span>Frontmatter valid</span>
                      </>
                    ) : (
                      <>
                        <AlertTriangleIcon className="h-3.5 w-3.5 text-rose-600" />
                        <span>Frontmatter validation failed ({validation.errors.length})</span>
                      </>
                    )}
                  </span>
                  {validation.parsed && (
                    <span className="font-mono text-[11px] font-normal">
                      slug: {validation.parsed.slug || "—"} &middot; description:{" "}
                      {validation.parsed.description.length}/300 &middot; tags:{" "}
                      {validation.parsed.tags.length}/10
                    </span>
                  )}
                </div>

                {validation.errors.length > 0 && (
                  <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[11px]">
                    {validation.errors.map((err, i) => (
                      <li key={i}>{err}</li>
                    ))}
                  </ul>
                )}
                {validation.warnings.length > 0 && (
                  <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[11px] text-amber-800">
                    {validation.warnings.map((w, i) => (
                      <li key={i}>{w}</li>
                    ))}
                  </ul>
                )}
              </div>

              {previewTab === "edit" && (
                <>
                  <textarea
                    rows={15}
                    disabled={!isOwner}
                    value={markdown}
                    onChange={(e) => setMarkdown(e.target.value)}
                    spellCheck={false}
                    className="log-scroll w-full flex-1 rounded-xl border border-slate-800 bg-slate-950 p-4 font-mono text-xs leading-relaxed text-slate-100 focus:border-indigo-500 focus:outline-none disabled:opacity-75"
                  />

                  {/* Sharing & Visibility Controls */}
                  <div className="grid grid-cols-1 gap-3 rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 sm:grid-cols-2">
                    <div>
                      <label className="mb-1 block text-xs font-semibold text-slate-700">
                        Sharing Scope
                      </label>
                      <select
                        disabled={!isOwner}
                        value={visibility}
                        onChange={(e) => setVisibility(e.target.value as SkillVisibility)}
                        className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs"
                      >
                        <option value="private">Private (Only me)</option>
                        <option value="group">Okta Groups (Shared with specific groups)</option>
                        <option value="org_wide">Org-Wide (All employees)</option>
                      </select>
                    </div>

                    {visibility === "group" ? (
                      <div>
                        <label className="mb-1 block text-xs font-semibold text-slate-700">
                          Okta Groups (comma-separated)
                        </label>
                        <input
                          type="text"
                          disabled={!isOwner}
                          value={groupGrantsText}
                          onChange={(e) => setGroupGrantsText(e.target.value)}
                          placeholder="platform-eng, sre-oncall"
                          className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs"
                        />
                      </div>
                    ) : (
                      !creatingNew && (
                        <div>
                          <label className="mb-1 block text-xs font-semibold text-slate-700">
                            Version Change Summary
                          </label>
                          <input
                            type="text"
                            disabled={!isOwner}
                            value={changeSummary}
                            onChange={(e) => setChangeSummary(e.target.value)}
                            placeholder="What changed in this revision?"
                            className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs"
                          />
                        </div>
                      )
                    )}
                  </div>
                </>
              )}

              {previewTab === "preview" && (
                <div className="flex-1 overflow-y-auto rounded-xl border border-slate-200 bg-slate-50/40 p-5">
                  <SafeMarkdown content={validation.parsed?.bodyMarkdown ?? ""} />
                </div>
              )}

              {previewTab === "versions" && selectedSkill && (
                <div className="flex-1 space-y-2.5 overflow-y-auto">
                  {(selectedSkill.versions ?? []).map((ver) => (
                    <div
                      key={ver.id}
                      className="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 text-xs"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono font-bold text-indigo-700">v{ver.version}</span>
                        <span className="text-[11px] text-slate-500">
                          {formatDateTime(ver.created_at)}
                        </span>
                      </div>
                      <p className="mt-1 text-slate-700">
                        {ver.change_summary || ver.description}
                      </p>
                      <button
                        type="button"
                        onClick={() => {
                          setMarkdown(ver.raw_skill_markdown);
                          setPreviewTab("edit");
                        }}
                        className="mt-2 rounded border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-50"
                      >
                        Load v{ver.version} into Editor
                      </button>
                    </div>
                  ))}
                  {(!selectedSkill.versions || selectedSkill.versions.length === 0) && (
                    <p className="text-xs text-slate-400">No historical revisions recorded yet.</p>
                  )}
                </div>
              )}

              {error && (
                <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                  {error}
                </div>
              )}
              {saveNotice && (
                <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700">
                  {saveNotice}
                </div>
              )}

              {isOwner && previewTab === "edit" && (
                <div className="flex items-center justify-between border-t border-slate-100 pt-3">
                  {selectedSkill ? (
                    <button
                      type="button"
                      onClick={() => void handleDelete()}
                      className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-100"
                    >
                      <TrashIcon className="h-3.5 w-3.5" />
                      <span>Delete Skill</span>
                    </button>
                  ) : (
                    <div />
                  )}
                  <button
                    type="submit"
                    disabled={saving || !validation.valid}
                    className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 disabled:opacity-50"
                  >
                    {saving
                      ? "Saving..."
                      : creatingNew
                      ? "Publish Skill"
                      : "Save New Version"}
                  </button>
                </div>
              )}
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
