import React, { useEffect, useState } from "react";
import { useWorkbench, type LlmConnectionTestResult } from "../context/WorkbenchContext";
import { isSafeLinkUrl } from "../security/safeMarkdown";
import type { TokenPersistenceMode } from "../types/contracts";
import {
  AlertTriangleIcon,
  CheckIcon,
  CloseIcon,
  ExternalLinkIcon,
  EyeIcon,
  KeyIcon,
  LockIcon,
  ShieldCheckIcon,
} from "./Icons";

interface OnboardingModalProps {
  open: boolean;
  onClose: (dismiss?: boolean) => void;
  onTokenSaved?: () => void;
}

export function OnboardingModal({ open, onClose, onTokenSaved }: OnboardingModalProps) {
  const {
    catalog,
    searchCapabilities,
    preferences,
    hasLlmToken,
    llmConnectionState,
    testLlmConnection,
    saveLlmToken,
    saveSearchToken,
    selectModel,
  } = useWorkbench();

  const [llmToken, setLlmToken] = useState("");
  const [showLlmToken, setShowLlmToken] = useState(false);
  const [searchToken, setSearchToken] = useState("");
  const [persistenceMode, setPersistenceMode] = useState<TokenPersistenceMode>(
    preferences.tokenPersistenceMode || "session"
  );
  const [ttlDays, setTtlDays] = useState<number>(
    preferences.tokenTtlDays || catalog.app.default_token_ttl_days || 7
  );

  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testResult, setTestResult] = useState<LlmConnectionTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setPersistenceMode(preferences.tokenPersistenceMode || "session");
    setTtlDays(preferences.tokenTtlDays || catalog.app.default_token_ttl_days || 7);
    setTestResult(null);
    setError(null);
    setLlmToken("");
    setSearchToken("");
    setShowLlmToken(false);
  }, [open, preferences.tokenPersistenceMode, preferences.tokenTtlDays, catalog.app.default_token_ttl_days]);

  if (!open) return null;

  const portalUrl = catalog.app.token_portal_url;
  const hasPortalLink = Boolean(portalUrl && isSafeLinkUrl(portalUrl));

  async function handleTestConnection() {
    const trimmed = llmToken.trim();
    if (!trimmed && !hasLlmToken) {
      setError("Paste your personal LLM API token first to test the connection.");
      return;
    }
    setTesting(true);
    setError(null);
    setTestResult(null);
    try {
      const res = await testLlmConnection(trimmed || undefined);
      setTestResult(res);
      if (res.ok && res.recommendedModelId) {
        await selectModel(res.recommendedModelId);
      }
    } finally {
      setTesting(false);
    }
  }

  async function handleSave(e: React.FormEvent) {
    e.preventDefault();
    const trimmedLlm = llmToken.trim();
    if (!trimmedLlm && !hasLlmToken) {
      setError("Enter your personal LLM API token, or click Skip to use Search first.");
      return;
    }

    setSaving(true);
    setError(null);
    try {
      const safeTtl = Math.max(1, Math.min(365, Math.round(Number(ttlDays) || 7)));
      if (trimmedLlm) {
        const res = await saveLlmToken(trimmedLlm, persistenceMode, safeTtl);
        setTestResult(res);
        if (!res.ok) {
          setError(res.diagnostic);
          setSaving(false);
          return;
        }
        if (res.recommendedModelId) {
          await selectModel(res.recommendedModelId);
        }
      }

      if (searchCapabilities.requires_user_token && searchToken.trim()) {
        await saveSearchToken(searchToken.trim(), persistenceMode, safeTtl);
      }

      onTokenSaved?.();
      onClose(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save credentials.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-labelledby="onboarding-modal-title"
      onClick={() => onClose(false)}
    >
      <div
        className="w-full max-w-xl overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-3 border-b border-slate-200 bg-slate-50/80 px-6 py-4">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-indigo-600 text-white shadow-sm">
              <KeyIcon className="h-4 w-4" />
            </div>
            <div>
              <h2 id="onboarding-modal-title" className="text-base font-bold text-slate-900">
                {llmConnectionState === "expired"
                  ? "Rotate Personal LLM Token"
                  : `Connect ${catalog.app.name}`}
              </h2>
              <p className="text-xs text-slate-600">
                Day-1 single-credential setup. Rotating your token never resets local rooms or chats.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => onClose(false)}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-200/60 hover:text-slate-700"
            aria-label="Close setup modal"
          >
            <CloseIcon className="h-4 w-4" />
          </button>
        </div>

        <form onSubmit={(e) => void handleSave(e)} className="space-y-4 p-6">
          {/* Personal On-Prem LLM Token */}
          <div>
            <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
              <label
                htmlFor="onboarding-llm-token"
                className="text-xs font-semibold text-slate-800"
              >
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

            <div className="flex gap-2">
              <div className="relative flex-1">
                <input
                  id="onboarding-llm-token"
                  type={showLlmToken ? "text" : "password"}
                  value={llmToken}
                  onChange={(e) => setLlmToken(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={
                    hasLlmToken
                      ? "Paste a new token to rotate (leave blank to test current token)"
                      : "sk-... (your personal corporate LLM key)"
                  }
                  className="w-full rounded-xl border border-slate-300 bg-white py-2 pl-3 pr-9 font-mono text-xs text-slate-900 placeholder:font-sans placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                />
                <button
                  type="button"
                  onClick={() => setShowLlmToken((v) => !v)}
                  aria-label={showLlmToken ? "Hide API token" : "Reveal API token"}
                  className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded p-1 text-slate-400 hover:text-slate-700"
                >
                  <EyeIcon className="h-3.5 w-3.5" />
                </button>
              </div>

              <button
                type="button"
                disabled={testing}
                onClick={() => void handleTestConnection()}
                className="shrink-0 rounded-xl border border-indigo-200 bg-indigo-50 px-3.5 py-2 text-xs font-semibold text-indigo-700 transition hover:bg-indigo-100 disabled:opacity-50"
              >
                {testing ? "Testing..." : "Test Connection"}
              </button>
            </div>
          </div>

          {/* Test Connection Diagnostic Feedback */}
          {testResult && (
            <div
              role="status"
              className={`flex items-start gap-2.5 rounded-xl border px-3.5 py-2.5 text-xs ${
                testResult.ok
                  ? "border-emerald-200 bg-emerald-50 text-emerald-900"
                  : "border-rose-200 bg-rose-50 text-rose-800"
              }`}
            >
              {testResult.ok ? (
                <CheckIcon className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
              ) : (
                <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0 text-rose-600" />
              )}
              <div className="space-y-0.5">
                <p className="font-semibold">
                  {testResult.ok ? "LLM Gateway Connected" : "Connection Diagnostic"}
                </p>
                <p>{testResult.diagnostic}</p>
              </div>
            </div>
          )}

          {/* Optional Search Token (ONLY rendered when backend requires a user token) */}
          {searchCapabilities.requires_user_token && (
            <div>
              <label
                htmlFor="onboarding-search-token"
                className="mb-1 block text-xs font-semibold text-slate-800"
              >
                {searchCapabilities.display_name} User Token
              </label>
              <input
                id="onboarding-search-token"
                type="password"
                value={searchToken}
                onChange={(e) => setSearchToken(e.target.value)}
                autoComplete="off"
                spellCheck={false}
                placeholder="Optional bearer token for enterprise search"
                className="w-full rounded-xl border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 placeholder:font-sans placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
              />
            </div>
          )}

          {/* Persistence Mode Toggle */}
          <div>
            <p className="mb-1.5 text-xs font-semibold text-slate-800">Token Persistence</p>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <label
                className={`flex cursor-pointer flex-col rounded-xl border p-3 text-xs transition ${
                  persistenceMode === "session"
                    ? "border-indigo-500 bg-indigo-50/70 ring-1 ring-indigo-300"
                    : "border-slate-200 hover:bg-slate-50"
                }`}
              >
                <span className="flex items-center gap-2 font-semibold text-slate-900">
                  <input
                    type="radio"
                    name="token-persistence"
                    value="session"
                    checked={persistenceMode === "session"}
                    onChange={() => setPersistenceMode("session")}
                    className="text-indigo-600 focus:ring-indigo-500"
                  />
                  <span>Session Only (Default)</span>
                </span>
                <span className="mt-1 text-[11px] leading-relaxed text-slate-600">
                  Synced across open tabs, wiped automatically when all Workbench tabs close.
                </span>
              </label>

              <label
                className={`flex cursor-pointer flex-col rounded-xl border p-3 text-xs transition ${
                  persistenceMode === "device"
                    ? "border-indigo-500 bg-indigo-50/70 ring-1 ring-indigo-300"
                    : "border-slate-200 hover:bg-slate-50"
                }`}
              >
                <span className="flex items-center gap-2 font-semibold text-slate-900">
                  <input
                    type="radio"
                    name="token-persistence"
                    value="device"
                    checked={persistenceMode === "device"}
                    onChange={() => setPersistenceMode("device")}
                    className="text-indigo-600 focus:ring-indigo-500"
                  />
                  <span>Remember on This Device</span>
                </span>
                <span className="mt-1 text-[11px] leading-relaxed text-slate-600">
                  Stored in isolated local device store with automatic expiry. Never exported in `.zip`.
                </span>
              </label>
            </div>

            {persistenceMode === "device" && (
              <div className="mt-2.5 flex items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs">
                <LockIcon className="h-3.5 w-3.5 text-slate-500" />
                <label htmlFor="onboarding-ttl-days" className="font-medium text-slate-700">
                  Auto-expire after
                </label>
                <input
                  id="onboarding-ttl-days"
                  type="number"
                  min={1}
                  max={365}
                  value={ttlDays}
                  onChange={(e) => setTtlDays(Number(e.target.value))}
                  className="w-16 rounded-md border border-slate-300 bg-white px-2 py-1 text-center font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
                <span className="text-slate-600">days</span>
              </div>
            )}
          </div>

          <div className="flex items-start gap-2 rounded-xl border border-slate-200 bg-slate-50/80 px-3.5 py-2.5 text-[11px] text-slate-600">
            <ShieldCheckIcon className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
            <span>
              Your token stays strictly on this device and is forwarded in memory by{" "}
              <code className="font-mono text-slate-800">workbench-gateway</code> with zero server
              logging. Pyodide sandboxes and HTML previews run in opaque null-origin iframes with no
              storage access.
            </span>
          </div>

          {error && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-700">
              {error}
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-4">
            <button
              type="button"
              onClick={() => onClose(true)}
              className="rounded-lg px-3 py-2 text-xs font-medium text-slate-600 hover:bg-slate-100 hover:text-slate-900"
            >
              {searchCapabilities.enabled
                ? "Dismiss — Use Search without LLM token"
                : "Dismiss for now"}
            </button>

            <button
              type="submit"
              disabled={saving || (!llmToken.trim() && !hasLlmToken)}
              className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700 disabled:opacity-50"
            >
              <CheckIcon className="h-3.5 w-3.5" />
              <span>{saving ? "Verifying & Saving..." : "Save Token & Continue"}</span>
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
