import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { fetchSources, searchKnowledge } from "../api/client";
import type {
  AnswerCitation,
  MetadataFilters,
  RecencyOption,
  SearchHitGroup,
  SearchResponse,
  SourcesResponse,
} from "../api/types";
import {
  DocumentContextModal,
  type DocumentContextTarget,
} from "../components/DocumentContextModal";
import { CloseIcon, FilterIcon, SearchIcon } from "../components/Icons";
import { PinToRoomModal } from "../components/PinToRoomModal";
import { SearchAnswerCard } from "../components/SearchAnswerCard";
import { SearchResultCard } from "../components/SearchResultCard";
import { useAuth } from "../hooks/AuthContext";
import {
  buildFilterRecord,
  computeDateFrom,
  formatSourceLabel,
  hasActiveMetadataFilters,
  RECENCY_OPTIONS,
} from "../utils/format";

const DEFAULT_SOURCE_TABS = ["all", "kb_postgres", "jira", "slack"];

const EMPTY_FILTERS: MetadataFilters = {
  component: "",
  status: "",
  author: "",
};

const EXAMPLE_QUERIES = [
  "ERR_CONN_REFUSED qdrant timeout",
  "OIDC JWKS rotation runbook",
  "Nutanix Objects S3 presigned CORS",
  "vLLM OOM KV cache tuning",
];

function isValidRecency(val: string | null): val is RecencyOption {
  return val === "any" || val === "24h" || val === "7d" || val === "30d" || val === "90d";
}

