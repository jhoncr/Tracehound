import React, { useEffect, useMemo, useRef, useState } from "react";
import { GatewayHttpError } from "../api/gatewayClient";
import { useWorkbench } from "../context/WorkbenchContext";
import { isSafeLinkUrl } from "../security/safeMarkdown";
import type { SearchAnswerCitation, SearchAnswerRequest } from "../types/contracts";
import { copyTextToClipboard } from "../utils/exportCopy";
import { formatSourceLabel } from "../utils/format";
import {
  AlertTriangleIcon,
  CheckIcon,
  CopyIcon,
  ExternalLinkIcon,
  RefreshIcon,
  SparklesIcon,
  StopCircleIcon,
} from "./Icons";

interface SearchAnswerCardProps {
  query: string;
  sourceTypes: string[] | undefined;
  filters: Record<string, string>;
  dateFrom: string | null;
  onOpenCitationContext: (citation: SearchAnswerCitation) => void;
}

type AnswerStatus = "idle" | "streaming" | "done" | "error" | "unavailable";

export function SearchAnswerCard({
  query,
  sourceTypes,
  filters,
  dateFrom,
  onOpenCitationContext,
}: SearchAnswerCardProps) {
  const { gateway, searchCapabilities } = useWorkbench();
  const [status, setStatus] = useState<AnswerStatus>("idle");
  const [answerText, setAnswerText] = useState("");
  const [modelName, setModelName] = useState<string | null>(null);
  const [citations, setCitations] = useState<SearchAnswerCitation[]>([]);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [copiedAnswer, setCopiedAnswer] = useState(false);
  const [copiedCites, setCopiedCites] = useState(false);
  const abortRef = useRef<AbortController | null>(null);

  const requestKey = useMemo(
    () => JSON.stringify({ query, sourceTypes, filters, dateFrom }),
    [query, sourceTypes, filters, dateFrom]
  );

  useEffect(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    setStatus("idle");
    setAnswerText("");
    setModelName(null);
    setCitations([]);
    setErrorMessage(null);
  }, [requestKey]);

  useEffect(() => () => abortRef.current?.abort(), []);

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

    const payload: SearchAnswerRequest = {
      query: query.trim(),
      source_types: sourceTypes,
      filters: Object.keys(filters).length > 0 ? filters : undefined,
      date_from: dateFrom,
      limit: 8,
      stream: true,
    };

    try {
      const resp = await gateway.streamSearchAnswer(
        payload,
        {
          onDelta: (text) => {
            if (!controller.signal.aborted) {
              setAnswerText((prev) => prev + text);
            }
          },
          onCitations: (c) => {
            if (!controller.signal.aborted) {
              setCitations(c);
            }
          },
          onDone: (finalResp) => {
            if (!controller.signal.aborted) {
              if (finalResp.answer && !answerText) setAnswerText(finalResp.answer);
              if (finalResp.citations?.length) setCitations(finalResp.citations);
              if (finalResp.model) setModelName(finalResp.model);
              setStatus("done");
            }
          },
        },
        controller.signal
      );

      if (!controller.signal.aborted) {
        if (resp.answer) setAnswerText(resp.answer);
        if (resp.citations?.length) setCitations(resp.citations);
        if (resp.model) setModelName(resp.model);
        setStatus("done");
      }
    } catch (err) {
      if (controller.signal.aborted) {
        setStatus((prev) => (prev === "streaming" ? "done" : prev));
        return;
      }
      if (err instanceof GatewayHttpError && (err.status === 501 || err.status === 503)) {
        setStatus("unavailable");
        return;
      }
      setErrorMessage(
        err instanceof Error ? err.message : "Grounded summary service is currently unavailable."
      );
      setStatus("error");
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
    }
  }

  function handleStop() {
    abortRef.current?.abort();
    abortRef.current = null;
    setStatus("done");
  }

  async function handleCopyAnswer() {
    const ok = await copyTextToClipboard(answerText);
    if (ok) {
      setCopiedAnswer(true);
      window.setTimeout(() => setCopiedAnswer(false), 1800);
    }
  }

  async function handleCopyCitations() {
    const lines = citations.map((c) =>
      c.canonical_url ? `[${c.index}] [${c.title}](${c.canonical_url})` : `[${c.index}] ${c.title}`
    );
    const ok = await copyTextToClipboard(lines.join("\n"));
    if (ok) {
      setCopiedCites(true);
      window.setTimeout(() => setCopiedCites(false), 1800);
    }
  }

  const citationMap = useMemo(() => {
    const map = new Map<number, SearchAnswerCitation>();
    for (const c of citations) map.set(c.index, c);
    return map;
  }, [citations]);

  const renderedNodes = useMemo(() => {
    if (!answerText) return null;
    return answerText.split(/(\[\d+\])/g).map((segment, idx) => {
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

  if (status === "unavailable") {
    return null;
  }

  if (status === "idle") {
    return (
      <div className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-indigo-200/80 bg-gradient-to-r from-indigo-50/90 via-white to-violet-50/70 px-4 py-3 shadow-sm">
        <div className="flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-600 text-white shadow-sm">
            <SparklesIcon className="h-4 w-4" />
          </div>
          <div>
            <p className="text-sm font-semibold text-slate-900">Grounded Search Summary</p>
            <p className="text-xs text-slate-600">
              Synthesize a cited single-turn answer directly from {searchCapabilities.display_name}{" "}
              passages.
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={() => void handleSynthesize()}
          className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700"
        >
          <SparklesIcon className="h-3.5 w-3.5" />
          <span>Synthesize Summary</span>
        </button>
      </div>
    );
  }

  return (
    <section
      aria-label="Grounded Search Summary"
      className="mb-5 overflow-hidden rounded-xl border border-indigo-200 bg-white shadow-sm"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-indigo-100 bg-indigo-50/60 px-4 py-2.5">
        <div className="flex items-center gap-2">
          <SparklesIcon className="h-4 w-4 text-indigo-600" />
          <span className="text-xs font-semibold text-slate-900">Grounded Search Summary</span>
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
          {answerText && (
            <button
              type="button"
              onClick={() => void handleCopyAnswer()}
              className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-600 hover:bg-slate-50"
            >
              {copiedAnswer ? (
                <>
                  <CheckIcon className="h-3 w-3 text-emerald-600" />
                  <span className="text-emerald-700">Copied</span>
                </>
              ) : (
                <>
                  <CopyIcon className="h-3 w-3" />
                  <span>Copy</span>
                </>
              )}
            </button>
          )}
          {status === "streaming" ? (
            <button
              type="button"
              onClick={handleStop}
              className="inline-flex items-center gap-1 rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:bg-slate-50"
            >
              <StopCircleIcon className="h-3.5 w-3.5 text-rose-500" />
              <span>Stop</span>
            </button>
          ) : (
            <button
              type="button"
              onClick={() => void handleSynthesize()}
              className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-600 transition hover:bg-slate-50 hover:text-slate-900"
            >
              <RefreshIcon className="h-3 w-3" />
              <span>Regenerate</span>
            </button>
          )}
        </div>
      </div>

      <div className="px-5 py-4">
        {errorMessage && (
          <div className="mb-3 flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900">
            <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
            <div className="flex-1">
              <p className="font-semibold">Summary synthesis unavailable</p>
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
            <div className="mb-2 flex items-center justify-between">
              <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                Cited Sources
              </p>
              <button
                type="button"
                onClick={() => void handleCopyCitations()}
                className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-500 hover:text-indigo-700"
              >
                {copiedCites ? (
                  <>
                    <CheckIcon className="h-3 w-3 text-emerald-600" />
                    <span className="text-emerald-700">Citations Copied</span>
                  </>
                ) : (
                  <>
                    <CopyIcon className="h-3 w-3" />
                    <span>Copy Citations</span>
                  </>
                )}
              </button>
            </div>
            <div className="flex flex-wrap gap-2">
              {citations.map((citation) => (
                <div
                  key={`${citation.index}-${citation.external_doc_id}`}
                  className="inline-flex max-w-full items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1 text-xs text-slate-700"
                >
                  <button
                    type="button"
                    onClick={() => onOpenCitationContext(citation)}
                    className="inline-flex min-w-0 items-center gap-1.5 text-left hover:text-indigo-700"
                  >
                    <span className="shrink-0 rounded bg-indigo-100 px-1.5 py-0.5 font-mono text-[10px] font-bold text-indigo-700">
                      {citation.index}
                    </span>
                    <span className="max-w-[200px] truncate font-medium">{citation.title}</span>
                  </button>
                  {citation.canonical_url && isSafeLinkUrl(citation.canonical_url) && (
                    <a
                      href={citation.canonical_url}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="shrink-0 text-slate-400 hover:text-indigo-600"
                      aria-label={`Open ${citation.title}`}
                    >
                      <ExternalLinkIcon className="h-3 w-3" />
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
