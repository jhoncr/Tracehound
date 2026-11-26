import React, { useEffect, useMemo, useRef, useState } from "react";
import { streamAnswer } from "../api";
import type { AnswerCitation, AnswerRequestPayload } from "../types";
import { formatSourceLabel, isSafeHttpUrl } from "../utils";
import {
  AlertTriangleIcon,
  ExternalLinkIcon,
  RefreshIcon,
  SparklesIcon,
  StopCircleIcon,
} from "./Icons";

interface AnswerCardProps {
  query: string;
  sourceTypes: string[] | null;
  filters: Record<string, string>;
  dateFrom: string | null;
  onOpenCitationContext: (citation: AnswerCitation) => void;
}

type AnswerStatus = "idle" | "streaming" | "done" | "error";

export function AnswerCard({
  query,
  sourceTypes,
  filters,
  dateFrom,
  onOpenCitationContext,
}: AnswerCardProps) {
  const [status, setStatus] = useState<AnswerStatus>("idle");
  const [answerText, setAnswerText] = useState("");
  const [modelName, setModelName] = useState<string | null>(null);
  const [citations, setCitations] = useState<AnswerCitation[]>([]);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const requestKey = useMemo(
    () => JSON.stringify({ query, sourceTypes, filters, dateFrom }),
    [query, sourceTypes, filters, dateFrom]
  );

  // Abort and reset whenever the active search parameters change
  useEffect(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    setStatus("idle");
    setAnswerText("");
    setModelName(null);
    setCitations([]);
    setErrorMessage(null);
  }, [requestKey]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  async function handleSynthesize() {
    if (!query.trim()) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    setStatus("streaming");
    setAnswerText("");
    setModelName(null);
    setCitations([]);
    setErrorMessage(null);

    const payload: AnswerRequestPayload = {
      query: query.trim(),
      source_types: sourceTypes,
      filters: Object.keys(filters).length > 0 ? filters : undefined,
      date_from: dateFrom,
      limit: 8,
      stream: true,
    };

    let sawStreamError = false;
    try {
      await streamAnswer(
        payload,
        {
          onEvent: (event) => {
            if (controller.signal.aborted) return;
            if (event.type === "citations") {
              setModelName(event.model);
              setCitations(event.citations);
            } else if (event.type === "delta") {
              setAnswerText((prev) => prev + event.text);
            } else if (event.type === "error") {
              sawStreamError = true;
              setErrorMessage(event.message || "AI answer synthesis failed.");
              setStatus("error");
            } else if (event.type === "done") {
              if (!sawStreamError) {
                setStatus("done");
              }
            }
          },
        },
        controller.signal
      );
      if (!controller.signal.aborted && !sawStreamError) {
        setStatus("done");
      }
    } catch (err) {
      if (controller.signal.aborted) {
        setStatus((prev) => (prev === "streaming" ? "done" : prev));
        return;
      }
      const message =
        err instanceof Error
          ? err.message
          : "On-prem vLLM chat cluster is currently unavailable.";
      setErrorMessage(message);
      setStatus("error");
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
    }
  }

  function handleStop() {
    abortRef.current?.abort();
    abortRef.current = null;
    setStatus("done");
  }

  const citationMap = useMemo(() => {
    const map = new Map<number, AnswerCitation>();
    for (const c of citations) {
      map.set(c.index, c);
    }
    return map;
  }, [citations]);

  /**
   * Renders streamed answer text with inline [1] citation pills as safe React elements.
   */
  const renderedNodes = useMemo(() => {
    if (!answerText) return null;
    const segments = answerText.split(/(\[\d+\])/g);
    return segments.map((segment, idx) => {
      const match = /^\[(\d+)\]$/.exec(segment);
      if (match) {
        const citationIndex = Number(match[1]);
        const citation = citationMap.get(citationIndex);
        if (citation) {
          return (
            <button
              key={idx}
              type="button"
              onClick={() => onOpenCitationContext(citation)}
              title={`${citation.title} (${formatSourceLabel(citation.source_type)})`}
              className="mx-0.5 inline-flex items-center rounded-md bg-indigo-100 px-1.5 py-0.5 align-baseline font-mono text-[11px] font-semibold text-indigo-700 transition hover:bg-indigo-200 hover:text-indigo-900"
            >
              {citationIndex}
            </button>
          );
        }
      }
      return <React.Fragment key={idx}>{segment}</React.Fragment>;
    });
  }, [answerText, citationMap, onOpenCitationContext]);

  if (status === "idle") {
    return (
      <div className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-indigo-200/80 bg-gradient-to-r from-indigo-50/90 via-white to-violet-50/70 px-4 py-3 shadow-sm">
        <div className="flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-600 text-white shadow-sm">
            <SparklesIcon className="w-4 h-4" />
          </div>
          <div>
            <p className="text-sm font-semibold text-slate-900">
              Grounded AI Answer
            </p>
            <p className="text-xs text-slate-600">
              Synthesize a cited summary from the top retrieved passages on demand.
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={() => void handleSynthesize()}
          className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700"
        >
          <SparklesIcon className="w-3.5 h-3.5" />
          <span>Synthesize AI Answer</span>
        </button>
      </div>
    );
  }

  return (
    <section
      aria-label="Grounded AI Answer"
      className="mb-5 overflow-hidden rounded-xl border border-indigo-200 bg-white shadow-sm"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-indigo-100 bg-indigo-50/60 px-4 py-2.5">
        <div className="flex items-center gap-2">
          <SparklesIcon className="w-4 h-4 text-indigo-600" />
          <span className="text-xs font-semibold text-slate-900">AI Grounded Answer</span>
          {modelName && (
            <span className="rounded-full bg-white px-2 py-0.5 font-mono text-[11px] text-slate-600 ring-1 ring-slate-200">
              {modelName}
            </span>
          )}
          {status === "streaming" && (
            <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-indigo-700">
              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-indigo-600" />
              Streaming...
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
          {status === "streaming" ? (
            <button
              type="button"
              onClick={handleStop}
              className="inline-flex items-center gap-1 rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:bg-slate-50"
            >
              <StopCircleIcon className="w-3.5 h-3.5 text-red-500" />
              <span>Stop</span>
            </button>
          ) : (
            <button
              type="button"
              onClick={() => void handleSynthesize()}
              className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-600 transition hover:bg-slate-50 hover:text-slate-900"
            >
              <RefreshIcon className="w-3 h-3" />
              <span>Regenerate</span>
            </button>
          )}
        </div>
      </div>

      <div className="px-5 py-4">
        {errorMessage && (
          <div className="mb-3 flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900">
            <AlertTriangleIcon className="mt-0.5 w-4 h-4 shrink-0 text-amber-600" />
            <div className="flex-1">
              <p className="font-semibold">AI synthesis unavailable</p>
              <p className="mt-0.5 text-amber-800">{errorMessage}</p>
            </div>
          </div>
        )}

        {answerText ? (
          <div className="whitespace-pre-line text-sm leading-relaxed text-slate-800">
            {renderedNodes}
            {status === "streaming" && (
              <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-indigo-500 align-middle" />
            )}
          </div>
        ) : status === "streaming" ? (
          <div className="space-y-2 py-1">
            <div className="h-3 w-3/4 animate-pulse rounded bg-slate-200" />
            <div className="h-3 w-full animate-pulse rounded bg-slate-100" />
            <div className="h-3 w-2/3 animate-pulse rounded bg-slate-100" />
          </div>
        ) : null}

        {citations.length > 0 && (
          <div className="mt-4 border-t border-slate-100 pt-3">
            <p className="mb-2 text-[11px] font-semibold uppercase tracking-wide text-slate-400">
              Cited Sources
            </p>
            <div className="flex flex-wrap gap-2">
              {citations.map((citation) => (
                <div
                  key={`${citation.index}-${citation.parent_doc_id}`}
                  className="inline-flex max-w-full items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1 text-xs text-slate-700"
                >
                  <button
                    type="button"
                    onClick={() => onOpenCitationContext(citation)}
                    className="inline-flex min-w-0 items-center gap-1.5 text-left hover:text-indigo-700"
                    title={`Inspect chunk context for ${citation.title}`}
                  >
                    <span className="shrink-0 rounded bg-indigo-100 px-1.5 py-0.5 font-mono text-[10px] font-bold text-indigo-700">
                      {citation.index}
                    </span>
                    <span className="truncate max-w-[200px] font-medium">{citation.title}</span>
                  </button>
                  {isSafeHttpUrl(citation.url) && (
                    <a
                      href={citation.url}
                      target="_blank"
                      rel="noreferrer"
                      className="shrink-0 text-slate-400 hover:text-indigo-600"
                      aria-label={`Open ${citation.title} in new tab`}
                    >
                      <ExternalLinkIcon className="w-3 h-3" />
                    </a>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