export function SearchPage() {
  const { user } = useAuth();
  const [searchParams, setSearchParams] = useSearchParams();

  const initialQ = searchParams.get("q") ?? "";
  const initialSource = searchParams.get("source") ?? "all";
  const rawRecency = searchParams.get("recency");
  const initialRecency: RecencyOption = isValidRecency(rawRecency) ? rawRecency : "any";

  const [query, setQuery] = useState(initialQ);
  const [submittedQuery, setSubmittedQuery] = useState(initialQ.trim());
  const [sourceTabs, setSourceTabs] = useState<string[]>(DEFAULT_SOURCE_TABS);
  const [sourcesData, setSourcesData] = useState<SourcesResponse | null>(null);
  const [selectedSource, setSelectedSource] = useState(initialSource);
  const [recency, setRecency] = useState<RecencyOption>(initialRecency);
  const [filters, setFilters] = useState<MetadataFilters>(EMPTY_FILTERS);
  const [showFilters, setShowFilters] = useState(false);

  const [response, setResponse] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [contextTarget, setContextTarget] = useState<DocumentContextTarget | null>(null);
  const [pinTarget, setPinTarget] = useState<SearchHitGroup | null>(null);

  const inputRef = useRef<HTMLInputElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const autoSearchRan = useRef(false);

  useEffect(() => {
    fetchSources()
      .then((data) => {
        setSourcesData(data);
        const names = (data.sources ?? []).map((s) => s.source_name).filter(Boolean);
        if (names.length > 0) {
          setSourceTabs(["all", ...Array.from(new Set(names))]);
        }
      })
      .catch(() => {
        // Keep default tabs if sources endpoint is unavailable
      });
  }, []);

  // Keyboard shortcut: `/` focuses search bar
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (pinTarget) setPinTarget(null);
        else if (contextTarget) setContextTarget(null);
        return;
      }
      if (
        e.key === "/" &&
        !e.metaKey &&
        !e.ctrlKey &&
        !e.altKey &&
        !(e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement)
      ) {
        e.preventDefault();
        inputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [contextTarget, pinTarget]);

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

      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;

      setSubmittedQuery(q);
      setLoading(true);
      setError(null);

      const nextParams = new URLSearchParams();
      nextParams.set("q", q);
      if (activeSource !== "all") nextParams.set("source", activeSource);
      if (activeRecency !== "any") nextParams.set("recency", activeRecency);
      setSearchParams(nextParams, { replace: true });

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
          setError(err instanceof Error ? err.message : "Search request failed.");
        }
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      }
    },
    [query, selectedSource, recency, filters, setSearchParams]
  );

  useEffect(() => {
    if (autoSearchRan.current) return;
    autoSearchRan.current = true;
    if (initialQ.trim()) {
      void executeSearch({
        queryOverride: initialQ,
        sourceOverride: initialSource,
        recencyOverride: initialRecency,
      });
    }
  }, [executeSearch, initialQ, initialRecency, initialSource]);

  useEffect(() => () => abortRef.current?.abort(), []);

  const activeFilterRecord = useMemo(() => buildFilterRecord(filters), [filters]);
  const activeFilterCount = Object.keys(activeFilterRecord).length;
  const activeDateFrom = useMemo(() => computeDateFrom(recency), [recency]);
  const activeSourceTypes = useMemo(
    () => (selectedSource === "all" ? null : [selectedSource]),
    [selectedSource]
  );

  const showAiAnswerCard =
    Boolean(submittedQuery) &&
    (sourcesData?.llm_enabled ?? user?.features?.tracehound_llm_enabled ?? true);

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

  return (
    <div className="flex flex-1 flex-col">
      {/* Search Controls Header */}
      <div className="border-b border-slate-200 bg-white">
        <div className="mx-auto max-w-6xl space-y-3 px-4 py-4 sm:px-6">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void executeSearch();
            }}
            className="flex gap-2"
          >
            <div className="relative flex-1">
              <SearchIcon className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
              <input
                ref={inputRef}
                type="text"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search KBs, Jira tickets, Slack threads, or exact error codes (press / to focus)..."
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
                  <CloseIcon className="h-3.5 w-3.5" />
                </button>
              )}
            </div>

            <button
              type="submit"
              disabled={loading || !query.trim()}
              className="rounded-xl bg-indigo-600 px-5 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-indigo-700 disabled:opacity-50"
            >
              {loading ? "Searching..." : "Search"}
            </button>
          </form>

          {/* Facet & Recency Bar */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-1.5" role="tablist" aria-label="Source facets">
              {sourceTabs.map((src) => {
                const active = selectedSource === src;
                return (
                  <button
                    key={src}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => {
                      setSelectedSource(src);
                      if (query.trim()) void executeSearch({ sourceOverride: src });
                    }}
                    className={`rounded-lg px-2.5 py-1 text-xs font-medium transition ${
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
              <div className="flex items-center rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-[11px]">
                {RECENCY_OPTIONS.map((opt) => (
                  <button
                    key={opt.value}
                    type="button"
                    onClick={() => {
                      setRecency(opt.value);
                      if (query.trim()) void executeSearch({ recencyOverride: opt.value });
                    }}
                    className={`rounded-md px-2 py-1 font-medium transition ${
                      recency === opt.value
                        ? "bg-white text-indigo-700 shadow-sm ring-1 ring-slate-200"
                        : "text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>

              <button
                type="button"
                onClick={() => setShowFilters((v) => !v)}
                className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition ${
                  showFilters || activeFilterCount > 0
                    ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                    : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                }`}
              >
                <FilterIcon className="h-3.5 w-3.5" />
                <span>Filters{activeFilterCount > 0 ? ` (${activeFilterCount})` : ""}</span>
              </button>
            </div>
          </div>

          {showFilters && (
            <form
              onSubmit={(e) => {
                e.preventDefault();
                if (query.trim()) void executeSearch();
              }}
              className="grid grid-cols-1 gap-2.5 rounded-xl border border-slate-200 bg-slate-50/70 p-3 sm:grid-cols-4"
            >
              <input
                type="text"
                value={filters.component}
                onChange={(e) => setFilters((f) => ({ ...f, component: e.target.value }))}
                placeholder="Component (e.g. qdrant)"
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
              />
              <input
                type="text"
                value={filters.status}
                onChange={(e) => setFilters((f) => ({ ...f, status: e.target.value }))}
                placeholder="Status (e.g. Open, Resolved)"
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
              />
              <input
                type="text"
                value={filters.author}
                onChange={(e) => setFilters((f) => ({ ...f, author: e.target.value }))}
                placeholder="Author"
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
              />
              <div className="flex items-center gap-2">
                <button
                  type="submit"
                  className="flex-1 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
                >
                  Apply
                </button>
                {(hasActiveMetadataFilters(filters) ||
                  selectedSource !== "all" ||
                  recency !== "any") && (
                  <button
                    type="button"
                    onClick={handleClearFilters}
                    className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50"
                  >
                    Reset
                  </button>
                )}
              </div>
            </form>
          )}
        </div>
      </div>

      {/* Results Body */}
      <div className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6">
        {error && (
          <div className="mb-5 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
            {error}
          </div>
        )}

        {showAiAnswerCard && (
          <SearchAnswerCard
            query={submittedQuery}
            sourceTypes={activeSourceTypes}
            filters={activeFilterRecord}
            dateFrom={activeDateFrom}
            onOpenCitationContext={(citation: AnswerCitation) =>
              setContextTarget({
                parentDocId: citation.parent_doc_id,
                chunkIndex: citation.chunk_index,
                title: citation.title,
                sourceType: citation.source_type,
                url: citation.url,
              })
            }
          />
        )}

        {!submittedQuery && !loading && (
          <div className="rounded-xl border border-slate-200 bg-white p-8 text-center shadow-sm">
            <div className="mx-auto mb-3 flex h-12 w-12 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
              <SearchIcon className="h-6 w-6" />
            </div>
            <h1 className="text-lg font-bold text-slate-900">Tracehound Enterprise Search</h1>
            <p className="mx-auto mt-1 max-w-lg text-sm text-slate-600">
              Search across Knowledge Base articles, Jira tickets, and Slack threads with hybrid
              dense + BM25 retrieval. Pin any result directly into a Workbench Room for deep
              agent analysis.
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

        {loading && (
          <div className="space-y-4">
            {[1, 2, 3].map((k) => (
              <div
                key={k}
                className="h-36 animate-pulse rounded-xl border border-slate-200 bg-white p-5"
              />
            ))}
          </div>
        )}

        {!loading && response && (
          <>
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500">
              <span>
                Showing <strong className="text-slate-800">{response.results.length}</strong>{" "}
                grouped documents for &ldquo;
                <span className="font-medium text-slate-800">{response.query}</span>&rdquo;
              </span>
              <span className="font-mono text-[11px] text-slate-400">
                {response.took_ms} ms
              </span>
            </div>

            {response.results.length === 0 ? (
              <div className="rounded-xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-600 shadow-sm">
                No matching documents found. Try broadening your query or clearing active facets.
              </div>
            ) : (
              <div className="space-y-4">
                {response.results.map((hit) => (
                  <SearchResultCard
                    key={hit.parent_doc_id}
                    hit={hit}
                    query={response.query}
                    onExpandContext={(h, chunkIdx) =>
                      setContextTarget({
                        parentDocId: h.parent_doc_id,
                        chunkIndex: chunkIdx,
                        title: h.title,
                        sourceType: h.source_type,
                        url: h.url,
                      })
                    }
                    onPinToRoom={(h) => setPinTarget(h)}
                  />
                ))}
              </div>
            )}
          </>
        )}
      </div>

      <DocumentContextModal
        target={contextTarget}
        query={submittedQuery}
        onClose={() => setContextTarget(null)}
      />
      <PinToRoomModal hit={pinTarget} onClose={() => setPinTarget(null)} />
    </div>
  );
}
