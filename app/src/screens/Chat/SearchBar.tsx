/* Search, in a conversation's header (Team chat card c1; docs/design/team-chat/spec.md, section 5.8;
   UC-15): live results from the device, followed by a fuller answer from the team server when available.
   Search covers this conversation or everything the person can read, narrowed by channel, sender, date
   and thread. Each result opens its message or thread. Answers for a query or filters that have since
   changed are dropped.

   One field, right after the conversation's name and the same width in every state; the sliders button
   beside it (named Filters) opens one row of four menus under the header, and shows how many filters are in
   use. With the row closed, an active search shows the filters in use, each with its own way off, followed
   by its results. The field shares the message box's ground and hairline; focus is a stronger
   hairline, nothing is tinted but the found words. The field, the button, the chips and their menus share
   one corner (--r-ctl). */

import { dateTimeTitle, useTimeFormat } from "../../lib/timeFormat";
import { useEffect, useId, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent, type ReactElement } from "react";
import { createPortal } from "react-dom";
import type { DaemonClient } from "../../api/client";
import { ChipMenu, SEPARATOR, type ChipMenuItem } from "../../components/ChipMenu";
import { CloseIcon, SearchIcon, SlidersIcon } from "../../components/icons";
import { PersonAvatar } from "../../components/PersonAvatar";
import { quiet } from "../../components/ui";
import { useAppTheme } from "../../components/useAppTheme";
import type { ChatConvDTO, ChatHitDTO, ChatPrincipalDTO, ChatSearchFilters } from "../../store/chat";
import { useAppState } from "../../store/useStore";
import { chatPreview } from "./chatPreview";
import { datedTime } from "./messageTime";
import { AiBadge, byName, useDirectoryAccount, usePerson } from "./people";
import { useConvTitle } from "./sidebarPeople";

/* The fill of the search field and of the search box in the From menu, in dark: the message box's ground,
   lifted a small step toward the app's raised surface (45%). In light the field keeps --field (white). */
const FIELD_FILL = "color-mix(in srgb, var(--surface-2) 45%, var(--field))";

/* Words as the device's index splits and compares them: letters and digits, without case or accents. */
const WORD = /([\p{L}\p{M}\p{N}]+)/u;
const plain = (word: string) => word.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();

/* The snippet with the searched words marked, as text: nothing of either is read as HTML or as a pattern. */
const marked = (text: string, words: Set<string>) => text.split(WORD).map((part, i) =>
  i % 2 && words.has(plain(part)) ? <mark key={i} className="rounded-sm bg-here px-0.5 text-ink">{part}</mark> : part);

/* One answer's most (the daemon's own default). */
const MOST = 20;

/* Once typing has paused this long, the team server is asked for the fuller answer (the device's hits show at once). */
const SERVER_PAUSE_MS = 300;

/* A hit: who, where and when on one line, the matched words under it. */
function Hit({ hit, words, where }: { hit: ChatHitDTO; words: Set<string>; where?: string }): ReactElement {
  useTimeFormat();
  const name = byName(hit, usePerson(hit.by?.sub));
  const ai = hit.by?.kind === "brindle";
  const you = useAppState((s) => !!hit.by?.sub && s.chat.me?.sub === hit.by.sub);
  const date = hit.at ? new Date(hit.at * 1000) : undefined;
  return (
    <>
      <span className="mt-0.5 flex-none"><PersonAvatar name={name} sub={hit.by?.sub} size="sm" kind={ai ? "brindle" : "person"} quiet you={you} /></span>
      <span className="min-w-0 flex-1">
        <span className="flex items-baseline gap-x-2 text-xs text-ink-3">
          <b className="truncate text-sm font-semibold text-ink">{name}</b>
          {ai && <AiBadge />}
          {where && <span className="truncate">{where}</span>}
          {hit.root ? <span className="whitespace-nowrap" data-in="thread">in a thread</span> : null}
          {date && <time title={dateTimeTitle(date)} className="ml-auto whitespace-nowrap pl-2 font-mono text-[11px]">{datedTime(date)}</time>}
        </span>
        <span className="block truncate text-sm leading-[21px] text-ink-2" data-testid="search-snippet">{chatPreview(hit.snippet ?? "").render((text) => marked(text, words))}</span>
      </span>
    </>
  );
}

export interface SearchBarProps {
  client: DaemonClient;
  conv?: string;
  onOpen(hit: ChatHitDTO, trigger: HTMLButtonElement): void;
  /* The place under the header for the filters and what a search found; the field itself is the header's. */
  drop: HTMLElement | null;
}

/* The date filter: how far back a message may be, in seconds ("" for any time). */
const SINCE: [string, string][] = [["", "Any time"], ["86400", "Past day"], ["604800", "Past week"],
  ["2592000", "Past month"], ["31536000", "Past year"]];
