import React, { useMemo, useState } from "react";
import { AlertTriangleIcon, CodeIcon, ShieldCheckIcon } from "../components/Icons";
import { LogSnippetViewer } from "../components/LogSnippetViewer";
import { buildSandboxedSrcDoc, getIframeSandboxAttr } from "../utils/sandboxHtml";

interface SandboxedHtmlViewerProps {
  markup: string;
  kind: "html" | "svg";
  title: string;
}

export function SandboxedHtmlViewer({ markup, kind, title }: SandboxedHtmlViewerProps) {
  const [interactive, setInteractive] = useState(false);
  const [showSource, setShowSource] = useState(false);

  const srcDoc = useMemo(
    () => buildSandboxedSrcDoc(markup, kind, interactive),
    [markup, kind, interactive]
  );
  const sandboxAttr = getIframeSandboxAttr(interactive);

  return (
    <div className="flex h-full flex-col gap-3">
      {/* Sandbox Security Controls Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2">
        <div className="flex items-center gap-2 text-xs">
          {interactive ? (
            <span className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2 py-0.5 font-semibold text-amber-800 ring-1 ring-amber-300">
              <AlertTriangleIcon className="h-3.5 w-3.5 text-amber-600" />
              Interactive Sandbox (Scripts Allowed)
            </span>
          ) : (
            <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 font-semibold text-emerald-700 ring-1 ring-emerald-200">
              <ShieldCheckIcon className="h-3.5 w-3.5 text-emerald-600" />
              Strict Static Sandbox
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setShowSource((prev) => !prev)}
            className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-xs font-medium transition ${
              showSource
                ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            <CodeIcon className="h-3.5 w-3.5" />
            <span>{showSource ? "Preview" : "Source"}</span>
          </button>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50">
            <input
              type="checkbox"
              checked={interactive}
              onChange={(e) => setInteractive(e.target.checked)}
              className="rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
            />
            <span>Interactive</span>
          </label>
        </div>
      </div>

      {/* Visible Security Warning Banner in Interactive Mode */}
      {interactive && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900"
        >
          <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div>
            <span className="font-semibold">Untrusted inline scripts enabled in isolated iframe.</span>{" "}
            Network requests (<code className="font-mono">connect-src 'none'</code>), cookies,
            same-origin DOM, popups, and forms remain strictly blocked by CSP and{" "}
            <code className="font-mono">sandbox="allow-scripts"</code>.
          </div>
        </div>
      )}

      {showSource ? (
        <LogSnippetViewer
          text={markup}
          label={kind.toUpperCase()}
          maxHeightClass="max-h-[600px]"
        />
      ) : (
        <div className="min-h-[420px] flex-1 overflow-hidden rounded-lg border border-slate-200 bg-white">
          <iframe
            key={interactive ? "interactive" : "static"}
            title={`Sandboxed ${kind.toUpperCase()} preview: ${title}`}
            srcDoc={srcDoc}
            sandbox={sandboxAttr}
            referrerPolicy="no-referrer"
            className="h-full min-h-[420px] w-full bg-white"
          />
        </div>
      )}
    </div>
  );
}
