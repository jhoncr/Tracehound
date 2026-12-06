import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  cancelChatTurn,
  listChatMessages,
  streamApprovalDecision,
  streamChatTurn,
} from "../api/client";
import type {
  AgentSSEEvent,
  ArtifactSummary,
  ChatCitation,
  ChatMessage,
  ChatToolCallRecord,
  PendingToolApproval,
  RoomRole,
} from "../api/types";
import { ApprovalCard } from "./ApprovalCard";
import {
  AlertTriangleIcon,
  CloseIcon,
  PaperclipIcon,
  SendIcon,
  SparklesIcon,
  StopCircleIcon,
  TerminalIcon,
} from "./Icons";
import { SafeMarkdown } from "./SafeMarkdown";
import { SandboxTerminalPanel } from "./SandboxTerminalPanel";

interface ChatPaneProps {
  roomId: string;
  chatId: string | null;
  chatTitle: string;
  effectiveRole: RoomRole;
  artifacts: ArtifactSummary[];
  sandboxEnabled: boolean;
  onCreateFirstChat: () => Promise<string | null>;
  onCitationClick: (citation: ChatCitation) => void;
  onArtifactProduced: (artifactId: string) => void;
}

export function ChatPane({
  roomId,
  chatId,
  chatTitle,
  effectiveRole,
  artifacts,
  sandboxEnabled,
  onCreateFirstChat,
  onCitationClick,
  onArtifactProduced,
}: ChatPaneProps) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [pendingApprovals, setPendingApprovals] = useState<PendingToolApproval[]>([]);
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [decidingApprovalId, setDecidingApprovalId] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);

  const [input, setInput] = useState("");
  const [attachedIds, setAttachedIds] = useState<string[]>([]);
  const [attachMenuOpen, setAttachMenuOpen] = useState(false);
  const [useSandbox, setUseSandbox] = useState(sandboxEnabled);

  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  const canWrite = effectiveRole === "owner" || effectiveRole === "editor";

  const loadMessages = useCallback(async (targetChatId: string) => {
    setLoading(true);
    setError(null);
    try {
      const res = await listChatMessages(targetChatId);
      setMessages(res.items ?? []);
      setPendingApprovals(res.pending_approvals ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load chat history.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    abortRef.current?.abort();
    setStreaming(false);
    setWarnings([]);
    setError(null);
    if (!chatId) {
      setMessages([]);
      setPendingApprovals([]);
      return;
    }
    void loadMessages(chatId);
  }, [chatId, loadMessages]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, pendingApprovals.length, streaming]);

  useEffect(() => () => abortRef.current?.abort(), []);

  function applyAgentEvent(assistantTempId: string, activeChatId: string, ev: AgentSSEEvent) {
    if (ev.event === "turn_started") {
      if (ev.data.warnings && ev.data.warnings.length > 0) {
        setWarnings(ev.data.warnings);
      }
      setMessages((prev) =>
        prev.map((m) => (m.id === assistantTempId ? { ...m, id: ev.data.message_id || m.id } : m))
      );
      return;
    }

    if (ev.event === "thinking") {
      setMessages((prev) =>
        prev.map((m) =>
          m.status === "streaming" ? { ...m, thinking: (m.thinking ?? "") + ev.data.delta } : m
        )
      );
      return;
    }

    if (ev.event === "text_delta" || ev.event === "token_delta") {
      setMessages((prev) =>
        prev.map((m) =>
          m.status === "streaming" ? { ...m, content: m.content + ev.data.delta } : m
        )
      );
      return;
    }

    if (ev.event === "tool_call") {
      const nextCall: ChatToolCallRecord = {
        tool_call_id: ev.data.tool_call_id,
        source: ev.data.source,
        server_name: ev.data.server_name,
        tool_name: ev.data.tool_name,
        arguments: ev.data.arguments,
        status: "running",
        sandbox_logs: [],
      };
      setMessages((prev) =>
        prev.map((m) =>
          m.status === "streaming" ? { ...m, tool_calls: [...m.tool_calls, nextCall] } : m
        )
      );
      return;
    }

    if (ev.event === "sandbox_output") {
      setMessages((prev) =>
        prev.map((m) => {
          if (m.status !== "streaming") return m;
          const updated = m.tool_calls.map((tc) =>
            tc.tool_call_id === ev.data.tool_call_id
              ? {
                  ...tc,
                  sandbox_logs: [
                    ...(tc.sandbox_logs ?? []),
                    { stream: ev.data.stream, chunk: ev.data.chunk },
                  ],
                }
              : tc
          );
          return { ...m, tool_calls: updated };
        })
      );
      return;
    }

    if (ev.event === "tool_result") {
      setMessages((prev) =>
        prev.map((m) => {
          if (m.status !== "streaming") return m;
          const updated = m.tool_calls.map((tc) =>
            tc.tool_call_id === ev.data.tool_call_id
              ? {
                  ...tc,
                  status: ev.data.status,
                  summary: ev.data.summary,
                  truncated: ev.data.truncated,
                }
              : tc
          );
          return { ...m, tool_calls: updated };
        })
      );
      return;
    }

    if (ev.event === "citation") {
      setMessages((prev) =>
        prev.map((m) =>
          m.status === "streaming" ? { ...m, citations: [...m.citations, ev.data] } : m
        )
      );
      return;
    }

    if (ev.event === "artifact_created" || ev.event === "artifact_updated") {
      setMessages((prev) =>
        prev.map((m) =>
          m.status === "streaming"
            ? {
                ...m,
                produced_artifact_ids: Array.from(
                  new Set([...m.produced_artifact_ids, ev.data.artifact_id])
                ),
              }
            : m
        )
      );
      onArtifactProduced(ev.data.artifact_id);
      return;
    }

    if (ev.event === "approval_required") {
      const approval: PendingToolApproval = {
        id: ev.data.approval_id,
        approval_id: ev.data.approval_id,
        chat_id: activeChatId,
        message_id: assistantTempId,
        room_id: roomId,
        user_subject: "",
        tool_call_id: ev.data.tool_call_id,
        mcp_server_id: ev.data.mcp_server_id,
        server_name: ev.data.server_name,
        tool_name: ev.data.tool_name,
        arguments_json: ev.data.arguments,
        arguments_sha256: ev.data.arguments_sha256,
        status: "pending",
        decided_at: null,
        expires_at: ev.data.expires_at,
        created_at: new Date().toISOString(),
      };
      setPendingApprovals((prev) => [...prev.filter((a) => a.id !== approval.id), approval]);
      setMessages((prev) =>
        prev.map((m) =>
          m.status === "streaming" ? { ...m, status: "awaiting_approval" } : m
        )
      );
      return;
    }

    if (ev.event === "turn_completed") {
      setMessages((prev) =>
        prev.map((m) =>
          m.status === "streaming" ? { ...m, status: ev.data.status } : m
        )
      );
      return;
    }

    if (ev.event === "error") {
      setError(`${ev.data.code}: ${ev.data.message}`);
      setMessages((prev) =>
        prev.map((m) => (m.status === "streaming" ? { ...m, status: "failed" } : m))
      );
    }
  }

  async function handleSendTurn(e: React.FormEvent) {
    e.preventDefault();
    const content = input.trim();
    if (!content || streaming || !canWrite) return;

    let activeChatId = chatId;
    if (!activeChatId) {
      activeChatId = await onCreateFirstChat();
      if (!activeChatId) return;
    }

    const userMsg: ChatMessage = {
      id: `user-${Date.now()}`,
      chat_id: activeChatId,
      seq: messages.length + 1,
      role: "user",
      content,
      status: "completed",
      tool_calls: [],
      citations: [],
      attached_artifact_ids: [...attachedIds],
      produced_artifact_ids: [],
      created_by: "me",
      created_at: new Date().toISOString(),
    };

    const assistantTempId = `assistant-${Date.now()}`;
    const assistantMsg: ChatMessage = {
      id: assistantTempId,
      chat_id: activeChatId,
      seq: messages.length + 2,
      role: "assistant",
      content: "",
      status: "streaming",
      tool_calls: [],
      citations: [],
      attached_artifact_ids: [],
      produced_artifact_ids: [],
      created_by: "assistant",
      created_at: new Date().toISOString(),
    };

    const payloadAttached = [...attachedIds];
    setMessages((prev) => [...prev, userMsg, assistantMsg]);
    setInput("");
    setAttachedIds([]);
    setAttachMenuOpen(false);
    setError(null);
    setWarnings([]);
    setStreaming(true);

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    try {
      await streamChatTurn(
        activeChatId,
        {
          content,
          attached_artifact_ids: payloadAttached.length > 0 ? payloadAttached : undefined,
          enable_sandbox: useSandbox,
        },
        (ev) => applyAgentEvent(assistantTempId, activeChatId!, ev),
        controller.signal
      );
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof Error ? err.message : "Agent turn failed.");
        setMessages((prev) =>
          prev.map((m) => (m.status === "streaming" ? { ...m, status: "failed" } : m))
        );
      }
    } finally {
      setStreaming(false);
      setMessages((prev) =>
        prev.map((m) => (m.status === "streaming" ? { ...m, status: "completed" } : m))
      );
    }
  }

  async function handleStopTurn() {
    abortRef.current?.abort();
    setStreaming(false);
    if (chatId) {
      void cancelChatTurn(chatId).catch(() => {});
    }
    setMessages((prev) =>
      prev.map((m) => (m.status === "streaming" ? { ...m, status: "cancelled" } : m))
    );
  }

  async function handleApprovalDecision(
    approval: PendingToolApproval,
    decision: "approve" | "deny"
  ) {
    if (!chatId) return;
    const approvalId = approval.approval_id || approval.id;
    setDecidingApprovalId(approvalId);
    setError(null);
    setStreaming(true);

    const assistantTempId = `resume-${Date.now()}`;
    setMessages((prev) => {
      const hasAwaiting = prev.some((m) => m.status === "awaiting_approval");
      if (hasAwaiting) {
        return prev.map((m) =>
          m.status === "awaiting_approval" ? { ...m, status: "streaming" } : m
        );
      }
      return [
        ...prev,
        {
          id: assistantTempId,
          chat_id: chatId,
          seq: prev.length + 1,
          role: "assistant",
          content: "",
          status: "streaming",
          tool_calls: [],
          citations: [],
          attached_artifact_ids: [],
          produced_artifact_ids: [],
          created_by: "assistant",
          created_at: new Date().toISOString(),
        },
      ];
    });

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    try {
      setPendingApprovals((prev) => prev.filter((a) => (a.approval_id || a.id) !== approvalId));
      await streamApprovalDecision(
        chatId,
        approvalId,
        {
          decision,
          arguments_sha256: approval.arguments_sha256,
        },
        (ev) => applyAgentEvent(assistantTempId, chatId, ev),
        controller.signal
      );
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof Error ? err.message : "Failed to submit approval decision.");
      }
    } finally {
      setDecidingApprovalId(null);
      setStreaming(false);
      setMessages((prev) =>
        prev.map((m) => (m.status === "streaming" ? { ...m, status: "completed" } : m))
      );
    }
  }

  function toggleAttachArtifact(id: string) {
    setAttachedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
    );
  }

  const artifactById = new Map(artifacts.map((a) => [a.id, a]));

  return (
    <section className="flex h-full flex-col bg-slate-50">
      {/* Chat Header */}
      <div className="flex items-center justify-between border-b border-slate-200 bg-white px-5 py-3">
        <div className="min-w-0">
          <h2 className="truncate text-sm font-bold text-slate-900">
            {chatId ? chatTitle : "Room Agent Workspace"}
          </h2>
          <p className="text-[11px] text-slate-500">
            Grounded with Tracehound MCP, room PDFs &amp; artifacts, enabled skills, and isolated
            sandbox execution.
          </p>
        </div>

        <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1 text-xs font-medium text-slate-700">
          <input
            type="checkbox"
            checked={useSandbox}
            onChange={(e) => setUseSandbox(e.target.checked)}
            className="rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
          />
          <TerminalIcon className="h-3.5 w-3.5 text-slate-500" />
          <span>Sandbox</span>
        </label>
      </div>

      {/* Warnings Banner (e.g., missing per-user MCP credentials) */}
      {warnings.length > 0 && (
        <div className="border-b border-amber-200 bg-amber-50 px-5 py-2 text-xs text-amber-900">
          {warnings.map((w, idx) => (
            <div key={idx} className="flex items-center gap-1.5">
              <AlertTriangleIcon className="h-3.5 w-3.5 shrink-0 text-amber-600" />
              <span>{w}</span>
            </div>
          ))}
        </div>
      )}

      {/* Messages Feed */}
      <div className="flex-1 space-y-4 overflow-y-auto px-5 py-5">
        {loading && (
          <div className="space-y-3">
            <div className="h-16 w-2/3 animate-pulse rounded-xl bg-white" />
            <div className="h-24 w-5/6 animate-pulse rounded-xl bg-white" />
          </div>
        )}

        {!loading && messages.length === 0 && (
          <div className="mx-auto my-12 max-w-md rounded-xl border border-slate-200 bg-white p-6 text-center shadow-sm">
            <div className="mx-auto mb-3 flex h-10 w-10 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
              <SparklesIcon className="h-5 w-5" />
            </div>
            <h3 className="text-sm font-bold text-slate-900">Start a Grounded Agent Turn</h3>
            <p className="mt-1 text-xs leading-relaxed text-slate-600">
              Ask questions across Tracehound KBs and room PDFs, attach images or logs, or request
              Python analysis and HTML/SVG dashboards.
            </p>
          </div>
        )}

        {messages.map((msg) => {
          const isUser = msg.role === "user";
          return (
            <div
              key={msg.id}
              className={`flex ${isUser ? "justify-end" : "justify-start"}`}
            >
              <div
                className={`max-w-3xl rounded-xl border px-4 py-3 shadow-sm ${
                  isUser
                    ? "border-indigo-200 bg-indigo-600 text-white"
                    : "w-full border-slate-200 bg-white text-slate-900"
                }`}
              >
                {isUser ? (
                  <div>
                    <p className="whitespace-pre-wrap text-sm leading-relaxed">{msg.content}</p>
                    {msg.attached_artifact_ids.length > 0 && (
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        {msg.attached_artifact_ids.map((aid) => (
                          <span
                            key={aid}
                            className="rounded bg-indigo-500/80 px-2 py-0.5 text-[11px] font-medium text-indigo-50"
                          >
                            {artifactById.get(aid)?.name ?? aid.slice(0, 8)}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                ) : (
                  <div className="space-y-2">
                    {/* Optional collapsible thinking trace */}
                    {msg.thinking && (
                      <details className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
                        <summary className="cursor-pointer font-semibold text-slate-700">
                          Agent Reasoning
                        </summary>
                        <p className="mt-1.5 whitespace-pre-wrap font-mono text-[11px]">
                          {msg.thinking}
                        </p>
                      </details>
                    )}

                    {/* Tool Calls & Collapsible Live Sandbox Terminal */}
                    {msg.tool_calls.length > 0 && (
                      <div className="space-y-2">
                        {msg.tool_calls.map((tc) => (
                          <div
                            key={tc.tool_call_id}
                            className="rounded-lg border border-slate-200 bg-slate-50/80 p-2.5 text-xs"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex items-center gap-1.5">
                                <span className="rounded bg-indigo-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-indigo-700">
                                  {tc.source}
                                </span>
                                <span className="font-mono font-semibold text-slate-800">
                                  {tc.server_name ? `${tc.server_name} / ` : ""}
                                  {tc.tool_name}
                                </span>
                              </div>
                              <span
                                className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${
                                  tc.status === "ok"
                                    ? "bg-emerald-50 text-emerald-700"
                                    : tc.status === "error" || tc.status === "denied"
                                    ? "bg-rose-50 text-rose-700"
                                    : "bg-indigo-50 text-indigo-700"
                                }`}
                              >
                                {tc.status ?? "running"}
                              </span>
                            </div>

                            {tc.summary && (
                              <p className="mt-1 text-[11px] text-slate-600">
                                {tc.summary}
                                {tc.truncated ? " (truncated)" : ""}
                              </p>
                            )}

                            {tc.sandbox_logs && tc.sandbox_logs.length > 0 && (
                              <SandboxTerminalPanel
                                title={`Sandbox: ${tc.tool_name}`}
                                logs={tc.sandbox_logs}
                                running={tc.status === "running"}
                              />
                            )}
                          </div>
                        ))}
                      </div>
                    )}

                    {/* Assistant Markdown with inline clickable [1] citations */}
                    {msg.content ? (
                      <SafeMarkdown
                        content={msg.content}
                        citations={msg.citations}
                        onCitationClick={onCitationClick}
                      />
                    ) : msg.status === "streaming" ? (
                      <div className="flex items-center gap-2 py-1 text-xs text-indigo-600">
                        <span className="h-2 w-2 animate-pulse rounded-full bg-indigo-600" />
                        <span>Thinking and invoking tools...</span>
                      </div>
                    ) : null}

                    {/* Citations Footer */}
                    {msg.citations.length > 0 && (
                      <div className="mt-3 flex flex-wrap gap-1.5 border-t border-slate-100 pt-2.5">
                        {msg.citations.map((cite) => (
                          <button
                            key={`${cite.index}-${cite.parent_doc_id ?? cite.artifact_id}`}
                            type="button"
                            onClick={() => onCitationClick(cite)}
                            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 text-[11px] font-medium text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                          >
                            <span className="rounded bg-indigo-100 px-1 py-0.5 font-mono text-[10px] font-bold text-indigo-700">
                              {cite.index}
                            </span>
                            <span className="max-w-[180px] truncate">{cite.title}</span>
                            {cite.page_number && (
                              <span className="font-mono text-[10px] text-slate-400">
                                p.{cite.page_number}
                              </span>
                            )}
                          </button>
                        ))}
                      </div>
                    )}

                    {/* Produced Artifacts Pills */}
                    {msg.produced_artifact_ids.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 pt-1">
                        {msg.produced_artifact_ids.map((aid) => (
                          <button
                            key={aid}
                            type="button"
                            onClick={() => onArtifactProduced(aid)}
                            className="inline-flex items-center gap-1 rounded-md border border-indigo-200 bg-indigo-50 px-2 py-1 text-[11px] font-semibold text-indigo-700 hover:bg-indigo-100"
                          >
                            <span>Open Artifact: {artifactById.get(aid)?.name ?? aid.slice(0, 8)}</span>
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          );
        })}

        {/* Pending HITL Tool Approvals */}
        {pendingApprovals.map((approval) => (
          <ApprovalCard
            key={approval.approval_id || approval.id}
            approval={approval}
            submitting={decidingApprovalId === (approval.approval_id || approval.id)}
            onDecide={(app, decision) => void handleApprovalDecision(app, decision)}
          />
        ))}

        {error && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
            {error}
          </div>
        )}

        <div ref={bottomRef} />
      </div>

      {/* Composer */}
      <div className="border-t border-slate-200 bg-white px-4 py-3">
        {!canWrite ? (
          <p className="text-center text-xs text-slate-500">
            You have read-only <strong>viewer</strong> access in this room.
          </p>
        ) : (
          <form onSubmit={(e) => void handleSendTurn(e)} className="space-y-2">
            {/* Attached Artifacts Chips */}
            {attachedIds.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {attachedIds.map((id) => (
                  <span
                    key={id}
                    className="inline-flex items-center gap-1 rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700 ring-1 ring-indigo-200"
                  >
                    <span>{artifactById.get(id)?.name ?? id.slice(0, 8)}</span>
                    <button
                      type="button"
                      onClick={() => toggleAttachArtifact(id)}
                      className="hover:text-indigo-900"
                      aria-label="Remove attachment"
                    >
                      <CloseIcon className="h-3 w-3" />
                    </button>
                  </span>
                ))}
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
                      const selected = attachedIds.includes(art.id);
                      return (
                        <button
                          key={art.id}
                          type="button"
                          onClick={() => toggleAttachArtifact(art.id)}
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
                  attachMenuOpen || attachedIds.length > 0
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
                    void handleSendTurn(e);
                  }
                }}
                placeholder="Ask the Workbench agent (Enter to send, Shift+Enter for newline)..."
                className="flex-1 resize-none rounded-xl border border-slate-300 bg-white px-3.5 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-100"
              />

              {streaming ? (
                <button
                  type="button"
                  onClick={() => void handleStopTurn()}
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
        )}
      </div>
    </section>
  );
}
