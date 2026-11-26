import React, { useMemo } from "react";
import { escapeRegExp, tokenizeQuery } from "../utils";

interface HighlightedTextProps {
  text: string;
  query: string;
  className?: string;
}

/**
 * Safely highlights query terms inside prose text using React elements.
 * Never uses dangerouslySetInnerHTML.
 */
export function HighlightedText({ text, query, className }: HighlightedTextProps) {
  const parts = useMemo(() => {
    const terms = tokenizeQuery(query);
    if (terms.length === 0 || !text) {
      return [{ value: text, matched: false }];
    }

    const pattern = new RegExp(`(${terms.map(escapeRegExp).join("|")})`, "gi");
    const lowerSet = new Set(terms.map((t) => t.toLowerCase()));
    const segments = text.split(pattern);

    return segments
      .filter((segment) => segment.length > 0)
      .map((segment) => ({
        value: segment,
        matched: lowerSet.has(segment.toLowerCase()),
      }));
  }, [text, query]);

  return (
    <span className={className}>
      {parts.map((part, idx) =>
        part.matched ? (
          <mark
            key={idx}
            className="rounded bg-amber-100 px-0.5 font-medium text-slate-900"
          >
            {part.value}
          </mark>
        ) : (
          <React.Fragment key={idx}>{part.value}</React.Fragment>
        )
      )}
    </span>
  );
}
