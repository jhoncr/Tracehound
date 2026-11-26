import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  clearAuthToken,
  fetchSources,
  getAuthToken,
  searchKnowledge,
  setAuthToken,
  subscribeAuthError,
} from "./api";
import { AdminView } from "./components/AdminView";
import { AnswerCard } from "./components/AnswerCard";
import { AuthModal } from "./components/AuthModal";
import {
  DocumentContextDrawer,
  type DocumentContextTarget,
} from "./components/DocumentContextDrawer";
import {
  CloseIcon,
  FilterIcon,
  LockIcon,
  SearchIcon,
  ShieldCheckIcon,
} from "./components/Icons";
import { ResultCard } from "./components/ResultCard";
import type {
  ActiveTab,
  AnswerCitation,
  MetadataFilters,
  RecencyOption,
  SearchHitGroup,
  SearchResponse,
  SourcesResponse,
} from "./types";
import {
  buildFilterRecord,
  computeDateFrom,
  formatSourceLabel,
  hasActiveMetadataFilters,
  readUrlState,
  RECENCY_OPTIONS,
  syncUrlState,
} from "./utils";

const DEFAULT_SOURCE_TABS = ["all", "kb_postgres", "jira", "slack"];

const EMPTY_FILTERS: MetadataFilters = {
  component: "",
  status: "",
  author: "",
};

const EXAMPLE_QUERIES = [
  "ERR_CONN_REFUSED qdrant timeout",
  "OIDC JWKS rotation runbook",
  "pgvector vs qdrant blue-green reindex",
  "vLLM OOM KV cache tuning",
];

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName.toLowerCase();
  return (
    tag === "input" ||
    tag === "textarea" ||
    tag === "select" ||
    target.isContentEditable
  );
}

