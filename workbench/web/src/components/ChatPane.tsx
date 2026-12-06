import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { runAgentTurn } from "../agent/agentLoop";
import { computeContextBudget, type ContextBudgetSnapshot } from "../agent/contextBudget";
import { useWorkbench } from "../context/WorkbenchContext";
import type {
  Artifact,
  Chat,
  Citation,
  DiscoveredModel,
  Message,
  PendingApproval,
  PinnedDoc,
  Room,
} from "../types/contracts";
import { copyTextToClipboard, formatChatAsShareableSummary } from "../utils/exportCopy";
import { formatTokenCount } from "../utils/format";
import { ApprovalCard } from "./ApprovalCard";
import {
  AlertTriangleIcon,
  CheckIcon,
  CloseIcon,
  CopyIcon,
  CpuIcon,
  KeyIcon,
  PaperclipIcon,
  PlayIcon,
  RefreshIcon,
  SendIcon,
  ShareIcon,
  SparklesIcon,
  StopCircleIcon,
  TerminalIcon,
} from "./Icons";
import { SafeMarkdown } from "./SafeMarkdown";
import { SandboxTerminalPanel } from "./SandboxTerminalPanel";

interface ChatPaneProps {
  room: Room;
  chat: Chat | null;
  artifacts: Artifact[];
  pins: PinnedDoc[];
  attachedArtifactIds: string[];
  initialPrompt?: string;
  onToggleAttachArtifact: (artifactId: string) => void;
  onClearAttachments: () => void;
  onCreateFirstChat: (title?: string) => Promise<Chat | null>;
  onRoomUpdated: (room: Room) => void;
  onCitationClick: (citation: Citation) => void;
  onArtifactProduced: (artifact: Artifact) => void;
  onOpenArtifactById: (artifactId: string) => void;
}

