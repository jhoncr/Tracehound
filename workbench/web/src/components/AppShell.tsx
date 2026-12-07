import { useState } from "react";
import { NavLink, Outlet } from "react-router-dom";
import { useWorkbench } from "../context/WorkbenchContext";
import { formatBytes } from "../utils/format";
import { CommandPalette } from "./CommandPalette";
import {
  AlertTriangleIcon,
  ArchiveIcon,
  CloseIcon,
  FolderIcon,
  KeyIcon,
  PlugIcon,
  SearchIcon,
  SettingsIcon,
} from "./Icons";
import { OnboardingModal } from "./OnboardingModal";
import { ZipImportModal } from "./ZipImportModal";

export function AppShell() {
  const {
    catalog,
    searchCapabilities,
    storageHealth,
    llmConnectionState,
    selectedModel,
    bootstrapError,
    refreshBootstrap,
    onboardingOpen,
    openOnboarding,
    closeOnboarding,
    zipImportOpen,
    zipImportInitialFile,
    openZipImport,
    closeZipImport,
    commandPaletteOpen,
    setCommandPaletteOpen,
  } = useWorkbench();

  const [privateBannerDismissed, setPrivateBannerDismissed] = useState(false);
  const [quotaBannerDismissed, setQuotaBannerDismissed] = useState(false);

  const navLinkClass = ({ isActive }: { isActive: boolean }) =>
    `inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
      isActive
        ? "bg-indigo-50 text-indigo-700 ring-1 ring-inset ring-indigo-200/70"
        : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
    }`;

  const brandName = catalog.app.name || "AI Workbench";
  const homePath = searchCapabilities.enabled ? "/search" : "/rooms";

  const statusPill = (() => {
    if (llmConnectionState === "connected") {
      return {
        dotClass: "bg-emerald-500",
        pillClass:
          "border-emerald-200 bg-emerald-50/80 text-emerald-800 hover:bg-emerald-100/80",
        label: selectedModel?.displayName || "LLM Connected",
      };
    }
    if (llmConnectionState === "expired") {
      return {
        dotClass: "bg-rose-500 animate-pulse",
        pillClass: "border-rose-300 bg-rose-50 text-rose-800 hover:bg-rose-100",
        label: "Token Expired — Update",
      };
    }
    if (llmConnectionState === "checking") {
      return {
        dotClass: "bg-indigo-500 animate-pulse",
        pillClass: "border-indigo-200 bg-indigo-50 text-indigo-800",
        label: "Connecting LLM...",
      };
    }
    if (llmConnectionState === "error") {
      return {
        dotClass: "bg-amber-500",
        pillClass: "border-amber-300 bg-amber-50 text-amber-900 hover:bg-amber-100",
        label: "LLM Gateway Issue",
      };
    }
    return {
      dotClass: "bg-slate-400",
      pillClass: "border-slate-200 bg-white text-slate-700 hover:border-indigo-300 hover:bg-indigo-50/50",
      label: "Connect LLM Token",
    };
  })();

  return (
    <div className="flex min-h-screen flex-col bg-slate-50 text-slate-900">
      <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur-sm">
        <div className="mx-auto flex h-14 max-w-[1640px] items-center justify-between gap-3 px-4 sm:px-6">
          <div className="flex items-center gap-5">
            <NavLink to={homePath} className="flex items-center gap-2 text-left">
              <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-indigo-600 text-xs font-bold text-white shadow-sm">
                W
              </div>
              <span className="text-sm font-bold tracking-tight text-slate-900 sm:text-base">
                {brandName}
              </span>
              <span className="hidden rounded-full bg-indigo-50 px-2 py-0.5 text-[10px] font-semibold text-indigo-700 ring-1 ring-inset ring-indigo-200 md:inline-block">
                Local-First
              </span>
            </NavLink>

            <nav className="flex items-center gap-1" aria-label="Primary navigation">
              {searchCapabilities.enabled && (
                <NavLink to="/search" className={navLinkClass}>
                  <SearchIcon className="h-3.5 w-3.5" />
                  <span>Search</span>
                </NavLink>
              )}
              <NavLink to="/rooms" className={navLinkClass}>
                <FolderIcon className="h-3.5 w-3.5" />
                <span>Rooms</span>
              </NavLink>
              <NavLink to="/skills-mcp" className={navLinkClass}>
                <PlugIcon className="h-3.5 w-3.5" />
                <span>Skills &amp; MCP</span>
              </NavLink>
              <NavLink to="/settings" className={navLinkClass}>
                <SettingsIcon className="h-3.5 w-3.5" />
                <span>Settings &amp; Backup</span>
              </NavLink>
            </nav>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setCommandPaletteOpen(true)}
              className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-slate-50/80 px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:border-indigo-300 hover:bg-indigo-50/50 hover:text-indigo-700"
              title="Open Command Palette (Cmd/Ctrl + K)"
              aria-label="Open command palette"
            >
              <SearchIcon className="h-3.5 w-3.5 text-slate-400" />
              <span className="hidden md:inline">Quick Jump...</span>
              <kbd className="rounded border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-500 shadow-2xs">
                ⌘K
              </kbd>
            </button>

            <button
              type="button"
              onClick={() => openZipImport(null)}
              className="hidden items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:border-indigo-300 hover:bg-slate-50 sm:inline-flex"
              title="Import Room or Full Workspace .zip archive"
            >
              <ArchiveIcon className="h-3.5 w-3.5 text-indigo-600" />
              <span>Import .zip</span>
            </button>

            <button
              type="button"
              onClick={openOnboarding}
              className={`inline-flex max-w-[230px] items-center gap-2 rounded-lg border px-2.5 py-1.5 text-xs font-semibold transition ${statusPill.pillClass}`}
              title="Configure personal LLM token and model connection"
            >
              <span className={`h-2 w-2 shrink-0 rounded-full ${statusPill.dotClass}`} />
              <KeyIcon className="h-3.5 w-3.5 shrink-0 opacity-75" />
              <span className="truncate">{statusPill.label}</span>
            </button>
          </div>
        </div>
      </header>

      {/* Non-Blocking Private / Incognito Mode Banner */}
      {storageHealth.isLikelyPrivateMode && !privateBannerDismissed && (
        <div
          role="status"
          className="border-b border-amber-200 bg-amber-50 px-4 py-2 text-xs text-amber-950 sm:px-6"
        >
          <div className="mx-auto flex max-w-[1640px] items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <AlertTriangleIcon className="h-4 w-4 shrink-0 text-amber-600" />
              <span>
                <strong>Private / Incognito browsing detected.</strong> Browser storage will be
                erased when this window closes — use <strong>Export .zip</strong> in Settings or
                Rooms to keep your work.
              </span>
            </div>
            <button
              type="button"
              onClick={() => setPrivateBannerDismissed(true)}
              className="rounded p-1 text-amber-700 hover:bg-amber-100"
              aria-label="Dismiss private mode banner"
            >
              <CloseIcon className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      )}

      {/* Non-Blocking >=70% Storage Quota Warning Banner */}
      {storageHealth.warningAt70Pct && !quotaBannerDismissed && (
        <div
          role="status"
          className="border-b border-rose-200 bg-rose-50 px-4 py-2 text-xs text-rose-900 sm:px-6"
        >
          <div className="mx-auto flex max-w-[1640px] items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-2">
              <AlertTriangleIcon className="h-4 w-4 shrink-0 text-rose-600" />
              <span>
                <strong>Local browser storage is {Math.round(storageHealth.percentUsed)}% full</strong>{" "}
                ({formatBytes(storageHealth.usageBytes)} / {formatBytes(storageHealth.quotaBytes)}).
                Export a workspace backup or sweep unused blobs in{" "}
                <NavLink to="/settings" className="font-semibold underline">
                  Settings &amp; Backup
                </NavLink>
                .
              </span>
            </div>
            <button
              type="button"
              onClick={() => setQuotaBannerDismissed(true)}
              className="rounded p-1 text-rose-700 hover:bg-rose-100"
              aria-label="Dismiss quota warning"
            >
              <CloseIcon className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      )}

      {/* Gateway Connectivity Notice */}
      {bootstrapError && (
        <div className="border-b border-amber-200 bg-amber-50/80 px-4 py-2 text-xs text-amber-900 sm:px-6">
          <div className="mx-auto flex max-w-[1640px] items-center justify-between gap-3">
            <span>{bootstrapError} — Local rooms remain accessible offline.</span>
            <button
              type="button"
              onClick={() => void refreshBootstrap()}
              className="rounded border border-amber-300 bg-white px-2.5 py-0.5 font-semibold text-amber-800 hover:bg-amber-100"
            >
              Retry
            </button>
          </div>
        </div>
      )}

      <main className="flex flex-1 flex-col">
        <Outlet />
      </main>

      <OnboardingModal
        open={onboardingOpen}
        onClose={(dismiss) => void closeOnboarding(dismiss)}
      />

      <ZipImportModal
        open={zipImportOpen}
        initialFile={zipImportInitialFile}
        onClose={closeZipImport}
      />

      <CommandPalette
        open={commandPaletteOpen}
        onClose={() => setCommandPaletteOpen(false)}
      />
    </div>
  );
}
