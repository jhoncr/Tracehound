export type DiffLineType = "equal" | "added" | "removed";

export interface DiffLine {
  type: DiffLineType;
  oldLine: number | null;
  newLine: number | null;
  text: string;
}

export interface SideBySideRow {
  left: { lineNumber: number | null; text: string; type: "equal" | "removed" | "empty" };
  right: { lineNumber: number | null; text: string; type: "equal" | "added" | "empty" };
}

/**
 * Computes a line-level unified diff between two text snapshots using LCS.
 * Falls back cleanly on very large files (>2000 lines) to avoid UI jank.
 */
export function computeLineDiff(oldText: string, newText: string): DiffLine[] {
  const a = oldText.replace(/\r\n/g, "\n").split("\n");
  const b = newText.replace(/\r\n/g, "\n").split("\n");

  if (a.length * b.length > 4_000_000) {
    const fallback: DiffLine[] = [];
    const maxLen = Math.max(a.length, b.length);
    for (let i = 0; i < maxLen; i++) {
      if (i < a.length && i < b.length && a[i] === b[i]) {
        fallback.push({ type: "equal", oldLine: i + 1, newLine: i + 1, text: a[i] });
      } else {
        if (i < a.length) {
          fallback.push({ type: "removed", oldLine: i + 1, newLine: null, text: a[i] });
        }
        if (i < b.length) {
          fallback.push({ type: "added", oldLine: null, newLine: i + 1, text: b[i] });
        }
      }
    }
    return fallback;
  }

  const m = a.length;
  const n = b.length;
  const dp: Uint32Array[] = Array.from({ length: m + 1 }, () => new Uint32Array(n + 1));

  for (let i = m - 1; i >= 0; i--) {
    for (let j = n - 1; j >= 0; j--) {
      if (a[i] === b[j]) {
        dp[i][j] = dp[i + 1][j + 1] + 1;
      } else {
        dp[i][j] = dp[i + 1][j] >= dp[i][j + 1] ? dp[i + 1][j] : dp[i][j + 1];
      }
    }
  }

  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < m && j < n) {
    if (a[i] === b[j]) {
      out.push({ type: "equal", oldLine: i + 1, newLine: j + 1, text: a[i] });
      i++;
      j++;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      out.push({ type: "removed", oldLine: i + 1, newLine: null, text: a[i] });
      i++;
    } else {
      out.push({ type: "added", oldLine: null, newLine: j + 1, text: b[j] });
      j++;
    }
  }

  while (i < m) {
    out.push({ type: "removed", oldLine: i + 1, newLine: null, text: a[i] });
    i++;
  }
  while (j < n) {
    out.push({ type: "added", oldLine: null, newLine: j + 1, text: b[j] });
    j++;
  }

  return out;
}

export function toSideBySideRows(lines: DiffLine[]): SideBySideRow[] {
  const rows: SideBySideRow[] = [];
  let idx = 0;
  while (idx < lines.length) {
    const line = lines[idx];
    if (line.type === "equal") {
      rows.push({
        left: { lineNumber: line.oldLine, text: line.text, type: "equal" },
        right: { lineNumber: line.newLine, text: line.text, type: "equal" },
      });
      idx++;
      continue;
    }

    const removed: DiffLine[] = [];
    const added: DiffLine[] = [];
    while (idx < lines.length && lines[idx].type !== "equal") {
      if (lines[idx].type === "removed") removed.push(lines[idx]);
      else added.push(lines[idx]);
      idx++;
    }

    const count = Math.max(removed.length, added.length);
    for (let k = 0; k < count; k++) {
      const rem = removed[k];
      const add = added[k];
      rows.push({
        left: rem
          ? { lineNumber: rem.oldLine, text: rem.text, type: "removed" }
          : { lineNumber: null, text: "", type: "empty" },
        right: add
          ? { lineNumber: add.newLine, text: add.text, type: "added" }
          : { lineNumber: null, text: "", type: "empty" },
      });
    }
  }
  return rows;
}
