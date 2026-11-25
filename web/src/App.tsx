import React, { useEffect, useRef, useState } from "react";

interface MatchedSnippet {
  chunk_index: number;
  total_chunks: number;
  chunk_type: "prose" | "log";
  text: string;
  score: number;
}

interface SearchHitGroup {
  parent_doc_id: string;
  source_type: string;
  external_id: string;
  title: string;
  url: string;
  updated_at: string;
  score: number;
  metadata: Record<string, unknown>;
  snippets: MatchedSnippet[];
}

interface SearchResponse {
  query: string;
  took_ms: number;
  total_returned: number;
  results: SearchHitGroup[];
}

const DEFAULT_SOURCE_TABS = ["all", "swebench_retrieval", "kb_postgres", "jira", "slack"];

export function App() {
  const [query, setQuery] = useState("");
  const [sourceTabs, setSourceTabs] = useState<string[]>(DEFAULT_SOURCE_TABS);
  const [selectedSource, setSelectedSource] = useState<string>("all");
  const [response, setResponse] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    fetch("/v1/sources")
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        const names: string[] = (data?.sources ?? []).map(
          (s: { source_name: string }) => s.source_name
        );
        if (names.length > 0) {
          setSourceTabs(["all", ...names]);
        }
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "/" && document.activeElement !== inputRef.current) {
        e.preventDefault();
        inputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  async function runSearch(e?: React.FormEvent, sourceOverride?: string) {
    e?.preventDefault();
    const q = query.trim();
    if (!q) return;

    const activeSource = sourceOverride ?? selectedSource;
    setLoading(true);
    setError(null);
    try {
      const res = await fetch("/v1/search", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: q,
          source_types: activeSource === "all" ? null : [activeSource],
          limit: 15,
          group_by_doc: true,
        }),
      });
      if (!res.ok) {
        throw new Error(`Search failed (${res.status})`);
      }
      const data: SearchResponse = await res.json();
      setResponse(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Unknown search error");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen flex flex-col">
      <header className="sticky top-0 z-10 bg-white border-b border-slate-200 px-6 py-4">
        <div className="max-w-5xl mx-auto flex flex-col gap-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <span className="font-bold text-lg tracking-tight text-indigo-700">Tracehound</span>
              <span className="text-xs px-2 py-0.5 rounded-full bg-slate-100 text-slate-600">
                Hybrid Knowledge &amp; Log Search
              </span>
            </div>
            <span className="text-xs text-slate-500">Press / to search</span>
          </div>

          <form onSubmit={runSearch} className="flex gap-2">
            <input
              ref={inputRef}
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search KBs, Jira tickets, Slack threads, or exact error codes (e.g. ERR_CONN_REFUSED)..."
              className="flex-1 rounded-lg border border-slate-300 px-4 py-2.5 text-sm shadow-sm focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
            />
            <button
              type="submit"
              disabled={loading}
              className="rounded-lg bg-indigo-600 px-5 py-2.5 text-sm font-medium text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {loading ? "Searching..." : "Search"}
            </button>
          </form>

          <div className="flex items-center gap-2 text-xs">
            {sourceTabs.map((src) => {
              const active = selectedSource === src;
              return (
                <button
                  key={src}
                  type="button"
                  onClick={() => {
                    setSelectedSource(src);
                    if (query.trim()) void runSearch(undefined, src);
                  }}
                  className={`px-3 py-1 rounded-full font-medium transition ${
                    active
                      ? "bg-indigo-100 text-indigo-800"
                      : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                  }`}
                >
                  {src === "all" ? "All Sources" : src}
                </button>
              );
            })}
          </div>
        </div>
      </header>

      <main className="flex-1 max-w-5xl w-full mx-auto px-6 py-6">
        {error && (
          <div className="mb-4 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {error}
          </div>
        )}

        {response && (
          <div className="mb-4 text-xs text-slate-500">
            {response.total_returned} grouped results in {response.took_ms} ms
          </div>
        )}

        <div className="space-y-4">
          {response?.results.map((hit) => (
            <article
              key={hit.parent_doc_id}
              className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm hover:border-indigo-200 transition"
            >
              <div className="flex items-start justify-between gap-4">
                <div>
                  <div className="flex items-center gap-2 text-xs text-slate-500 mb-1">
                    <span className="uppercase font-semibold text-indigo-700">
                      {hit.source_type}
                    </span>
                    <span>&middot;</span>
                    <span className="font-mono">{hit.external_id}</span>
                    <span>&middot;</span>
                    <span>Updated {new Date(hit.updated_at).toLocaleDateString()}</span>
                  </div>
                  <a
                    href={hit.url}
                    target="_blank"
                    rel="noreferrer"
                    className="text-base font-semibold text-slate-900 hover:text-indigo-700"
                  >
                    {hit.title}
                  </a>
                </div>
                <span className="text-xs font-mono text-slate-400">
                  {hit.score.toFixed(3)}
                </span>
              </div>

              <div className="mt-3 space-y-2">
                {hit.snippets.map((snippet) =>
                  snippet.chunk_type === "log" ? (
                    <pre
                      key={snippet.chunk_index}
                      className="overflow-x-auto rounded-lg bg-slate-900 p-3 text-xs font-mono text-slate-100 leading-relaxed"
                    >
                      {snippet.text}
                    </pre>
                  ) : (
                    <p
                      key={snippet.chunk_index}
                      className="text-sm text-slate-700 whitespace-pre-line leading-relaxed"
                    >
                      {snippet.text}
                    </p>
                  )
                )}
              </div>
            </article>
          ))}
        </div>
      </main>
    </div>
  );
}
