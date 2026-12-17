/* @mentions in a plan's comment and reply boxes (design: at-mention). Typing "@" at the start of a
   word opens a short list under the caret: brindle first and already picked, then the people on
   the plan. Typing narrows it, Enter or a click picks, Esc closes it and leaves a plain "@".
   A note that names brindle ("@brindle", any case) is a question for the
   supervisor and goes at once; a note that doesn't stays between people. Sent, a mention reads as
   a quiet grey chip. */

import { createContext, useContext, useEffect, useLayoutEffect,useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import type { PlanReplyDTO, PlanThreadDTO } from "../../../api/schema";
import { BrindleAvatar } from "../../../components/BrindleAvatar";
import { Avatar } from "./PlanCards";

export interface MentionPerson {
  /* Who they are to the plan (an account id), for the list's key and avatar colour. */
  key: string;
  /* What the list offers and a pick writes: a name, never an email address (mentionName). */
  name: string;
  /* Other words a sent note may name them by: the email address an earlier picker wrote. */
  aliases?: string[];
  /* Team chat (c2): the picker's group. `member`: in the conversation; `outside`: in the organization but
     not in it, so a mention notifies nobody and the sender is offered to add them. */
  group?: "member" | "outside" | "supervisor";
  /* Team chat (s3, UC-20, UC-21): a supervisor session's row. `name` is "<owner>.<tag>", `key` the
     session id, `sub` its owner's account; `goal` narrows the picker ("@maya lay" finds the layout work). */
  session?: { sub: string; owner: string; tag: string; goal?: string };
}

/* A person's name as a mention says it. Someone known only by an email address is named from its
   first part ("sam.lee@gmail.com" → "Sam Lee"): an address isn't a name, and its second "@" would
   read as another mention. */
export function mentionName(name: string): string {
  const at = name.indexOf("@");
  if (at < 0) return name;
  const words = name.slice(0, at).split(/[\s._+-]+/).filter(Boolean);
  return words.map((w) => w[0].toUpperCase() + w.slice(1)).join(" ") || "A teammate";
}

/* The people on the plan, where an explicit @brindle question goes, and whether
   the local supervisor follows replies after joining a thread. */
export interface MentionScope {
  people: MentionPerson[];
  canAskBrindle?: boolean;
  askInApp?(): void;
  hint?: string;
  repliesReach: boolean;
  /* Team chat (c2): `@here` is offered (a channel's composer). */
  here?: boolean;
  replyQuestions?: boolean;
}

export const Mentions = createContext<MentionScope>({ people: [], repliesReach: false });

const BRINDLE = /(^|[^\w@])@brindle(?![\w-])/gi;

export type PickedMention = { start: number; end: number; kind: "brindle" | "person" };

/* A picked person keeps their identity even when their name matches a supervisor mention. */
export function mentionsBrindle(text: string, picked: PickedMention[] = []): boolean {
  for (const match of text.matchAll(BRINDLE)) {
    const start = match.index + match[1].length;
    const mention = picked.find((mention) => mention.start <= start && start < mention.end);
    if (mention?.kind !== "person") return true;
  }
  return false;
}

export const isBrindleAuthor = (note: Pick<PlanReplyDTO, "author" | "from_supervisor">) =>
  note.from_supervisor === true || note.author === "supervisor";

/* The local supervisor's messages make later replies routable on the author's copy. */
export const brindleInThread = (t: PlanThreadDTO) =>
  t.author === "supervisor" || !!t.replies?.some((r) => r.author === "supervisor");

export function brindleSeesReplies(t: PlanThreadDTO): boolean {
  if (brindleInThread(t)) return true;
  const pending = new Set<number>();
  if (t.author === "person" && t.question) pending.add(t.id);
  for (const reply of t.replies ?? []) {
    if (reply.author === "system") {
      // Older failure notes have no question ID. Use the earliest outstanding question for those.
      const failed = reply.failed_question_id ?? pending.values().next().value;
      if (failed !== undefined) pending.delete(failed);
    } else if (reply.author === "person" && reply.question) {
      pending.add(reply.id);
    }
  }
  return pending.size > 0;
}

/* On a thread's Reply row once brindle is in it. */
export function BrindleSeesReplies() {
  return <span className="ml-auto whitespace-nowrap text-right text-[11px] text-ink-3" data-state="brindle-sees-replies">brindle sees replies</span>;
}

const escape =(s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const chip = "rounded-[3px] bg-surface-2 px-1 py-px font-medium text-ink shadow-[inset_0_0_0_1px_var(--line)]";

/* A sent note's words, each mention (brindle, or someone on the plan) as a grey chip. brindle
   always reads "@brindle", however it was typed. */
export function MentionText({ text }: { text: string }) {
  const { people } = useContext(Mentions);
  const said = (p: MentionPerson) => [p.name, ...(p.aliases ?? [])].filter(Boolean);
  // Longest first, brindle among them: "@brindle@gmail.com" is a person's old email mention, and
  // a name the text runs on from with "@" ("@brindle@…") isn't that name.
  const names = ["brindle", ...people.flatMap(said)].sort((a, b) => b.length - a.length).map(escape);
  const found = new RegExp(`(^|[^\\w@])@(${names.join("|")})(?![\\w@-])`, "gi");
  const parts: ReactNode[] = [];
  let at = 0;
  for (const m of text.matchAll(found)) {
    const start = m.index + m[1].length;
    const name = m[2];
    const brindle = name.toLowerCase() === "brindle";
    const person = people.find((p) => said(p).some((n) => n.toLowerCase() === name.toLowerCase()));
    parts.push(text.slice(at, start));
    parts.push(<span key={start} className={chip} data-mention={brindle ? "brindle" : "person"} data-key={brindle ? undefined : person?.key}>{`@${brindle ? "brindle" : person?.name ?? name}`}</span>);
    at = start + 1 + name.length;
  }
  if (!parts.length) return text;
  parts.push(text.slice(at));
  return <>{parts}</>;
}

type Row = { key: string; name: string; kind: PickedMention["kind"]; hint?: string };

/* Keep picks outside the replaced range, moving any that follow it with the rest of the text. */
function movePicks(picked: PickedMention[], start: number, oldEnd: number, newEnd: number) {
  const shift = newEnd - oldEnd;
  return picked.flatMap((mention) => {
    if (mention.end <= start) return [mention];
    if (mention.start >= oldEnd) return [{ ...mention, start: mention.start + shift, end: mention.end + shift }];
    return [];
  });
}

function editPicks(picked: PickedMention[], before: string, after: string, caret: number) {
  if (!picked.length || before === after) return picked;
  // Use the caret to tell identical text on either side of the edit apart.
  const suffix = after.slice(caret);
  let oldEnd = before.length;
  let newEnd = after.length;
  if (before.endsWith(suffix)) {
    oldEnd -= suffix.length;
    newEnd = caret;
  }
  let start = 0;
  while (start < oldEnd && start < newEnd && before[start] === after[start]) start++;
  while (oldEnd > start && newEnd > start && before[oldEnd - 1] === after[newEnd - 1]) {
    oldEnd--;
    newEnd--;
  }
  return movePicks(picked, start, oldEnd, newEnd);
}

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
export function MentionBox({ multiline = false, reply = false, value, picked = [], onText, className, wrapClass = "", label, placeholder, autoFocus }: {
  multiline?: boolean;
  /* A reply box: brindle is offered only where a reply reaches it. */
  reply?: boolean;
  value: string;
  picked?: PickedMention[];
  onText(text: string, picked: PickedMention[]): void;
  className: string;
  wrapClass?: string;
  label: string;
  placeholder?: string;
  autoFocus?: boolean;
}) {
  const { people, canAskBrindle = true, askInApp, hint, replyQuestions } = useContext(Mentions);
  const offersBrindle = canAskBrindle && (!reply || replyQuestions);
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
    ...(offersBrindle && "brindle".startsWith(q) ? [{ key: "brindle", name: "brindle", kind: "brindle" as const, hint }] : []),
    ...people.filter((p) => !q || p.name.toLowerCase().startsWith(q) || p.name.toLowerCase().split(/[\s._-]+/).some((w) => w.startsWith(q)))
      .map((p) => ({ ...p, kind: "person" as const })),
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
    const mention = `@${row.name}`;
    const word = rest ? mention : mention + " ";
    caret.current = token.start + word.length;
    setToken(null);
    onText(value.slice(0, token.start) + word + rest, [
      ...movePicks(picked, token.start, value.length - rest.length, token.start + word.length),
      { start: token.start, end: token.start + mention.length, kind: row.kind },
    ]);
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
    onChange: ({ target }: { target: HTMLInputElement | HTMLTextAreaElement }) => {
      onText(target.value, editPicks(picked, value, target.value, target.selectionEnd ?? target.value.length));
      read(target);
    },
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
      {!reply && askInApp && (
        <button type="button" className="text-[11px] text-ink-3 underline hover:text-ink" data-testid="open-in-app-to-ask" onClick={askInApp}>Open in brindle to ask</button>
      )}
      {open && (
        <ul role="listbox" aria-label="Mention" data-testid="mention-list" style={{ top: at.top + 4, left: Math.max(0, at.left) }}
          className="absolute z-20 m-0 grid w-[236px] list-none rounded-[6px] border border-line-strong bg-canvas p-1 font-sans text-[12.5px] leading-[1.2] shadow-[0_18px_44px_-18px_rgba(0,0,0,.75)]"
          onMouseDown={(e) => e.preventDefault()}>
          {rows.map((row, i) => (
            <li key={`${row.kind}:${row.key}`} role="option" aria-selected={i === chosen} data-mention={row.kind} data-key={row.key} title={row.hint}
              className={`flex h-7 cursor-pointer items-center gap-2 rounded-[4px] px-[7px] text-ink ${i === chosen ? "bg-surface-2" : ""} ${row.kind === "brindle" && rows.length > 1 ? "relative mb-[9px] after:absolute after:inset-x-0 after:-bottom-[5px] after:h-px after:bg-line" : ""}`}
              onMouseEnter={() => setActive(i)} onClick={() => pick(row)}>
              {row.kind === "brindle"
                ? <BrindleAvatar small />
                : <Avatar who={row.name} small />}
              <span className="min-w-0 flex-1 truncate font-medium">{row.name}</span>
              {row.kind === "brindle" && <span data-mention-hint className="shrink-0 text-[11px] text-ink-3">your supervisor</span>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/* ---- The chat composer's mention picker (Team chat card c2; spec.md UC-20, UC-22) ----
   Typing "@" at the start of a word opens the list above the box: `@here` (everyone in a channel), the
   conversation's members, then, under their own heading, people in the organization who are not in it
   (a mention of one notifies nobody, and the sent message offers to add them). Typing narrows it by handle;
   Enter, Tab or a click picks; Esc leaves a plain "@". s3 adds the supervisors' rows. */

type PickRow = { key: string; name: string; group: "here" | "member" | "outside" | "supervisor"; goal?: string };

const GROUP_HEADING: Record<PickRow["group"], string> = { here: "", member: "In this conversation", outside: "Not in this conversation", supervisor: "Supervisors" };

/* s3 (UC-21): whether a supervisor row matches what is typed after "@": its "owner.tag" by any of its
   words, or the owner then a word of its goal ("maya lay"). */
function supervisorMatches(p: MentionPerson, q: string, matches: (name: string) => boolean): boolean {
  if (!p.session) return false;
  const [who, word] = q.split(" ");
  if (word === undefined) return matches(p.name) || (!!q && words(p.session.goal).some((w) => w.startsWith(q)));
  return p.session.owner.toLowerCase().startsWith(who) && (!word || words(p.session.goal).some((w) => w.startsWith(word)));
}
const words = (text?: string) => (text ?? "").toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);

export interface ChatMentions {
  /* The list, to render beside the box (it opens upward), or null while closed. */
  list: ReactNode;
  /* The box's keydown, first: true when the picker took the key. */
  onKeyDown(e: KeyboardEvent): boolean;
  /* The caret moved (a key, a click, a change): open, narrow or close the list. */
  onCaret(el: HTMLTextAreaElement | HTMLInputElement): void;
  close(): void;
}

export function useChatMentions({ people, here, value, onText, box }: {
  people?: MentionPerson[];
  here?: boolean;
  value: string;
  onText(text: string): void;
  box: { current: HTMLTextAreaElement | HTMLInputElement | null };
}): ChatMentions {
  const [token, setToken] = useState<{ start: number; query: string } | null>(null);
  const dismissed = useRef<number | null>(null);
  const [active, setActive] = useState(0);
  const caret = useRef<number | null>(null);

  const onCaret = (el: HTMLInputElement | HTMLTextAreaElement) => {
    if (!people) return;
    const end = el.selectionStart ?? el.value.length;
    const before = el.value.slice(0, end);
    // s3 (UC-21): "@maya lay" keeps the picker open on Maya's supervisors while a word of a goal is typed.
    const owned = /(^|\s)@([\w-]+) ([^\s@]*)$/.exec(before);
    const goal = owned && people.some((p) => p.session?.owner.toLowerCase() === owned[2].toLowerCase()) ? `${owned[2]} ${owned[3]}`.toLowerCase() : null;
    const typed = goal === null ? /(^|\s)@([^\s@]*)$/.exec(before) : null;
    const query = goal ?? typed?.[2] ?? null;
    const start = query === null ? null : end - query.length - 1;
    if (start === null || dismissed.current !== start) dismissed.current = null;
    const next = start === null || query === null || dismissed.current === start ? null : { start, query };
    if (!next || !token || token.start !== next.start) setActive(0);
    setToken(next);
  };

  // The people are read after the conversation opens: what was typed before they arrived opens the
  // picker then, not at the next keystroke.
  const loaded = !!people;
  useEffect(() => {
    if (loaded && box.current && document.activeElement === box.current) onCaret(box.current);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loaded]);

  const q = token?.query.toLowerCase() ?? "";
  const matches = (name: string) => !q || name.toLowerCase().startsWith(q) || name.toLowerCase().split(/[\s._-]+/).some((w) => w.startsWith(q));
  const rows: PickRow[] = token && people ? [
    ...(here && "here".startsWith(q) ? [{ key: "@here", name: "here", group: "here" as const }] : []),
    ...people.filter((p) => p.group !== "outside" && p.group !== "supervisor" && !q.includes(" ") && matches(p.name)).map((p) => ({ key: p.key, name: p.name, group: "member" as const })),
    ...people.filter((p) => p.group === "supervisor" && supervisorMatches(p, q, matches)).map((p) => ({ key: p.key, name: p.name, group: "supervisor" as const, goal: p.session?.goal })),
    ...people.filter((p) => p.group === "outside" && !q.includes(" ") && matches(p.name)).map((p) => ({ key: p.key, name: p.name, group: "outside" as const })),
  ] : [];
  const open = rows.length > 0;
  const chosen = Math.min(active, rows.length - 1);

  useLayoutEffect(() => {
    if (caret.current === null || !box.current) return;
    box.current.setSelectionRange(caret.current, caret.current);
    caret.current = null;
  }, [value, box]);

  const pick = (row: PickRow) => {
    if (!token) return;
    const rest = value.slice(token.start + 1 + token.query.length).replace(/^[\w.-]+/, "");
    const word = `@${row.name}${rest ? "" : " "}`;
    caret.current = token.start + word.length;
    setToken(null);
    onText(value.slice(0, token.start) + word + rest);
    box.current?.focus();
  };
  const onKeyDown = (e: KeyboardEvent) => {
    if (!open) return false;
    const handled = () => { e.preventDefault(); e.stopPropagation(); return true; };
    if (e.key === "ArrowDown") { setActive((chosen + 1) % rows.length); return handled(); }
    if (e.key === "ArrowUp") { setActive((chosen - 1 + rows.length) % rows.length); return handled(); }
    if ((e.key === "Enter" && !e.shiftKey && !e.metaKey && !e.ctrlKey) || e.key === "Tab") { pick(rows[chosen]); return handled(); }
    if (e.key === "Escape") { dismissed.current = token!.start; setToken(null); return handled(); }
    return false;
  };

  const list = open && (
    <ul role="listbox" aria-label="Mention" data-testid="mention-list"
      className="absolute bottom-full left-3 z-20 m-0 mb-1 grid max-h-72 w-[280px] list-none overflow-y-auto rounded-[6px] border border-line-strong bg-canvas p-1 font-sans text-[12.5px] leading-[1.2] shadow-[0_18px_44px_-18px_rgba(0,0,0,.75)]"
      onMouseDown={(e) => e.preventDefault()}>
      {rows.map((row, i) => {
        const heading = row.group !== "here" && rows[i - 1]?.group !== row.group ? GROUP_HEADING[row.group] : "";
        return [
          heading && <li key={`h:${row.group}`} role="presentation" className="px-[7px] pb-0.5 pt-1.5 text-[11px] font-medium text-ink-3" data-group-heading={row.group}>{heading}</li>,
          <li key={row.key} role="option" aria-selected={i === chosen} data-mention={row.group} data-key={row.key}
            className={`flex h-7 cursor-pointer items-center gap-2 rounded-[4px] px-[7px] text-ink ${i === chosen ? "bg-surface-2" : ""}`}
            onMouseEnter={() => setActive(i)} onClick={() => pick(row)}>
            {row.group === "here" ? <span className="inline-flex size-[18px] items-center justify-center font-mono text-ink-3">@</span> : <Avatar who={row.name} small />}
            <span className="min-w-0 flex-1 truncate font-medium">@{row.name}</span>
            {row.group === "here" && <span className="shrink-0 text-[11px] text-ink-3">everyone here</span>}
            {row.group === "outside" && <span className="shrink-0 text-[11px] text-ink-3">won't be notified</span>}
            {row.group === "supervisor" && row.goal && <span className="min-w-0 max-w-[45%] shrink truncate text-[11px] text-ink-3">{row.goal}</span>}
          </li>,
        ];
      })}
      {/* UC-20: what a mention of a supervisor does (mock.html's picker). */}
      {rows.some((r) => r.group === "supervisor") && (
        <li role="presentation" className="px-[7px] pb-1 pt-1.5 text-[11px] leading-[1.4] text-ink-3">The supervisor of a teammate takes your message as information. Only its owner can direct it.</li>
      )}
    </ul>
  );
  return { list: list || null, onKeyDown, onCaret, close: () => setToken(null) };
}
