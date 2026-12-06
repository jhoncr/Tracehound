import React from "react";
import type { PendingToolApproval } from "../api/types";
import { CheckIcon, CloseIcon, ShieldAlertIcon } from "./Icons";
import { formatDateTime } from "../utils/format";

interface ApprovalCardProps {
  approval: PendingToolApproval;
  submitting: boolean;
  onDecide: (approval: PendingToolApproval, decision: "approve" | "deny") => void;
}

export function ApprovalCard({ approval, submitting, onDecide }: ApprovalCardProps) {
  const formattedArgs = JSON.stringify(approval.arguments_json ?? {}, null, 2);
  const isPending = approval.status === "pending";

  return (
    <div
      className="my-3 overflow-hidden rounded-xl border border-amber-300 bg-amber-50/60 shadow-sm"
      role="region"
      aria-label={`Tool approval required for ${approval.tool_name}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-amber-200/80 bg-amber-100/70 px-4 py-2.5">
        <div className="flex items-center gap-2">
          <ShieldAlertIcon className="h-4 w-4 text-amber-700" />
          <span className="text-xs font-bold text-amber-950">
            Human Approval Required
          </span>
          <span className="rounded bg-white px-1.5 py-0.5 font-mono text-[11px] font-semibold text-indigo-700 ring-1 ring-amber-300">
            {approval.tool_name}
          </span>
          {approval.server_name && (
            <span className="rounded bg-amber-200/70 px-1.5 py-0.5 text-[11px] font-medium text-amber-900">
              MCP: {approval.server_name}
            </span>
          )}
        </div>
        <span className="font-mono text-[10px] text-amber-800">
          Expires {formatDateTime(approval.expires_at)}
        </span>
      </div>

      <div className="space-y-3 p-4">
        <div>
          <div className="mb-1 flex items-center justify-between text-[11px] text-slate-600">
            <span className="font-semibold uppercase tracking-wide">Arguments JSON</span>
            <span className="font-mono text-[10px] text-slate-400" title="Arguments SHA-256">
              sha256:{approval.arguments_sha256.slice(0, 12)}
            </span>
          </div>
          <pre className="log-scroll max-h-56 overflow-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-xs leading-relaxed text-slate-100">
            {formattedArgs}
          </pre>
        </div>

        {isPending ? (
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-[11px] text-amber-900">
              Verify arguments carefully before allowing this MCP tool to run under your credentials.
            </p>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={submitting}
                onClick={() => onDecide(approval, "deny")}
                className="inline-flex items-center gap-1 rounded-lg border border-rose-300 bg-white px-3 py-1.5 text-xs font-semibold text-rose-700 transition hover:bg-rose-50 disabled:opacity-50"
              >
                <CloseIcon className="h-3.5 w-3.5" />
                <span>Deny</span>
              </button>
              <button
                type="button"
                disabled={submitting}
                onClick={() => onDecide(approval, "approve")}
                className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-sm transition hover:bg-emerald-700 disabled:opacity-50"
              >
                <CheckIcon className="h-3.5 w-3.5" />
                <span>{submitting ? "Resuming..." : "Approve & Resume"}</span>
              </button>
            </div>
          </div>
        ) : (
          <div className="text-xs font-semibold capitalize text-slate-600">
            Status: {approval.status}
          </div>
        )}
      </div>
    </div>
  );
}
