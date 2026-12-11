/* A conversation's header (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-10): its name,
   the root address and linked repositories under it (or its topic), and its controls: Search and Members.
   Later cards render theirs in `slots`: mute (c2), Active work (s3), the Slack mark (b2). A channel's name
   can be changed in place. */

import { useState, type ReactElement, type ReactNode } from "react";
import { field, main, quiet } from "../../components/ui";
import type { ChatConvDTO } from "../../store/chat";
import { conflictOf } from "./conflict";

export interface ChannelHeaderProps {
  conv: ChatConvDTO;
  onMembers(): void;
  onSearch(q: string): void;
  slots?: ReactNode;
  /* A channel's new name; resolves once renamed. A rejection leaves the field open. */
  onRename?(name: string): Promise<unknown>;
  /* Under the header: what a rename that lost to another member's change found (ConflictNote). */
  note?: ReactNode;
}

/* "github.com/acme-search · search, search-ui": the owner once, then each repository's name. */
export function linksLine(conv: ChatConvDTO): string {
  const addresses = (conv.links ?? []).map((l) => l.address);
  if (!addresses.length) return "";
  const split = addresses.map((a) => { const at = a.lastIndexOf("/"); return at > 0 ? [a.slice(0, at), a.slice(at + 1)] : ["", a]; });
  const owners = new Set(split.map(([owner]) => owner));
  if (owners.size === 1 && split[0][0]) return `${split[0][0]} · ${split.map(([, name]) => name).join(", ")}`;
  return addresses.join(", ");
}

/* Mute, in the header's slots (c2, UC-61): a muted conversation keeps only a mention of the person in the
   sidebar and the Inbox, and raises no notification for anything else. `onMute` resolves once the daemon
   took it (its outbox sends it on); a failure says so in place. */
export function MuteToggle({ conv, onMute }: { conv: ChatConvDTO; onMute(muted: boolean): Promise<unknown> }): ReactElement {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const muted = !!conv.muted;
  return (
    <span className="inline-flex items-center gap-1">
      <button type="button" className={quiet} aria-pressed={muted} data-testid="mute-toggle" data-state={muted ? "muted" : "on"} disabled={busy}
        title={muted ? "Muted: only a mention of you shows" : "Mute: only a mention of you will show"}
        onClick={() => {
          setBusy(true);
          setError(null);
          onMute(!muted).catch((e: unknown) => setError(e instanceof Error ? e.message : String(e))).finally(() => setBusy(false));
        }}>{muted ? "Unmute" : "Mute"}</button>
      {error && <span role="alert" className="text-[12px] text-sap">{error}</span>}
    </span>
  );
}

export const convTitle = (conv: ChatConvDTO) => conv.name || (conv.type === "channel" ? conv.conv : "Direct message");

export function ChannelHeader({ conv, onMembers, onSearch, slots, onRename, note }: ChannelHeaderProps): ReactElement {
  const channel = conv.type === "channel";
  const [naming, setNaming] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sub = linksLine(conv) || conv.topic || "";
  const save = () => {
    const name = (naming ?? "").trim().replace(/^#/, "");
    if (!name || !onRename || name === conv.name) { setNaming(null); return; }
    setBusy(true);
    setError(null);
    // A conflict is shown in `note` (what changed); the field stays open with the name typed.
    onRename(name).then(() => setNaming(null), (e: unknown) => setError(conflictOf(e) ? null : e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false));
  };
  return (
    <header className="shrink-0 border-b border-line px-5 py-3" data-testid="channel-header" data-state={conv.state ?? "active"}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {naming !== null ? (
          <form className="flex items-center gap-2" onSubmit={(e) => { e.preventDefault(); save(); }}>
            <input className={`${field} w-56`} aria-label="Channel name" value={naming} autoFocus disabled={busy}
              onChange={(e) => setNaming(e.target.value)} onKeyDown={(e) => { if (e.key === "Escape") setNaming(null); }} />
            <button type="submit" className={main} disabled={busy || !naming.trim()}>Rename</button>
            <button type="button" className={quiet} onClick={() => setNaming(null)}>Cancel</button>
          </form>
        ) : (
          <h1 className="min-w-0 truncate text-[17px] font-semibold text-ink" title={conv.visibility === "private" ? "Only its members can read this channel" : "Everyone here can read everything in this channel"}>
            {channel && <span className="mr-0.5 font-mono text-ink-3">#</span>}{convTitle(conv)}
            {conv.visibility === "private" && <span className="ml-2 align-middle text-xs font-normal text-ink-3" data-visibility="private">private</span>}
            {conv.state === "archived" && <span className="ml-2 align-middle text-xs font-normal text-ink-3">archived</span>}
          </h1>
        )}
        <nav className="ml-auto flex flex-wrap items-center gap-1" aria-label="Conversation">
          <button type="button" className={quiet} onClick={() => onSearch("")}>Search</button>
          <button type="button" className={quiet} onClick={onMembers}>Members</button>
          {channel && onRename && naming === null && <button type="button" className={quiet} onClick={() => { setError(null); setNaming(conv.name ?? ""); }}>Rename</button>}
          {slots}
        </nav>
      </div>
      {sub && <p className="mt-0.5 truncate text-[12.5px] text-ink-3" title={sub}>{sub}</p>}
      {error && <p role="alert" className="mt-1 text-[12.5px] text-sap">{error}</p>}
      {note}
    </header>
  );
}
