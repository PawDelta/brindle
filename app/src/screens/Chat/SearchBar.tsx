/* Search, from a conversation's header (Team chat card c1; docs/design/team-chat/spec.md, section 5.8;
   UC-15): live results from the copy of the messages kept on this device, in this conversation or in
   everything the person can read, each opening its message (or its thread). An answer for a query the
   person has since changed is dropped. A message not yet on this device is not found. */

import { useEffect, useRef, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import { field } from "../../components/ui";
import type { ChatHitDTO } from "../../store/chat";
import { useAppState } from "../../store/useStore";
import { byName, when } from "./MessageRow";

export interface SearchBarProps {
  client: DaemonClient;
  conv?: string;
  onOpen(hit: ChatHitDTO): void;
}

export function SearchBar({ client, conv, onOpen }: SearchBarProps): ReactElement {
  const [q, setQ] = useState("");
  const [scope, setScope] = useState<"here" | "all">(conv ? "here" : "all");
  const [hits, setHits] = useState<ChatHitDTO[] | null>(null);
  const [failed, setFailed] = useState(false);
  const asked = useRef("");
  const names = useAppState((s) => s.chat.convs);
  const where = scope === "here" ? conv : undefined;

  useEffect(() => {
    const query = q.trim();
    const key = `${where ?? ""}\n${query}`;
    asked.current = key;
    if (!query) {
      setHits(null);
      return;
    }
    client.chatSearch(query, where ? { conv: where } : {}).then(
      (got) => { if (asked.current === key) { setFailed(false); setHits(got.hits); } },
      () => { if (asked.current === key) setFailed(true); },
    );
  }, [client, q, where]);

  return (
    <div role="search" className="shrink-0 border-b border-line px-5 py-2.5" data-testid="search-bar">
      <div className="flex flex-wrap items-center gap-2">
        <input className={`${field} min-w-48 flex-1`} type="search" autoFocus value={q} placeholder="Search messages" aria-label="Search messages"
          onChange={(e) => setQ(e.target.value)} />
        {conv && (
          <select className={field} aria-label="Where to search" value={scope} onChange={(e) => setScope(e.target.value as "here" | "all")}>
            <option value="here">This conversation</option>
            <option value="all">Everything you can read</option>
          </select>
        )}
      </div>
      <p className="mt-1 text-[11.5px] text-ink-3">Searches the copy of your messages kept on this device.</p>
      {failed && <p role="alert" data-state="failed" className="mt-1 text-[12.5px] text-sap">Couldn't search just now.</p>}
      {hits && (
        <ul className="mt-2 grid max-h-72 gap-0.5 overflow-y-auto" aria-label="Results" aria-live="polite" data-state={hits.length ? "found" : "none"}>
          {hits.length === 0 && <li className="text-[12.5px] text-ink-3">Nothing found on this device.</li>}
          {hits.map((h) => {
            const row = h.conv ? names[h.conv] : undefined;
            return (
              <li key={`${h.conv}:${h.root ?? 0}:${h.seq}`}>
                <button type="button" className="flex w-full items-start gap-2.5 rounded-md px-2 py-1.5 text-left hover:bg-surface-2" onClick={() => onOpen(h)}>
                  <PersonAvatar name={byName(h)} sub={h.by?.sub} size="sm" />
                  <span className="min-w-0 flex-1">
                    <span className="flex gap-2 text-[12px] text-ink-3">
                      <b className="font-medium text-ink-2">{byName(h)}</b>
                      {scope === "all" && row && <span>{row.type === "channel" ? `#${row.name}` : row.name}</span>}
                      {h.root ? <span data-in="thread">in a thread</span> : null}
                      <span>{when(h.at)}</span>
                    </span>
                    <span className="block truncate text-[13px] text-ink">{h.snippet}</span>
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
