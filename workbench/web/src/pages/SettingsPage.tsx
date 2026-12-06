import React, { useEffect, useState } from "react";
import {
  AlertTriangleIcon,
  ArchiveIcon,
  CheckIcon,
  CopyIcon,
  DatabaseIcon,
  DownloadIcon,
  ExternalLinkIcon,
  EyeIcon,
  KeyIcon,
  LockIcon,
  RefreshIcon,
  ShieldCheckIcon,
  TrashIcon,
} from "../components/Icons";
import { useWorkbench, type LlmConnectionTestResult } from "../context/WorkbenchContext";
import { isSafeLinkUrl } from "../security/safeMarkdown";
import { exportWorkspaceZip } from "../storage/zipArchive";
import type { TokenPersistenceMode } from "../types/contracts";
import { copyTextToClipboard, downloadBlob } from "../utils/exportCopy";
import { formatBytes, formatDateTime, formatTokenCount } from "../utils/format";

export function SettingsPage() {
  const {
    repo,
    catalog,
    searchCapabilities,
    clientId,
    tabSessionId,
    preferences,
    storageHealth,
    hasLlmToken,
    hasSearchToken,
    llmConnectionState,
    models,
    selectedModelId,
    selectModel,
    testLlmConnection,
    saveLlmToken,
    saveSearchToken,
    clearAllCredentials,
    requestPersistentStorage,
    sweepOrphanBlobs,
    markBackupCompleted,
    openZipImport,
  } = useWorkbench();

  const [llmToken, setLlmToken] = useState("");
  const [showLlmToken, setShowLlmToken] = useState(false);
  const [searchToken, setSearchToken] = useState("");
  const [persistenceMode, setPersistenceMode] = useState<TokenPersistenceMode>(
    preferences.tokenPersistenceMode
  );
  const [ttlDays, setTtlDays] = useState<number>(preferences.tokenTtlDays || 7);

  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testResult, setTestResult] = useState<LlmConnectionTestResult | null>(null);
  const [credNotice, setCredNotice] = useState<string | null>(null);
  const [credError, setCredError] = useState<string | null>(null);

  const [copiedClientId, setCopiedClientId] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [sweeping, setSweeping] = useState(false);
  const [requestingPersist, setRequestingPersist] = useState(false);
  const [storageNotice, setStorageNotice] = useState<string | null>(null);
  const [storageError, setStorageError] = useState<string | null>(null);

  useEffect(() => {
    setPersistenceMode(preferences.tokenPersistenceMode);
    setTtlDays(preferences.tokenTtlDays || catalog.app.default_token_ttl_days || 7);
  }, [preferences.tokenPersistenceMode, preferences.tokenTtlDays, catalog.app.default_token_ttl_days]);

  const portalUrl = catalog.app.token_portal_url;
  const hasPortalLink = Boolean(portalUrl && isSafeLinkUrl(portalUrl));

  async function handleTest() {
    setTesting(true);
    setCredError(null);
    setCredNotice(null);
    try {
      const res = await testLlmConnection(llmToken.trim() || undefined);
      setTestResult(res);
    } finally {
      setTesting(false);
    }
  }

  async function handleSaveTokens(e: React.FormEvent) {
    e.preventDefault();
    setSaving(true);
    setCredError(null);
    setCredNotice(null);
    try {
      const safeTtl = Math.max(1, Math.min(365, Math.round(Number(ttlDays) || 7)));
      if (llmToken.trim()) {
        const res = await saveLlmToken(llmToken.trim(), persistenceMode, safeTtl);
        setTestResult(res);
        if (!res.ok) {
          setCredError(res.diagnostic);
          setSaving(false);
          return;
        }
        setLlmToken("");
        setCredNotice(
          "Personal LLM token updated cleanly — all local rooms, chats, artifacts, and client_id preserved."
        );
      } else {
        setCredNotice("Persistence settings ready. Paste a token above to rotate your key.");
      }

      if (searchCapabilities.requires_user_token && searchToken.trim()) {
        await saveSearchToken(searchToken.trim(), persistenceMode, safeTtl);
        setSearchToken("");
      }
    } catch (err) {
      setCredError(err instanceof Error ? err.message : "Failed to save credentials.");
    } finally {
      setSaving(false);
    }
  }

  async function handleClearAllCredentials() {
    if (
      !window.confirm(
        "Clear all stored LLM, Search, and MCP tokens from this device? Your local rooms, chats, and artifacts will remain untouched."
      )
    ) {
      return;
    }
    await clearAllCredentials();
    setLlmToken("");
    setSearchToken("");
    setTestResult(null);
    setCredNotice("All stored credentials cleared. Local workspace data remains intact.");
  }

  async function handleExportFullWorkspace() {
    setExporting(true);
    setStorageError(null);
    setStorageNotice(null);
    try {
      const blob = await exportWorkspaceZip(repo);
      const stamp = new Date().toISOString().slice(0, 10);
      downloadBlob(blob, `ai-workbench-backup-${stamp}.zip`);
      await markBackupCompleted();
      setStorageNotice("Full workspace .zip backup downloaded (credentials excluded).");
    } catch (err) {
      setStorageError(err instanceof Error ? err.message : "Failed to export workspace backup.");
    } finally {
      setExporting(false);
    }
  }

  async function handleSweepOrphans() {
    setSweeping(true);
    setStorageError(null);
    setStorageNotice(null);
    try {
      const count = await sweepOrphanBlobs();
      setStorageNotice(
        count > 0
          ? `Swept ${count} unreferenced local blob${count === 1 ? "" : "s"}.`
          : "Storage is already clean — zero orphan blobs found."
      );
    } catch (err) {
      setStorageError(err instanceof Error ? err.message : "Failed to sweep orphan blobs.");
    } finally {
      setSweeping(false);
    }
  }

  async function handleRequestPersist() {
    setRequestingPersist(true);
    setStorageNotice(null);
    try {
      const granted = await requestPersistentStorage();
      setStorageNotice(
        granted
          ? "Browser granted persistent local storage."
          : "Browser kept best-effort storage (common on non-bookmarked origins or private windows). Use .zip backups periodically."
      );
    } finally {
      setRequestingPersist(false);
    }
  }

  const pctUsed = Math.min(100, Math.round(storageHealth.percentUsed));
  const meterColor =
    storageHealth.warningAt70Pct || pctUsed >= 70
      ? pctUsed >= 85
        ? "bg-rose-500"
        : "bg-amber-500"
      : "bg-indigo-600";

  return (
    <div className="mx-auto w-full max-w-5xl flex-1 space-y-6 px-4 py-6 sm:px-6">
      <div>
        <h1 className="text-xl font-bold tracking-tight text-slate-900">
          Settings, Credentials &amp; Local Backup
        </h1>
        <p className="mt-0.5 text-sm text-slate-600">
          Rotate personal API tokens without losing workspace state, inspect browser storage health,
          and export or restore unified `.zip` backups.
        </p>
      </div>

      {/* SECTION 1: Personal Credentials & Token Rotation */}
      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-sm">
        <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
              <KeyIcon className="h-4 w-4" />
            </div>
            <div>
              <h2 className="text-sm font-bold text-slate-900">Personal API Credentials</h2>
              <p className="text-xs text-slate-500">
                Decoupled from <code className="font-mono">client_id</code> — rotating tokens never
                resets rooms, chats, or artifacts.
              </p>
            </div>
          </div>

          <span
            className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-semibold ${
              llmConnectionState === "connected"
                ? "bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200"
                : llmConnectionState === "expired"
                ? "bg-rose-50 text-rose-700 ring-1 ring-rose-200"
                : "bg-slate-100 text-slate-600 ring-1 ring-slate-200"
            }`}
          >
            <span
              className={`h-2 w-2 rounded-full ${
                llmConnectionState === "connected"
                  ? "bg-emerald-500"
                  : llmConnectionState === "expired"
                  ? "bg-rose-500"
                  : "bg-slate-400"
              }`}
            />
            {llmConnectionState === "connected"
              ? "LLM Token Active"
              : llmConnectionState === "expired"
              ? "Token Expired"
              : hasLlmToken
              ? "Token Stored"
              : "No LLM Token Set"}
          </span>
        </div>

        <form onSubmit={(e) => void handleSaveTokens(e)} className="space-y-4">
          <div>
            <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
              <label htmlFor="settings-llm-token" className="text-xs font-semibold text-slate-700">
                Personal On-Prem LLM API Token
              </label>
              {hasPortalLink && (
                <a
                  href={portalUrl}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="inline-flex items-center gap-1 text-xs font-semibold text-indigo-600 hover:text-indigo-800"
                >
                  <span>{catalog.app.token_portal_label || "Get your personal API token"} &rarr;</span>
                  <ExternalLinkIcon className="h-3 w-3" />
                </a>
              )}
            </div>
            <div className="flex flex-wrap gap-2">
              <div className="relative min-w-[240px] flex-1">
                <input
                  id="settings-llm-token"
                  type={showLlmToken ? "text" : "password"}
                  value={llmToken}
                  onChange={(e) => setLlmToken(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={
                    hasLlmToken
                      ? "Paste a new personal token to rotate..."
                      : "Paste your personal on-prem LLM API token..."
                  }
                  className="w-full rounded-xl border border-slate-300 bg-white py-2 pl-3 pr-9 font-mono text-xs text-slate-900 placeholder:font-sans focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                />
                <button
                  type="button"
                  onClick={() => setShowLlmToken((v) => !v)}
                  aria-label={showLlmToken ? "Hide token" : "Show token"}
                  className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded p-1 text-slate-400 hover:text-slate-700"
                >
                  <EyeIcon className="h-3.5 w-3.5" />
                </button>
              </div>
              <button
                type="button"
                disabled={testing || (!llmToken.trim() && !hasLlmToken)}
                onClick={() => void handleTest()}
                className="rounded-xl border border-indigo-200 bg-indigo-50 px-3.5 py-2 text-xs font-semibold text-indigo-700 hover:bg-indigo-100 disabled:opacity-50"
              >
                {testing ? "Testing..." : "Test Connection"}
              </button>
            </div>
          </div>

          {searchCapabilities.requires_user_token && (
            <div>
              <label
                htmlFor="settings-search-token"
                className="mb-1 block text-xs font-semibold text-slate-700"
              >
                {searchCapabilities.display_name} User Token{" "}
                {hasSearchToken ? "(Saved)" : "(Optional)"}
              </label>
              <input
                id="settings-search-token"
                type="password"
                value={searchToken}
                onChange={(e) => setSearchToken(e.target.value)}
                autoComplete="off"
                placeholder="Paste personal search bearer token..."
                className="w-full rounded-xl border border-slate-300 bg-white px-3 py-2 font-mono text-xs focus:border-indigo-500 focus:outline-none"
              />
            </div>
          )}

          {/* Persistence Mode & TTL */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label
              className={`flex cursor-pointer items-start gap-2.5 rounded-xl border p-3 text-xs ${
                persistenceMode === "session"
                  ? "border-indigo-500 bg-indigo-50/60 ring-1 ring-indigo-300"
                  : "border-slate-200 hover:bg-slate-50"
              }`}
            >
              <input
                type="radio"
                name="settings-persistence"
                value="session"
                checked={persistenceMode === "session"}
                onChange={() => setPersistenceMode("session")}
                className="mt-0.5 text-indigo-600 focus:ring-indigo-500"
              />
              <span>
                <span className="font-semibold text-slate-900">Session Only</span>
                <span className="mt-0.5 block text-[11px] text-slate-500">
                  Cleared when all Workbench tabs close; synced across open tabs.
                </span>
              </span>
            </label>

            <label
              className={`flex cursor-pointer items-start gap-2.5 rounded-xl border p-3 text-xs ${
                persistenceMode === "device"
                  ? "border-indigo-500 bg-indigo-50/60 ring-1 ring-indigo-300"
                  : "border-slate-200 hover:bg-slate-50"
              }`}
            >
              <input
                type="radio"
                name="settings-persistence"
                value="device"
                checked={persistenceMode === "device"}
                onChange={() => setPersistenceMode("device")}
                className="mt-0.5 text-indigo-600 focus:ring-indigo-500"
              />
              <span className="flex-1">
                <span className="font-semibold text-slate-900">Remember on This Device</span>
                <span className="mt-0.5 block text-[11px] text-slate-500">
                  Isolated IndexedDB credential store with automatic expiry.
                </span>
                {persistenceMode === "device" && (
                  <span className="mt-2 inline-flex items-center gap-1.5 text-[11px] text-slate-700">
                    <LockIcon className="h-3 w-3 text-slate-400" />
                    <span>TTL:</span>
                    <input
                      type="number"
                      min={1}
                      max={365}
                      value={ttlDays}
                      onChange={(e) => setTtlDays(Number(e.target.value))}
                      className="w-14 rounded border border-slate-300 bg-white px-1.5 py-0.5 text-center font-mono text-xs"
                    />
                    <span>days</span>
                  </span>
                )}
              </span>
            </label>
          </div>

          {/* Default Active Model Selector */}
          {models.length > 0 && (
            <div className="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5">
              <label
                htmlFor="settings-default-model"
                className="mb-1.5 block text-xs font-semibold text-slate-700"
              >
                Default Active LLM Model
              </label>
              <select
                id="settings-default-model"
                value={selectedModelId || ""}
                onChange={(e) => void selectModel(e.target.value)}
                className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-900 focus:border-indigo-500 focus:outline-none"
              >
                {models.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.displayName} ({formatTokenCount(m.contextWindow)} ctx
                    {m.supportsTools ? ", Tools" : ", RAG-only"}
                    {m.supportsVision ? ", Vision" : ""}
                    {m.supportsReasoning ? ", Reasoning" : ""})
                  </option>
                ))}
              </select>
            </div>
          )}

          {testResult && (
            <div
              className={`rounded-xl border px-3.5 py-2.5 text-xs ${
                testResult.ok
                  ? "border-emerald-200 bg-emerald-50 text-emerald-900"
                  : "border-rose-200 bg-rose-50 text-rose-800"
              }`}
            >
              {testResult.diagnostic}
            </div>
          )}
          {credError && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-700">
              {credError}
            </div>
          )}
          {credNotice && (
            <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-3.5 py-2.5 text-xs text-emerald-800">
              {credNotice}
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-4">
            <button
              type="button"
              onClick={() => void handleClearAllCredentials()}
              className="inline-flex items-center gap-1.5 rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-100"
            >
              <TrashIcon className="h-3.5 w-3.5" />
              <span>Clear All Credentials</span>
            </button>

            <button
              type="submit"
              disabled={saving}
              className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 disabled:opacity-50"
            >
              <CheckIcon className="h-3.5 w-3.5" />
              <span>{saving ? "Saving..." : "Save Token Settings"}</span>
            </button>
          </div>
        </form>
      </section>

      {/* SECTION 2: Storage Health, Identity & Unified .zip Backup */}
      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-sm">
        <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-slate-100 text-slate-700">
              <DatabaseIcon className="h-4 w-4" />
            </div>
            <div>
              <h2 className="text-sm font-bold text-slate-900">
                Local Browser Storage &amp; Unified `.zip` Backup
              </h2>
              <p className="text-xs text-slate-500">
                Zero Workbench server databases — back up or transfer your entire workspace anytime.
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
            <span
              className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-semibold ${
                storageHealth.persisted
                  ? "bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200"
                  : "bg-amber-50 text-amber-800 ring-1 ring-amber-200"
              }`}
            >
              <ShieldCheckIcon className="h-3 w-3" />
              <span>{storageHealth.persisted ? "Storage Persisted" : "Best-Effort Storage"}</span>
            </span>
            <span className="rounded-full bg-slate-100 px-2.5 py-0.5 font-mono font-medium text-slate-600">
              {storageHealth.storageBackend === "opfs" ? "OPFS Binary Store" : "IndexedDB Fallback"}
            </span>
            {storageHealth.isLikelyPrivateMode && (
              <span className="inline-flex items-center gap-1 rounded-full bg-rose-100 px-2.5 py-0.5 font-semibold text-rose-800">
                <AlertTriangleIcon className="h-3 w-3" />
                Private / Incognito Mode
              </span>
            )}
          </div>
        </div>

        {/* Client UUID & Tab Session */}
        <div className="mb-4 grid grid-cols-1 gap-3 rounded-xl border border-slate-200 bg-slate-50/80 p-3.5 text-xs sm:grid-cols-2">
          <div>
            <p className="text-[10px] font-bold uppercase tracking-wide text-slate-400">
              Persistent Client UUID (client_id)
            </p>
            <div className="mt-1 flex items-center gap-2">
              <code className="truncate font-mono text-xs text-slate-800">
                {clientId || "Initializing..."}
              </code>
              {clientId && (
                <button
                  type="button"
                  onClick={async () => {
                    const ok = await copyTextToClipboard(clientId);
                    if (ok) {
                      setCopiedClientId(true);
                      window.setTimeout(() => setCopiedClientId(false), 1800);
                    }
                  }}
                  className="inline-flex shrink-0 items-center gap-1 rounded border border-slate-200 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-600 hover:text-indigo-700"
                >
                  {copiedClientId ? (
                    <>
                      <CheckIcon className="h-3 w-3 text-emerald-600" />
                      <span>Copied</span>
                    </>
                  ) : (
                    <>
                      <CopyIcon className="h-3 w-3" />
                      <span>Copy</span>
                    </>
                  )}
                </button>
              )}
            </div>
          </div>
          <div>
            <p className="text-[10px] font-bold uppercase tracking-wide text-slate-400">
              Last Backup &amp; Active Tab Session
            </p>
            <p className="mt-1 text-slate-700">
              Last export:{" "}
              <strong>
                {preferences.lastBackupAt ? formatDateTime(preferences.lastBackupAt) : "Never"}
              </strong>
            </p>
            <p className="truncate font-mono text-[10px] text-slate-400">tab:{tabSessionId}</p>
          </div>
        </div>

        {/* Storage Quota Meter */}
        <div className="mb-5 rounded-xl border border-slate-200 bg-white p-4">
          <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-xs">
            <span className="font-semibold text-slate-800">Browser Storage Quota Meter</span>
            <span className="font-mono text-slate-600">
              {formatBytes(storageHealth.usageBytes)} /{" "}
              {storageHealth.quotaBytes > 0 ? formatBytes(storageHealth.quotaBytes) : "Unknown"} (
              {pctUsed}%)
            </span>
          </div>
          <div className="h-2.5 w-full overflow-hidden rounded-full bg-slate-100">
            <div
              className={`h-full rounded-full transition-all ${meterColor}`}
              style={{ width: `${Math.max(pctUsed, 2)}%` }}
            />
          </div>
          {storageHealth.warningAt70Pct && (
            <p className="mt-2 flex items-center gap-1.5 text-xs font-medium text-amber-800">
              <AlertTriangleIcon className="h-3.5 w-3.5 text-amber-600" />
              <span>
                Storage usage exceeds 70% of browser quota. Export a `.zip` backup and sweep orphan
                blobs or remove unneeded large artifacts.
              </span>
            </p>
          )}
          {!storageHealth.persisted && (
            <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-500">
              <span>
                Requesting persistent storage prevents the browser from auto-evicting local data
                under disk pressure.
              </span>
              <button
                type="button"
                disabled={requestingPersist}
                onClick={() => void handleRequestPersist()}
                className="rounded-md border border-slate-300 bg-white px-2.5 py-1 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
              >
                {requestingPersist ? "Requesting..." : "Request Persistent Storage"}
              </button>
            </div>
          )}
        </div>

        {storageError && (
          <div className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-700">
            {storageError}
          </div>
        )}
        {storageNotice && (
          <div className="mb-4 rounded-xl border border-emerald-200 bg-emerald-50 px-3.5 py-2.5 text-xs text-emerald-800">
            {storageNotice}
          </div>
        )}

        {/* Action Buttons */}
        <div className="flex flex-wrap items-center gap-2.5">
          <button
            type="button"
            disabled={exporting}
            onClick={() => void handleExportFullWorkspace()}
            className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2.5 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700 disabled:opacity-50"
          >
            <DownloadIcon className="h-4 w-4" />
            <span>{exporting ? "Building Backup .zip..." : "Export Full Workspace .zip"}</span>
          </button>

          <button
            type="button"
            onClick={() => openZipImport(null)}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-300 bg-white px-4 py-2.5 text-xs font-semibold text-slate-700 shadow-sm transition hover:border-indigo-300 hover:bg-slate-50"
          >
            <ArchiveIcon className="h-4 w-4 text-indigo-600" />
            <span>Import .zip</span>
          </button>

          <button
            type="button"
            disabled={sweeping}
            onClick={() => void handleSweepOrphans()}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-slate-50 px-4 py-2.5 text-xs font-semibold text-slate-700 transition hover:bg-slate-100 disabled:opacity-50"
          >
            <RefreshIcon className="h-4 w-4 text-slate-500" />
            <span>{sweeping ? "Sweeping..." : "Sweep Orphan Blobs"}</span>
          </button>
        </div>
      </section>
    </div>
  );
}
