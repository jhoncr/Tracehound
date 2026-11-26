import React, { useCallback, useEffect, useState } from "react";
import {
  ApiError,
  fetchDlq,
  fetchModelsHealth,
  fetchSources,
  retryDlq,
  triggerSourceSync,
} from "../api";
import type {
  DLQItem,
  ModelHealthStatus,
  ModelsHealthResponse,
  SourcesResponse,
} from "../types";
import { formatDateTime, formatRelativeTime, formatSourceLabel } from "../utils";
import {
  ActivityIcon,
  AlertTriangleIcon,
  DatabaseIcon,
  LockIcon,
  RefreshIcon,
  ServerIcon,
} from "./Icons";

interface AdminViewProps {
  sourcesData: SourcesResponse | null;
  onSourcesUpdated: (data: SourcesResponse) => void;
  onRequestAuth: (reason?: string) => void;
}

function StatusBadge({ status }: { status: string }) {
  const normalized = status.toLowerCase();
  let cls = "bg-slate-100 text-slate-700 ring-slate-200";
  if (normalized === "success" || normalized === "completed" || normalized === "ok") {
    cls = "bg-emerald-50 text-emerald-700 ring-emerald-200";
  } else if (normalized === "running" || normalized === "pending" || normalized === "queued") {
    cls = "bg-sky-50 text-sky-700 ring-sky-200";
  } else if (normalized === "failed" || normalized === "error") {
    cls = "bg-rose-50 text-rose-700 ring-rose-200";
  }
  return (
    <span
      className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-[11px] font-semibold ring-1 ring-inset ${cls}`}
    >
      {status || "unknown"}
    </span>
  );
}

function ModelHealthCard({
  role,
  status,
  disabledLabel,
}: {
  role: string;
  status: ModelHealthStatus | null;
  disabledLabel?: string;
}) {
  if (!status) {
    return (
      <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-4">
        <div className="flex items-center justify-between">
          <span className="text-xs font-semibold uppercase tracking-wide text-slate-500">
            {role}
          </span>
          <span className="rounded-full bg-slate-200/80 px-2 py-0.5 text-[11px] font-medium text-slate-600">
            {disabledLabel ?? "Disabled"}
          </span>
        </div>
        <p className="mt-2 text-xs text-slate-500">Not enabled in current model configuration.</p>
      </div>
    );
  }

  return (
    <div
      className={`rounded-xl border p-4 ${
        status.ok
          ? "border-emerald-200 bg-emerald-50/30"
          : "border-rose-200 bg-rose-50/40"
      }`}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-semibold uppercase tracking-wide text-slate-700">
          {role}
        </span>
        <span
          className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-semibold ${
            status.ok
              ? "bg-emerald-100 text-emerald-800"
              : "bg-rose-100 text-rose-800"
          }`}
        >
          <span
            className={`h-1.5 w-1.5 rounded-full ${
              status.ok ? "bg-emerald-600" : "bg-rose-600"
            }`}
          />
          {status.ok ? "Healthy" : "Unhealthy"}
        </span>
      </div>

      <dl className="mt-3 space-y-1.5 text-xs">
        <div className="flex items-center justify-between gap-2">
          <dt className="text-slate-500">Model</dt>
          <dd className="truncate font-mono font-medium text-slate-900" title={status.model}>
            {status.model}
          </dd>
        </div>
        <div className="flex items-center justify-between gap-2">
          <dt className="text-slate-500">Provider</dt>
          <dd className="font-mono text-slate-700">{status.provider}</dd>
        </div>
        <div className="flex items-center justify-between gap-2">
          <dt className="text-slate-500">Endpoint</dt>
          <dd
            className="truncate max-w-[210px] font-mono text-[11px] text-slate-700"
            title={status.endpoint}
          >
            {status.endpoint || "—"}
          </dd>
        </div>
        <div className="flex items-center justify-between gap-2">
          <dt className="text-slate-500">Latency</dt>
          <dd className="font-mono text-slate-700">
            {typeof status.latency_ms === "number" ? `${status.latency_ms.toFixed(1)} ms` : "—"}
          </dd>
        </div>
        {status.model_found !== null && (
          <div className="flex items-center justify-between gap-2">
            <dt className="text-slate-500">Model Advertised</dt>
            <dd
              className={`font-medium ${
                status.model_found ? "text-emerald-700" : "text-amber-700"
              }`}
            >
              {status.model_found ? "Yes" : "Not found in /models"}
            </dd>
          </div>
        )}
      </dl>

      {status.detail && (
        <p className="mt-2.5 rounded-md bg-white/80 px-2.5 py-1.5 font-mono text-[11px] text-slate-600 ring-1 ring-slate-200/70">
          {status.detail}
        </p>
      )}
    </div>
  );
}

