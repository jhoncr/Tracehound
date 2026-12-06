import { useEffect, useMemo, useState } from "react";
import { AlertTriangleIcon, CheckIcon, CodeIcon, ShieldCheckIcon } from "../components/Icons";
import { LogSnippetViewer } from "../components/LogSnippetViewer";
import { buildSandboxedSrcDoc, getIframeSandboxAttr } from "../security/sandboxHtml";

interface SandboxedHtmlViewerProps {
  markup: string;
  kind: "html" | "svg";
  title: string;
  onSave?: (updatedMarkup: string, changeSummary: string) => Promise<void>;
}

type ViewMode = "preview" | "source" | "split";

export function SandboxedHtmlViewer({
  markup,
  kind,
  title,
  onSave,
}: SandboxedHtmlViewerProps) {
  const [interactive, setInteractive] = useState(false);
  const [viewMode, setViewMode] = useState<ViewMode>("preview");
  const [draft, setDraft] = useState(markup);
  const [changeSummary, setChangeSummary] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    setDraft(markup);
    setChangeSummary("");
    setSaveError(null);
  }, [markup]);

  const activeMarkup = onSave && (viewMode === "source" || viewMode === "split") ? draft : markup;
  const isDirty = Boolean(onSave && draft !== markup);

  const srcDoc = useMemo(
    () => buildSandboxedSrcDoc(activeMarkup, kind, interactive),
    [activeMarkup, kind, interactive]
  );
  const sandboxAttr = getIframeSandboxAttr(interactive);

  async function handleSave() {
    if (!onSave || !isDirty) return;
    setSaving(true);
    setSaveError(null);
    try {
      await onSave(draft, changeSummary.trim() || `Edited ${kind.toUpperCase()} artifact`);
      setChangeSummary("");
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "Failed to save new version.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex h-full flex-col gap-3">
      {/* Sandbox Security & Mode Controls Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2">
        <div className="flex items-center gap-2 text-xs">
          {interactive ? (
            <span className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2 py-0.5 font-semibold text-amber-800 ring-1 ring-amber-300">
              <AlertTriangleIcon className="h-3.5 w-3.5 text-amber-600" />
              Interactive Preview
            </span>
          ) : (
            <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 font-semibold text-emerald-700 ring-1 ring-emerald-200">
              <ShieldCheckIcon className="h-3.5 w-3.5 text-emerald-600" />
              Safe Preview
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex rounded-md border border-slate-200 bg-white p-0.5 text-[11px]">
            {(
              [
                { id: "preview", label: "Preview" },
                { id: "split", label: "Split View" },
                { id: "source", label: onSave ? "Source / Edit" : "Source" },
              ] as const
            ).map((opt) => (
              <button
                key={opt.id}
                type="button"
                onClick={() => setViewMode(opt.id)}
                className={`inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium transition ${
                  viewMode === opt.id
                    ? "bg-indigo-600 text-white"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                {opt.id === "source" && <CodeIcon className="h-3 w-3" />}
                <span>{opt.label}</span>
              </button>
            ))}
          </div>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50">
            <input
              type="checkbox"
              checked={interactive}
              onChange={(e) => setInteractive(e.target.checked)}
              className="rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
            />
            <span>Interactive Preview</span>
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
            <span className="font-semibold">
              Interactive Preview active in opaque null-origin iframe.
            </span>{" "}
            Inline scripts can run, while network calls (
            <code className="font-mono">connect-src 'none'</code>), storage/tokens, same-origin
            DOM, popups, and forms remain strictly blocked via{" "}
            <code className="font-mono">sandbox="allow-scripts"</code>.
          </div>
        </div>
      )}

      {saveError && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {saveError}
        </div>
      )}

      {/* Save bar when editing */}
      {onSave && (viewMode === "source" || viewMode === "split") && (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs">
          <input
            type="text"
            value={changeSummary}
            onChange={(e) => setChangeSummary(e.target.value)}
            placeholder="Optional change summary for next version..."
            className="min-w-[160px] flex-1 rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-800 focus:border-indigo-500 focus:outline-none"
          />
          <button
            type="button"
            disabled={!isDirty || saving}
            onClick={() => void handleSave()}
            className="inline-flex items-center gap-1 rounded-md bg-indigo-600 px-3 py-1 font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
          >
            <CheckIcon className="h-3.5 w-3.5" />
            <span>{saving ? "Saving..." : "Save v(n+1)"}</span>
          </button>
        </div>
      )}

      {/* Main Content Area */}
      <div
        className={`flex-1 ${
          viewMode === "split" ? "grid min-h-[440px] grid-cols-1 gap-3 lg:grid-cols-2" : "flex flex-col"
        }`}
      >
        {(viewMode === "source" || viewMode === "split") &&
          (onSave ? (
            <textarea
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              spellCheck={false}
              aria-label={`Edit ${kind.toUpperCase()} source`}
              className="log-scroll min-h-[420px] w-full flex-1 resize-none rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-xs leading-relaxed text-slate-100 focus:border-indigo-500 focus:outline-none"
            />
          ) : (
            <LogSnippetViewer
              text={markup}
              label={kind.toUpperCase()}
              showLineNumbers
              maxHeightClass="max-h-[600px]"
            />
          ))}

        {(viewMode === "preview" || viewMode === "split") && (
          <div className="min-h-[420px] flex-1 overflow-hidden rounded-lg border border-slate-200 bg-white">
            <iframe
              key={interactive ? "interactive" : "safe"}
              title={`Sandboxed ${kind.toUpperCase()} preview: ${title}`}
              srcDoc={srcDoc}
              sandbox={sandboxAttr}
              referrerPolicy="no-referrer"
              className="h-full min-h-[420px] w-full bg-white"
            />
          </div>
        )}
      </div>
    </div>
  );
}
