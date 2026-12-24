import { forwardRef, type ReactNode } from "react";
import type { DiffPart } from "./diff";

/* The words of a post, as the network shows them, and editable where they are. A real textarea sits exactly over a
   drawn copy of the text: the copy carries the colours (hashtags, mentions, links, the part that is over the limit) and
   the textarea carries the caret and the typing, so a click anywhere in the post puts the cursor there. */

const TOKEN = /(#[\p{L}\p{N}_]+|@[\p{L}\p{N}_.]+|https?:\/\/[^\s]+)/gu;

function tokens(text: string): ReactNode[] {
  return text.split(TOKEN).map((piece, i) => (i % 2 ? <span key={i} data-token className="text-[var(--post-link)]">{piece}</span> : piece));
}

function drawn(text: string, overAt: number): ReactNode {
  if (overAt < 0 || overAt >= text.length) return tokens(text);
  return (
    <>
      {tokens(text.slice(0, overAt))}
      <span data-over className="underline decoration-fail decoration-wavy underline-offset-4">{tokens(text.slice(overAt))}</span>
    </>
  );
}

function diffed(parts: DiffPart[]): ReactNode {
  return parts.map((p, i) => p.kind === "removed"
    ? <del key={i} data-removed className="text-ink-3 decoration-ink-3">{p.text}</del>
    : p.kind === "added"
      ? <ins key={i} data-added className="rounded-[var(--m-r-xs)] bg-pass-soft text-ink no-underline">{p.text}</ins>
      : <span key={i}>{p.text}</span>);
}

export const EditableText = forwardRef<HTMLTextAreaElement, {
  value: string;
  label: string;
  onChange(text: string): void;
  placeholder?: string;
  readOnly?: boolean;
  /* The string index where the count first goes over the limit, or -1. */
  overAt?: number;
  /* A change just made, drawn as words taken out and put in; the text cannot be typed in while it shows. */
  diff?: DiffPart[];
  className?: string;
}>(function EditableText({ value, label, onChange, placeholder, readOnly, overAt = -1, diff, className = "" }, ref) {
  const locked = readOnly || !!diff;
  return (
    <div data-editable className={`relative ${className}`}>
      <div aria-hidden className="min-h-[1.5em] whitespace-pre-wrap break-words text-ink">
        {diff ? diffed(diff) : value ? drawn(value, overAt) : <span className="text-ink-3">{placeholder}</span>}
        {"\n"}
      </div>
      <textarea
        ref={ref}
        aria-label={label}
        value={value}
        readOnly={locked}
        spellCheck
        onChange={(e) => onChange(e.target.value)}
        className={`absolute inset-0 h-full w-full resize-none overflow-hidden border-0 bg-transparent p-0 font-[inherit] leading-[inherit] text-transparent caret-[var(--ink)] outline-none ${diff ? "pointer-events-none" : ""} selection:bg-[color-mix(in_srgb,var(--branch)_30%,transparent)]`}
      />
    </div>
  );
});
