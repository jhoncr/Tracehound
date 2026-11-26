import React, { useEffect, useRef, useState } from "react";
import { CloseIcon, LockIcon, ShieldCheckIcon } from "./Icons";

interface AuthModalProps {
  open: boolean;
  hasToken: boolean;
  reason: string | null;
  onSaveToken: (token: string) => void;
  onSignOut: () => void;
  onClose: () => void;
}

export function AuthModal({
  open,
  hasToken,
  reason,
  onSaveToken,
  onSignOut,
  onClose,
}: AuthModalProps) {
  const [tokenInput, setTokenInput] = useState("");
  const [showToken, setShowToken] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (open) {
      setTokenInput("");
      setShowToken(false);
      window.setTimeout(() => inputRef.current?.focus(), 20);
    }
  }, [open]);

  if (!open) return null;

  function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    const cleaned = tokenInput.trim();
    if (!cleaned) return;
    onSaveToken(cleaned);
    setTokenInput("");
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-labelledby="auth-modal-title"
      onClick={onClose}
    >
      <div
        className="w-full max-w-md rounded-2xl border border-slate-200 bg-white shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between border-b border-slate-100 px-6 py-4">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-indigo-50 text-indigo-600">
              {hasToken ? <ShieldCheckIcon className="w-5 h-5" /> : <LockIcon className="w-5 h-5" />}
            </div>
            <div>
              <h2 id="auth-modal-title" className="text-base font-semibold text-slate-900">
                Enterprise Authentication
              </h2>
              <p className="text-xs text-slate-500">
                Stored only in this browser tab&apos;s sessionStorage
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 transition hover:bg-slate-100 hover:text-slate-600"
            aria-label="Close authentication modal"
          >
            <CloseIcon className="w-4 h-4" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="space-y-4 px-6 py-5">
          {reason && (
            <div className="rounded-lg border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-800">
              {reason}
            </div>
          )}

          {hasToken && (
            <div className="flex items-center justify-between rounded-lg border border-emerald-200 bg-emerald-50 px-3.5 py-2.5 text-xs text-emerald-800">
              <span>A Bearer token is currently active for this session.</span>
              <button
                type="button"
                onClick={onSignOut}
                className="font-semibold text-emerald-900 underline decoration-emerald-400 underline-offset-2 hover:text-red-700"
              >
                Sign out
              </button>
            </div>
          )}

          <div>
            <label htmlFor="tracehound-token-input" className="block text-xs font-medium text-slate-700">
              API Key or OIDC Bearer JWT
            </label>
            <div className="relative mt-1.5">
              <input
                ref={inputRef}
                id="tracehound-token-input"
                type={showToken ? "text" : "password"}
                value={tokenInput}
                onChange={(e) => setTokenInput(e.target.value)}
                autoComplete="off"
                spellCheck={false}
                placeholder="Paste your Tracehound API key or OIDC JWT..."
                className="w-full rounded-lg border border-slate-300 py-2.5 pl-3.5 pr-16 font-mono text-xs text-slate-900 shadow-sm focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
              />
              <button
                type="button"
                onClick={() => setShowToken((prev) => !prev)}
                className="absolute right-2 top-1/2 -translate-y-1/2 rounded px-2 py-1 text-[11px] font-medium text-slate-500 hover:bg-slate-100 hover:text-slate-700"
              >
                {showToken ? "Hide" : "Show"}
              </button>
            </div>
            <p className="mt-1.5 text-[11px] text-slate-500">
              Sent as <code className="rounded bg-slate-100 px-1 py-0.5 text-slate-700">Authorization: Bearer &lt;token&gt;</code> on all{" "}
              <code className="rounded bg-slate-100 px-1 py-0.5 text-slate-700">/v1/*</code> requests. Admin actions require an admin key or admin OIDC group.
            </p>
          </div>

          <div className="flex items-center justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-200 px-3.5 py-2 text-xs font-medium text-slate-600 transition hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={!tokenInput.trim()}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {hasToken ? "Update Token" : "Save & Sign In"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
