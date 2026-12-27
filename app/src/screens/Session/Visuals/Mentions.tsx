/* @mentions in a plan's comment and reply boxes (design: at-mention). Typing "@" at the start of a
   word opens a short list under the caret: brindle first and already picked, then the people on
   the plan. Typing narrows it, Enter or a click picks, Esc closes it and leaves a plain "@".
   A note that names brindle ("@brindle", any case) is a question for the
   supervisor and goes at once; a note that doesn't stays between people. Sent, a mention reads as
   a quiet grey chip. */

import { createContext, useContext, useEffect, useLayoutEffect,useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import type { PlanReplyDTO, PlanThreadDTO } from "../../../api/schema";
import { BrindleAvatar } from "../../../components/BrindleAvatar";
import { PersonAvatar } from "../../../components/PersonAvatar";
import { FileIcon } from "../../../components/icons";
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
  group?: "member" | "outside";
  /* Team chat: the person's full name, shown before their @handle. */
  full?: string;
  /* Team chat: @brindle, the AI agent. */
  ai?: boolean;
  /* Team chat: the person typing; listed last, so it is never the row already picked. */
  self?: boolean;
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
  /* The channel's name, and how many people `@here` notifies in it. */
  channel?: string;
  notified?: number;
  /* A direct conversation where @brindle exists: nobody is offered, and it is asked in a channel. */
  askElsewhere?: boolean;
  replyQuestions?: boolean;
  /* Team chat: selecting a plan attaches the document to this draft. */
  plans?: { key: string; name: string; kind?: string; owner?: string; changed?: string; stage?: string; pick(): void }[];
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
   Typing "@" at the start of a word opens the list above the box: the conversation's members (the person
   themselves last), people in the organization who are not in it (a mention of one notifies nobody, and
   the sent message offers to add them), then, under "Everyone", `@here` (a channel only). The list never
   starts on `@here` or on oneself while another person is listed. Typing narrows it by the words of a
   handle or full name; Enter, Tab or a click picks; Esc leaves a plain "@". Where @brindle is a member
   it is listed with the people, marked an AI agent; a direct conversation says to ask it in a channel. */

type PickRow = { key: string; name: string; group: "here" | "member" | "outside" | "plan"; full?: string; kind?: string; owner?: string; changed?: string; stage?: string; ai?: boolean; self?: boolean; pick?(): void };

const words = (text: string) => text.toLowerCase().split(/[\s._-]+/).filter(Boolean);
const EVERYONE = ["here", "channel", "everyone", "all"];

export interface ChatMentions {
  /* The list, to render beside the box (it opens upward), or null while closed. */
  list: ReactNode;
  /* The box's keydown, first: true when the picker took the key. */
  onKeyDown(e: KeyboardEvent): boolean;
  /* The caret moved (a key, a click, a change): open, narrow or close the list. */
  onCaret(el: HTMLTextAreaElement | HTMLInputElement): void;
  close(): void;
}

