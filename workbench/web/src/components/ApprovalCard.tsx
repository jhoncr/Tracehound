import { useMemo } from "react";
import type { PendingApproval } from "../types/contracts";
import { formatDateTime } from "../utils/format";
import { CheckIcon, CloseIcon, ShieldAlertIcon, TerminalIcon } from "./Icons";

interface ApprovalCardProps {
  approval: PendingApproval;
  submitting?: boolean;
  onDecide: (approval: PendingApproval, decision: "approved" | "denied") => void;
}

export function ApprovalCard({ approval, submitting = false, onDecide }: ApprovalCardProps) {
  const formattedArgs = useMemo(() => {
    try {
      const parsed = JSON.parse(approval.argumentsJson || "{}");
      return JSON.stringify(parsed, null, 2);
    } catch {
      return approval.argumentsJson || "{}";
    }
  }, [approval.argumentsJson]);

  const isPending = approval.status === "pending";
  const isPython = approval.kind === "python";

  const statusLabel =
    approval.status === "cancelled_reload"
      ? "Cancelled (tab reloaded)"
      : approval.status === "approved"
      ? "Approved"
      : approval.status === "denied"
      ? "Denied"
      : "Pending";

  return (
    <div
      className={`my-3 overflow-hidden rounded-xl border shadow-sm ${
        isPending
          ? "border-amber-300 bg-amber-50/70"
          : "border-slate-200 bg-slate-50/80"
      }`}
      role="region"
      aria-label={`Tool approval required for ${approval.toolName}`}
    >
      <div
        className={`flex flex-wrap items-center justify-between gap-2 border-b px-4 py-2.5 ${
          isPending
            ? "border-amber-200/80 bg-amber-100/70"
            : "border-slate-200 bg-slate-100/80"
        }`}
      >
        <div className="flex flex-wrap items-center gap-2">
          {isPython ? (
            <TerminalIcon className="h-4 w-4 text-amber-700" />
          ) : (
            <ShieldAlertIcon className="h-4 w-4 text-amber-700" />
          )}
          <span className="text-xs font-bold text-amber-950">
            {isPython ? "Python Execution Approval" : "Human Approval Required"}
          </span>
          <span className="rounded bg-white px-1.5 py-0.5 font-mono text-[11px] font-semibold text-indigo-700 ring-1 ring-amber-300">
            {approval.toolName}
          </span>
          {approval.serverName && (
            <span className="rounded bg-amber-200/70 px-1.5 py-0.5 text-[11px] font-medium text-amber-900">
              Server: {approval.serverName}
            </span>
          )}
        </div>
        <span className="font-mono text-[10px] text-amber-800">
          {formatDateTime(approval.createdAt)}
        </span>
      </div>

      <div className="space-y-3 p-4">
        <div>
          <div className="mb-1 flex items-center justify-between text-[11px] text-slate-600">
            <span className="font-semibold uppercase tracking-wide">Exact Arguments JSON</span>
            <span className="font-mono text-[10px] text-slate-400">
              {approval.kind.toUpperCase()}
            </span>
          </div>
          <pre className="log-scroll max-h-56 overflow-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-xs leading-relaxed text-slate-100">
            {formattedArgs}
          </pre>
        </div>

        {isPending ? (
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-[11px] text-amber-900">
              {isPython
                ? "Code runs in an isolated null-origin Pyodide WASM sandbox with zero access to tokens or network."
                : "Verify server, tool name, and arguments before permitting this MCP tool call."}
            </p>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={submitting}
                onClick={() => onDecide(approval, "denied")}
                className="inline-flex items-center gap-1 rounded-lg border border-rose-300 bg-white px-3 py-1.5 text-xs font-semibold text-rose-700 transition hover:bg-rose-50 disabled:opacity-50"
              >
                <CloseIcon className="h-3.5 w-3.5" />
                <span>Deny</span>
              </button>
              <button
                type="button"
                disabled={submitting}
                onClick={() => onDecide(approval, "approved")}
                className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-sm transition hover:bg-emerald-700 disabled:opacity-50"
              >
                <CheckIcon className="h-3.5 w-3.5" />
                <span>{submitting ? "Resuming..." : "Approve"}</span>
              </button>
            </div>
          </div>
        ) : (
          <div className="text-xs font-semibold text-slate-600">
            Status: <span className="font-mono">{statusLabel}</span>
          </div>
        )}
      </div>
    </div>
  );
}
