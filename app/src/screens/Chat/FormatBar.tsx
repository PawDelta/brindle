import { ALargeSmall, Bold, Italic, Link, List, ListOrdered, Maximize2, Minimize2, Underline } from "lucide-react";
import { Fragment, type KeyboardEvent } from "react";
import { shortcut } from "../../lib/platform";
import { FENCE, linkLabel } from "../Knowledge/Markdown";

const BUTTONS = [
  { command: "bold", label: "Bold", key: "b", Icon: Bold },
  { command: "italic", label: "Italic", key: "i", Icon: Italic },
  { command: "underline", label: "Underline", key: "u", Icon: Underline },
  { command: "link", label: "Link", key: "k", Icon: Link, divider: true },
  { command: "bullets", label: "Bulleted list", Icon: List, divider: true },
  { command: "numbers", label: "Numbered list", Icon: ListOrdered },
] as const;
export type FormatCommand = typeof BUTTONS[number]["command"];
export const formatShortcut = (key: string) => BUTTONS.find((button) => "key" in button && button.key === key)?.command;

export const formatButtonClass = "inline-flex size-7 shrink-0 items-center justify-center rounded-[4px] text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink-2 disabled:opacity-[var(--dim)]";
const glyph = { size: 17, strokeWidth: 1.75, "aria-hidden": true } as const;

export function isNewline(e: KeyboardEvent, expanded: boolean) {
  return e.shiftKey !== (expanded && !e.metaKey && !e.ctrlKey);
}

export function ExpandedKeys({ action }: { action: "send" | "save" }) {
  return <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 text-[11px] text-ink-3 [&_kbd]:rounded [&_kbd]:border [&_kbd]:px-0.5">
    <span className="whitespace-nowrap"><kbd>Enter</kbd> new line</span>
    <span className="whitespace-nowrap"><kbd>Shift</kbd> <kbd>Enter</kbd> {action}</span>
  </div>;
}

export function FormatToggle({ open, disabled, toggle }: { open: boolean; disabled: boolean; toggle(): void }) {
  return <button type="button" aria-label="Formatting" title="Formatting" aria-expanded={open} disabled={disabled}
    className={formatButtonClass + (open ? " bg-surface-2 text-ink" : "")} onMouseDown={(e) => e.preventDefault()} onClick={toggle}>
    <ALargeSmall {...glyph} />
  </button>;
}

export function ExpandToggle({ open, disabled, toggle }: { open: boolean; disabled: boolean; toggle(): void }) {
  const Icon = open ? Minimize2 : Maximize2;
  const label = open ? "Collapse message" : "Expand message";
  return <button type="button" aria-label={label} title={label} aria-expanded={open} disabled={disabled}
    className={formatButtonClass} onMouseDown={(e) => e.preventDefault()} onClick={toggle}>
    <Icon {...glyph} />
  </button>;
}

export function FormatBar({ disabled, apply }: { disabled: boolean; apply(command: FormatCommand): void }) {
  return <div role="toolbar" aria-label="Message formatting" className="flex shrink-0 flex-wrap items-center gap-0.5 px-1.5 pt-1.5">
    {BUTTONS.map(({ command, label, Icon, ...options }) => <Fragment key={command}>
      {"divider" in options && <span aria-hidden className="mx-1 h-4 w-px bg-line" />}
      <button type="button" aria-label={label} title={"key" in options ? `${label} (${shortcut(`⌘${options.key.toUpperCase()}`)})` : label}
        disabled={disabled} className={formatButtonClass} onMouseDown={(e) => e.preventDefault()} onClick={() => apply(command)}>
        <Icon {...glyph} />
      </button>
    </Fragment>)}
  </div>;
}

export interface ChatFormatEdit {
  from: number;
  to: number;
  insert: string;
  selection: [number, number];
}

const LIST_PREFIX = /^([ \t]*)(?:([-*+])|(\d+)([.)]))([ \t]+)/;
const lineStart = (text: string, at: number) => at ? text.lastIndexOf("\n", at - 1) + 1 : 0;
const lineEnd = (text: string, at: number) => {
  const next = text.indexOf("\n", at);
  return next < 0 ? text.length : next;
};

/* Whether the line that starts at `start` is inside a fenced block. */
function inFence(text: string, start: number): boolean {
  let fence: string | undefined;
  for (const line of text.slice(0, start).split("\n")) {
    if (!fence) fence = FENCE.exec(line)?.[1];
    else if (line.trim().startsWith(fence)) fence = undefined;
  }
  return !!fence;
}

export function continueList(text: string, from: number, to: number): ChatFormatEdit | undefined {
  const start = lineStart(text, from);
  const end = lineEnd(text, from);
  const line = text.slice(start, end);
  const match = LIST_PREFIX.exec(line);
  if (!match || to > end || from < start + match[0].length || inFence(text, start)) return;
  if (!line.slice(match[0].length).trim()) return { from: start, to: end, insert: "", selection: [start, start] };
  const [, indent, bullet, number, delimiter, space] = match;
  const insert = "\n" + indent + (bullet ?? (BigInt(number) + 1n).toString() + delimiter) + space;
  const caret = from + insert.length;
  return { from, to, insert, selection: [caret, caret] };
}