export function useChatMentions({ scope, value, onText, box }: {
  scope?: MentionScope;
  value: string;
  onText(text: string): void;
  box: { current: HTMLTextAreaElement | HTMLInputElement | null };
}): ChatMentions {
  const people = scope?.people;
  const [token, setToken] = useState<{ start: number; query: string } | null>(null);
  // A picked or dismissed "@" stays closed until the text is cut back into it.
  const closed = useRef<{ start: number; end: number } | null>(null);
  const [active, setActive] = useState<string | null>(null);
  const caret = useRef<number | null>(null);

  const onCaret = (el: HTMLInputElement | HTMLTextAreaElement) => {
    if (!people) return;
    const end = el.selectionStart ?? el.value.length;
    // A full name's words may follow the "@", each after a single space.
    const query = /(^|\s)@((?:[^\s@]+(?: [^\s@]+)*)?)$/.exec(el.value.slice(0, end))?.[2] ?? null;
    const start = query === null || query.length > 40 ? null : end - query.length - 1;
    const shut = closed.current;
    if (shut && (el.value[shut.start] !== "@" || el.value.length < shut.end)) closed.current = null;
    const next = start === null || query === null || closed.current?.start === start ? null : { start, query };
    if (!next || token?.start !== next.start || token.query !== next.query) setActive(null);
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
  // Split on spaces only: a sentence's full stop after a handle still closes the list.
  const toks = q.split(" ").filter(Boolean);
  const matches = (p: MentionPerson) => {
    if (!q || p.name.toLowerCase().startsWith(q)) return true;
    const hay = [...words(p.name), ...words(p.full ?? "")];
    return toks.length > 0 && toks.every((t) => hay.some((w) => w.startsWith(t)));
  };
  const elsewhere = !!scope?.askElsewhere;
  const found = elsewhere ? [] : (people ?? []).filter(matches);
  const row = (group: "member" | "outside") => (p: MentionPerson): PickRow => ({ key: p.key, name: p.name, group, full: p.full, ai: p.ai, self: p.self });
  const everyone = !!scope?.here && toks.length <= 1 && EVERYONE.some((w) => w.startsWith(q));
  const rows: PickRow[] = token && people ? [
    ...found.filter((p) => p.group !== "outside").sort((a, b) => Number(!!a.self) - Number(!!b.self)).map(row("member")),
    ...found.filter((p) => p.group === "outside").map(row("outside")),
    ...(everyone ? [{ key: "@here", name: "here", group: "here" as const }] : []),
    ...(q ? (scope?.plans ?? []).filter((plan) => plan.name.toLowerCase().includes(q))
      .map((plan) => ({ ...plan, key: `plan:${plan.key}`, group: "plan" as const })) : []),
  ] : [];
  const agents = !!people?.some((p) => p.ai);
  const open = rows.length > 0;
  const isPerson = (r: PickRow) => r.group === "member" || r.group === "outside";
  const someone = rows.findIndex((r) => isPerson(r) && !r.self);
  // A person can be preselected. Plans and @here need an explicit choice.
  const first = someone >= 0 ? someone : rows.findIndex(isPerson);
  const activeIndex = rows.findIndex((row) => row.key === active);
  const chosen = activeIndex < 0 ? first : activeIndex;
  // In place of the list: why nobody is offered.
  const none = !token || !people || open || q.includes(" ") ? null
    : elsewhere ? "direct" : q ? "nobody" : null;

  useLayoutEffect(() => {
    // An emptied box (a send) has no "@" left to keep closed.
    if (!value) closed.current = null;
    if (caret.current === null || !box.current) return;
    box.current.setSelectionRange(caret.current, caret.current);
    caret.current = null;
  }, [value, box]);

  // The "@" being typed stays plain text: the keyup that follows must not open the list again.
  const shut = () => {
    closed.current = { start: token!.start, end: token!.start + 1 + token!.query.length };
    setToken(null);
  };
  const pick = (row: PickRow) => {
    if (!token) return;
    const rest = value.slice(token.start + 1 + token.query.length).replace(/^[\w.-]+/, "");
    // A title can contain text that would notify a person or @here in chat.
    const word = `${row.group === "plan" ? row.name.replaceAll("@", "") : `@${row.name}`}${rest ? "" : " "}`;
    caret.current = token.start + word.length;
    closed.current = { start: token.start, end: caret.current };
    setToken(null);
    onText(value.slice(0, token.start) + word + rest);
    row.pick?.();
    box.current?.focus();
  };
  const onKeyDown = (e: KeyboardEvent) => {
    if (!open && !none) return false;
    const handled = () => { e.preventDefault(); e.stopPropagation(); return true; };
    if (e.key === "Escape") { shut(); return handled(); }
    // With nothing chosen, Enter is the box's own: the text goes as typed, and the list with it.
    if (e.key === "Enter" && chosen < 0) shut();
    if (!open) return false;
    if (e.key === "ArrowDown") { setActive(rows[(chosen + 1) % rows.length].key); return handled(); }
    if (e.key === "ArrowUp") { setActive(rows[chosen < 0 ? rows.length - 1 : (chosen - 1 + rows.length) % rows.length].key); return handled(); }
    if (chosen >= 0 && ((e.key === "Enter" && !e.shiftKey && !e.metaKey && !e.ctrlKey) || e.key === "Tab")) { pick(rows[chosen]); return handled(); }
    return false;
  };

  const panel = "absolute inset-x-0 bottom-full z-20 mb-1 max-w-[560px] rounded-[4px] border border-line-strong bg-surface p-1 shadow-lg";
  const hereLine = scope?.channel && scope.notified
    ? ` · notifies ${scope.notified === 1 ? "1 person" : `all ${scope.notified} people`} in #${scope.channel}` : "";
  const list = none ? (
    <div role="status" data-testid="mention-none" data-none={none} className={`${panel} px-2 py-1.5 text-xs text-ink-2`}>
      {none === "direct" ? "Nobody else can be mentioned in a direct message. To ask @brindle, write in a channel."
        : `No member matches “@${token!.query}”. Try a name${agents ? ", or @brindle" : ""}.`}
    </div>
  ) : open && (
    <ul role="listbox" aria-label="Mention" data-testid="mention-list"
      className={`${panel} max-h-[min(430px,70vh)] list-none overflow-y-auto`}
      onMouseDown={(e) => e.preventDefault()}>
      {rows.map((row, i) => {
        const section = (item: PickRow) => isPerson(item) ? "people" : item.group;
        const group = section(row);
        const heading = i === 0 || group !== section(rows[i - 1]);
        return [
          heading && <li key={`h:${group}`} role="presentation" className="px-2 pb-0.5 pt-1.5 text-[11px] font-semibold uppercase leading-[1.4] tracking-[0.08em] text-ink-3" data-group-heading={group}>{group === "here" ? "Everyone" : group === "plan" ? "Documents" : "People"}</li>,
          <li key={row.key} role="option" aria-label={row.group === "plan" ? row.name : undefined} aria-selected={i === chosen} data-mention={row.group} data-key={row.key} data-stage={row.stage}
            className="grid cursor-pointer grid-cols-[22px_minmax(0,1fr)_auto] items-center gap-2.5 rounded-[4px] px-2 py-1 text-sm text-ink hover:bg-surface-2 aria-selected:bg-here"
            onMouseEnter={() => setActive(row.key)} onClick={() => pick(row)}>
            {row.group === "here" ? <span className="inline-grid size-5 place-items-center rounded-full bg-surface-2 font-mono text-ink-3">@</span>
              : row.group === "plan" ? <FileIcon size={15} />
              : row.ai ? <BrindleAvatar /> : <PersonAvatar name={row.full || row.name} sub={row.key} size="sm" quiet you={row.self} />}
            <span className="truncate">
              {(row.ai || row.full) && <><span className="font-semibold">{row.ai ? "brindle" : row.full}</span><span className="text-ink-2"> · </span></>}
              {row.group === "plan" ? row.name : <span className="font-mono font-medium">@{row.name}</span>}
              {row.group === "plan" && <span className="block text-xs text-ink-3">{row.kind}{row.owner ? ` · ${row.owner}` : ""}{row.stage ? ` · ${row.stage}` : ""}</span>}
              {row.group === "here" && <span className="text-ink-2">{hereLine}</span>}
            </span>
            <span className="font-mono text-[11px] text-ink-2">
              {row.group === "plan" ? row.changed : row.group === "here" ? "people only" : row.group === "outside" ? "won't be notified" : row.ai ? "AI" : row.self ? "you" : "person"}
            </span>
          </li>,
        ];
      })}
    </ul>
  );
  return { list: list || null, onKeyDown, onCaret, close: () => setToken(null) };
}