export function ChatPane({
  room,
  chat,
  artifacts,
  pins,
  attachedArtifactIds,
  initialPrompt,
  onToggleAttachArtifact,
  onClearAttachments,
  onCreateFirstChat,
  onRoomUpdated,
  onCitationClick,
  onArtifactProduced,
  onOpenArtifactById,
}: ChatPaneProps) {
  const {
    repo,
    deviceStore,
    gateway,
    searchManager,
    executor,
    catalog,
    searchCapabilities,
    models,
    selectedModel,
    selectModel,
    hasLlmToken,
    llmConnectionState,
    openOnboarding,
    markTokenExpired,
    resetPythonRuntime,
    workspaceVersion,
  } = useWorkbench();

  const [messages, setMessages] = useState<Message[]>([]);
  const [draftAssistant, setDraftAssistant] = useState<Partial<Message> | null>(null);
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [pausedReason, setPausedReason] = useState<
    "max_steps" | "token_expired" | "aborted" | "error" | null
  >(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [lastUserPrompt, setLastUserPrompt] = useState<string>("");

  const [input, setInput] = useState(initialPrompt || "");
  const [attachMenuOpen, setAttachMenuOpen] = useState(false);
  const [budget, setBudget] = useState<ContextBudgetSnapshot | null>(null);

  const [liveApproval, setLiveApproval] = useState<PendingApproval | null>(null);
  const approvalResolverRef = useRef<((decision: "approved" | "denied") => void) | null>(null);

  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [copiedSummary, setCopiedSummary] = useState(false);
  const [resettingPython, setResettingPython] = useState(false);
  const [pythonResetNotice, setPythonResetNotice] = useState<string | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const consumedInitialPromptRef = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (initialPrompt && consumedInitialPromptRef.current !== initialPrompt) {
      consumedInitialPromptRef.current = initialPrompt;
      setInput(initialPrompt);
    }
  }, [initialPrompt]);

  const activeModel: DiscoveredModel = useMemo(() => {
    const chatModel = chat?.modelId ? models.find((m) => m.id === chat.modelId) : undefined;
    if (chatModel) return chatModel;
    if (selectedModel) return selectedModel;
    return {
      id: "default-model",
      displayName: "No model discovered",
      contextWindow: catalog.models.default_capabilities.context_window,
      defaultMaxTokens: catalog.models.default_capabilities.default_max_tokens,
      supportsVision: catalog.models.default_capabilities.supports_vision,
      supportsTools: catalog.models.default_capabilities.supports_tools,
      supportsReasoning: catalog.models.default_capabilities.supports_reasoning,
      recommended: false,
      source: "catalog",
    };
  }, [catalog.models.default_capabilities, chat?.modelId, models, selectedModel]);

  const loadMessages = useCallback(
    async (targetChatId: string) => {
      setLoading(true);
      setErrorMessage(null);
      try {
        const list = await repo.listMessages(targetChatId);
        list.sort((a, b) => a.seq - b.seq);
        setMessages(list);
      } catch (err) {
        setErrorMessage(err instanceof Error ? err.message : "Failed to load chat history.");
      } finally {
        setLoading(false);
      }
    },
    [repo]
  );

  useEffect(() => {
    abortRef.current?.abort();
    setStreaming(false);
    setDraftAssistant(null);
    setLiveApproval(null);
    approvalResolverRef.current = null;
    setPausedReason(null);
    setErrorMessage(null);

    if (!chat?.id) {
      setMessages([]);
      return;
    }
    void loadMessages(chat.id);
  }, [chat?.id, loadMessages]);

  // Cross-tab sync refresh when not actively streaming
  useEffect(() => {
    if (!chat?.id || streaming) return;
    void repo
      .listMessages(chat.id)
      .then((list) => {
        list.sort((a, b) => a.seq - b.seq);
        setMessages(list);
      })
      .catch(() => {});
  }, [workspaceVersion, chat?.id, repo, streaming]);

  // Compute live Context Budget estimate whenever history or selected model changes
  useEffect(() => {
    const serialized = messages.map((m) => ({ role: m.role, content: m.content }));
    if (input.trim()) {
      serialized.push({ role: "user", content: input });
    }
    const snap = computeContextBudget(
      serialized,
      activeModel.contextWindow,
      activeModel.defaultMaxTokens
    );
    setBudget(snap);
  }, [messages, input, activeModel.contextWindow, activeModel.defaultMaxTokens]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, draftAssistant?.content, liveApproval?.id]);

  useEffect(() => () => abortRef.current?.abort(), []);

  async function handleModelChange(nextModelId: string) {
    await selectModel(nextModelId);
    if (chat) {
      await repo.updateChat(chat.id, { modelId: nextModelId }).catch(() => {});
    }
  }

  async function handleToggleAutoRunPython() {
    try {
      const updated = await repo.updateRoom(room.id, { autoRunPython: !room.autoRunPython });
      onRoomUpdated(updated);
    } catch {
      // Ignore error
    }
  }

  async function handleResetPythonRuntime() {
    setResettingPython(true);
    setPythonResetNotice(null);
    try {
      await resetPythonRuntime(chat?.id || room.id);
      setPythonResetNotice("Python runtime reset cleanly.");
      window.setTimeout(() => setPythonResetNotice(null), 2500);
    } finally {
      setResettingPython(false);
    }
  }

  async function handleCopyShareableSummary() {
    if (!chat) return;
    const summary = formatChatAsShareableSummary(room, chat, messages, pins);
    const ok = await copyTextToClipboard(summary);
    if (ok) {
      setCopiedSummary(true);
      window.setTimeout(() => setCopiedSummary(false), 2200);
    }
  }

  async function handleCopyMessage(key: string, text: string) {
    const ok = await copyTextToClipboard(text);
    if (ok) {
      setCopiedId(key);
      window.setTimeout(() => setCopiedId((prev) => (prev === key ? null : prev)), 1800);
    }
  }

  async function executeTurn(promptText: string, clearComposerOnStart: boolean) {
    const cleaned = promptText.trim();
    if (!cleaned || streaming) return;

    if (!hasLlmToken) {
      openOnboarding();
      return;
    }

    let activeChat = chat;
    if (!activeChat) {
      activeChat = await onCreateFirstChat(cleaned.slice(0, 64));
      if (!activeChat) return;
    }

    setLastUserPrompt(cleaned);
    if (clearComposerOnStart) {
      setInput("");
    }
    setAttachMenuOpen(false);
    setErrorMessage(null);
    setPausedReason(null);
    setStreaming(true);
    setDraftAssistant({
      id: `draft-${Date.now()}`,
      chatId: activeChat.id,
      role: "assistant",
      content: "",
      reasoningContent: "",
      model: activeModel.id,
      ragOnlyMode: !activeModel.supportsTools,
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [],
      producedArtifactIds: [],
    });

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const result = await runAgentTurn({
        room,
        chat: activeChat,
        userPrompt: cleaned,
        model: activeModel,
        catalog,
        searchCapabilities,
        repo,
        deviceStore,
        gateway,
        searchManager,
        executor,
        attachedArtifactIds: [...attachedArtifactIds],
        maxSteps: 8,
        signal: controller.signal,
        onAssistantDraft: (draft) => {
          setDraftAssistant((prev) => ({
            ...prev,
            ...draft,
          }));
        },
        onBudgetUpdate: (nextBudget) => {
          setBudget(nextBudget);
        },
        onApprovalRequested: (approval) => {
          setLiveApproval(approval);
          return new Promise<"approved" | "denied">((resolve) => {
            approvalResolverRef.current = resolve;
          });
        },
        onArtifactCreated: (artifact) => {
          onArtifactProduced(artifact);
        },
        onTokenExpired: () => {
          markTokenExpired();
          setPausedReason("token_expired");
          // Restore unsent draft if composer was cleared so user never loses text
          if (clearComposerOnStart) {
            setInput((curr) => curr || cleaned);
          }
        },
      });

      setBudget(result.budget);
      if (result.pausedReason) {
        setPausedReason(result.pausedReason);
        if (result.pausedReason === "token_expired") {
          markTokenExpired();
          if (clearComposerOnStart) {
            setInput((curr) => curr || cleaned);
          }
        } else if (result.pausedReason === "error" && result.assistantMessage.errorMessage) {
          setErrorMessage(result.assistantMessage.errorMessage);
        }
      } else {
        onClearAttachments();
      }

      const refreshed = await repo.listMessages(activeChat.id);
      refreshed.sort((a, b) => a.seq - b.seq);
      setMessages(refreshed);
    } catch (err) {
      if (!controller.signal.aborted) {
        const msg = err instanceof Error ? err.message : "Agent turn interrupted unexpectedly.";
        if (/401|403|token/i.test(msg)) {
          markTokenExpired(msg);
          setPausedReason("token_expired");
          if (clearComposerOnStart) {
            setInput((curr) => curr || cleaned);
          }
        } else {
          setPausedReason("error");
          setErrorMessage(msg);
        }
        const refreshed = await repo.listMessages(activeChat.id).catch(() => []);
        if (refreshed.length > 0) {
          refreshed.sort((a, b) => a.seq - b.seq);
          setMessages(refreshed);
        }
      }
    } finally {
      setDraftAssistant(null);
      setLiveApproval(null);
      approvalResolverRef.current = null;
      setStreaming(false);
    }
  }

  function handleStopGeneration() {
    if (approvalResolverRef.current) {
      approvalResolverRef.current("denied");
      approvalResolverRef.current = null;
      setLiveApproval(null);
    }
    abortRef.current?.abort();
    setPausedReason("aborted");
  }

  function handleApprovalDecision(approval: PendingApproval, decision: "approved" | "denied") {
    setLiveApproval({ ...approval, status: decision });
    if (approvalResolverRef.current) {
      approvalResolverRef.current(decision);
      approvalResolverRef.current = null;
    }
    window.setTimeout(() => setLiveApproval(null), 300);
  }

  async function handleFormSubmit(e: React.FormEvent) {
    e.preventDefault();
    await executeTurn(input, true);
  }

  const artifactById = useMemo(() => new Map(artifacts.map((a) => [a.id, a])), [artifacts]);
  const hasAttachedImage = useMemo(
    () => attachedArtifactIds.some((id) => artifactById.get(id)?.kind === "image"),
    [attachedArtifactIds, artifactById]
  );

  const budgetPct = Math.min(100, Math.round(budget?.percent ?? 0));
  const budgetBarColor =
    budgetPct >= 85 ? "bg-rose-500" : budgetPct >= 65 ? "bg-amber-500" : "bg-indigo-600";

  const persistedCancelledApproval =
    chat?.pendingApproval && chat.pendingApproval.status === "cancelled_reload"
      ? chat.pendingApproval
      : null;

  const displayMessages: Array<Message | Partial<Message>> = draftAssistant
    ? [...messages, draftAssistant]
    : messages;

  return (
    <section className="flex h-full flex-col bg-slate-50">
      {/* Top Chat Toolbar: Model Selector, Capability Badges, Context Budget, Python Controls, Shareable Summary */}
      <div className="space-y-2 border-b border-slate-200 bg-white px-4 py-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <h2 className="truncate text-sm font-bold text-slate-900">
              {chat ? chat.title : "New Room Chat"}
            </h2>
            {!activeModel.supportsTools && (
              <span
                title="Selected model does not support native tool calling. Workbench automatically injects top Enterprise Search and local room BM25 excerpts (MCP and Python tools are disabled)."
                className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2 py-0.5 text-[10px] font-bold text-amber-900 ring-1 ring-amber-300"
              >
                RAG-Only Mode
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {chat && messages.length > 0 && (
              <button
                type="button"
                onClick={() => void handleCopyShareableSummary()}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50/50 hover:text-indigo-700"
                title="Copy clean Markdown digest with canonical source links for Slack, Jira, or Confluence"
              >
                {copiedSummary ? (
                  <>
                    <CheckIcon className="h-3.5 w-3.5 text-emerald-600" />
                    <span className="text-emerald-700">Summary Copied</span>
                  </>
                ) : (
                  <>
                    <ShareIcon className="h-3.5 w-3.5 text-indigo-600" />
                    <span>Copy as Shareable Summary</span>
                  </>
                )}
              </button>
            )}
          </div>
        </div>

        {/* Second Toolbar Row: Model Picker + Badges + Context Budget + Python Controls */}
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex flex-wrap items-center gap-1.5">
            <div className="inline-flex items-center gap-1.5">
              <CpuIcon className="h-3.5 w-3.5 text-slate-400" />
              <select
                value={activeModel.id}
                onChange={(e) => void handleModelChange(e.target.value)}
                aria-label="Select LLM model"
                className="max-w-[210px] rounded-md border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-800 focus:border-indigo-500 focus:outline-none"
              >
                {models.length === 0 ? (
                  <option value={activeModel.id}>{activeModel.displayName}</option>
                ) : (
                  models.map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.displayName}
                      {m.recommended ? " ★" : ""}
                    </option>
                  ))
                )}
              </select>
            </div>

            {/* Capability Badges */}
            <div className="flex flex-wrap items-center gap-1">
              <span
                className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                  activeModel.supportsTools
                    ? "bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200"
                    : "bg-slate-100 text-slate-400 line-through"
                }`}
              >
                Tools
              </span>
              <span
                className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                  activeModel.supportsVision
                    ? "bg-sky-50 text-sky-700 ring-1 ring-sky-200"
                    : "bg-slate-100 text-slate-400"
                }`}
              >
                Vision
              </span>
              {activeModel.supportsReasoning && (
                <span className="rounded bg-violet-50 px-1.5 py-0.5 text-[10px] font-semibold text-violet-700 ring-1 ring-violet-200">
                  Reasoning
                </span>
              )}
              <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                {formatTokenCount(activeModel.contextWindow)} ctx
              </span>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {/* Visible Context Budget Meter */}
            <div
              className="flex items-center gap-2 rounded-md border border-slate-200 bg-slate-50 px-2 py-1"
              title={
                budget
                  ? `Context window usage: ~${budget.usedTokens} / ${budget.maxTokens} tokens (${budget.prunedToolOutputs} pruned tool outputs, ${budget.droppedMessages} dropped turns)`
                  : "Context budget"
              }
            >
              <span className="font-mono text-[10px] font-semibold text-slate-600">
                ~{formatTokenCount(budget?.usedTokens ?? 0)} /{" "}
                {formatTokenCount(budget?.maxTokens ?? activeModel.contextWindow)} tok
              </span>
              <div className="h-1.5 w-16 overflow-hidden rounded-full bg-slate-200">
                <div
                  className={`h-full rounded-full transition-all ${budgetBarColor}`}
                  style={{ width: `${budgetPct}%` }}
                />
              </div>
            </div>

            {/* Room-Level run_python Auto-run vs Approve-before-run Toggle */}
            <button
              type="button"
              onClick={() => void handleToggleAutoRunPython()}
              className={`inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium transition ${
                room.autoRunPython
                  ? "border-emerald-300 bg-emerald-50 text-emerald-800"
                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
              }`}
              title="Toggle whether agent Python calls auto-run in the null-origin Pyodide sandbox or prompt for approval first"
            >
              <TerminalIcon className="h-3 w-3" />
              <span>Python: {room.autoRunPython ? "Auto-run" : "Approve first"}</span>
            </button>

            <button
              type="button"
              disabled={resettingPython}
              onClick={() => void handleResetPythonRuntime()}
              className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-600 hover:bg-slate-50 hover:text-slate-900 disabled:opacity-50"
              title="Terminate and reset the isolated Pyodide WASM iframe runtime"
            >
              <RefreshIcon className="h-3 w-3" />
              <span>{resettingPython ? "Resetting..." : "Reset Python"}</span>
            </button>
          </div>
        </div>

        {pythonResetNotice && (
          <p className="text-[11px] font-medium text-emerald-700">{pythonResetNotice}</p>
        )}
      </div>

      {/* Inline Token Expired — Update Token & Retry Banner */}
      {(pausedReason === "token_expired" || llmConnectionState === "expired") && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-rose-200 bg-rose-50 px-4 py-2.5 text-xs text-rose-900"
        >
          <div className="flex items-center gap-2">
            <AlertTriangleIcon className="h-4 w-4 shrink-0 text-rose-600" />
            <span>
              <strong>Token Expired</strong> — Update your personal LLM token to continue. Your
              draft and room history remain intact.
            </span>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={openOnboarding}
              className="inline-flex items-center gap-1 rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-rose-700"
            >
              <KeyIcon className="h-3.5 w-3.5" />
              <span>Update Token</span>
            </button>
            {lastUserPrompt && (
              <button
                type="button"
                disabled={streaming}
                onClick={() => void executeTurn(lastUserPrompt, false)}
                className="inline-flex items-center gap-1 rounded-lg border border-rose-300 bg-white px-3 py-1.5 text-xs font-semibold text-rose-700 hover:bg-rose-100"
              >
                <RefreshIcon className="h-3.5 w-3.5" />
                <span>Retry</span>
              </button>
            )}
          </div>
        </div>
      )}

      {/* Messages Feed */}
      <div className="flex-1 space-y-4 overflow-y-auto px-4 py-5 sm:px-5">
        {loading && (
          <div className="space-y-3">
            <div className="h-16 w-2/3 animate-pulse rounded-xl bg-white" />
            <div className="h-24 w-5/6 animate-pulse rounded-xl bg-white" />
          </div>
        )}

        {!loading && displayMessages.length === 0 && (
          <div className="mx-auto my-10 max-w-md rounded-xl border border-slate-200 bg-white p-6 text-center shadow-sm">
            <div className="mx-auto mb-3 flex h-10 w-10 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
              <SparklesIcon className="h-5 w-5" />
            </div>
            <h3 className="text-sm font-bold text-slate-900">Start a Grounded Local Agent Turn</h3>
            <p className="mt-1 text-xs leading-relaxed text-slate-600">
              Search room PDFs &amp; logs locally, query{" "}
              {searchCapabilities.enabled ? searchCapabilities.display_name : "room artifacts"},
              invoke enabled skills/MCPs, or run isolated Python to produce versioned charts &amp;
              reports.
            </p>
            {!hasLlmToken && (
              <button
                type="button"
                onClick={openOnboarding}
                className="mt-4 inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                <KeyIcon className="h-3.5 w-3.5" />
                <span>Configure Personal LLM Token</span>
              </button>
            )}
          </div>
        )}

        {displayMessages.map((msg, idx) => {
          const msgId = msg.id || `msg-${idx}`;
          const isUser = msg.role === "user";
          const isDraft = Boolean(draftAssistant && msg === draftAssistant);
          const citations = msg.citations ?? [];
          const toolCalls = msg.toolCalls ?? [];
          const attachedIds = msg.attachedArtifactIds ?? [];
          const producedIds = msg.producedArtifactIds ?? [];

          return (
            <div key={msgId} className={`flex ${isUser ? "justify-end" : "justify-start"}`}>
              <div
                className={`group relative max-w-3xl rounded-xl border px-4 py-3 shadow-sm ${
                  isUser
                    ? "border-indigo-200 bg-indigo-600 text-white"
                    : "w-full border-slate-200 bg-white text-slate-900"
                }`}
              >
                {/* Turn Header Actions (Model badge + One-click Copy) */}
                <div className="mb-1.5 flex items-center justify-between gap-2 text-[10px]">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span
                      className={`font-semibold uppercase tracking-wide ${
                        isUser ? "text-indigo-100" : "text-slate-400"
                      }`}
                    >
                      {isUser ? "You" : msg.model || "Assistant"}
                    </span>
                    {!isUser && msg.ragOnlyMode && (
                      <span className="rounded bg-amber-100 px-1.5 py-0.5 font-semibold text-amber-800">
                        RAG-Only
                      </span>
                    )}
                    {!isUser && msg.partial && (
                      <span className="rounded bg-amber-100 px-1.5 py-0.5 font-semibold text-amber-800">
                        Partial
                      </span>
                    )}
                  </div>

                  {msg.content && (
                    <button
                      type="button"
                      onClick={() => void handleCopyMessage(msgId, msg.content || "")}
                      className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium transition ${
                        isUser
                          ? "text-indigo-100 hover:bg-indigo-500"
                          : "text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                      }`}
                      aria-label="Copy message"
                    >
                      {copiedId === msgId ? (
                        <>
                          <CheckIcon className="h-3 w-3 text-emerald-400" />
                          <span>Copied</span>
                        </>
                      ) : (
                        <>
                          <CopyIcon className="h-3 w-3" />
                          <span>Copy</span>
                        </>
                      )}
                    </button>
                  )}
                </div>

                {isUser ? (
                  <div>
                    <p className="whitespace-pre-wrap text-sm leading-relaxed">{msg.content}</p>
                    {attachedIds.length > 0 && (
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        {attachedIds.map((aid) => (
                          <button
                            key={aid}
                            type="button"
                            onClick={() => onOpenArtifactById(aid)}
                            className="rounded bg-indigo-500/80 px-2 py-0.5 text-[11px] font-medium text-indigo-50 hover:bg-indigo-500"
                          >
                            {artifactById.get(aid)?.name ?? aid.slice(0, 8)}
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                ) : (
                  <div className="space-y-2.5">
                    {/* Collapsible Reasoning Block */}
                    {msg.reasoningContent && (
                      <details className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
                        <summary className="cursor-pointer font-semibold text-slate-700">
                          Reasoning Trace
                        </summary>
                        <p className="mt-1.5 whitespace-pre-wrap font-mono text-[11px] leading-relaxed">
                          {msg.reasoningContent}
                        </p>
                      </details>
                    )}

                    {/* Tool Status Chips & Collapsible Pyodide Sandbox Output */}
                    {toolCalls.length > 0 && (
                      <div className="space-y-2">
                        {toolCalls.map((tc) => (
                          <div
                            key={tc.id}
                            className="rounded-lg border border-slate-200 bg-slate-50/80 p-2.5 text-xs"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex flex-wrap items-center gap-1.5">
                                <span className="font-mono font-semibold text-slate-800">
                                  {tc.serverName ? `${tc.serverName} / ` : ""}
                                  {tc.name}
                                </span>
                                {typeof tc.durationMs === "number" && (
                                  <span className="font-mono text-[10px] text-slate-400">
                                    {tc.durationMs} ms
                                  </span>
                                )}
                              </div>
                              <span
                                className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${
                                  tc.status === "completed"
                                    ? "bg-emerald-50 text-emerald-700"
                                    : tc.status === "error" ||
                                      tc.status === "denied" ||
                                      tc.status === "cancelled"
                                    ? "bg-rose-50 text-rose-700"
                                    : tc.status === "pending_approval"
                                    ? "bg-amber-100 text-amber-800"
                                    : "bg-indigo-50 text-indigo-700"
                                }`}
                              >
                                {tc.status.replace(/_/g, " ")}
                              </span>
                            </div>

                            {tc.resultPreview && (
                              <p className="mt-1 line-clamp-3 font-mono text-[11px] text-slate-600">
                                {tc.resultPreview}
                                {tc.truncated ? " (truncated at 32 KiB)" : ""}
                              </p>
                            )}

                            {(tc.stdout || tc.stderr || (tc.name === "run_python" && tc.status === "running")) && (
                              <SandboxTerminalPanel
                                title={`Pyodide: ${tc.name}`}
                                stdout={tc.stdout}
                                stderr={tc.stderr}
                                running={tc.status === "running"}
                              />
                            )}
                          </div>
                        ))}
                      </div>
                    )}

                    {/* Assistant Content via SafeMarkdown */}
                    {msg.content ? (
                      <SafeMarkdown
                        content={msg.content}
                        citations={citations}
                        onCitationClick={onCitationClick}
                      />
                    ) : isDraft ? (
                      <div className="flex items-center gap-2 py-1 text-xs text-indigo-600">
                        <span className="h-2 w-2 animate-pulse rounded-full bg-indigo-600" />
                        <span>Streaming response &amp; invoking tools...</span>
                      </div>
                    ) : null}

                    {/* Citations Footer */}
                    {citations.length > 0 && (
                      <div className="mt-2 flex flex-wrap items-center gap-1.5 border-t border-slate-100 pt-2.5">
                        {citations.map((cite, cIdx) => (
                          <button
                            key={cite.id || `${cIdx}-${cite.externalDocId}`}
                            type="button"
                            onClick={() => onCitationClick(cite)}
                            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 text-[11px] font-medium text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                          >
                            <span className="rounded bg-indigo-100 px-1 py-0.5 font-mono text-[10px] font-bold text-indigo-700">
                              {cIdx + 1}
                            </span>
                            <span className="max-w-[180px] truncate">{cite.title}</span>
                            {cite.pageNumber && (
                              <span className="font-mono text-[10px] text-slate-400">
                                p.{cite.pageNumber}
                              </span>
                            )}
                            {cite.lineStart && (
                              <span className="font-mono text-[10px] text-slate-400">
                                L{cite.lineStart}
                                {cite.lineEnd && cite.lineEnd !== cite.lineStart
                                  ? `–${cite.lineEnd}`
                                  : ""}
                              </span>
                            )}
                          </button>
                        ))}
                      </div>
                    )}

                    {/* Produced Artifacts Pills */}
                    {producedIds.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 pt-1">
                        {producedIds.map((aid) => (
                          <button
                            key={aid}
                            type="button"
                            onClick={() => onOpenArtifactById(aid)}
                            className="inline-flex items-center gap-1 rounded-md border border-indigo-200 bg-indigo-50 px-2 py-1 text-[11px] font-semibold text-indigo-700 hover:bg-indigo-100"
                          >
                            <span>Open Artifact: {artifactById.get(aid)?.name ?? aid.slice(0, 8)}</span>
                          </button>
                        ))}
                      </div>
                    )}

                    {/* Unexpected Disconnect / Error Retry Action */}
                    {msg.errorMessage && (
                      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                        <span>{msg.errorMessage}</span>
                        {lastUserPrompt && !streaming && (
                          <button
                            type="button"
                            onClick={() => void executeTurn(lastUserPrompt, false)}
                            className="inline-flex items-center gap-1 rounded-md border border-rose-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:bg-rose-100"
                          >
                            <RefreshIcon className="h-3 w-3" />
                            <span>Retry</span>
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          );
        })}

        {/* Inline Live HITL Approval Card */}
        {liveApproval && (
          <ApprovalCard
            approval={liveApproval}
            onDecide={handleApprovalDecision}
          />
        )}

        {/* Persisted Stale Approval Reconciled on Tab Reload */}
        {!liveApproval && persistedCancelledApproval && (
          <ApprovalCard
            approval={persistedCancelledApproval}
            onDecide={() => {}}
          />
        )}

        {/* Manual Continue Button when Agent hits max_steps */}
        {pausedReason === "max_steps" && !streaming && (
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-indigo-200 bg-indigo-50/80 px-4 py-3 text-xs text-indigo-900">
            <span>
              Agent reached the per-turn tool step guardrail (8 steps). Review intermediate output
              and click Continue if you want it to proceed.
            </span>
            <button
              type="button"
              onClick={() =>
                void executeTurn("Continue from the previous step and complete the task.", false)
              }
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-1.5 font-semibold text-white hover:bg-indigo-700"
            >
              <PlayIcon className="h-3.5 w-3.5" />
              <span>Continue</span>
            </button>
          </div>
        )}

        {errorMessage && pausedReason !== "token_expired" && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
            <span>{errorMessage}</span>
            {lastUserPrompt && !streaming && (
              <button
                type="button"
                onClick={() => void executeTurn(lastUserPrompt, false)}
                className="inline-flex items-center gap-1 rounded-lg border border-rose-300 bg-white px-3 py-1 font-semibold text-rose-700 hover:bg-rose-100"
              >
                <RefreshIcon className="h-3.5 w-3.5" />
                <span>Retry</span>
              </button>
            )}
          </div>
        )}

        <div ref={bottomRef} />
      </div>

      {/* Composer */}
      <div className="border-t border-slate-200 bg-white px-4 py-3">
        <form onSubmit={(e) => void handleFormSubmit(e)} className="space-y-2">
          {/* Attached Artifacts Chips */}
          {attachedArtifactIds.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              {attachedArtifactIds.map((id) => (
                <span
                  key={id}
                  className="inline-flex items-center gap-1 rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700 ring-1 ring-indigo-200"
                >
                  <span>{artifactById.get(id)?.name ?? id.slice(0, 8)}</span>
                  <button
                    type="button"
                    onClick={() => onToggleAttachArtifact(id)}
                    className="hover:text-indigo-900"
                    aria-label="Remove attachment"
                  >
                    <CloseIcon className="h-3 w-3" />
                  </button>
                </span>
              ))}
              {hasAttachedImage && !activeModel.supportsVision && (
                <span className="text-[11px] font-medium text-amber-700">
                  Selected model does not advertise Vision — switch to a Vision model to inspect images.
                </span>
              )}
            </div>
          )}

          {/* Attachment Picker Popover */}
          {attachMenuOpen && (
            <div className="max-h-36 overflow-y-auto rounded-lg border border-slate-200 bg-slate-50 p-2">
              <p className="mb-1.5 text-[11px] font-semibold text-slate-600">
                Attach Room Artifacts / Images to Turn
              </p>
              {artifacts.length === 0 ? (
                <p className="text-[11px] text-slate-400">No artifacts uploaded in this room yet.</p>
              ) : (
                <div className="flex flex-wrap gap-1.5">
                  {artifacts.map((art) => {
                    const selected = attachedArtifactIds.includes(art.id);
                    return (
                      <button
                        key={art.id}
                        type="button"
                        onClick={() => onToggleAttachArtifact(art.id)}
                        className={`rounded-md border px-2 py-1 text-[11px] font-medium transition ${
                          selected
                            ? "border-indigo-400 bg-indigo-600 text-white"
                            : "border-slate-200 bg-white text-slate-700 hover:bg-slate-100"
                        }`}
                      >
                        {art.name} ({art.kind})
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          <div className="flex items-end gap-2">
            <button
              type="button"
              onClick={() => setAttachMenuOpen((o) => !o)}
              className={`rounded-xl border p-2.5 transition ${
                attachMenuOpen || attachedArtifactIds.length > 0
                  ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                  : "border-slate-200 bg-white text-slate-500 hover:bg-slate-50 hover:text-slate-700"
              }`}
              title="Attach room artifacts or images"
              aria-label="Attach artifacts"
            >
              <PaperclipIcon className="h-4 w-4" />
            </button>

            <textarea
              rows={2}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void handleFormSubmit(e);
                }
              }}
              placeholder={
                hasLlmToken
                  ? "Ask the Workbench agent (Enter to send, Shift+Enter for newline)..."
                  : "Draft your prompt — you'll be prompted for your personal LLM token on send..."
              }
              className="flex-1 resize-none rounded-xl border border-slate-300 bg-white px-3.5 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
            />

            {streaming ? (
              <button
                type="button"
                onClick={handleStopGeneration}
                className="inline-flex items-center gap-1.5 rounded-xl bg-rose-600 px-4 py-2.5 text-xs font-semibold text-white shadow-sm hover:bg-rose-700"
              >
                <StopCircleIcon className="h-4 w-4" />
                <span>Stop</span>
              </button>
            ) : (
              <button
                type="submit"
                disabled={!input.trim()}
                className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2.5 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700 disabled:opacity-50"
              >
                <SendIcon className="h-4 w-4" />
                <span>Send</span>
              </button>
            )}
          </div>
        </form>
      </div>
    </section>
  );
}