const WRAPS = {
  bold: { marks: ["**", "**"], applied: /\*\*([^\n]*?)\*\*(?!\*)|(?<!\w)(?!__\w+__\.\w)__([^\n]*?)__/g },
  italic: { marks: ["_", "_"], applied: /(?<!\*)\*([^*\n]*)\*(?!\*)|\b_([^_\n]*)_\b|(?<!\w)__(?!\w)/g },
  underline: { marks: ["<u>", "</u>"], applied: /<u>([^\n]*?)<\/u>/gi },
  link: { marks: ["[", "](https://)"], applied: /\[((?:\\[[\]\\]|[^[\]\\\n]|\\(?![[\]\\])|\[[^[\]\n]*\])*)\]\((?:[^\s()]|\([^\s()]*\))+\)/g },
};

export function editChatFormat(text: string, from: number, to: number, command: FormatCommand): ChatFormatEdit {
  if (command === "bullets" || command === "numbers") {
    const start = lineStart(text, from);
    const end = lineEnd(text, to > from && text[to - 1] === "\n" ? to - 1 : to);
    const lines = text.slice(start, end).split("\n");
    const marks = lines.map((line) => LIST_PREFIX.exec(line));
    const remove = marks.every((mark) => mark && (command === "bullets" ? mark[2] : mark[3]));
    const prefixes = marks.map((mark, i) => (mark?.[1] ?? "") + (remove ? "" : command === "bullets" ? "- " : `${i + 1}. `));
    const insert = lines.map((line, i) => prefixes[i] + line.slice(marks[i]?.[0].length ?? 0)).join("\n");
    const caret = start + prefixes[0].length + Math.max(0, from - start - (marks[0]?.[0].length ?? 0));
    return { from: start, to: end, insert, selection: from === to ? [caret, caret] : [start, start + insert.length] };
  }

  if (command === "link" || from === to) {
    return unwrapSelection(text, from, to, command) ?? wrapSelection(text, from, to, command);
  }

  const start = lineStart(text, from);
  const end = lineEnd(text, text[to - 1] === "\n" ? to - 1 : to);
  let lineAt = start;
  const segments = text.slice(start, end).split("\n").map((line) => {
    const at = lineAt;
    lineAt += line.length + 1;
    const left = Math.max(from - at, 0);
    const right = Math.min(to - at, line.length);
    const bodyStart = LIST_PREFIX.exec(line)?.[0].length ?? 0;
    const selectedStart = Math.min(right, Math.max(left, bodyStart));
    const picked = line.slice(selectedStart, right);
    const first = selectedStart + picked.length - picked.trimStart().length;
    const last = right - (picked.length - picked.trimEnd().length);
    const unwrapped = first < last ? unwrapSelection(line, first, last, command) : undefined;
    return { line, at, left, right, first, last, unwrapped };
  });
  const remove = segments.every(({ first, last, unwrapped }) => first >= last || unwrapped);
  let resultAt = start;
  const selection: [number, number] = [from, to];
  const insert = segments.map(({ line, at, left, right, first, last, unwrapped }) => {
    const edit = remove ? unwrapped : !unwrapped && first < last ? wrapSelection(line, first, last, command) : undefined;
    const updated = edit ? line.slice(0, edit.from) + edit.insert + line.slice(edit.to) : line;
    if (from >= at && from <= at + line.length) {
      selection[0] = resultAt + (edit && left === first ? edit.selection[0] : left);
    }
    if (to >= at && to <= at + line.length + 1) {
      selection[1] = resultAt + (edit && right === last && to === at + right ? edit.selection[1] : to - at + updated.length - line.length);
    }
    resultAt += updated.length + 1;
    return updated;
  }).join("\n");
  return { from: start, to: end, insert, selection };
}

function unwrapSelection(text: string, from: number, to: number, command: keyof typeof WRAPS): ChatFormatEdit | undefined {
  const { marks: [open], applied } = WRAPS[command];
  for (const match of text.matchAll(applied)) {
    const start = match.index;
    const end = start + match[0].length;
    const body = match[1] ?? match[2] ?? "";
    const inner = command === "link" ? linkLabel(body) : body;
    const bodyStart = start + open.length;
    const bodyEnd = bodyStart + body.length;
    if ((from >= start && to <= end && from <= bodyEnd && to >= bodyStart)
      || (command === "link" && from > bodyEnd && to < end)) {
      const offset = (at: number) => start + Math.min(inner.length, Math.max(0, at - bodyStart));
      return { from: start, to: end, insert: inner, selection: [offset(from), offset(to)] };
    }
  }
}

function wrapSelection(text: string, from: number, to: number, command: keyof typeof WRAPS): ChatFormatEdit {
  const { marks: [open, close] } = WRAPS[command];
  const picked = text.slice(from, to);
  if (command === "link") {
    // A label is one line, and its square brackets come in pairs or after a \ (Markdown.tsx).
    const line = picked.replace(/\s*\n\s*/g, " ");
    const paired = /^(?:[^[\]]|\[[^[\]]*\])*$/.test(line) && linkLabel(line) === line && !line.endsWith("\\");
    const label = (paired ? line : line.replace(/[[\]\\]/g, "\\$&")) || "link";
    const address = from + label.length + 3;
    return { from, to, insert: open + label + close, selection: [address, address + "https://".length] };
  }
  // _ marks italic only around whole words with no _ of their own.
  const star = command === "italic" && (picked.includes("_") || /\w/.test(text[from - 1] ?? "") || /\w/.test(text[to] ?? ""));
  return { from, to, insert: star ? `*${picked}*` : open + picked + close, selection: [from + open.length, to + open.length] };
}