const THREADS: ["" | "only" | "none", string][] = [["", "Messages and replies"], ["only", "Replies only"], ["none", "Messages only"]];

/* A filter in use, with the row closed: what it is, and its own way off. */
function InUse({ text, onClear }: { text: string; onClear(): void }): ReactElement {
  return (
    <span className="inline-flex h-7 max-w-full items-center gap-1 rounded-[var(--r-ctl)] border border-line-strong pl-2.5 pr-1 text-[13px] font-medium text-ink" data-testid="search-filter-on">
      <span className="min-w-0 max-w-[16rem] truncate">{text}</span>
      <button type="button" className="inline-flex size-5 shrink-0 items-center justify-center rounded-[3px] text-ink-3 hover:bg-ink/8 hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-line-strong"
        aria-label={`Remove filter: ${text}`} onClick={onClear}><CloseIcon size={12} /></button>
    </span>
  );
}

export function SearchBar({ client, conv, onOpen, drop }: SearchBarProps): ReactElement {
  const [q, setQ] = useState("");
  const [place, setPlace] = useState(conv ?? "");          // a conversation, or "" for everything the person can read
  const [sender, setSender] = useState("");
  const [since, setSince] = useState("");
  const [thread, setThread] = useState<"" | "only" | "none">("");
  const [open, setOpen] = useState(false);                 // the row of filters
  const [people, setPeople] = useState<ChatPrincipalDTO[]>([]);
  const names = useAppState((s) => s.chat.convs);
  const titleOf = useConvTitle();
  const label = (c: ChatConvDTO) => c.type === "channel" ? `#${titleOf(c)}` : titleOf(c);
  const gen = useAppState((s) => s.chat.gen);
  const currentAccount = useDirectoryAccount(conv);
  const reread = useAppState((s) => s.chat.reread);
  const swept = useAppState((s) => s.chat.swept);
  const theme = useAppTheme();
  const where = place || undefined;
  // A session's log is no channel to pick, unless it is the one the bar was opened in.
  const convs = Object.values(names).filter((c) => c.type !== "session" || c.conv === conv)
    .sort((a, b) => label(a).localeCompare(label(b)));
  const field = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLUListElement>(null);
  const row = useId();
  const resultsId = useId();

  // The sender filter's people: from the server, so offline it offers only Anyone.
  useEffect(() => {
    if (!open) return;
    let live = true;
    const account = currentAccount();
    if (!account) return;
    client.chatPeople("", conv, account).then(
      ({ people: got }) => { if (live && currentAccount()) setPeople(got.filter((p) => p.kind === "person" && p.sub)); },
      () => undefined,
    );
    return () => { live = false; };
  }, [client, conv, currentAccount, open]);

  const query = q.trim();
  // Ordinary message events refresh the device search. Only a sweep or a change to what's searched
  // restarts the server pause.
  const fullRequest = useMemo(() => ({ client, query, where, sender, since, thread, swept }),
    [client, query, where, sender, since, thread, swept]);
  const request = useMemo(() => ({ fullRequest, gen, reread }), [fullRequest, gen, reread]);
  // Reached is not everything: the server looks 90 days back (routes_chat.py, SEARCH_DAYS), and the empty answer says so.
  // Match against the current request during render so a cache change immediately hides old snippets.
  const [answer, setAnswer] = useState<{ request: typeof request; hits: ChatHitDTO[] | null }>();
  const [fuller, setFuller] = useState<{ request: typeof fullRequest; reached: boolean }>();
  const device = useRef<{ request: typeof request; read(): void; show(hits: ChatHitDTO[]): void } | null>(null);
  const current = answer?.request === request ? answer : undefined;
  const full = fuller?.request === fullRequest ? fuller : undefined;
  const failed = current?.hits === null;
  const shown = current?.hits;
  const hits = shown?.filter((hit) => {
    const at = hit.conv && names[hit.conv];
    return at && (hit.root ?? hit.seq ?? 0) >= (at.floor ?? 0);
  });

  useEffect(() => {
    const { client, query, where, sender, since, thread } = request.fullRequest;
    const account = currentAccount();
    if (!query || !account) return;
    const filters: ChatSearchFilters = {
      conv: where, sender: sender || undefined, thread: thread || undefined,
      after: since ? Math.floor(Date.now() / 1000) - Number(since) : undefined,
    };
    let version = 0;
    const read = () => {
      const started = ++version;
      const finish = (hits: ChatHitDTO[] | null) => {
        if (started === version && currentAccount()) setAnswer({ request, hits });
      };
      client.chatSearch(query, filters, account).then((got) => finish(got.hits), () => finish(null));
    };
    device.current = {
      request, read,
      show(hits) {
        version++;  // A device read already in flight can predate these hits.
        setAnswer({ request, hits });
      },
    };
    read();
    return () => { version++; device.current = null; };
  }, [request, currentAccount]);

  useEffect(() => {
    const { client, query, where, sender, since, thread } = fullRequest;
    const account = currentAccount();
    if (!query || !account) return;
    let live = true;
    const filters: ChatSearchFilters & { server: 1 } = {
      conv: where, sender: sender || undefined, thread: thread || undefined,
      after: since ? Math.floor(Date.now() / 1000) - Number(since) : undefined, server: 1,
    };
    const pause = setTimeout(() => {
      const asked = device.current?.request;
      client.chatSearch(query, filters, account).then(
        (got) => {
          const latest = device.current;
          if (!live || !currentAccount() || latest?.request.fullRequest !== fullRequest) return;
          // Even when the server could not be fully searched, replies it did name may now be in the device's
          // cache. Read it again if an event changed it while the server search was in flight.
          setFuller({ request: fullRequest, reached: got.source === "server" });
          if (latest.request === asked) latest.show(got.hits);
          else latest.read();
        },
        () => { if (live && currentAccount()) setFuller({ request: fullRequest, reached: false }); },
      );
    }, SERVER_PAUSE_MS);
    return () => { live = false; clearTimeout(pause); };
  }, [fullRequest, currentAccount]);

  const words = new Set(query.split(WORD).filter((_, i) => i % 2).map(plain));
  const cut = (shown?.length ?? 0) >= MOST;

  /* The four filters, each as its menu shows it and as it reads when in use. */
  const here = conv ? names[conv] : undefined;
  const placeText = place === "" ? "Everywhere" : `In ${names[place] ? label(names[place]) : "this conversation"}`;
  const who = people.find((p) => p.sub === sender);
  const senderText = `From ${who ? who.name || who.handle || "someone" : "anyone"}`;
  const sinceText = SINCE.find(([value]) => value === since)?.[1] ?? "Any time";
  const threadText = THREADS.find(([value]) => value === thread)?.[1] ?? "Messages and replies";
  const pick = (key: string, text: string, checked: boolean, onSelect: () => void): ChipMenuItem => ({ key: key || "any", label: text, checked, onSelect });
  const filters = [
    { name: "Where", text: placeText, on: place !== (conv ?? ""), clear: () => setPlace(conv ?? ""), width: 240,
      items: [
        ...(here ? [pick(here.conv!, label(here), place === conv, () => setPlace(conv!))] : []),
        pick("", "Everywhere", place === "", () => setPlace("")),
        SEPARATOR,
        ...convs.filter((c) => c.conv !== conv).map((c) => pick(c.conv!, label(c), place === c.conv, () => setPlace(c.conv!))),
      ] },
    { name: "From", text: senderText, on: !!sender, clear: () => setSender(""), width: 240,
      items: [pick("", "Anyone", !sender, () => setSender("")),
        ...people.map((p) => pick(p.sub!, p.name || p.handle || "Someone", sender === p.sub, () => setSender(p.sub!)))],
      footer: people.length ? undefined : "People show once you're back online." },
    { name: "When", text: sinceText, on: !!since, clear: () => setSince(""), width: 180,
      items: SINCE.map(([value, text]) => pick(value, text, since === value, () => setSince(value))) },
    { name: "Threads", text: threadText, on: !!thread, clear: () => setThread(""), width: 220,
      items: THREADS.map(([value, text]) => pick(value, text, thread === value, () => setThread(value))) },
  ];
  const inUse = filters.filter((f) => f.on);
  const clearAll = () => inUse.forEach((f) => f.clear());

  /* ↓ from the field goes into the results, ↑ and ↓ move through them, ↑ on the first goes back to the field. */
  const keys = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Escape" && (open || q)) {
      e.preventDefault();
      e.stopPropagation();
      if (open) setOpen(false); else setQ("");
      if (drop?.contains(e.target as Node)) field.current?.focus();
      return;
    }
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    const rows = [...(list.current?.querySelectorAll<HTMLButtonElement>("button[data-hit]") ?? [])];
    if (!rows.length) return;
    const at = rows.indexOf(document.activeElement as HTMLButtonElement);
    if (document.activeElement !== field.current && at < 0) return;      // a menu's own arrows
    e.preventDefault();
    const next = at + (e.key === "ArrowDown" ? 1 : -1);
    (next < 0 ? field.current : rows[Math.min(next, rows.length - 1)])?.focus();
  };

  const fill = { "--search-field": theme === "dark" ? FIELD_FILL : "var(--field)" } as CSSProperties;
  const showingFilters = open || (!!query && inUse.length > 0);
  const details = drop && (showingFilters || hits || failed) && createPortal(
    <div className="relative z-[1] border-b border-line px-4 pb-3 pt-3 min-[420px]:px-6" style={fill} data-testid="search-drop">
      <div className="max-w-[760px] [&>*:first-child]:mt-0">
        {open ? (
          <div id={row} role="group" aria-label="Filters" className="mt-2 flex flex-wrap items-center gap-1.5" data-testid="search-filters">
            {filters.map((f) => (
              <ChipMenu key={f.name} outline label={f.name} value={f.text} width={f.width} items={f.items} footer={f.footer}
                searchable={f.items.length > 8}
                chip={<span className={`min-w-0 truncate ${f.on ? "font-medium text-ink" : ""}`}>{f.text}</span>} />
            ))}
            {inUse.length > 0 && <button type="button" className={`${quiet} -mr-2 ml-auto text-xs`} onClick={clearAll}>Clear</button>}
          </div>
        ) : showingFilters && (
          <div id={row} role="group" aria-label="Filters in use" className="mt-2 flex flex-wrap items-center gap-1.5" data-testid="search-filters">
            {inUse.map((f) => <InUse key={f.name} text={f.text} onClear={f.clear} />)}
            <button type="button" className={`${quiet} -mr-2 ml-auto text-xs`} onClick={clearAll}>Clear</button>
          </div>
        )}

        {failed && <p role="alert" data-state="failed" className="mt-2.5 text-xs text-sap">Couldn't search just now.</p>}
        {!!hits?.length && <p className="mt-2.5 text-xs text-ink-3" data-testid="search-count" data-count={hits.length}>
          {cut ? `The ${hits.length} newest matches` : `${hits.length} ${hits.length === 1 ? "message" : "messages"}`}</p>}
        {hits && (
          <ul id={resultsId} ref={list} className="-mx-2 mt-1 grid max-h-[min(44vh,400px)] grid-cols-[minmax(0,1fr)] gap-px overflow-y-auto" aria-label="Results" aria-live="polite" data-state={hits.length ? "found" : full ? "none" : "searching"}>
            {hits.length === 0 && <li className="px-2 pt-1.5 text-sm text-ink-3">{!full ? "Searching…" : full.reached ? "Nothing found. Threads over 90 days old may be missing." : "Nothing found on this device."}</li>}
            {hits.map((h) => {
              const at = h.conv ? names[h.conv] : undefined;
              return (
                <li key={`${h.conv}:${h.root ?? 0}:${h.seq}`}>
                  <button type="button" data-hit className="flex w-full items-start gap-2.5 rounded-md px-2 py-1.5 text-left outline-none hover:bg-surface-2 focus-visible:bg-surface-2 focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-line-strong"
                    onClick={(e) => onOpen(h, e.currentTarget)}>
                    <Hit hit={h} words={words} where={place !== conv && at ? label(at) : undefined} />
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </div>, drop);

  // The portal keeps the results in the conversation's Tab order and bubbles their key events here.
  return (
    <div role="search" className="flex min-w-[190px] max-w-[520px] flex-[1_10000_280px] items-center gap-1.5 @max-[560px]:min-w-32 @max-[440px]:basis-32" style={fill} data-testid="search-bar" onKeyDown={keys}>
      <label className="flex h-8 min-w-0 flex-1 items-center gap-2 rounded-[var(--r-ctl)] border border-line bg-[var(--search-field)] px-2.5 text-ink-3 transition-colors focus-within:border-line-strong">
        <SearchIcon size={14} />
        <input ref={field} className="min-w-0 flex-1 bg-transparent text-[13px] text-ink outline-none placeholder:text-ink-3 [&::-webkit-search-cancel-button]:hidden"
          type="search" value={q} placeholder="Search messages" aria-label="Search messages"
          aria-controls={drop && hits ? resultsId : undefined}
          onChange={(e) => setQ(e.target.value)} />
      </label>
      <button type="button" title="Filters" aria-label="Filters" aria-description={inUse.length ? `${inUse.length} in use` : undefined}
        className={`${quiet} h-8 min-w-8 shrink-0 justify-center gap-1.5 rounded-[var(--r-ctl)] border border-transparent !px-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-line-strong aria-expanded:border-line-strong aria-expanded:text-ink`}
        aria-expanded={open} aria-controls={drop && showingFilters ? row : undefined}
        onClick={() => setOpen(!open)}>
        <SlidersIcon size={16} />
        {inUse.length > 0 && <span className="text-xs font-medium tabular-nums text-ink" data-testid="search-filters-count">{inUse.length}</span>}
      </button>
      {details}
    </div>
  );
}
