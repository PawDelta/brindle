/* @mentions in a plan's comment and reply boxes (design: at-mention). Typing "@" at the start of a
   word opens a short list under the caret: brindle first and already picked, then the people on
   the plan. Typing narrows it, Enter or a click picks, Esc closes it and leaves a plain "@".
   A note that names brindle ("@brindle", or "@supervisor", any case) is a question for the
   supervisor and goes at once; a note that doesn't stays between people. Sent, a mention reads as
   a quiet grey chip. */

import { createContext, useContext, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import type { PlanThreadDTO } from "../../../api/schema";
import Logo from "../../../components/Logo";
import { Avatar } from "./PlanCards";

export interface MentionPerson {
  /* Who they are to the plan (an account id), for the list's key and avatar colour. */
  key: string;
  name: string;
}

/* What the boxes on screen offer: the people on the plan, whose supervisor brindle is in words
   ("your supervisor", "Alex Kim's supervisor"), and whether a reply that names brindle reaches it
   (the author's own plan: replies on a reviewer's copy aren't routed). */
export interface MentionScope {
  people: MentionPerson[];
  hint: string;
  repliesReach: boolean;
}

export const Mentions = createContext<MentionScope>({ people: [], hint: "your supervisor", repliesReach: false });

const BRINDLE = /(^|[^\w@])@(?:brindle|supervisor)(?![\w-])/i;

/* Whether a note asks brindle: it names it, anywhere in the sentence. */
export const mentionsBrindle = (text: string) => BRINDLE.test(text);

/* Whether brindle has spoken in a thread: from then on, every reply there reaches it. */
export const brindleInThread = (t: PlanThreadDTO) =>
  t.author === "supervisor" || !!t.replies?.some((r) => r.from_supervisor || r.author === "supervisor");

/* On a thread's Reply row once brindle is in it. */
export function BrindleSeesReplies() {
  return <span className="text-[11.5px] text-ink-3" data-state="brindle-sees-replies">brindle sees replies</span>;
}

const escape =(s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const chip = "rounded-sm bg-surface-2 px-[3px] py-px";

/* A sent note's words, each mention (brindle, or someone on the plan) as a grey chip. brindle
   always reads "@brindle", however it was typed. */
export function MentionText({ text }: { text: string }) {
  const { people } = useContext(Mentions);
  const names = people.map((p) => p.name).filter(Boolean).sort((a, b) => b.length - a.length).map(escape);
  const found = new RegExp(`(^|[^\\w@])@(brindle|supervisor${names.map((n) => `|${n}`).join("")})(?![\\w-])`, "gi");
  const parts: ReactNode[] = [];
  let at = 0;
  for (const m of text.matchAll(found)) {
    const start = m.index + m[1].length;
    const name = m[2];
    const brindle = /^(brindle|supervisor)$/i.test(name);
    parts.push(text.slice(at, start));
    parts.push(<span key={start} className={chip} data-mention={brindle ? "brindle" : "person"}>{`@${brindle ? "brindle" : people.find((p) => p.name.toLowerCase() === name.toLowerCase())?.name ?? name}`}</span>);
    at = start + 1 + name.length;
  }
  if (!parts.length) return text;
  parts.push(text.slice(at));
  return <>{parts}</>;
}

type Row = { key: string; name: string; hint?: string };

/* Where the caret sits in a box, from its top left: a hidden copy of the box's text up to it. */
function caretAt(el: HTMLInputElement | HTMLTextAreaElement, index: number) {
  const copy = document.createElement("div");
  const style = getComputedStyle(el);
  for (const p of ["font", "letterSpacing", "lineHeight", "padding", "borderWidth", "borderStyle", "boxSizing", "textTransform", "tabSize"] as const)
    copy.style[p] = style[p];
  Object.assign(copy.style, { position: "absolute", visibility: "hidden", top: "0", left: "0", width: `${el.offsetWidth}px`,
    whiteSpace: el instanceof HTMLTextAreaElement ? "pre-wrap" : "pre", overflowWrap: "break-word" });
  copy.textContent = el.value.slice(0, index);
  const mark = document.createElement("span");
  mark.textContent = "​";
  copy.appendChild(mark);
  el.parentElement!.appendChild(copy);
  const line = parseFloat(style.lineHeight) || parseFloat(style.fontSize) * 1.4 || 16;
  const at = { top: el.offsetTop + mark.offsetTop - el.scrollTop + line, left: el.offsetLeft + mark.offsetLeft - el.scrollLeft };
  copy.remove();
  return at;
}

/* A comment or reply box that offers mentions. */
export function MentionBox({ multiline = false, reply = false, value, onText, className, wrapClass = "", label, placeholder, autoFocus }: {
  multiline?: boolean;
  /* A reply box: brindle is offered only where a reply reaches it. */
  reply?: boolean;
  value: string;
  onText(text: string): void;
  className: string;
  wrapClass?: string;
  label: string;
  placeholder?: string;
  autoFocus?: boolean;
}) {
  const { people, hint, repliesReach } = useContext(Mentions);
  const offersBrindle = !reply || repliesReach;
  const box = useRef<HTMLInputElement & HTMLTextAreaElement>(null);
  // The "@" being typed: where it is, and the words after it so far.
  const [token, setToken] = useState<{ start: number; query: string } | null>(null);
  // An "@" closed with Esc stays plain text until the caret leaves its word.
  const dismissed = useRef<number | null>(null);
  const [active, setActive] = useState(0);
  const [at, setAt] = useState({ top: 0, left: 0 });
  const caret = useRef<number | null>(null);

  const read = (el: HTMLInputElement | HTMLTextAreaElement) => {
    const end = el.selectionStart ?? el.value.length;
    const typed = /(^|\s)@([^\s@]*)$/.exec(el.value.slice(0, end));
    const start = typed ? end - typed[2].length - 1 : null;
    if (start === null || dismissed.current !== start) dismissed.current = null;
    const next = start === null || dismissed.current === start ? null : { start, query: typed![2] };
    if (!next || !token || token.start !== next.start) setActive(0);
    setToken(next);
  };

  const q = token?.query.toLowerCase() ?? "";
  const rows: Row[] = token ? [
    ...(offersBrindle && ("brindle".startsWith(q) || "supervisor".startsWith(q)) ? [{ key: "brindle", name: "brindle", hint }] : []),
    ...people.filter((p) => !q || p.name.toLowerCase().startsWith(q) || p.name.toLowerCase().split(/[\s._-]+/).some((w) => w.startsWith(q))),
  ] : [];
  const open = rows.length > 0;
  const chosen = Math.min(active, rows.length - 1);

  useLayoutEffect(() => {
    if (token && box.current) setAt(caretAt(box.current, token.start));
  }, [token?.start]); // eslint-disable-line react-hooks/exhaustive-deps -- placed once per "@"
  useLayoutEffect(() => {
    if (caret.current === null || !box.current) return;
    box.current.setSelectionRange(caret.current, caret.current);
    caret.current = null;
  }, [value]);

  const pick = (row: Row) => {
    if (!token) return;
    // The whole word is replaced, the part after the caret too ("@bri|ndle"); what follows it
    // (a comma, the rest of the sentence) stays, and a space is added only at the end of the text.
    const rest = value.slice(token.start + 1 + token.query.length).replace(/^[\w-]+/, "");
    const word = `@${row.key === "brindle" ? "brindle" : row.name}${rest ? "" : " "}`;
    caret.current = token.start + word.length;
    setToken(null);
    onText(value.slice(0, token.start) + word + rest);
    box.current?.focus();
  };
  const keys = (e: KeyboardEvent) => {
    if (!open) return;
    const handled = () => { e.preventDefault(); e.stopPropagation(); };
    if (e.key === "ArrowDown") { handled(); setActive((chosen + 1) % rows.length); }
    else if (e.key === "ArrowUp") { handled(); setActive((chosen - 1 + rows.length) % rows.length); }
    else if ((e.key === "Enter" && !e.metaKey && !e.ctrlKey) || e.key === "Tab") { handled(); pick(rows[chosen]); }
    else if (e.key === "Escape") { handled(); dismissed.current = token!.start; setToken(null); }
  };
  const props = {
    ref: box, className, "aria-label": label, placeholder, autoFocus, value,
    "aria-autocomplete": "list" as const, "data-mentions": open ? "open" : undefined,
    onChange: (e: { target: HTMLInputElement | HTMLTextAreaElement }) => { onText(e.target.value); read(e.target); },
    // The caret moved by a key or a click. (Not onSelect: React fires it during the keydown that
    // picks a row, with the box's old text, which would open the list again.)
    onKeyUp: (e: { currentTarget: HTMLInputElement | HTMLTextAreaElement }) => read(e.currentTarget),
    onClick: (e: { currentTarget: HTMLInputElement | HTMLTextAreaElement }) => read(e.currentTarget),
    onKeyDown: keys,
    onBlur: () => setToken(null),
  };
  return (
    <div className={`relative ${wrapClass}`}>
      {multiline ? <textarea {...props} /> : <input {...props} />}
      {open && (
        <ul role="listbox" aria-label="Mention" data-testid="mention-list" style={{ top: at.top + 4, left: Math.max(0, at.left) }}
          className="absolute z-20 m-0 grid w-[232px] list-none gap-px rounded-md border border-line-strong bg-canvas-2 p-1 font-sans text-[12.5px] shadow-lg"
          onMouseDown={(e) => e.preventDefault()}>
          {rows.map((row, i) => (
            <li key={row.key} role="option" aria-selected={i === chosen} data-mention={row.key === "brindle" ? "brindle" : "person"} data-key={row.key}
              className={`flex cursor-pointer items-center gap-2 rounded-[3px] px-2 py-1 text-ink ${i === chosen ? "bg-surface-2" : "hover:bg-surface-2"} ${row.key === "brindle" && rows.length > 1 ? "mb-0.5 shadow-[0_1px_0_var(--line)]" : ""}`}
              onMouseEnter={() => setActive(i)} onClick={() => pick(row)}>
              {row.key === "brindle"
                ? <span aria-hidden className="inline-grid size-5 flex-none place-items-center rounded-full border border-line-strong [&_svg]:size-3"><Logo mark /></span>
                : <Avatar who={row.name} />}
              <span className="min-w-0 flex-1 truncate">{row.name}</span>
              {row.hint && <span className="flex-none text-[11.5px] text-ink-3">{row.hint}</span>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
