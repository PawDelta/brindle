/* A conversation's header (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-10): its name,
   the root address and linked repositories (or its topic), and the conversation's controls. A channel's
   name can be changed in place. */

import { useState, type MouseEventHandler, type ReactElement } from "react";
import { BellIcon, BellOffIcon } from "../../components/icons";
import { field, main, panel, quiet } from "../../components/ui";
import type { ChatConvDTO } from "../../store/chat";
import { ConflictNote } from "./conflict";
import { useChatFeature } from "./people";

export interface ChannelHeaderProps {
  conv: ChatConvDTO;
  onMembers(): void;
  onSearch(q: string): void;
  onPlans?: MouseEventHandler<HTMLButtonElement>;
  plansOpen?: boolean;
  onMute?(muted: boolean): Promise<unknown>;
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

const action = "inline-flex items-center gap-1 whitespace-nowrap text-xs text-ink-2 hover:text-ink hover:underline disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-branch";

/* Mute (c2, UC-61): a muted conversation keeps only a mention of the person in the
   sidebar and the Inbox, and raises no notification for anything else. `onMute` resolves once the daemon
   took it (its outbox sends it on); a failure says so in place. */
function MuteToggle({ conv, onMute }: { conv: ChatConvDTO; onMute(muted: boolean): Promise<unknown> }): ReactElement {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const muted = !!conv.muted;
  return (
    <span className="relative inline-flex">
      <button type="button" className={action} aria-pressed={muted} data-testid="mute-toggle" data-state={muted ? "muted" : "on"} disabled={busy}
        title={muted ? "Muted: only a mention of you shows" : "Mute: only a mention of you will show"}
        onClick={() => {
          setBusy(true);
          setError(null);
          onMute(!muted).catch((e: unknown) => setError(e instanceof Error ? e.message : String(e))).finally(() => setBusy(false));
        }}>{muted ? <BellOffIcon size={14} /> : <BellIcon size={14} />}{muted ? "Unmute" : "Mute"}</button>
      {error && <span role="alert" className={`${panel} absolute right-0 top-full z-10 mt-1 w-56 p-2 text-xs text-sap`}>{error}</span>}
    </span>
  );
}

/* The Slack mark (b2, UC-63): a channel linked to a Slack channel shows it in the header; it opens a pop-up
   saying what flows between them. Linking and unlinking are Settings › Integrations'. */
export function SlackMark({ conv }: { conv: ChatConvDTO }): ReactElement {
  const [open, setOpen] = useState(false);
  const brindle = useChatFeature("brindle");
  const there = conv.slack_channel?.name ? ` #${conv.slack_channel.name}` : "";
  return (
    <span className="relative inline-flex">
      <button type="button" className={action} data-testid="slack-mark" aria-expanded={open} title={`Linked to Slack${there}`}
        onClick={() => setOpen(!open)}>⇄ Slack</button>
      {open && (
        <div role="dialog" aria-label="Slack" data-testid="slack-pop"
          className={`${panel} absolute right-0 top-full z-10 mt-1 w-72 p-3 text-[12.5px] text-ink-2 shadow-lg`}>
          <p className="font-mono text-ink"># {convTitle(conv)} ⇄ Slack{there}</p>
          <p className="mt-1">Slack gets channel messages only{brindle && ", @brindle's included"}; no direct messages or approvals.</p>
          <p className="mt-1 text-ink-3">Messages written in Slack appear here tagged “via Slack”. Manage the link in Settings › Integrations.</p>
          <div className="mt-2 text-right"><button type="button" className={quiet} onClick={() => setOpen(false)}>Close</button></div>
        </div>
      )}
    </span>
  );
}

export const convTitle = (conv: ChatConvDTO) => conv.name || (conv.type === "channel" ? conv.conv : "Direct message");

export function ChannelHeader({ conv, onMembers, onSearch, onPlans, plansOpen, onMute, onRename }: ChannelHeaderProps): ReactElement {
  const channel = conv.type === "channel";
  const [naming, setNaming] = useState<{ name: string; base: ChatConvDTO; was?: ChatConvDTO } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sub = linksLine(conv) || conv.topic || "";
  const title = <>{channel && <span className="mr-2 font-mono text-ink-3">#</span>}{convTitle(conv)}</>;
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
    <header className="shrink-0 border-b border-line px-7" data-testid="channel-header" data-state={conv.state ?? "active"}>
      <div className={`flex min-h-[51px] items-center gap-x-4 gap-y-1 ${naming ? "flex-wrap py-2" : ""}`}>
        {naming !== null ? (
          <form className="flex items-center gap-2" onSubmit={(e) => { e.preventDefault(); save(); }}>
            <input className={`${field} w-56 min-w-0`} aria-label="Channel name" value={naming.name} autoFocus disabled={busy}
              onChange={(e) => setNaming({ ...naming, name: e.target.value })} onKeyDown={(e) => { if (e.key === "Escape") setNaming(null); }} />
            <button type="submit" className={main} disabled={busy || !naming.name.trim() || naming.base.version == null}>Rename</button>
            <button type="button" className={quiet} disabled={busy} onClick={() => setNaming(null)}>Cancel</button>
          </form>
        ) : (
          <h1 className="flex min-w-0 items-baseline text-base font-semibold text-ink" aria-label={channel && onRename ? `#${convTitle(conv)}` : undefined}
            title={conv.visibility === "private" ? "Only its members can read this channel" : "Everyone here can read everything in this channel"}>
            {channel && onRename ? <button type="button" className="min-w-0 truncate text-left hover:underline disabled:cursor-not-allowed focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-branch"
              aria-label="Rename" disabled={conv.version == null}
              onClick={() => { setError(null); setNaming({ name: conv.name ?? "", base: conv }); }}>{title}</button>
              : <span className="min-w-0 truncate">{title}</span>}
            {conv.visibility === "private" && <span className="ml-2 align-middle text-xs font-normal text-ink-3" data-visibility="private">private</span>}
            {conv.state === "archived" && <span className="ml-2 align-middle text-xs font-normal text-ink-3">archived</span>}
          </h1>
        )}
        {sub && naming === null && <p className="min-w-0 flex-1 truncate text-xs text-ink-3" title={sub}>{sub}</p>}
        <nav className="ml-auto flex shrink-0 items-center gap-3.5" aria-label="Conversation">
          <button type="button" className={action} onClick={() => onSearch("")}>Search</button>
          {channel && onPlans && <button type="button" className="whitespace-nowrap text-xs text-ink-2 hover:text-ink hover:underline"
            aria-expanded={plansOpen} onClick={onPlans}>Plans</button>}
          <button type="button" className={action} onClick={onMembers}>Members</button>
          {onMute && <MuteToggle conv={conv} onMute={onMute} />}
          {channel && conv.slack && <SlackMark conv={conv} />}
        </nav>
      </div>
      {error && <p role="alert" className="mt-1 text-[12.5px] text-sap">{error}</p>}
      {naming?.was && <div className="mt-1"><ConflictNote was={naming.was} now={naming.base} /></div>}
    </header>
  );
}
