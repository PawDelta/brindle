/* A conversation's header (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-10): its name,
   the root address and linked repositories under it (or its topic), and its controls: Search and Members.
   Later cards render theirs in `slots`: mute (c2), Active work (s3); the Slack mark (b2) shows itself from
   `conv.slack`, so every channel header has it. A channel's name
   can be changed in place. */

import { useState, type ReactElement, type ReactNode } from "react";
import { field, main, panel, quiet } from "../../components/ui";
import type { ChatConvDTO } from "../../store/chat";
import { ConflictNote } from "./conflict";

export interface ChannelHeaderProps {
  conv: ChatConvDTO;
  onMembers(): void;
  onSearch(q: string): void;
  slots?: ReactNode;
  /* A conflict returns the current conversation for the person to review before submitting again. */
  onRename?(name: string, version: number): Promise<ChatConvDTO | null>;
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

/* Active work, in the header's slots (s3, UC-16): opens the channel's supervisor sessions beside its
   messages. */
export function ActiveWorkToggle({ open, onToggle }: { open: boolean; onToggle(): void }): ReactElement {
  return (
    <button type="button" className={quiet} aria-pressed={open} data-testid="active-work-toggle" data-state={open ? "open" : "closed"}
      title="The supervisor sessions working in this channel's repositories" onClick={onToggle}>Active work</button>
  );
}

/* The Slack mark (b2, UC-63): a channel linked to a Slack channel shows it in the header; it opens a pop-up
   saying what flows between them. Linking and unlinking are Settings › Integrations'. */
export function SlackMark({ conv }: { conv: ChatConvDTO }): ReactElement {
  const [open, setOpen] = useState(false);
  const there = conv.slack_channel?.name ? ` #${conv.slack_channel.name}` : "";
  return (
    <span className="relative inline-flex">
      <button type="button" className={quiet} data-testid="slack-mark" aria-expanded={open} title={`Linked to Slack${there}`}
        onClick={() => setOpen(!open)}>⇄ Slack</button>
      {open && (
        <div role="dialog" aria-label="Slack" data-testid="slack-pop"
          className={`${panel} absolute right-0 top-full z-10 mt-1 w-72 p-3 text-[12.5px] text-ink-2 shadow-lg`}>
          <p className="font-mono text-ink"># {convTitle(conv)} ⇄ Slack{there}</p>
          <p className="mt-1">Slack gets channel messages only; no transcripts, direct messages or approvals.</p>
          <p className="mt-1 text-ink-3">Messages written in Slack appear here tagged “via Slack”. Manage the link in Settings › Integrations.</p>
          <div className="mt-2 text-right"><button type="button" className={quiet} onClick={() => setOpen(false)}>Close</button></div>
        </div>
      )}
    </span>
  );
}

export const convTitle = (conv: ChatConvDTO) => conv.name || (conv.type === "channel" ? conv.conv : "Direct message");

export function ChannelHeader({ conv, onMembers, onSearch, slots, onRename }: ChannelHeaderProps): ReactElement {
  const channel = conv.type === "channel";
  const [naming, setNaming] = useState<{ name: string; base: ChatConvDTO; was?: ChatConvDTO } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sub = linksLine(conv) || conv.topic || "";
  const save = () => {
    if (busy || !naming || naming.base.version == null) return;
    const name = naming.name.trim().replace(/^#/, "");
    if (!name || !onRename || name === conv.name) { setNaming(null); return; }
    setBusy(true);
    setError(null);
    onRename(name, naming.base.version).then((now) => {
      setNaming(now ? { name: naming.name, was: naming.base, base: now } : null);
    }, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false));
  };
  return (
    <header className="shrink-0 border-b border-line px-5 py-3" data-testid="channel-header" data-state={conv.state ?? "active"}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {naming !== null ? (
          <form className="flex items-center gap-2" onSubmit={(e) => { e.preventDefault(); save(); }}>
            <input className={`${field} w-56`} aria-label="Channel name" value={naming.name} autoFocus disabled={busy}
              onChange={(e) => setNaming({ ...naming, name: e.target.value })} onKeyDown={(e) => { if (e.key === "Escape") setNaming(null); }} />
            <button type="submit" className={main} disabled={busy || !naming.name.trim() || naming.base.version == null}>Rename</button>
            <button type="button" className={quiet} disabled={busy} onClick={() => setNaming(null)}>Cancel</button>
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
          {channel && onRename && naming === null && <button type="button" className={quiet} disabled={conv.version == null}
            onClick={() => { setError(null); setNaming({ name: conv.name ?? "", base: conv }); }}>Rename</button>}
          {slots}
          {channel && conv.slack && <SlackMark conv={conv} />}
        </nav>
      </div>
      {sub && <p className="mt-0.5 truncate text-[12.5px] text-ink-3" title={sub}>{sub}</p>}
      {error && <p role="alert" className="mt-1 text-[12.5px] text-sap">{error}</p>}
      {naming?.was && <div className="mt-1"><ConflictNote was={naming.was} now={naming.base} /></div>}
    </header>
  );
}
