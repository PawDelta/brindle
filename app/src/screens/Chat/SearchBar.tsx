/* Search, from a conversation's header (Team chat card c1; docs/design/team-chat/spec.md, section 5.8;
   UC-15): live results from the copy of the messages kept on this device, in this conversation or in
   everything the person can read, narrowed by channel, sender, date and thread (the daemon applies them
   to the cache), each opening its message (or its thread). An answer for a query or filters the
   person has since changed is dropped. A message not yet on this device is not found. */

import { useEffect, useMemo, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import { field } from "../../components/ui";
import type { ChatConvDTO, ChatHitDTO, ChatPrincipalDTO, ChatSearchFilters } from "../../store/chat";
import { useAppState } from "../../store/useStore";
import { AiBadge, byName, useDirectoryAccount, usePerson } from "./people";
import { useConvTitle } from "./sidebarPeople";

/* Words as the device's index splits and compares them: letters and digits, without case or accents. */
const WORD = /([\p{L}\p{M}\p{N}]+)/u;
const plain = (word: string) => word.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();

/* The snippet with the searched words marked, as text: nothing of either is read as HTML or as a pattern. */
const marked = (text: string, words: Set<string>) => text.split(WORD).map((part, i) =>
  i % 2 && words.has(plain(part)) ? <mark key={i} className="rounded-sm bg-sap-soft text-inherit">{part}</mark> : part);

/* One answer's most (the daemon's own default). */
const MOST = 20;

/* A hit's sender: their avatar and, after it, the line that names them. */
function Hit({ hit, words, where }: { hit: ChatHitDTO; words: Set<string>; where?: string }): ReactElement {
  const name = byName(hit, usePerson(hit.by?.sub));
  const ai = hit.by?.kind === "brindle";
  const you = useAppState((s) => !!hit.by?.sub && s.chat.me?.sub === hit.by.sub);
  const date = hit.at ? new Date(hit.at * 1000) : undefined;
  return (
    <>
      <PersonAvatar name={name} sub={hit.by?.sub} size="sm" kind={ai ? "brindle" : "person"} quiet you={you} />
      <span className="min-w-0 flex-1">
        <span className="flex flex-wrap items-baseline gap-x-2 text-xs text-ink-3">
          <b className="text-sm font-semibold text-ink">{name}</b>
          {ai && <AiBadge />}
          {where && <span>{where}</span>}
          {hit.root ? <span data-in="thread">in a thread</span> : null}
          {date && <time title={date.toLocaleString()} className="font-mono text-[11px]">{date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}</time>}
        </span>
        <span className="block truncate text-sm leading-[21px] text-ink" data-testid="search-snippet">{marked(hit.snippet ?? "", words)}</span>
      </span>
    </>
  );
}

export interface SearchBarProps {
  client: DaemonClient;
  conv?: string;
  onOpen(hit: ChatHitDTO, trigger: HTMLButtonElement): void;
}

/* The date filter: how far back a message may be, in seconds ("" for any time). */
const SINCE: [string, string][] = [["", "Any time"], ["86400", "Past day"], ["604800", "Past week"],
  ["2592000", "Past month"], ["31536000", "Past year"]];

export function SearchBar({ client, conv, onOpen }: SearchBarProps): ReactElement {
  const [q, setQ] = useState("");
  const [scope, setScope] = useState<"here" | "all">(conv ? "here" : "all");
  const [channel, setChannel] = useState("");             // the channel filter, when searching everything
  const [sender, setSender] = useState("");
  const [since, setSince] = useState("");
  const [thread, setThread] = useState<"" | "only" | "none">("");
  const [people, setPeople] = useState<ChatPrincipalDTO[]>([]);
  const names = useAppState((s) => s.chat.convs);
  const titleOf = useConvTitle();
  const label = (c: ChatConvDTO) => c.type === "channel" ? `#${titleOf(c)}` : titleOf(c);
  const gen = useAppState((s) => s.chat.gen);
  const currentAccount = useDirectoryAccount(conv);
  const reread = useAppState((s) => s.chat.reread);
  const where = scope === "here" ? conv : channel || undefined;
  // A session's log is no channel to pick, unless it is the one the bar was opened in.
  const convs = Object.values(names).filter((c) => c.type !== "session" || c.conv === conv)
    .sort((a, b) => label(a).localeCompare(label(b)));

  // The sender filter's people: from the server, so offline it offers only Anyone.
  useEffect(() => {
    let live = true;
    const account = currentAccount();
    if (!account) return;
    client.chatPeople("", conv, account).then(
      ({ people: got }) => { if (live && currentAccount()) setPeople(got.filter((p) => p.kind === "person" && p.sub)); },
      () => undefined,
    );
    return () => { live = false; };
  }, [client, conv, currentAccount]);

  // A delete or offline sweep can change the cache without changing any conversation row.
  // Match the answer during render so even the first render after the event hides old snippets.
  const query = q.trim();
  const request = useMemo(() => ({ client, query, where, sender, since, thread, gen, reread }),
    [client, query, where, sender, since, thread, gen, reread]);
  const [answer, setAnswer] = useState<{ request: typeof request; hits: ChatHitDTO[] | null }>();
  const current = answer?.request === request ? answer : undefined;
  const failed = current?.hits === null;
  const hits = current?.hits?.filter((hit) => {
    const row = hit.conv && names[hit.conv];
    return row && (hit.root ?? hit.seq ?? 0) >= (row.floor ?? 0);
  });

  useEffect(() => {
    const { client, query, where, sender, since, thread } = request;
    const account = currentAccount();
    if (!query || !account) return;
    let live = true;
    const filters: ChatSearchFilters = {
      conv: where, sender: sender || undefined, thread: thread || undefined,
      after: since ? Math.floor(Date.now() / 1000) - Number(since) : undefined,
    };
    client.chatSearch(query, filters, account).then(
      (got) => { if (live && currentAccount()) setAnswer({ request, hits: got.hits }); },
      () => { if (live && currentAccount()) setAnswer({ request, hits: null }); },
    );
    return () => { live = false; };
  }, [request, currentAccount]);

  const words = new Set(query.split(WORD).filter((_, i) => i % 2).map(plain));
  const cut = (current?.hits?.length ?? 0) >= MOST;

  // The channel filter and the scope choice say the same thing two ways: this conversation is "here".
  const pickChannel = (value: string) => {
    if (conv && value === conv) { setScope("here"); return; }
    setScope("all");
    setChannel(value);
  };

  return (
    <div role="search" className="shrink-0 border-b border-line px-7 py-2.5 max-[860px]:px-5" data-testid="search-bar">
      <div className="flex max-w-[760px] flex-wrap items-center gap-2">
        <input className={`${field} min-w-48 flex-1`} type="search" autoFocus value={q} placeholder="Search messages" aria-label="Search messages"
          onChange={(e) => setQ(e.target.value)} />
        {conv && (
          <select className={field} aria-label="Where to search" value={scope}
            onChange={(e) => { setScope(e.target.value as "here" | "all"); setChannel(""); }}>
            <option value="here">This conversation</option>
            <option value="all">Everything you can read</option>
          </select>
        )}
      </div>
      <div className="mt-2 flex max-w-[760px] flex-wrap items-center gap-2" data-testid="search-filters">
        <select className={field} aria-label="Channel" value={scope === "here" && conv ? conv : channel}
          onChange={(e) => pickChannel(e.target.value)}>
          <option value="">Any conversation</option>
          {convs.map((c) => <option key={c.conv} value={c.conv}>{label(c)}</option>)}
        </select>
        <select className={field} aria-label="From" value={sender} onChange={(e) => setSender(e.target.value)}>
          <option value="">Anyone</option>
          {people.map((p) => <option key={p.sub} value={p.sub}>{p.name || p.handle || p.sub}</option>)}
        </select>
        <select className={field} aria-label="Date" value={since} onChange={(e) => setSince(e.target.value)}>
          {SINCE.map(([value, text]) => <option key={value} value={value}>{text}</option>)}
        </select>
        <select className={field} aria-label="Thread" value={thread} onChange={(e) => setThread(e.target.value as "" | "only" | "none")}>
          <option value="">Messages and replies</option>
          <option value="only">Replies in threads only</option>
          <option value="none">Not in threads</option>
        </select>
      </div>
      <p className="mt-1 text-xs text-ink-3">Searches the copy of your messages kept on this device.</p>
      {failed && <p role="alert" data-state="failed" className="mt-1 text-xs text-sap">Couldn't search just now.</p>}
      {!!hits?.length && <p className="mt-1 text-xs text-ink-3" data-testid="search-count" data-count={hits.length}>
        {cut ? `The ${hits.length} newest matches` : `${hits.length} ${hits.length === 1 ? "message" : "messages"}`}</p>}
      {hits && (
        <ul className="mt-2 grid max-h-[260px] max-w-[760px] gap-0.5 overflow-y-auto" aria-label="Results" aria-live="polite" data-state={hits.length ? "found" : "none"}>
          {hits.length === 0 && <li className="text-xs text-ink-3">Nothing found on this device.</li>}
          {hits.map((h) => {
            const row = h.conv ? names[h.conv] : undefined;
            return (
              <li key={`${h.conv}:${h.root ?? 0}:${h.seq}`}>
                <button type="button" className="flex w-full items-start gap-2.5 rounded-md px-2 py-1.5 text-left hover:bg-surface-2" onClick={(e) => onOpen(h, e.currentTarget)}>
                  <Hit hit={h} words={words} where={scope === "all" && row ? label(row) : undefined} />
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
