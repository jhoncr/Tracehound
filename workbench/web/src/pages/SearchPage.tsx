import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  DocumentContextModal,
  type DocumentContextTarget,
} from "../components/DocumentContextModal";
import {
  ArrowRightIcon,
  CloseIcon,
  FilterIcon,
  FolderIcon,
  SearchIcon,
  SparklesIcon,
} from "../components/Icons";
import { PinToRoomModal } from "../components/PinToRoomModal";
import { SearchAnswerCard } from "../components/SearchAnswerCard";
import { SearchResultCard } from "../components/SearchResultCard";
import { useWorkbench } from "../context/WorkbenchContext";
import type {
  Room,
  SearchAnswerCitation,
  SearchHit,
  SearchQueryResponse,
} from "../types/contracts";
import {
  buildFilterRecord,
  computeDateFrom,
  formatSourceLabel,
  hasActiveMetadataFilters,
  RECENCY_OPTIONS,
  type MetadataFilters,
  type RecencyOption,
} from "../utils/format";

const EMPTY_FILTERS: MetadataFilters = {
  component: "",
  status: "",
  author: "",
};

const EXAMPLE_QUERIES = [
  "ERR_CONN_REFUSED qdrant timeout",
  "OIDC JWKS rotation runbook",
  "vLLM OOM KV cache tuning",
  "incident postmortem database failover",
];

function isValidRecency(val: string | null): val is RecencyOption {
  return val === "any" || val === "24h" || val === "7d" || val === "30d" || val === "90d";
}