export function App() {
  const initialUrl = useMemo(() => readUrlState(), []);

  const [activeTab, setActiveTab] = useState<ActiveTab>(initialUrl.tab);
  const [query, setQuery] = useState(initialUrl.q);
  const [submittedQuery, setSubmittedQuery] = useState(initialUrl.q.trim());
  const [sourceTabs, setSourceTabs] = useState<string[]>(DEFAULT_SOURCE_TABS);
  const [sourcesData, setSourcesData] = useState<SourcesResponse | null>(null);
  const [selectedSource, setSelectedSource] = useState<string>(initialUrl.source);
  const [recency, setRecency] = useState<RecencyOption>(initialUrl.recency);
  const [filters, setFilters] = useState<MetadataFilters>(EMPTY_FILTERS);
  const [showFilters, setShowFilters] = useState(false);

  const [response, setResponse] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [hasToken, setHasToken] = useState<boolean>(() => Boolean(getAuthToken()));
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [authModalReason, setAuthModalReason] = useState<string | null>(null);

  const [contextTarget, setContextTarget] = useState<DocumentContextTarget | null>(null);

  const inputRef = useRef<HTMLInputElement>(null);
  const searchAbortRef = useRef<AbortController | null>(null);
  const initialAutoSearchDone = useRef(false);

  const refreshSources = useCallback(async () => {
    try {
      const data = await fetchSources();
      setSourcesData(data);
      const names = (data.sources ?? [])
        .map((s) => s.source_name)
        .filter((name) => Boolean(name));
      if (names.length > 0) {
        setSourceTabs(["all", ...Array.from(new Set(names))]);
      }
    } catch {
      // Keep default tabs if API requires auth or is temporarily unreachable
    }
  }, []);

  useEffect(() => {
    void refreshSources();
  }, [refreshSources]);

  // Open Sign-In / API Token modal automatically on 401/403 from any /v1/* call
  useEffect(() => {
    return subscribeAuthError((apiErr) => {
      if (apiErr.status === 401) {
        setAuthModalReason(
          "Authentication required (HTTP 401). Enter an API key or OIDC Bearer token to continue."
        );
      } else if (apiErr.status === 403) {
        setAuthModalReason(
          "Access denied (HTTP 403). Your current credentials lack permission for this action."
        );
      }
      setAuthModalOpen(true);
    });
  }, []);

  // Sync URL query params for shareable search links
  useEffect(() => {
    syncUrlState({
      q: submittedQuery,
      source: selectedSource,
      recency,
      tab: activeTab,
    });
  }, [submittedQuery, selectedSource, recency, activeTab]);

  // Global keyboard shortcuts: `/` focuses search, `Escape` closes modals/drawers
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (authModalOpen) {
          e.preventDefault();
          setAuthModalOpen(false);
          return;
        }
        if (contextTarget) {
          e.preventDefault();
          setContextTarget(null);
          return;
        }
        if (document.activeElement === inputRef.current) {
          inputRef.current?.blur();
        }
        return;
      }

      if (
        e.key === "/" &&
        !e.metaKey &&
        !e.ctrlKey &&
        !e.altKey &&
        !authModalOpen &&
        !contextTarget &&
        !isEditableElement(e.target)
      ) {
        e.preventDefault();
        if (activeTab !== "search") {
          setActiveTab("search");
          window.setTimeout(() => inputRef.current?.focus(), 0);
        } else {
          inputRef.current?.focus();
        }
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeTab, authModalOpen, contextTarget]);

  const executeSearch = useCallback(
    async (opts?: {
      queryOverride?: string;
      sourceOverride?: string;
      recencyOverride?: RecencyOption;
      filtersOverride?: MetadataFilters;
    }) => {
      const q = (opts?.queryOverride ?? query).trim();
      if (!q) return;

      const activeSource = opts?.sourceOverride ?? selectedSource;
      const activeRecency = opts?.recencyOverride ?? recency;
      const activeFilters = opts?.filtersOverride ?? filters;

      searchAbortRef.current?.abort();
      const controller = new AbortController();
      searchAbortRef.current = controller;

      setSubmittedQuery(q);
      setLoading(true);
      setError(null);

      try {
        const filterRecord = buildFilterRecord(activeFilters);
        const data = await searchKnowledge(
          {
            query: q,
            source_types: activeSource === "all" ? null : [activeSource],
            filters: Object.keys(filterRecord).length > 0 ? filterRecord : undefined,
            date_from: computeDateFrom(activeRecency),
            limit: 15,
            group_by_doc: true,
          },
          controller.signal
        );
        if (!controller.signal.aborted) {
          setResponse(data);
        }
      } catch (err) {
        if (!controller.signal.aborted) {
          setError(err instanceof Error ? err.message : "Unknown search error");
        }
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      }
    },
    [query, selectedSource, recency, filters]
  );

  // Auto-run search on load when arriving via a shareable ?q=... link
  useEffect(() => {
    if (initialAutoSearchDone.current) return;
    initialAutoSearchDone.current = true;
    if (initialUrl.q.trim() && initialUrl.tab === "search") {
      void executeSearch({
        queryOverride: initialUrl.q,
        sourceOverride: initialUrl.source,
        recencyOverride: initialUrl.recency,
      });
    }
  }, [executeSearch, initialUrl]);

  useEffect(() => {
    return () => {
      searchAbortRef.current?.abort();
    };
  }, []);

  function handleFormSubmit(e: React.FormEvent) {
    e.preventDefault();
    void executeSearch();
  }

  function handleSourceSelect(src: string) {
    setSelectedSource(src);
    if (query.trim()) {
      void executeSearch({ sourceOverride: src });
    }
  }

  function handleRecencySelect(next: RecencyOption) {
    setRecency(next);
    if (query.trim()) {
      void executeSearch({ recencyOverride: next });
    }
  }

  function handleApplyMetadataFilters(e: React.FormEvent) {
    e.preventDefault();
    if (query.trim()) {
      void executeSearch();
    }
  }

  function handleClearFilters() {
    setSelectedSource("all");
    setRecency("any");
    setFilters(EMPTY_FILTERS);
    if (query.trim()) {
      void executeSearch({
        sourceOverride: "all",
        recencyOverride: "any",
        filtersOverride: EMPTY_FILTERS,
      });
    }
  }

  function handleSaveToken(token: string) {
    setAuthToken(token);
    setHasToken(true);
    setAuthModalOpen(false);
    setAuthModalReason(null);
    void refreshSources();
    if (activeTab === "search" && submittedQuery) {
      void executeSearch({ queryOverride: submittedQuery });
    }
  }

  function handleSignOut() {
    clearAuthToken();
    setHasToken(false);
    setAuthModalOpen(false);
    setAuthModalReason(null);
  }

  const handleOpenHitContext = useCallback((hit: SearchHitGroup, chunkIndex: number) => {
    setContextTarget({
      parentDocId: hit.parent_doc_id,
      chunkIndex,
      title: hit.title,
      sourceType: hit.source_type,
      url: hit.url,
    });
  }, []);

  const handleOpenCitationContext = useCallback((citation: AnswerCitation) => {
    setContextTarget({
      parentDocId: citation.parent_doc_id,
      chunkIndex: citation.chunk_index,
      title: citation.title,
      sourceType: citation.source_type,
      url: citation.url,
    });
  }, []);

  const activeFilterRecord = useMemo(() => buildFilterRecord(filters), [filters]);
  const activeFilterCount = Object.keys(activeFilterRecord).length;
  const activeDateFrom = useMemo(() => computeDateFrom(recency), [recency]);
  const activeSourceTypes = useMemo(
    () => (selectedSource === "all" ? null : [selectedSource]),
    [selectedSource]
  );

  return (
    <div className="min-h-screen flex flex-col bg-slate-50">
      {/* Top Enterprise Header */}
      <header className="sticky top-0 z-20 border-b border-slate-200 bg-white/95 backdrop-blur-sm">
        <div className="mx-auto max-w-6xl px-4 sm:px-6">
          <div className="flex h-14 items-center justify-between gap-4">
            <div className="flex items-center gap-6">
              <button
                type="button"
                onClick={() => setActiveTab("search")}
                className="flex items-center gap-2 text-left"
              >
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-indigo-600 text-xs font-bold text-white shadow-sm">
                  T
                </div>
                <span className="text-base font-bold tracking-tight text-slate-900">
                  Tracehound
                </span>
                <span className="hidden rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600 sm:inline-block">
                  Enterprise Search
                </span>
              </button>

              <nav className="flex items-center gap-1" aria-label="Primary navigation">
                <button
                  type="button"
                  onClick={() => setActiveTab("search")}
                  className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                    activeTab === "search"
                      ? "bg-indigo-50 text-indigo-700"
                      : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
                  }`}
                >
                  Search
                </button>
                <button
                  type="button"
                  onClick={() => setActiveTab("admin")}
                  className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                    activeTab === "admin"
                      ? "bg-indigo-50 text-indigo-700"
                      : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
                  }`}
                >
                  Admin
                </button>
              </nav>
            </div>

            <div className="flex items-center gap-2.5">
              {activeTab === "search" && (
                <span className="hidden items-center gap-1 text-[11px] text-slate-400 md:inline-flex">
                  Press
                  <kbd className="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-600">
                    /
                  </kbd>
                  to search
                </span>
              )}

              <button
                type="button"
                onClick={() => {
                  setAuthModalReason(null);
                  setAuthModalOpen(true);
                }}
                className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
                  hasToken
                    ? "border-emerald-200 bg-emerald-50 text-emerald-800 hover:bg-emerald-100"
                    : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
                }`}
              >
                {hasToken ? (
                  <>
                    <ShieldCheckIcon className="w-3.5 h-3.5 text-emerald-600" />
                    <span>Auth Active</span>
                  </>
                ) : (
                  <>
                    <LockIcon className="w-3.5 h-3.5 text-slate-500" />
                    <span>Auth</span>
                  </>
                )}
              </button>
            </div>
          </div>

          {/* Search Controls Bar (shown on Search tab) */}
          {activeTab === "search" && (
            <div className="space-y-3 pb-3.5 pt-1">
              <form onSubmit={handleFormSubmit} className="flex gap-2">
                <div className="relative flex-1">
                  <SearchIcon className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
                  <input
                    ref={inputRef}
                    type="text"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="Search KBs, Jira tickets, Slack threads, or exact error codes (e.g. ERR_CONN_REFUSED)..."
                    className="w-full rounded-xl border border-slate-300 bg-white py-2.5 pl-10 pr-10 text-sm text-slate-900 shadow-sm transition placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
                  />
                  {query && (
                    <button
                      type="button"
                      onClick={() => {
                        setQuery("");
                        inputRef.current?.focus();
                      }}
                      className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded-md p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-600"
                      aria-label="Clear search query"
                    >
                      <CloseIcon className="w-3.5 h-3.5" />
                    </button>
                  )}
                </div>
                <button
                  type="submit"
                  disabled={loading || !query.trim()}
                  className="rounded-xl bg-indigo-600 px-5 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {loading ? "Searching..." : "Search"}
                </button>
              </form>

              {/* Source Tabs + Recency Pills + Metadata Filter Toggle */}
              <div className="flex flex-wrap items-center justify-between gap-2.5 text-xs">
                <div className="flex flex-wrap items-center gap-1.5" role="tablist" aria-label="Source filter">
                  {sourceTabs.map((src) => {
                    const active = selectedSource === src;
                    return (
                      <button
                        key={src}
                        type="button"
                        role="tab"
                        aria-selected={active}
                        onClick={() => handleSourceSelect(src)}
                        className={`rounded-full px-3 py-1 font-medium transition ${
                          active
                            ? "bg-indigo-600 text-white shadow-sm"
                            : "bg-slate-100 text-slate-600 hover:bg-slate-200 hover:text-slate-900"
                        }`}
                      >
                        {formatSourceLabel(src)}
                      </button>
                    );
                  })}
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  {/* Recency pills */}
                  <div className="inline-flex items-center rounded-lg border border-slate-200 bg-slate-50 p-0.5">
                    {RECENCY_OPTIONS.map((opt) => {
                      const active = recency === opt.value;
                      return (
                        <button
                          key={opt.value}
                          type="button"
                          onClick={() => handleRecencySelect(opt.value)}
                          className={`rounded-md px-2 py-1 text-[11px] font-medium transition ${
                            active
                              ? "bg-white text-indigo-700 shadow-sm"
                              : "text-slate-600 hover:text-slate-900"
                          }`}
                        >
                          {opt.label}
                        </button>
                      );
                    })}
                  </div>

                  {/* Metadata facets toggle */}
                  <button
                    type="button"
                    onClick={() => setShowFilters((prev) => !prev)}
                    className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-medium transition ${
                      showFilters || activeFilterCount > 0
                        ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                        : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                    }`}
                  >
                    <FilterIcon className="w-3 h-3" />
                    <span>Filters</span>
                    {activeFilterCount > 0 && (
                      <span className="rounded-full bg-indigo-600 px-1.5 py-0.5 text-[10px] font-bold text-white">
                        {activeFilterCount}
                      </span>
                    )}
                  </button>
                </div>
              </div>

              {/* Metadata Facet Filter Bar */}
              {showFilters && (
                <form
                  onSubmit={handleApplyMetadataFilters}
                  className="flex flex-wrap items-end gap-3 rounded-xl border border-slate-200 bg-slate-50/80 p-3"
                >
                  <div className="min-w-[150px] flex-1">
                    <label
                      htmlFor="filter-component"
                      className="block text-[11px] font-medium text-slate-600"
                    >
                      Component
                    </label>
                    <input
                      id="filter-component"
                      type="text"
                      value={filters.component}
                      onChange={(e) =>
                        setFilters((prev) => ({ ...prev, component: e.target.value }))
                      }
                      placeholder="e.g. search-api, billing"
                      className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                    />
                  </div>

                  <div className="min-w-[140px] flex-1">
                    <label
                      htmlFor="filter-status"
                      className="block text-[11px] font-medium text-slate-600"
                    >
                      Status
                    </label>
                    <input
                      id="filter-status"
                      type="text"
                      value={filters.status}
                      onChange={(e) =>
                        setFilters((prev) => ({ ...prev, status: e.target.value }))
                      }
                      placeholder="e.g. Resolved, Open"
                      className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                    />
                  </div>

                  <div className="min-w-[150px] flex-1">
                    <label
                      htmlFor="filter-author"
                      className="block text-[11px] font-medium text-slate-600"
                    >
                      Author
                    </label>
                    <input
                      id="filter-author"
                      type="text"
                      value={filters.author}
                      onChange={(e) =>
                        setFilters((prev) => ({ ...prev, author: e.target.value }))
                      }
                      placeholder="e.g. alice, sre-bot"
                      className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                    />
                  </div>

                  <div className="flex items-center gap-2">
                    <button
                      type="submit"
                      className="rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-indigo-700"
                    >
                      Apply
                    </button>
                    {hasActiveMetadataFilters(filters) && (
                      <button
                        type="button"
                        onClick={() => {
                          setFilters(EMPTY_FILTERS);
                          if (query.trim()) {
                            void executeSearch({ filtersOverride: EMPTY_FILTERS });
                          }
                        }}
                        className="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-100"
                      >
                        Reset
                      </button>
                    )}
                  </div>
                </form>
              )}
            </div>
          )}
        </div>
      </header>

      {/* Main Content */}
      <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6">
        {activeTab === "admin" ? (
          <AdminView
            sourcesData={sourcesData}
            onSourcesUpdated={(data) => {
              setSourcesData(data);
              const names = (data.sources ?? []).map((s) => s.source_name).filter(Boolean);
              if (names.length > 0) {
                setSourceTabs(["all", ...Array.from(new Set(names))]);
              }
            }}
            onRequestAuth={(reason) => {
              setAuthModalReason(reason ?? null);
              setAuthModalOpen(true);
            }}
          />
        ) : (
          <>
            {error && (
              <div className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800">
                {error}
              </div>
            )}

            {/* Optional Single-Turn Grounded AI Answer Card (only when llm_enabled) */}
            {sourcesData?.llm_enabled && submittedQuery && (
              <AnswerCard
                query={submittedQuery}
                sourceTypes={activeSourceTypes}
                filters={activeFilterRecord}
                dateFrom={activeDateFrom}
                onOpenCitationContext={handleOpenCitationContext}
              />
            )}

            {/* Active Metadata Filter Chips & Result Stats */}
            {response && (
              <div className="mb-4 flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500">
                <div>
                  <span className="font-semibold text-slate-700">
                    {response.total_returned}
                  </span>{" "}
                  grouped result{response.total_returned === 1 ? "" : "s"} in{" "}
                  <span className="font-mono text-slate-700">{response.took_ms} ms</span>
                </div>

                {(selectedSource !== "all" ||
                  recency !== "any" ||
                  activeFilterCount > 0) && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    {Object.entries(activeFilterRecord).map(([k, v]) => (
                      <span
                        key={k}
                        className="inline-flex items-center gap-1 rounded-full bg-indigo-50 px-2.5 py-0.5 text-[11px] font-medium text-indigo-700 ring-1 ring-indigo-200"
                      >
                        {k}: {v}
                      </span>
                    ))}
                    <button
                      type="button"
                      onClick={handleClearFilters}
                      className="text-[11px] font-medium text-indigo-600 hover:underline"
                    >
                      Clear all filters
                    </button>
                  </div>
                )}
              </div>
            )}

            {/* Welcome / Initial Empty State */}
            {!response && !loading && !error && (
              <div className="mx-auto my-10 max-w-2xl rounded-2xl border border-slate-200 bg-white p-8 text-center shadow-sm">
                <div className="mx-auto mb-3 flex h-11 w-11 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
                  <SearchIcon className="h-5 w-5" />
                </div>
                <h1 className="text-lg font-bold text-slate-900">
                  Search internal engineering knowledge &amp; logs
                </h1>
                <p className="mt-1.5 text-sm text-slate-600">
                  Hybrid dense + BM25 search across Knowledge Base articles, Jira issues, Slack threads, and stack traces.
                </p>
                <div className="mt-5 flex flex-wrap justify-center gap-2">
                  {EXAMPLE_QUERIES.map((example) => (
                    <button
                      key={example}
                      type="button"
                      onClick={() => {
                        setQuery(example);
                        void executeSearch({ queryOverride: example });
                      }}
                      className="rounded-full border border-slate-200 bg-slate-50 px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                    >
                      {example}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* Zero results */}
            {response && !loading && response.results.length === 0 && (
              <div className="rounded-2xl border border-slate-200 bg-white p-10 text-center shadow-sm">
                <p className="text-sm font-semibold text-slate-900">
                  No matching documents found for &ldquo;{response.query}&rdquo;
                </p>
                <p className="mt-1 text-xs text-slate-500">
                  Try broadening your source, recency window, or metadata filters.
                </p>
                {(selectedSource !== "all" ||
                  recency !== "any" ||
                  activeFilterCount > 0) && (
                  <button
                    type="button"
                    onClick={handleClearFilters}
                    className="mt-4 rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                  >
                    Clear filters &amp; search all sources
                  </button>
                )}
              </div>
            )}

            {/* Results List */}
            <div className="space-y-4">
              {response?.results.map((hit) => (
                <ResultCard
                  key={hit.parent_doc_id}
                  hit={hit}
                  query={response.query}
                  onExpandContext={handleOpenHitContext}
                />
              ))}
            </div>
          </>
        )}
      </main>

      {/* Enterprise Sign-In / API Token Modal */}
      <AuthModal
        open={authModalOpen}
        hasToken={hasToken}
        reason={authModalReason}
        onSaveToken={handleSaveToken}
        onSignOut={handleSignOut}
        onClose={() => setAuthModalOpen(false)}
      />

      {/* Document Context Slide-Over Drawer */}
      <DocumentContextDrawer
        target={contextTarget}
        query={submittedQuery}
        onClose={() => setContextTarget(null)}
      />
    </div>
  );
}