export function AdminView({
  sourcesData,
  onSourcesUpdated,
  onRequestAuth,
}: AdminViewProps) {
  const [refreshingSources, setRefreshingSources] = useState(false);
  const [sourcesError, setSourcesError] = useState<string | null>(null);

  const [modelsHealth, setModelsHealth] = useState<ModelsHealthResponse | null>(null);
  const [checkingHealth, setCheckingHealth] = useState(false);
  const [healthError, setHealthError] = useState<string | null>(null);

  const [dlqItems, setDlqItems] = useState<DLQItem[]>([]);
  const [dlqCollection, setDlqCollection] = useState<string>("");
  const [dlqSourceFilter, setDlqSourceFilter] = useState<string>("");
  const [loadingDlq, setLoadingDlq] = useState(false);
  const [dlqError, setDlqError] = useState<string | null>(null);
  const [adminAuthNeeded, setAdminAuthNeeded] = useState(false);

  const [syncingSource, setSyncingSource] = useState<string | null>(null);
  const [retryingKey, setRetryingKey] = useState<string | null>(null);
  const [banner, setBanner] = useState<{ kind: "success" | "error"; text: string } | null>(null);

  const loadSources = useCallback(async () => {
    setRefreshingSources(true);
    setSourcesError(null);
    try {
      const data = await fetchSources();
      onSourcesUpdated(data);
    } catch (err) {
      setSourcesError(err instanceof Error ? err.message : "Failed to fetch sources.");
    } finally {
      setRefreshingSources(false);
    }
  }, [onSourcesUpdated]);

  const loadDlq = useCallback(async (sourceFilter?: string) => {
    setLoadingDlq(true);
    setDlqError(null);
    try {
      const res = await fetchDlq(sourceFilter || undefined);
      setDlqItems(res.items ?? []);
      setDlqCollection(res.collection ?? "");
      setAdminAuthNeeded(false);
    } catch (err) {
      if (err instanceof ApiError && err.isAuthError) {
        setAdminAuthNeeded(true);
      }
      setDlqError(err instanceof Error ? err.message : "Failed to load DLQ entries.");
    } finally {
      setLoadingDlq(false);
    }
  }, []);

  useEffect(() => {
    void loadSources();
    void loadDlq(dlqSourceFilter);
  }, [loadSources, loadDlq, dlqSourceFilter]);

  async function handleCheckModelsHealth() {
    setCheckingHealth(true);
    setHealthError(null);
    try {
      const res = await fetchModelsHealth();
      setModelsHealth(res);
      setAdminAuthNeeded(false);
    } catch (err) {
      if (err instanceof ApiError && err.isAuthError) {
        setAdminAuthNeeded(true);
      }
      setHealthError(err instanceof Error ? err.message : "Model health check failed.");
    } finally {
      setCheckingHealth(false);
    }
  }

  async function handleTriggerSync(sourceName: string) {
    setSyncingSource(sourceName);
    setBanner(null);
    try {
      await triggerSourceSync(sourceName, false);
      setBanner({
        kind: "success",
        text: `Incremental sync queued for "${sourceName}". The worker will process it shortly.`,
      });
      setAdminAuthNeeded(false);
      await loadSources();
    } catch (err) {
      if (err instanceof ApiError && err.isAuthError) {
        setAdminAuthNeeded(true);
      }
      setBanner({
        kind: "error",
        text: err instanceof Error ? err.message : `Failed to trigger sync for ${sourceName}.`,
      });
    } finally {
      setSyncingSource(null);
    }
  }

  async function handleRetryAllDlq() {
    setRetryingKey("__all__");
    setBanner(null);
    try {
      const res = await retryDlq(dlqSourceFilter ? { source: dlqSourceFilter } : {});
      setBanner({
        kind: "success",
        text: `Scheduled ${res.retried} DLQ item${res.retried === 1 ? "" : "s"} for immediate retry.`,
      });
      await Promise.all([loadDlq(dlqSourceFilter), loadSources()]);
    } catch (err) {
      if (err instanceof ApiError && err.isAuthError) {
        setAdminAuthNeeded(true);
      }
      setBanner({
        kind: "error",
        text: err instanceof Error ? err.message : "Failed to retry DLQ items.",
      });
    } finally {
      setRetryingKey(null);
    }
  }

  async function handleRetrySingleDlq(item: DLQItem) {
    const key = `${item.source_name}:${item.parent_doc_id}`;
    setRetryingKey(key);
    setBanner(null);
    try {
      const res = await retryDlq({
        source: item.source_name,
        parent_doc_ids: [item.parent_doc_id],
      });
      setBanner({
        kind: "success",
        text: `Queued retry for ${item.parent_doc_id} (${res.retried} updated).`,
      });
      await Promise.all([loadDlq(dlqSourceFilter), loadSources()]);
    } catch (err) {
      if (err instanceof ApiError && err.isAuthError) {
        setAdminAuthNeeded(true);
      }
      setBanner({
        kind: "error",
        text: err instanceof Error ? err.message : `Failed to retry ${item.parent_doc_id}.`,
      });
    } finally {
      setRetryingKey(null);
    }
  }

  const sources = sourcesData?.sources ?? [];
  const totalDocs = sources.reduce((acc, s) => acc + (s.doc_count ?? 0), 0);
  const totalChunks = sources.reduce((acc, s) => acc + (s.chunk_count ?? 0), 0);
  const totalDlq = sources.reduce((acc, s) => acc + (s.dlq_count ?? 0), 0);

  return (
    <div className="space-y-6">
      {/* Header row */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-bold tracking-tight text-slate-900">
            Operations &amp; Cluster Status
          </h1>
          <p className="text-xs text-slate-500">
            Monitor active Qdrant collections, on-prem vLLM endpoints, connector syncs, and dead-letter queue retries.
          </p>
        </div>
        <button
          type="button"
          onClick={() => {
            void loadSources();
            void loadDlq(dlqSourceFilter);
          }}
          disabled={refreshingSources || loadingDlq}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 shadow-sm transition hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshIcon className={`w-3.5 h-3.5 ${refreshingSources ? "animate-spin" : ""}`} />
          <span>Refresh Status</span>
        </button>
      </div>

      {adminAuthNeeded && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900">
          <div className="flex items-center gap-2">
            <LockIcon className="w-4 h-4 shrink-0 text-amber-600" />
            <span>
              Admin API operations (vLLM health probe, manual sync, DLQ inspection/retry) require an admin Bearer token or OIDC admin group.
            </span>
          </div>
          <button
            type="button"
            onClick={() =>
              onRequestAuth("Enter an admin API key or OIDC JWT to access Admin operations.")
            }
            className="rounded-lg bg-amber-600 px-3 py-1.5 font-semibold text-white transition hover:bg-amber-700"
          >
            Sign In as Admin
          </button>
        </div>
      )}

      {banner && (
        <div
          className={`rounded-xl border px-4 py-3 text-xs font-medium ${
            banner.kind === "success"
              ? "border-emerald-200 bg-emerald-50 text-emerald-800"
              : "border-rose-200 bg-rose-50 text-rose-800"
          }`}
        >
          {banner.text}
        </div>
      )}

      {/* System Overview Cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <div className="flex items-center gap-2 text-xs font-medium text-slate-500">
            <DatabaseIcon className="w-4 h-4 text-indigo-600" />
            <span>Active Collection</span>
          </div>
          <p
            className="mt-2 truncate font-mono text-sm font-semibold text-slate-900"
            title={sourcesData?.active_collection ?? "—"}
          >
            {sourcesData?.active_collection || "—"}
          </p>
          <p className="mt-1 text-[11px] text-slate-500">
            {totalDocs.toLocaleString()} docs &middot; {totalChunks.toLocaleString()} chunks
          </p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <div className="flex items-center gap-2 text-xs font-medium text-slate-500">
            <ServerIcon className="w-4 h-4 text-indigo-600" />
            <span>Embedding Model</span>
          </div>
          <p
            className="mt-2 truncate font-mono text-sm font-semibold text-slate-900"
            title={sourcesData?.embedding_model ?? "—"}
          >
            {sourcesData?.embedding_model || "—"}
          </p>
          <p className="mt-1 text-[11px] text-slate-500">Dense + BM25 Hybrid RRF</p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <div className="text-xs font-medium text-slate-500">Model Capabilities</div>
          <div className="mt-2.5 flex flex-wrap gap-2">
            <span
              className={`rounded-full px-2.5 py-0.5 text-[11px] font-semibold ${
                sourcesData?.llm_enabled
                  ? "bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200"
                  : "bg-slate-100 text-slate-600 ring-1 ring-slate-200"
              }`}
            >
              LLM: {sourcesData?.llm_enabled ? "Enabled" : "Disabled"}
            </span>
            <span
              className={`rounded-full px-2.5 py-0.5 text-[11px] font-semibold ${
                sourcesData?.reranker_enabled
                  ? "bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200"
                  : "bg-slate-100 text-slate-600 ring-1 ring-slate-200"
              }`}
            >
              Reranker: {sourcesData?.reranker_enabled ? "Enabled" : "Disabled"}
            </span>
          </div>
          <p className="mt-1.5 text-[11px] text-slate-500">Configured via models.yaml</p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <div className="flex items-center gap-2 text-xs font-medium text-slate-500">
            <AlertTriangleIcon
              className={`w-4 h-4 ${totalDlq > 0 ? "text-amber-500" : "text-emerald-600"}`}
            />
            <span>DLQ Backlog</span>
          </div>
          <p className="mt-2 font-mono text-xl font-bold text-slate-900">
            {totalDlq.toLocaleString()}
          </p>
          <p className="mt-0.5 text-[11px] text-slate-500">
            {totalDlq === 0 ? "All documents indexing cleanly" : "Documents pending retry"}
          </p>
        </div>
      </div>

      {/* On-Prem vLLM Cluster Health Panel */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-50 text-indigo-600">
              <ActivityIcon className="w-4 h-4" />
            </div>
            <div>
              <h2 className="text-sm font-semibold text-slate-900">
                On-Prem vLLM Cluster Health
              </h2>
              <p className="text-xs text-slate-500">
                Live reachability, latency, and advertised model verification across configured endpoints.
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2.5">
            {modelsHealth && (
              <span
                className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${
                  modelsHealth.ok
                    ? "bg-emerald-100 text-emerald-800"
                    : "bg-rose-100 text-rose-800"
                }`}
              >
                {modelsHealth.ok ? "Cluster Healthy" : "Cluster Degraded"}
              </span>
            )}
            <button
              type="button"
              onClick={() => void handleCheckModelsHealth()}
              disabled={checkingHealth}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700 disabled:opacity-50"
            >
              <ActivityIcon className={`w-3.5 h-3.5 ${checkingHealth ? "animate-pulse" : ""}`} />
              <span>{checkingHealth ? "Probing vLLM..." : "Check vLLM Health"}</span>
            </button>
          </div>
        </div>

        {healthError && (
          <div className="mt-4 rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-800">
            {healthError}
          </div>
        )}

        {modelsHealth ? (
          <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-3">
            <ModelHealthCard role="Embedding" status={modelsHealth.embedding} />
            <ModelHealthCard role="Chat LLM" status={modelsHealth.llm} disabledLabel="LLM Disabled" />
            <ModelHealthCard
              role="Reranker"
              status={modelsHealth.reranker}
              disabledLabel="Reranker Disabled"
            />
          </div>
        ) : (
          <div className="mt-4 rounded-lg border border-dashed border-slate-200 bg-slate-50/70 px-4 py-6 text-center text-xs text-slate-500">
            Click <span className="font-semibold text-slate-700">Check vLLM Health</span> to run live endpoint probes via{" "}
            <code className="rounded bg-slate-100 px-1 py-0.5">GET /v1/admin/models/health</code>.
          </div>
        )}
      </section>

      {/* Sources Table */}
      <section className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm">
        <div className="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <div>
            <h2 className="text-sm font-semibold text-slate-900">Knowledge Sources</h2>
            <p className="text-xs text-slate-500">
              Sync watermarks, indexed document counts, and manual sync triggers.
            </p>
          </div>
        </div>

        {sourcesError && (
          <div className="mx-5 my-3 rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-800">
            {sourcesError}
          </div>
        )}

        <div className="overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200 text-left text-xs">
            <thead className="bg-slate-50 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
              <tr>
                <th className="px-5 py-3">Source</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Last Sync</th>
                <th className="px-4 py-3 text-right">Docs</th>
                <th className="px-4 py-3 text-right">Chunks</th>
                <th className="px-4 py-3 text-right">DLQ</th>
                <th className="px-4 py-3">Last Error</th>
                <th className="px-5 py-3 text-right">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 bg-white">
              {sources.length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-5 py-8 text-center text-slate-500">
                    No connector status rows recorded yet.
                  </td>
                </tr>
              ) : (
                sources.map((src) => (
                  <tr key={src.source_name} className="hover:bg-slate-50/70">
                    <td className="px-5 py-3.5">
                      <div className="font-semibold text-slate-900">
                        {formatSourceLabel(src.source_name)}
                      </div>
                      <div className="font-mono text-[11px] text-slate-400">
                        {src.source_name}
                      </div>
                    </td>
                    <td className="px-4 py-3.5">
                      <StatusBadge status={src.last_run_status} />
                    </td>
                    <td
                      className="px-4 py-3.5 text-slate-600"
                      title={formatDateTime(src.last_success_at)}
                    >
                      {formatRelativeTime(src.last_success_at)}
                    </td>
                    <td className="px-4 py-3.5 text-right font-mono text-slate-800">
                      {(src.doc_count ?? 0).toLocaleString()}
                    </td>
                    <td className="px-4 py-3.5 text-right font-mono text-slate-800">
                      {(src.chunk_count ?? 0).toLocaleString()}
                    </td>
                    <td className="px-4 py-3.5 text-right font-mono">
                      <span
                        className={
                          (src.dlq_count ?? 0) > 0
                            ? "font-semibold text-amber-700"
                            : "text-slate-500"
                        }
                      >
                        {(src.dlq_count ?? 0).toLocaleString()}
                      </span>
                    </td>
                    <td className="max-w-xs truncate px-4 py-3.5 text-slate-500" title={src.last_error ?? ""}>
                      {src.last_error || "—"}
                    </td>
                    <td className="px-5 py-3.5 text-right">
                      <button
                        type="button"
                        disabled={syncingSource === src.source_name}
                        onClick={() => void handleTriggerSync(src.source_name)}
                        className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700 disabled:opacity-50"
                      >
                        <RefreshIcon
                          className={`w-3 h-3 ${
                            syncingSource === src.source_name ? "animate-spin" : ""
                          }`}
                        />
                        <span>{syncingSource === src.source_name ? "Queuing..." : "Sync Now"}</span>
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* DLQ Inspector Table */}
      <section className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 px-5 py-4">
          <div>
            <h2 className="text-sm font-semibold text-slate-900">
              Dead-Letter Queue (DLQ) Inspector
            </h2>
            <p className="text-xs text-slate-500">
              Failed documents isolated during ingestion{dlqCollection ? ` in ${dlqCollection}` : ""}.
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <select
              value={dlqSourceFilter}
              onChange={(e) => setDlqSourceFilter(e.target.value)}
              aria-label="Filter DLQ by source"
              className="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-700 focus:border-indigo-500 focus:outline-none"
            >
              <option value="">All sources</option>
              {sources.map((s) => (
                <option key={s.source_name} value={s.source_name}>
                  {formatSourceLabel(s.source_name)}
                </option>
              ))}
            </select>

            <button
              type="button"
              onClick={() => void loadDlq(dlqSourceFilter)}
              disabled={loadingDlq}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-50"
            >
              <RefreshIcon className={`w-3 h-3 ${loadingDlq ? "animate-spin" : ""}`} />
              <span>Reload</span>
            </button>

            <button
              type="button"
              disabled={dlqItems.length === 0 || retryingKey !== null}
              onClick={() => void handleRetryAllDlq()}
              className="inline-flex items-center gap-1 rounded-lg bg-amber-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-amber-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <span>{retryingKey === "__all__" ? "Retrying..." : "Retry All"}</span>
            </button>
          </div>
        </div>

        {dlqError && (
          <div className="mx-5 my-3 rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-800">
            {dlqError}
          </div>
        )}

        <div className="overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200 text-left text-xs">
            <thead className="bg-slate-50 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
              <tr>
                <th className="px-5 py-3">Source</th>
                <th className="px-4 py-3">Document ID</th>
                <th className="px-4 py-3">Error</th>
                <th className="px-4 py-3 text-right">Retries</th>
                <th className="px-4 py-3">Next Retry</th>
                <th className="px-5 py-3 text-right">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 bg-white">
              {loadingDlq && dlqItems.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-5 py-8 text-center text-slate-500">
                    Loading DLQ entries...
                  </td>
                </tr>
              ) : dlqItems.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-5 py-8 text-center text-slate-500">
                    Dead-letter queue is empty.
                  </td>
                </tr>
              ) : (
                dlqItems.map((item) => {
                  const rowKey = `${item.source_name}:${item.parent_doc_id}`;
                  return (
                    <tr key={item.id ?? rowKey} className="hover:bg-slate-50/70">
                      <td className="px-5 py-3 font-medium text-slate-800">
                        {formatSourceLabel(item.source_name)}
                      </td>
                      <td className="px-4 py-3 font-mono text-[11px] text-slate-700">
                        {item.parent_doc_id}
                      </td>
                      <td
                        className="max-w-md truncate px-4 py-3 text-rose-700"
                        title={item.error_message}
                      >
                        {item.error_message}
                      </td>
                      <td className="px-4 py-3 text-right font-mono text-slate-700">
                        {item.retry_count}
                      </td>
                      <td
                        className="px-4 py-3 text-slate-600"
                        title={formatDateTime(item.next_retry_at)}
                      >
                        {formatDateTime(item.next_retry_at)}
                      </td>
                      <td className="px-5 py-3 text-right">
                        <button
                          type="button"
                          disabled={retryingKey !== null}
                          onClick={() => void handleRetrySingleDlq(item)}
                          className="rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:border-amber-300 hover:bg-amber-50 hover:text-amber-800 disabled:opacity-50"
                        >
                          {retryingKey === rowKey ? "Retrying..." : "Retry"}
                        </button>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
