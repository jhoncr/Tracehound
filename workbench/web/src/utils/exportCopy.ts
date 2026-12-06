/**
 * First-class Copy, File Download, and Shareable Chat Summary utilities.
 */

import type { Chat, Citation, Message, PinnedDoc, Room } from "../types/contracts";

function isSafeMarkdownUrl(url: string): boolean {
  const trimmed = (url || "").trim();
  if (!trimmed) {
    return false;
  }
  try {
    const parsed = new URL(trimmed);
    return (
      parsed.protocol === "https:" ||
      parsed.protocol === "http:" ||
      parsed.protocol === "mailto:"
    );
  } catch {
    return false;
  }
}

function escapeMarkdownLinkText(text: string): string {
  return (text || "Untitled").replace(/\[/g, "\\[").replace(/\]/g, "\\]").replace(/\r?\n/g, " ");
}

function formatCitationMarkdown(citation: Citation): string {
  if (citation.kind === "artifact") {
    const loc =
      citation.pageNumber !== undefined
        ? ` (p. ${citation.pageNumber})`
        : citation.lineStart !== undefined && citation.lineEnd !== undefined
          ? ` L${citation.lineStart}-L${citation.lineEnd}`
          : "";
    const excerpt = citation.excerptSnapshot
      ? ` — ${citation.excerptSnapshot.replace(/\s+/g, " ").trim().slice(0, 180)}`
      : "";
    return `\`${citation.title}${loc}\`${excerpt}`;
  }

  const label = escapeMarkdownLinkText(citation.title || citation.externalDocId);
  const link = isSafeMarkdownUrl(citation.canonicalUrl)
    ? `[${label}](${citation.canonicalUrl})`
    : `**${label}**`;
  const sourceBadge = citation.sourceType ? ` _(${citation.sourceType})_` : "";
  const excerpt = citation.excerptSnapshot
    ? `\n  > ${citation.excerptSnapshot.replace(/\r?\n/g, "\n  > ").trim().slice(0, 280)}`
    : "";
  return `${link}${sourceBadge}${excerpt}`;
}

export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (
    typeof navigator !== "undefined" &&
    navigator.clipboard &&
    typeof navigator.clipboard.writeText === "function"
  ) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback.
    }
  }

  if (typeof document === "undefined" || !document.body) {
    return false;
  }

  let textarea: HTMLTextAreaElement | null = null;
  try {
    textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.top = "-9999px";
    textarea.style.left = "-9999px";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    const ok = typeof document.execCommand === "function" && document.execCommand("copy");
    return Boolean(ok);
  } catch {
    return false;
  } finally {
    if (textarea && textarea.parentNode) {
      textarea.parentNode.removeChild(textarea);
    }
  }
}

export function downloadBlob(blob: Blob, filename: string): void {
  if (typeof document === "undefined" || typeof URL === "undefined") {
    return;
  }
  const safeFilename = (filename || "download").replace(/[\r\n\0/\\]/g, "_");
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = objectUrl;
  anchor.download = safeFilename;
  anchor.rel = "noopener";
  anchor.style.display = "none";

  document.body?.appendChild(anchor);
  try {
    anchor.click();
  } finally {
    anchor.remove();
    setTimeout(() => {
      try {
        URL.revokeObjectURL(objectUrl);
      } catch {
        // Ignore revocation errors.
      }
    }, 1000);
  }
}

export function formatChatAsShareableSummary(
  room: Room,
  chat: Chat,
  messages: Message[],
  pinnedDocs: PinnedDoc[]
): string {
  const lines: string[] = [];
  const orderedMessages = [...messages].sort((a, b) => a.seq - b.seq);

  lines.push(`# ${room.name} — ${chat.title}`);
  lines.push("");
  if (room.description.trim()) {
    lines.push(`> ${room.description.trim()}`);
    lines.push("");
  }
  lines.push(`- **Exported:** ${new Date().toISOString()}`);
  lines.push(`- **Messages:** ${orderedMessages.length}`);
  if (chat.modelId) {
    lines.push(`- **Model:** \`${chat.modelId}\``);
  }
  lines.push("");

  // Deduplicated citations collected across the thread.
  const uniqueCitations = new Map<string, Citation>();

  lines.push("## Conversation");
  lines.push("");

  for (const msg of orderedMessages) {
    if (msg.role === "system" && !msg.content.trim()) {
      continue;
    }

    const speaker =
      msg.role === "user"
        ? "User"
        : msg.role === "assistant"
          ? msg.model
            ? `Assistant (${msg.model})`
            : "Assistant"
          : msg.role === "tool"
            ? "Tool"
            : "System";

    lines.push(`### ${speaker}`);
    lines.push("");
    lines.push(msg.content.trim() || "_(empty message)_");
    lines.push("");

    if (msg.citations && msg.citations.length > 0) {
      lines.push("**References:**");
      for (const cit of msg.citations) {
        const dedupKey = `${cit.kind}:${cit.provider}:${cit.externalDocId}:${cit.pageNumber ?? ""}:${cit.lineStart ?? ""}`;
        if (!uniqueCitations.has(dedupKey)) {
          uniqueCitations.set(dedupKey, cit);
        }
        lines.push(`- ${formatCitationMarkdown(cit)}`);
      }
      lines.push("");
    }
  }

  if (uniqueCitations.size > 0) {
    lines.push("## Sources & Citations");
    lines.push("");
    let idx = 1;
    for (const cit of uniqueCitations.values()) {
      lines.push(`${idx}. ${formatCitationMarkdown(cit)}`);
      idx += 1;
    }
    lines.push("");
  }

  if (pinnedDocs.length > 0) {
    lines.push("## Pinned Documents");
    lines.push("");
    for (const pin of pinnedDocs) {
      const title = escapeMarkdownLinkText(pin.title || pin.externalDocId);
      const link = isSafeMarkdownUrl(pin.canonicalUrl)
        ? `[${title}](${pin.canonicalUrl})`
        : `**${title}**`;
      const sourceMeta = pin.sourceType ? ` _(${pin.sourceType})_` : "";
      lines.push(`- ${link}${sourceMeta}`);
      if (pin.note.trim()) {
        lines.push(`  - Note: ${pin.note.trim()}`);
      }
      if (pin.excerptSnapshot.trim()) {
        lines.push(
          `  > ${pin.excerptSnapshot.replace(/\r?\n/g, "\n  > ").trim().slice(0, 280)}`
        );
      }
    }
    lines.push("");
  }

  return `${lines.join("\n").trimEnd()}\n`;
}
