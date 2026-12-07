import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useWorkbench } from "../context/WorkbenchContext";
import { importZipArchive, inspectZipArchive } from "../storage/zipArchive";
import type { ZipImportPreview } from "../types/contracts";
import { formatBytes } from "../utils/format";
import {
  AlertTriangleIcon,
  ArchiveIcon,
  CheckIcon,
  CloseIcon,
  ShieldAlertIcon,
  ShieldCheckIcon,
  UploadIcon,
} from "./Icons";

interface ZipImportModalProps {
  open: boolean;
  initialFile?: File | null;
  onClose: () => void;
  onImported?: (result: {
    importedRoomIds: string[];
    importedSkillCount: number;
    importedMcpCount: number;
  }) => void;
}

export function ZipImportModal({
  open,
  initialFile = null,
  onClose,
  onImported,
}: ZipImportModalProps) {
  const navigate = useNavigate();
  const { repo, searchManager, refreshStorageHealth } = useWorkbench();
  const fileInputRef = useRef<HTMLInputElement>(null);

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [preview, setPreview] = useState<ZipImportPreview | null>(null);
  const [enableSkills, setEnableSkills] = useState(false);
  const [enableMcps, setEnableMcps] = useState(false);
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<{
    importedRoomIds: string[];
    importedSkillCount: number;
    importedMcpCount: number;
  } | null>(null);

  async function inspectFile(file: File) {
    setSelectedFile(file);
    setInspecting(true);
    setPreview(null);
    setError(null);
    setResult(null);
    setEnableSkills(false);
    setEnableMcps(false);
    try {
      const parsed = await inspectZipArchive(file);
      setPreview(parsed);
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "Invalid or unsafe .zip archive. Import rejected."
      );
    } finally {
      setInspecting(false);
    }
  }

  useEffect(() => {
    if (!open) return;
    setSelectedFile(null);
    setPreview(null);
    setError(null);
    setResult(null);
    setEnableSkills(false);
    setEnableMcps(false);
    if (initialFile) {
      void inspectFile(initialFile);
    }
  }, [open, initialFile]);

  if (!open) return null;

  async function handleConfirmImport() {
    if (!selectedFile || !preview) return;
    setImporting(true);
    setError(null);
    try {
      const res = await importZipArchive(repo, searchManager, selectedFile, {
        enableImportedSkills: enableSkills,
        enableImportedMcpServers: enableMcps,
      });
      setResult(res);
      await refreshStorageHealth();
      onImported?.(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to import .zip archive.");
    } finally {
      setImporting(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-labelledby="zip-import-modal-title"
      onClick={onClose}
    >
      <div
        className="w-full max-w-xl overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-slate-200 bg-slate-50 px-6 py-4">
          <div className="flex items-center gap-2.5">
            <ArchiveIcon className="h-5 w-5 text-indigo-600" />
            <div>
              <h2 id="zip-import-modal-title" className="text-sm font-bold text-slate-900">
                Import Room or Workspace Archive (.zip)
              </h2>
              <p className="text-xs text-slate-500">
                Hardened inspection checks paths, size limits, and untrusted Skills / MCP configs.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-200/60 hover:text-slate-700"
            aria-label="Close import modal"
          >
            <CloseIcon className="h-4 w-4" />
          </button>
        </div>

        <div className="max-h-[75vh] space-y-4 overflow-y-auto p-6">
          {!result && (
            <div
              onClick={() => fileInputRef.current?.click()}
              onDragOver={(e) => e.preventDefault()}
              onDrop={(e) => {
                e.preventDefault();
                const file = e.dataTransfer.files?.[0];
                if (file) void inspectFile(file);
              }}
              className="cursor-pointer rounded-xl border-2 border-dashed border-slate-300 bg-slate-50/70 p-5 text-center transition hover:border-indigo-400 hover:bg-indigo-50/40"
            >
              <input
                ref={fileInputRef}
                type="file"
                accept=".zip,application/zip"
                className="hidden"
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  if (file) void inspectFile(file);
                }}
              />
              <UploadIcon className="mx-auto mb-1.5 h-5 w-5 text-indigo-600" />
              <p className="text-xs font-semibold text-slate-800">
                {selectedFile ? selectedFile.name : "Drop a Workbench .zip archive or click to browse"}
              </p>
              <p className="mt-0.5 text-[11px] text-slate-500">
                Supports single-room exports and full workspace backups
              </p>
            </div>
          )}

          {inspecting && (
            <div className="flex items-center gap-2 rounded-xl border border-indigo-200 bg-indigo-50 px-4 py-3 text-xs text-indigo-800">
              <span className="h-2 w-2 animate-pulse rounded-full bg-indigo-600" />
              <span>Inspecting archive manifest and validating safety limits...</span>
            </div>
          )}

          {error && (
            <div className="flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
              <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0 text-rose-600" />
              <span>{error}</span>
            </div>
          )}

          {preview && !result && (
            <div className="space-y-4">
              {/* Summary Grid */}
              <div className="rounded-xl border border-slate-200 bg-slate-50/80 p-4">
                <div className="mb-2 flex items-center justify-between">
                  <span className="rounded-md bg-indigo-100 px-2 py-0.5 text-[11px] font-semibold uppercase text-indigo-800">
                    {preview.scope === "workspace"
                      ? "Full Workspace Backup"
                      : preview.scope === "skill"
                      ? "Skill Bundle Archive"
                      : "Single Room Archive"}
                  </span>
                  <span className="font-mono text-[11px] text-slate-500">
                    schema v{preview.schemaVersion} &middot; {formatBytes(preview.totalUncompressedBytes)}
                  </span>
                </div>

                <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
                  <div className="rounded-lg bg-white p-2.5 ring-1 ring-slate-200/80">
                    <p className="text-[10px] uppercase text-slate-400">Rooms</p>
                    <p className="text-sm font-bold text-slate-900">{preview.roomCount}</p>
                  </div>
                  <div className="rounded-lg bg-white p-2.5 ring-1 ring-slate-200/80">
                    <p className="text-[10px] uppercase text-slate-400">Chats</p>
                    <p className="text-sm font-bold text-slate-900">{preview.chatCount}</p>
                  </div>
                  <div className="rounded-lg bg-white p-2.5 ring-1 ring-slate-200/80">
                    <p className="text-[10px] uppercase text-slate-400">Artifacts</p>
                    <p className="text-sm font-bold text-slate-900">{preview.artifactCount}</p>
                  </div>
                  <div className="rounded-lg bg-white p-2.5 ring-1 ring-slate-200/80">
                    <p className="text-[10px] uppercase text-slate-400">Pinned Docs</p>
                    <p className="text-sm font-bold text-slate-900">{preview.pinnedDocCount}</p>
                  </div>
                </div>

                {preview.roomNames.length > 0 && (
                  <p className="mt-2.5 text-xs text-slate-600">
                    <span className="font-semibold text-slate-700">Rooms included:</span>{" "}
                    {preview.roomNames.join(", ")}
                  </p>
                )}
              </div>

              {/* Warnings */}
              {preview.warnings.length > 0 && (
                <div className="rounded-xl border border-amber-200 bg-amber-50 p-3.5 text-xs text-amber-900">
                  <p className="mb-1 flex items-center gap-1.5 font-semibold">
                    <AlertTriangleIcon className="h-3.5 w-3.5 text-amber-600" />
                    <span>Archive Warnings</span>
                  </p>
                  <ul className="list-disc space-y-0.5 pl-4 text-[11px]">
                    {preview.warnings.map((w, idx) => (
                      <li key={idx}>{w}</li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Hardened Skills Opt-In Preview */}
              {preview.skills.length > 0 && (() => {
                const skillsWithScripts = preview.skills.filter(
                  (s) => (s.bundledScripts?.length ?? 0) > 0
                );
                const totalBundledScripts = skillsWithScripts.reduce(
                  (sum, s) => sum + (s.bundledScripts?.length ?? 0),
                  0
                );
                return (
                  <div className="rounded-xl border border-amber-300 bg-amber-50/60 p-4 text-xs">
                    <div className="mb-2 flex flex-wrap items-center justify-between gap-2 font-semibold text-amber-950">
                      <span className="flex items-center gap-1.5">
                        <ShieldAlertIcon className="h-4 w-4 text-amber-700" />
                        <span>
                          Archive contains {preview.skills.length} Personal Skill
                          {preview.skills.length === 1 ? "" : "s"}
                        </span>
                      </span>
                      {totalBundledScripts > 0 && (
                        <span
                          data-testid="zip-bundled-scripts-badge"
                          className="inline-flex items-center gap-1 rounded-full border border-amber-400 bg-amber-200/80 px-2 py-0.5 text-[10px] font-bold text-amber-950"
                        >
                          <AlertTriangleIcon className="h-3 w-3 text-amber-800" />
                          <span>
                            Bundled scripts/ detected ({totalBundledScripts})
                          </span>
                        </span>
                      )}
                    </div>

                    {totalBundledScripts > 0 && (
                      <div
                        role="alert"
                        data-testid="zip-bundled-scripts-warning"
                        className="mb-3 flex items-start gap-2 rounded-lg border border-amber-400 bg-amber-100/90 px-3 py-2 text-[11px] text-amber-950"
                      >
                        <AlertTriangleIcon className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-800" />
                        <span>
                          <strong>Security review required:</strong> One or more skills include
                          bundled <code className="font-mono font-semibold">scripts/</code> files.
                          Imported scripts never auto-execute and always obey your room&apos;s{" "}
                          <code className="font-mono">run_python</code> approval policy. Inspect
                          every script path below before enabling.
                        </span>
                      </div>
                    )}

                    <ul className="mb-3 space-y-2 rounded-lg bg-white p-2.5 text-[11px] ring-1 ring-amber-200">
                      {preview.skills.map((s) => {
                        const scripts = s.bundledScripts ?? [];
                        return (
                          <li key={s.slug} className="space-y-1 text-slate-700">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <div>
                                <span className="font-mono font-semibold text-slate-900">
                                  {s.slug}
                                </span>{" "}
                                &mdash; {s.description || s.name}
                              </div>
                              <div className="flex flex-wrap items-center gap-1">
                                {typeof s.fileCount === "number" && s.fileCount > 0 && (
                                  <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600">
                                    {s.fileCount} file{s.fileCount === 1 ? "" : "s"}
                                  </span>
                                )}
                                {scripts.length > 0 && (
                                  <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-bold text-amber-900 ring-1 ring-amber-300">
                                    {scripts.length} script{scripts.length === 1 ? "" : "s"}
                                  </span>
                                )}
                              </div>
                            </div>

                            {scripts.length > 0 && (
                              <ul className="mt-1 space-y-1 rounded-md border border-amber-200 bg-amber-50/70 px-2.5 py-1.5">
                                {scripts.map((sc) => (
                                  <li
                                    key={sc.relativePath}
                                    className="flex flex-wrap items-center justify-between gap-2 text-[10px]"
                                  >
                                    <code className="font-mono font-semibold text-amber-950">
                                      {sc.relativePath}
                                    </code>
                                    {sc.executableInPyodide ? (
                                      <span className="rounded bg-emerald-50 px-1.5 py-0.5 font-semibold text-emerald-800 ring-1 ring-emerald-200">
                                        Pure-Python (.py) · Pyodide sandbox
                                      </span>
                                    ) : (
                                      <span className="rounded bg-rose-50 px-1.5 py-0.5 font-semibold text-rose-800 ring-1 ring-rose-200">
                                        Unsupported shell/binary script · Not executable in v1 Pyodide
                                      </span>
                                    )}
                                  </li>
                                ))}
                              </ul>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                    <label className="flex cursor-pointer items-center gap-2 font-medium text-amber-950">
                      <input
                        type="checkbox"
                        checked={enableSkills}
                        onChange={(e) => setEnableSkills(e.target.checked)}
                        className="rounded border-amber-400 text-indigo-600 focus:ring-indigo-500"
                      />
                      <span>
                        I have reviewed these Skills
                        {totalBundledScripts > 0 ? " (including all bundled scripts)" : ""} and
                        want to import &amp; enable them
                      </span>
                    </label>
                  </div>
                );
              })()}

              {/* Hardened Custom MCP Opt-In Preview */}
              {preview.customMcpServers.length > 0 && (
                <div className="rounded-xl border border-rose-300 bg-rose-50/60 p-4 text-xs">
                  <div className="mb-2 flex items-center gap-1.5 font-semibold text-rose-950">
                    <ShieldAlertIcon className="h-4 w-4 text-rose-700" />
                    <span>
                      Archive contains {preview.customMcpServers.length} Custom MCP Server
                      {preview.customMcpServers.length === 1 ? "" : "s"}
                    </span>
                  </div>
                  <ul className="mb-3 space-y-1 rounded-lg bg-white p-2.5 text-[11px] ring-1 ring-rose-200">
                    {preview.customMcpServers.map((srv) => (
                      <li key={srv.id} className="text-slate-700">
                        <span className="font-semibold text-slate-900">{srv.name}</span>{" "}
                        <span className="font-mono text-slate-500">({srv.url})</span>
                      </li>
                    ))}
                  </ul>
                  <label className="flex cursor-pointer items-center gap-2 font-medium text-rose-950">
                    <input
                      type="checkbox"
                      checked={enableMcps}
                      onChange={(e) => setEnableMcps(e.target.checked)}
                      className="rounded border-rose-400 text-indigo-600 focus:ring-indigo-500"
                    />
                    <span>
                      I trust these MCP server endpoints and want to import them (HITL approval
                      still applies)
                    </span>
                  </label>
                </div>
              )}

              <div className="flex items-center gap-2 rounded-lg bg-slate-50 px-3 py-2 text-[11px] text-slate-600">
                <ShieldCheckIcon className="h-3.5 w-3.5 shrink-0 text-emerald-600" />
                <span>
                  Personal API tokens and credentials are automatically stripped and never imported.
                </span>
              </div>
            </div>
          )}

          {result && (
            <div className="space-y-3 rounded-xl border border-emerald-200 bg-emerald-50 p-4 text-xs text-emerald-900">
              <div className="flex items-center gap-2 font-bold">
                <CheckIcon className="h-4 w-4 text-emerald-600" />
                <span>Import Completed Successfully</span>
              </div>
              <p>
                Imported <strong>{result.importedRoomIds.length}</strong> room
                {result.importedRoomIds.length === 1 ? "" : "s"}, {result.importedSkillCount} skill
                {result.importedSkillCount === 1 ? "" : "s"}, and {result.importedMcpCount} custom
                MCP server{result.importedMcpCount === 1 ? "" : "s"}.
              </p>
              {result.importedRoomIds.length > 0 && (
                <button
                  type="button"
                  onClick={() => {
                    const firstRoomId = result.importedRoomIds[0];
                    onClose();
                    navigate(`/rooms/${firstRoomId}`);
                  }}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-700 px-3.5 py-2 font-semibold text-white hover:bg-emerald-800"
                >
                  Open Imported Room &rarr;
                </button>
              )}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-slate-100 bg-slate-50/70 px-6 py-3.5">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
          >
            {result ? "Done" : "Cancel"}
          </button>
          {!result && (
            <button
              type="button"
              disabled={!preview || importing || inspecting}
              onClick={() => void handleConfirmImport()}
              className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 disabled:opacity-50"
            >
              <ArchiveIcon className="h-3.5 w-3.5" />
              <span>{importing ? "Importing..." : "Confirm Import"}</span>
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
