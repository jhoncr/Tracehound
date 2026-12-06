import React, { useCallback, useEffect, useState } from "react";
import {
  deleteMcpServer,
  listAdminSandboxes,
  listAuditLogs,
  listMcpServers,
  terminateAdminSandbox,
  upsertAdminMcpCatalog,
} from "../api/client";
import type {
  AdminSandboxesResponse,
  AuditLogEntry,
  McpAuthMode,
  McpServer,
  McpTransport,
} from "../api/types";
import {
  AlertTriangleIcon,
  PlugIcon,
  RefreshIcon,
  ServerIcon,
  ShieldCheckIcon,
  TerminalIcon,
  TrashIcon,
} from "../components/Icons";
import { useAuth } from "../hooks/AuthContext";
import { formatDateTime } from "../utils/format";

type AdminTab = "catalog" | "audit" | "sandboxes";

export function AdminPage() {
  const { user } = useAuth();
  const [tab, setTab] = useState<AdminTab>("catalog");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Org MCP Catalog
  const [catalog, setCatalog] = useState<McpServer[]>([]);
  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");
  const [url, setUrl] = useState("https://");
  const [transport, setTransport] = useState<McpTransport>("streamable_http");
  const [authMode, setAuthMode] = useState<McpAuthMode>("okta_passthrough");
  const [autoApproveCsv, setAutoApproveCsv] = useState("");
  const [trustReadonly, setTrustReadonly] = useState(false);
  const [savingCatalog, setSavingCatalog] = useState(false);

  // Audit logs
  const [auditLogs, setAuditLogs] = useState<AuditLogEntry[]>([]);
  const [actionFilter, setActionFilter] = useState("");
  const [loadingAudit, setLoadingAudit] = useState(false);

  // Active Sandboxes
  const [sandboxesData, setSandboxesData] = useState<AdminSandboxesResponse | null>(null);
  const [loadingSandboxes, setLoadingSandboxes] = useState(false);

  const loadCatalog = useCallback(async () => {
    try {
      const res = await listMcpServers();
      setCatalog((res.items ?? []).filter((s) => s.is_org_catalog));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load org MCP catalog.");
    }
  }, []);

  const loadAudit = useCallback(async () => {
    setLoadingAudit(true);
    try {
      const res = await listAuditLogs({
        action: actionFilter.trim() || undefined,
        limit: 50,
      });
      setAuditLogs(res.items ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load audit logs.");
    } finally {
      setLoadingAudit(false);
    }
  }, [actionFilter]);

  const loadSandboxes = useCallback(async () => {
    setLoadingSandboxes(true);
    try {
      const res = await listAdminSandboxes();
      setSandboxesData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load active sandboxes.");
    } finally {
      setLoadingSandboxes(false);
    }
  }, []);

  useEffect(() => {
    if (!user?.is_admin) return;
    setError(null);
    if (tab === "catalog") void loadCatalog();
    else if (tab === "audit") void loadAudit();
    else void loadSandboxes();
  }, [tab, user?.is_admin, loadCatalog, loadAudit, loadSandboxes]);

  if (!user?.is_admin) {
    return (
      <div className="mx-auto max-w-xl p-8">
        <div className="flex items-start gap-3 rounded-xl border border-amber-200 bg-amber-50 p-5 text-sm text-amber-900">
          <AlertTriangleIcon className="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
          <div>
            <p className="font-bold">Admin Privileges Required</p>
            <p className="mt-1 text-xs">
              This console is restricted to members of the configured Workbench admin Okta groups.
            </p>
          </div>
        </div>
      </div>
    );
  }

  async function handleUpsertCatalog(e: React.FormEvent) {
    e.preventDefault();
    setSavingCatalog(true);
    setError(null);
    setNotice(null);
    try {
      await upsertAdminMcpCatalog({
        slug: slug.trim() || undefined,
        name: name.trim(),
        url: url.trim(),
        transport,
        auth_mode: authMode,
        tool_policy: {
          auto_approve_tools: autoApproveCsv
            .split(",")
            .map((t) => t.trim())
            .filter(Boolean),
          trust_readonly_hint: trustReadonly,
        },
      });
      setSlug("");
      setName("");
      setUrl("https://");
      setAutoApproveCsv("");
      setTrustReadonly(false);
      setNotice("Org-catalog MCP server saved.");
      await loadCatalog();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save catalog server.");
    } finally {
      setSavingCatalog(false);
    }
  }

  async function handleTerminateSandbox(sandboxId: string) {
    if (!window.confirm("Force-terminate this active sandbox session?")) return;
    setError(null);
    try {
      await terminateAdminSandbox(sandboxId);
      setNotice("Sandbox termination requested.");
      await loadSandboxes();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to terminate sandbox.");
    }
  }

  return (
    <div className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-2.5">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-indigo-600 text-white shadow-sm">
            <ShieldCheckIcon className="h-5 w-5" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight text-slate-900">
              Workbench Administration
            </h1>
            <p className="text-xs text-slate-500">
              Manage Org-Curated MCP Catalog, inspect security audit logs, and monitor active
              sandboxes.
            </p>
          </div>
        </div>

        <div className="inline-flex rounded-xl border border-slate-200 bg-white p-1 shadow-sm">
          {[
            { id: "catalog" as const, label: "Org MCP Catalog", Icon: PlugIcon },
            { id: "audit" as const, label: "Audit Logs", Icon: ServerIcon },
            { id: "sandboxes" as const, label: "Active Sandboxes", Icon: TerminalIcon },
          ].map(({ id, label, Icon }) => (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                tab === id
                  ? "bg-indigo-600 text-white shadow-sm"
                  : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              <span>{label}</span>
            </button>
          ))}
        </div>
      </div>

      {error && (
        <div className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}
      {notice && (
        <div className="mb-4 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-xs text-emerald-700">
          {notice}
        </div>
      )}

      {/* Tab 1: Org MCP Catalog CRUD */}
      {tab === "catalog" && (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-[400px_minmax(0,1fr)]">
          <form
            onSubmit={(e) => void handleUpsertCatalog(e)}
            className="space-y-3.5 rounded-xl border border-slate-200 bg-white p-5 shadow-sm"
          >
            <h2 className="text-sm font-bold text-slate-900">Add / Update Org MCP Server</h2>

            <div>
              <label className="mb-1 block text-xs font-semibold text-slate-700">Slug</label>
              <input
                type="text"
                value={slug}
                onChange={(e) => setSlug(e.target.value)}
                placeholder="e.g. jira-enterprise"
                className="w-full rounded-lg border border-slate-300 px-3 py-1.5 font-mono text-xs"
              />
            </div>

            <div>
              <label className="mb-1 block text-xs font-semibold text-slate-700">Name *</label>
              <input
                type="text"
                required
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Enterprise Jira MCP"
                className="w-full rounded-lg border border-slate-300 px-3 py-1.5 text-xs"
              />
            </div>

            <div>
              <label className="mb-1 block text-xs font-semibold text-slate-700">URL *</label>
              <input
                type="url"
                required
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder="https://mcp-jira.corp.internal/mcp"
                className="w-full rounded-lg border border-slate-300 px-3 py-1.5 font-mono text-xs"
              />
            </div>

            <div className="grid grid-cols-2 gap-2.5">
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Transport</label>
                <select
                  value={transport}
                  onChange={(e) => setTransport(e.target.value as McpTransport)}
                  className="w-full rounded-lg border border-slate-300 px-2 py-1.5 text-xs"
                >
                  <option value="streamable_http">streamable_http</option>
                  <option value="sse">sse</option>
                </select>
              </div>
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Auth Mode</label>
                <select
                  value={authMode}
                  onChange={(e) => setAuthMode(e.target.value as McpAuthMode)}
                  className="w-full rounded-lg border border-slate-300 px-2 py-1.5 text-xs"
                >
                  <option value="okta_passthrough">okta_passthrough</option>
                  <option value="user_secret">user_secret</option>
                  <option value="none">none</option>
                </select>
              </div>
            </div>

            <div>
              <label className="mb-1 block text-xs font-semibold text-slate-700">
                Auto-Approve Read Tools (comma-separated)
              </label>
              <input
                type="text"
                value={autoApproveCsv}
                onChange={(e) => setAutoApproveCsv(e.target.value)}
                placeholder="search_issues, get_issue"
                className="w-full rounded-lg border border-slate-300 px-3 py-1.5 font-mono text-xs"
              />
            </div>

            <label className="flex items-center gap-2 text-xs text-slate-700">
              <input
                type="checkbox"
                checked={trustReadonly}
                onChange={(e) => setTrustReadonly(e.target.checked)}
                className="rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
              />
              <span>Trust server&apos;s <code className="font-mono">readOnlyHint</code></span>
            </label>

            <button
              type="submit"
              disabled={savingCatalog}
              className="w-full rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 disabled:opacity-50"
            >
              {savingCatalog ? "Saving..." : "Save to Org Catalog"}
            </button>
          </form>

          <div className="space-y-3">
            {catalog.map((srv) => (
              <div
                key={srv.id}
                className="flex items-start justify-between gap-3 rounded-xl border border-slate-200 bg-white p-4 shadow-sm"
              >
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-bold text-slate-900">{srv.name}</span>
                    {srv.slug && (
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                        {srv.slug}
                      </span>
                    )}
                    <span className="rounded bg-indigo-50 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-indigo-700">
                      {srv.auth_mode}
                    </span>
                  </div>
                  <p className="mt-1 truncate font-mono text-xs text-slate-500">{srv.url}</p>
                  <p className="mt-1 text-[11px] text-slate-500">
                    Auto-approve:{" "}
                    <span className="font-mono">
                      {srv.tool_policy?.auto_approve_tools?.join(", ") || "none"}
                    </span>
                  </p>
                </div>

                {!srv.is_builtin_tracehound && (
                  <button
                    type="button"
                    onClick={() =>
                      void deleteMcpServer(srv.id)
                        .then(() => loadCatalog())
                        .catch((err) =>
                          setError(err instanceof Error ? err.message : "Delete failed.")
                        )
                    }
                    className="rounded-lg border border-slate-200 p-1.5 text-slate-400 hover:border-rose-200 hover:bg-rose-50 hover:text-rose-600"
                    aria-label={`Remove ${srv.name}`}
                  >
                    <TrashIcon className="h-4 w-4" />
                  </button>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Tab 2: Audit Logs */}
      {tab === "audit" && (
        <div className="rounded-xl border border-slate-200 bg-white shadow-sm">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3">
            <input
              type="text"
              value={actionFilter}
              onChange={(e) => setActionFilter(e.target.value)}
              placeholder="Filter by action (e.g. room.transfer_owner, mcp.create)..."
              className="w-72 rounded-lg border border-slate-300 px-3 py-1.5 text-xs"
            />
            <button
              type="button"
              onClick={() => void loadAudit()}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              <RefreshIcon className={`h-3.5 w-3.5 ${loadingAudit ? "animate-spin" : ""}`} />
              <span>Refresh</span>
            </button>
          </div>

          <div className="overflow-x-auto">
            <table className="min-w-full divide-y divide-slate-200 text-xs">
              <thead className="bg-slate-50 text-left text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                <tr>
                  <th className="px-4 py-2.5">Timestamp</th>
                  <th className="px-4 py-2.5">Actor</th>
                  <th className="px-4 py-2.5">Action</th>
                  <th className="px-4 py-2.5">Resource</th>
                  <th className="px-4 py-2.5">Request ID</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {auditLogs.map((entry) => (
                  <tr key={entry.id} className="hover:bg-slate-50/70">
                    <td className="whitespace-nowrap px-4 py-2.5 text-slate-500">
                      {formatDateTime(entry.created_at)}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-slate-800">{entry.actor_subject}</td>
                    <td className="px-4 py-2.5">
                      <span className="rounded bg-indigo-50 px-1.5 py-0.5 font-mono font-semibold text-indigo-700">
                        {entry.action}
                      </span>
                    </td>
                    <td className="px-4 py-2.5 font-mono text-slate-600">
                      {entry.resource_type}:{entry.resource_id}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-[11px] text-slate-400">
                      {entry.request_id ?? "—"}
                    </td>
                  </tr>
                ))}
                {!loadingAudit && auditLogs.length === 0 && (
                  <tr>
                    <td colSpan={5} className="px-4 py-8 text-center text-slate-400">
                      No audit events recorded yet.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Tab 3: Active Sandboxes */}
      {tab === "sandboxes" && (
        <div className="space-y-4">
          {sandboxesData?.pool_stats && (
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
                <p className="text-[11px] font-semibold uppercase text-slate-400">Backend</p>
                <p className="mt-1 font-mono text-sm font-bold text-slate-900">
                  {sandboxesData.pool_stats.backend ?? "—"}
                </p>
              </div>
              <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
                <p className="text-[11px] font-semibold uppercase text-slate-400">Active</p>
                <p className="mt-1 font-mono text-sm font-bold text-indigo-700">
                  {sandboxesData.pool_stats.active_count ?? sandboxesData.items.length}
                </p>
              </div>
              <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
                <p className="text-[11px] font-semibold uppercase text-slate-400">Warm Ready</p>
                <p className="mt-1 font-mono text-sm font-bold text-emerald-700">
                  {sandboxesData.pool_stats.warm_ready ?? "—"}
                </p>
              </div>
              <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
                <p className="text-[11px] font-semibold uppercase text-slate-400">Global Cap</p>
                <p className="mt-1 font-mono text-sm font-bold text-slate-900">
                  {sandboxesData.pool_stats.max_global ?? 200}
                </p>
              </div>
            </div>
          )}

          <div className="rounded-xl border border-slate-200 bg-white shadow-sm">
            <div className="flex items-center justify-between border-b border-slate-200 px-4 py-3">
              <span className="text-xs font-bold text-slate-700">
                Active Ephemeral Sandboxes ({sandboxesData?.items.length ?? 0})
              </span>
              <button
                type="button"
                onClick={() => void loadSandboxes()}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                <RefreshIcon
                  className={`h-3.5 w-3.5 ${loadingSandboxes ? "animate-spin" : ""}`}
                />
                <span>Refresh</span>
              </button>
            </div>

            <div className="overflow-x-auto">
              <table className="min-w-full divide-y divide-slate-200 text-xs">
                <thead className="bg-slate-50 text-left text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                  <tr>
                    <th className="px-4 py-2.5">Pod / Container</th>
                    <th className="px-4 py-2.5">User Subject</th>
                    <th className="px-4 py-2.5">Backend</th>
                    <th className="px-4 py-2.5">Status</th>
                    <th className="px-4 py-2.5">Idle Expiry</th>
                    <th className="px-4 py-2.5 text-right">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {(sandboxesData?.items ?? []).map((sb) => (
                    <tr key={sb.id} className="hover:bg-slate-50/70">
                      <td className="px-4 py-2.5 font-mono text-slate-800">
                        {sb.pod_or_container_id}
                      </td>
                      <td className="px-4 py-2.5 font-mono text-slate-600">{sb.user_subject}</td>
                      <td className="px-4 py-2.5 font-mono text-slate-600">{sb.backend}</td>
                      <td className="px-4 py-2.5">
                        <span className="rounded bg-emerald-50 px-2 py-0.5 text-[10px] font-semibold uppercase text-emerald-700">
                          {sb.status}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 text-slate-500">
                        {formatDateTime(sb.idle_expires_at)}
                      </td>
                      <td className="px-4 py-2.5 text-right">
                        <button
                          type="button"
                          onClick={() => void handleTerminateSandbox(sb.id)}
                          className="rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:bg-rose-100"
                        >
                          Terminate
                        </button>
                      </td>
                    </tr>
                  ))}
                  {!loadingSandboxes && (sandboxesData?.items.length ?? 0) === 0 && (
                    <tr>
                      <td colSpan={6} className="px-4 py-8 text-center text-slate-400">
                        No active sandbox sessions right now.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