export function SearchPage() {
  const navigate = useNavigate();
  const { gateway, repo, searchCapabilities, booting } = useWorkbench();
  const [searchParams, setSearchParams] = useSearchParams();

  const initialQ = searchParams.get("q") ?? "";
  const initialSource = searchParams.get("source") ?? "all";
  const rawRecency = searchParams.get("recency");
  const initialRecency: RecencyOption = isValidRecency(rawRecency) ? rawRecency : "any";

  const [query, setQuery] = useState(initialQ);
  const [submittedQuery, setSubmittedQuery] = useState(initialQ.trim());
  const [selectedSource, setSelectedSource] = useState(initialSource);
  const [recency, setRecency] = useState<RecencyOption>(initialRecency);
  const [filters, setFilters] = useState<MetadataFilters>(EMPTY_FILTERS);
  const [showFilters, setShowFilters] = useState(false);

  const [response, setResponse] = useState<SearchQueryResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [contextTarget, setContextTarget] = useState<DocumentContextTarget | null>(null);
  const [pinTarget, setPinTarget] = useState<SearchHit | null>(null);
  const [selectedHitIds, setSelectedHitIds] = useState<string[]>([]);

  // Continue-in-Room modal state
  const [continueOpen, setContinueOpen] = useState(false);
  const [existingRooms, setExistingRooms] = useState<Room[]>([]);
  const [continueMode, setContinueMode] = useState<"new" | "existing">("new");
  const [targetRoomId, setTargetRoomId] = useState<string>("");
  const [newRoomName, setNewRoomName] = useState("");
  const [continuing, setContinuing] = useState(false);

  const inputRef = useRef<HTMLInputElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const autoSearchRan = useRef(false);

  const sourceTabs = useMemo(() => {
    const names = (searchCapabilities.sources ?? [])
      .map((s) => s.source_type || s.name)
      .filter(Boolean);
    return ["all", ...Array.from(new Set(names))];
  }, [searchCapabilities.sources]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (continueOpen) setContinueOpen(false);
        else if (pinTarget) setPinTarget(null);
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
  }, [contextTarget, continueOpen, pinTarget]);

  const executeSearch = useCallback(
    async (opts?: {
      queryOverride?: string;
      sourceOverride?: string;
      recencyOverride?: RecencyOption;
      filtersOverride?: MetadataFilters;
    }) => {
      if (!searchCapabilities.enabled) return;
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
      setSelectedHitIds([]);

      const nextParams = new URLSearchParams();
      nextParams.set("q", q);
      if (activeSource !== "all") nextParams.set("source", activeSource);
      if (activeRecency !== "any") nextParams.set("recency", activeRecency);
      setSearchParams(nextParams, { replace: true });

      try {
        const filterRecord = buildFilterRecord(activeFilters);
        const data = await gateway.searchQuery(
          {
            query: q,
            source_types: activeSource === "all" ? undefined : [activeSource],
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
    [filters, gateway, query, recency, searchCapabilities.enabled, selectedSource, setSearchParams]
  );

  useEffect(() => {
    if (!searchCapabilities.enabled || autoSearchRan.current) return;
    autoSearchRan.current = true;
    if (initialQ.trim()) {
      void executeSearch({
        queryOverride: initialQ,
        sourceOverride: initialSource,
        recencyOverride: initialRecency,
      });
    }
  }, [executeSearch, initialQ, initialRecency, initialSource, searchCapabilities.enabled]);

  useEffect(() => () => abortRef.current?.abort(), []);

  const activeFilterRecord = useMemo(() => buildFilterRecord(filters), [filters]);
  const activeFilterCount = Object.keys(activeFilterRecord).length;
  const activeDateFrom = useMemo(() => computeDateFrom(recency), [recency]);
  const activeSourceTypes = useMemo(
    () => (selectedSource === "all" ? undefined : [selectedSource]),
    [selectedSource]
  );

  function toggleSelectHit(hit: SearchHit) {
    setSelectedHitIds((prev) =>
      prev.includes(hit.external_doc_id)
        ? prev.filter((id) => id !== hit.external_doc_id)
        : [...prev, hit.external_doc_id]
    );
  }

  async function openContinueModal() {
    setNewRoomName(submittedQuery ? `Investigation: ${submittedQuery.slice(0, 50)}` : "Search Workspace");
    setContinueMode("new");
    try {
      const rooms = await repo.listRooms();
      setExistingRooms(rooms);
      if (rooms.length > 0) setTargetRoomId(rooms[0].id);
    } catch {
      setExistingRooms([]);
    }
    setContinueOpen(true);
  }

  async function handleConfirmContinueInRoom(e: React.FormEvent) {
    e.preventDefault();
    setContinuing(true);
    try {
      const allHits = response?.results ?? [];
      const hitsToPin =
        selectedHitIds.length > 0
          ? allHits.filter((h) => selectedHitIds.includes(h.external_doc_id))
          : allHits.slice(0, 3);

      let roomId = targetRoomId;
      if (continueMode === "new" || !roomId) {
        const created = await repo.createRoom({
          name: newRoomName.trim() || `Search: ${submittedQuery.slice(0, 48)}`,
          description: submittedQuery
            ? `Seeded from enterprise search query: "${submittedQuery}"`
            : "Created from Enterprise Search",
          defaultSearchScope: selectedSource === "all" ? [] : [selectedSource],
        });
        roomId = created.id;
      }

      for (const hit of hitsToPin) {
        const excerptSnapshot =
          hit.excerpt_snapshot ||
          hit.snippets
            .map((s) => s.text)
            .join("\n\n")
            .slice(0, 1200);
        await repo.pinDoc({
          roomId,
          provider: hit.provider,
          externalDocId: hit.external_doc_id,
          title: hit.title,
          sourceType: hit.source_type,
          canonicalUrl: hit.canonical_url,
          excerptSnapshot,
          note: submittedQuery ? `From search: "${submittedQuery}"` : "",
        });
      }

      const chat = await repo.createChat(
        roomId,
        submittedQuery ? submittedQuery.slice(0, 64) : "Search Follow-Up"
      );

      setContinueOpen(false);
      navigate(`/rooms/${roomId}/chats/${chat.id}`, {
        state: { initialPrompt: submittedQuery },
      });
    } finally {
      setContinuing(false);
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

  // Graceful disabled state when search.provider === "none"
  if (!booting && !searchCapabilities.enabled) {
    return (
      <div className="mx-auto flex w-full max-w-2xl flex-1 flex-col items-center justify-center px-6 py-16 text-center">
        <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-2xl bg-slate-100 text-slate-500">
          <SearchIcon className="h-6 w-6" />
        </div>
        <h1 className="text-lg font-bold text-slate-900">Enterprise Search Disabled</h1>
        <p className="mt-1.5 text-sm text-slate-600">
          Your administrator has configured <code className="font-mono text-xs">search.provider: none</code>{" "}
          in <code className="font-mono text-xs">gateway.yaml</code>. Local Rooms, PDF/artifact
          search, Skills, MCP servers, and isolated Python execution remain fully available.
        </p>
        <button
          type="button"
          onClick={() => navigate("/rooms")}
          className="mt-5 inline-flex items-center gap-2 rounded-xl bg-indigo-600 px-4 py-2.5 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700"
        >
          <FolderIcon className="h-4 w-4" />
          <span>Go to Local Rooms</span>
        </button>
      </div>
    );
  }

  const hitsSelectedCount = selectedHitIds.length;
  const showAiAnswerCard = Boolean(submittedQuery) && searchCapabilities.supports_answer;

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
                placeholder={`Search ${searchCapabilities.display_name} — works immediately without an LLM token (press / to focus)...`}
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
            <div
              className="flex flex-wrap items-center gap-1.5"
              role="tablist"
              aria-label="Source facets"
            >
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
            onOpenCitationContext={(citation: SearchAnswerCitation) =>
              setContextTarget({
                externalDocId: citation.external_doc_id,
                chunkIndex: citation.chunk_index,
                title: citation.title,
                sourceType: citation.source_type,
                canonicalUrl: citation.canonical_url,
                provider: citation.provider,
              })
            }
          />
        )}

        {!submittedQuery && !loading && (
          <div className="rounded-xl border border-slate-200 bg-white p-8 text-center shadow-sm">
            <div className="mx-auto mb-3 flex h-12 w-12 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
              <SearchIcon className="h-6 w-6" />
            </div>
            <h1 className="text-lg font-bold text-slate-900">{searchCapabilities.display_name}</h1>
            <p className="mx-auto mt-1 max-w-lg text-sm text-slate-600">
              Hybrid dense + BM25 search across internal knowledge bases, tickets, and threads.
              Works out-of-the-box with zero LLM token required — pin results or continue directly
              in a local Workbench Room.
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
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white px-4 py-2.5 text-xs shadow-sm">
              <div className="flex flex-wrap items-center gap-2 text-slate-600">
                <span>
                  Showing <strong className="text-slate-900">{response.results.length}</strong>{" "}
                  results for &ldquo;
                  <span className="font-medium text-slate-900">{response.query}</span>&rdquo;
                </span>
                <span className="font-mono text-[11px] text-slate-400">
                  ({response.took_ms} ms &middot; {response.provider})
                </span>
              </div>

              <button
                type="button"
                onClick={() => void openContinueModal()}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700"
              >
                <SparklesIcon className="h-3.5 w-3.5" />
                <span>
                  Continue in Room
                  {hitsSelectedCount > 0
                    ? ` (${hitsSelectedCount} selected)`
                    : response.results.length > 0
                    ? ` (top ${Math.min(3, response.results.length)})`
                    : ""}
                </span>
                <ArrowRightIcon className="h-3.5 w-3.5" />
              </button>
            </div>

            {response.results.length === 0 ? (
              <div className="rounded-xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-600 shadow-sm">
                No matching documents found. Try broadening your query or clearing active facets.
              </div>
            ) : (
              <div className="space-y-4">
                {response.results.map((hit) => (
                  <SearchResultCard
                    key={hit.external_doc_id}
                    hit={hit}
                    query={response.query}
                    selectedForRoom={selectedHitIds.includes(hit.external_doc_id)}
                    onToggleSelectForRoom={toggleSelectHit}
                    onExpandContext={(h, chunkIdx) =>
                      setContextTarget({
                        externalDocId: h.external_doc_id,
                        chunkIndex: chunkIdx,
                        title: h.title,
                        sourceType: h.source_type,
                        canonicalUrl: h.canonical_url,
                        excerptSnapshot: h.excerpt_snapshot,
                        provider: h.provider,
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

      {/* Continue in Room Modal */}
      {continueOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-sm"
          role="dialog"
          aria-modal="true"
          aria-labelledby="continue-room-title"
          onClick={() => setContinueOpen(false)}
        >
          <div
            className="w-full max-w-lg rounded-xl border border-slate-200 bg-white shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
              <div className="flex items-center gap-2">
                <SparklesIcon className="h-4 w-4 text-indigo-600" />
                <h2 id="continue-room-title" className="text-sm font-bold text-slate-900">
                  Continue Investigation in a Room
                </h2>
              </div>
              <button
                type="button"
                onClick={() => setContinueOpen(false)}
                className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                aria-label="Close modal"
              >
                <CloseIcon className="h-4 w-4" />
              </button>
            </div>

            <form onSubmit={(e) => void handleConfirmContinueInRoom(e)} className="space-y-4 p-5">
              <p className="text-xs text-slate-600">
                Pins{" "}
                <strong>
                  {hitsSelectedCount > 0
                    ? `${hitsSelectedCount} selected`
                    : `top ${Math.min(3, response?.results.length ?? 0)}`}
                </strong>{" "}
                documents (with cached excerpt snapshots) and opens a chat pre-filled with{" "}
                <span className="font-mono text-slate-800">&ldquo;{submittedQuery}&rdquo;</span>.
              </p>

              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => setContinueMode("new")}
                  className={`flex-1 rounded-lg border px-3 py-2 text-xs font-semibold ${
                    continueMode === "new"
                      ? "border-indigo-500 bg-indigo-50 text-indigo-700"
                      : "border-slate-200 text-slate-600 hover:bg-slate-50"
                  }`}
                >
                  Create New Room
                </button>
                <button
                  type="button"
                  disabled={existingRooms.length === 0}
                  onClick={() => setContinueMode("existing")}
                  className={`flex-1 rounded-lg border px-3 py-2 text-xs font-semibold disabled:opacity-40 ${
                    continueMode === "existing"
                      ? "border-indigo-500 bg-indigo-50 text-indigo-700"
                      : "border-slate-200 text-slate-600 hover:bg-slate-50"
                  }`}
                >
                  Existing Room ({existingRooms.length})
                </button>
              </div>

              {continueMode === "new" ? (
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    New Room Name
                  </label>
                  <input
                    type="text"
                    required
                    value={newRoomName}
                    onChange={(e) => setNewRoomName(e.target.value)}
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                  />
                </div>
              ) : (
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Choose Room
                  </label>
                  <select
                    value={targetRoomId}
                    onChange={(e) => setTargetRoomId(e.target.value)}
                    className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                  >
                    {existingRooms.map((r) => (
                      <option key={r.id} value={r.id}>
                        {r.name}
                      </option>
                    ))}
                  </select>
                </div>
              )}

              <div className="flex items-center justify-end gap-2 border-t border-slate-100 pt-3">
                <button
                  type="button"
                  onClick={() => setContinueOpen(false)}
                  className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={continuing}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  <span>{continuing ? "Opening Room..." : "Open in Room"}</span>
                  <ArrowRightIcon className="h-3.5 w-3.5" />
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      <DocumentContextModal
        target={contextTarget}
        query={submittedQuery}
        onClose={() => setContextTarget(null)}
      />
      <PinToRoomModal hit={pinTarget} onClose={() => setPinTarget(null)} />
    </div>
  );
}
