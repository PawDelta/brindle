/* A conversation's header (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-10): its name,
   the root address and linked repositories (or its topic), and the conversation's controls. A channel's
   name can be changed in place. */

import { Fragment, useRef, useState, type MouseEventHandler, type ReactElement, type Ref } from "react";
import { ChevronDownIcon } from "../../components/icons";
import { button, field, main, panel, quiet } from "../../components/ui";
import { useDismiss } from "../../media/useDismiss";
import type { ChatConvDTO } from "../../store/chat";
import { ConflictNote } from "./conflict";
import { memberCountLabel, useChatFeature, useChatPeople } from "./people";
import { convTitle, privateTo, useConvTitle, useDirectPeople } from "./sidebarPeople";

export interface ChannelHeaderProps {
  conv: ChatConvDTO;
  onMembers(): void;
  onSearch(q: string): void;
  onPlans?: MouseEventHandler<HTMLButtonElement>;
  plansOpen?: boolean;
  plansButtonRef?: Ref<HTMLButtonElement>;
  onMute?(muted: boolean): Promise<unknown>;
  /* A conflict returns the current conversation for the person to review before submitting again. */
  onEdit?(change: { name: string } | { topic: string }, version: number): Promise<ChatConvDTO | null>;
  onLeave?(): Promise<void>;
  /* Said before the description. */
  note?: string;
  /* The Slack pop-up's way to the link's settings. */
  onSlackSettings?(): void;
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

const action = "inline-flex items-center whitespace-nowrap text-xs text-ink-2 hover:text-ink hover:underline disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-ink";

/* Mute (c2, UC-61): a muted conversation keeps only a mention of the person in the
   sidebar and the Inbox, and raises no notification for anything else. `onMute` resolves once the daemon
   took it (its outbox sends it on); a failure says so in place. */
function MuteToggle({ conv, onMute }: { conv: ChatConvDTO; onMute(muted: boolean): Promise<unknown> }): ReactElement {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const muted = !!conv.muted;
  return (
    <span className="relative inline-flex">
      <button type="button" className={`${action} rounded-sm px-2 -mx-2 aria-pressed:bg-[var(--here,var(--surface-2))] aria-pressed:text-ink`} aria-pressed={muted} data-testid="mute-toggle" data-state={muted ? "muted" : "on"} disabled={busy}
        title={muted ? "Muted: only a mention of you shows" : "Mute: only a mention of you will show"}
        onClick={() => {
          setBusy(true);
          setError(null);
          onMute(!muted).catch((e: unknown) => setError(e instanceof Error ? e.message : String(e))).finally(() => setBusy(false));
        }}>Mute</button>
      {error && <span role="alert" className={`${panel} absolute right-0 top-full z-10 mt-1 w-56 p-2 text-xs text-sap`}>{error}</span>}
    </span>
  );
}

/* The Slack mark (b2, UC-63): a channel linked to a Slack channel shows it in the header; it opens a pop-up
   saying what flows between them. Linking and unlinking are Settings › Integrations'. */
export function SlackMark({ conv, onManage }: { conv: ChatConvDTO; onManage?(): void }): ReactElement {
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
          <p className="mt-1 text-ink-3">Messages written in Slack appear here tagged “via Slack”.</p>
          <div className="mt-2 flex justify-end gap-2">
            {onManage && <button type="button" className={button} data-action="slack-settings" onClick={onManage}>Manage in settings</button>}
            <button type="button" className={quiet} onClick={() => setOpen(false)}>Close</button>
          </div>
        </div>
      )}
    </span>
  );
}

export function ChannelHeader({ conv, onMembers, onSearch, onPlans, plansOpen, plansButtonRef, onMute, onEdit, onLeave, note, onSlackSettings }: ChannelHeaderProps): ReactElement {
  const channel = conv.type === "channel";
  const name = useConvTitle()(conv);
  const direct = useDirectPeople()(conv);
  const only = direct?.length === 1 ? direct[0].handle : undefined;
  const privacy = privateTo(direct);
  const about = [note, privacy && (direct!.length > 1 ? `Group conversation, ${privacy}` : `${only ? `@${only} · d` : "D"}irect message, ${privacy}`), conv.topic]
    .filter((part): part is string => !!part);
  const people = useChatPeople();
  const count = channel ? people?.memberCount : undefined;
  const [menu, setMenu] = useState(false);
  const menuArea = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const [edit, setEdit] = useState<{ key: "name" | "topic"; value: string; base: ChatConvDTO; was?: ChatConvDTO } | null>(null);
  const [leaving, setLeaving] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useDismiss(menu, () => setMenu(false), menuArea);
  const repos = linksLine(conv);
  const title = <>{channel && <span className="mr-1 font-mono text-ink-3">#</span>}{name}</>;
  const closeEditor = () => {
    setEdit(null);
    setLeaving(false);
    setError(null);
    trigger.current?.focus();
  };
  const startEdit = (key: "name" | "topic") => {
    setMenu(false);
    setError(null);
    setEdit({ key, value: conv[key] ?? "", base: conv });
  };
  const fail = (e: unknown) => setError(e instanceof Error ? e.message : String(e));
  const save = () => {
    if (busy || !edit || edit.base.version == null || !onEdit) return;
    const value = edit.key === "name" ? edit.value.trim().replace(/^#/, "") : edit.value.trim();
    if ((edit.key === "name" && !value) || value === (conv[edit.key] ?? "")) { closeEditor(); return; }
    setBusy(true);
    setError(null);
    onEdit(edit.key === "name" ? { name: value } : { topic: value }, edit.base.version).then((now) => {
      if (now) setEdit({ ...edit, was: edit.base, base: now });
      else closeEditor();
    }, fail).finally(() => setBusy(false));
  };
  return (
    <header className="shrink-0 border-b border-line px-4 min-[420px]:px-6" data-testid="channel-header" data-state={conv.state ?? "active"}>
      <div className="flex min-h-[51px] items-center gap-3">
        <div ref={menuArea} className="relative flex min-w-0 items-center gap-3">
          <h1 className="flex min-w-0 items-baseline text-base font-semibold text-ink">
            {channel && (onEdit || onLeave) ? (
              <button ref={trigger} type="button" className="flex min-w-0 items-center gap-1.5 text-left hover:underline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ink"
                aria-expanded={menu} title={name}
                onClick={() => { if (!busy) { closeEditor(); setMenu(!menu); } }}>
                <span className="min-w-0 truncate">{title}</span><ChevronDownIcon size={12} className="shrink-0 text-ink-3" />
              </button>
            ) : <span className="min-w-0 truncate">{title}</span>}
            {conv.visibility === "private" && <span className="ml-2 shrink-0 text-xs font-normal text-ink-3" data-visibility="private" title="Only its members can read this channel">private</span>}
            {conv.state === "archived" && <span className="ml-2 shrink-0 text-xs font-normal text-ink-3">archived</span>}
          </h1>
          {menu && <div className={`${panel} absolute left-0 top-full z-20 mt-2 grid w-max max-w-xs p-1 shadow-lg`}>
            {repos && <p className="px-2 py-1 text-xs text-ink-3 [overflow-wrap:anywhere]">{repos}</p>}
            {onEdit && <>
              {!conv.company && <button type="button" className={`${quiet} justify-start`} disabled={conv.version == null} onClick={() => startEdit("name")}>Rename</button>}
              <button type="button" className={`${quiet} justify-start`} disabled={conv.version == null} onClick={() => startEdit("topic")}>Edit description</button>
            </>}
            {onLeave && <button type="button" className={`${quiet} justify-start`} onClick={() => {
              setMenu(false);
              setEdit(null);
              setError(null);
              setLeaving(true);
            }}>Leave channel</button>}
          </div>}
        </div>
        {about.length > 0 && <p className="min-w-0 flex-1 truncate text-xs text-ink-3" title={about.join(" · ")}>
          {about.map((part, i) => <Fragment key={part}>{i > 0 && " · "}<span data-note={part === note ? "no-sessions" : undefined}>{part}</span></Fragment>)}
        </p>}
        <nav className="ml-auto flex shrink-0 items-center gap-2 min-[420px]:gap-4" aria-label="Conversation">
          <button type="button" className={action} onClick={onMembers}>{count == null ? "Members" : memberCountLabel(count)}</button>
          <button type="button" className={action} onClick={() => onSearch("")}>Search</button>
          {onMute && <MuteToggle conv={conv} onMute={onMute} />}
          {channel && onPlans && <button ref={plansButtonRef} type="button" className={action} aria-expanded={plansOpen} onClick={onPlans}>Plans</button>}
          {channel && conv.slack && <SlackMark conv={conv} onManage={onSlackSettings} />}
        </nav>
      </div>
      {edit && (
        <form className="flex items-center gap-2 pb-2" onSubmit={(e) => { e.preventDefault(); save(); }}>
          <input className={`${field} w-56 min-w-0`} aria-label={edit.key === "name" ? "Channel name" : "Description"} value={edit.value}
            autoFocus disabled={busy} onChange={(e) => setEdit({ ...edit, value: e.target.value })}
            onKeyDown={(e) => { if (e.key === "Escape") { e.stopPropagation(); closeEditor(); } }} />
          <button type="submit" className={main} disabled={busy || (edit.key === "name" && !edit.value.trim()) || edit.base.version == null}>
            {edit.key === "name" ? "Rename" : "Save description"}
          </button>
          <button type="button" className={quiet} disabled={busy} onClick={closeEditor}>Cancel</button>
        </form>
      )}
      {leaving && onLeave && <div className="flex flex-wrap items-center gap-2 pb-2 text-xs text-ink-2">
        Leave this channel?{conv.visibility === "private" && " It is private: you need an invite to come back."}
        <button type="button" className={main} disabled={busy} onClick={() => {
          setBusy(true);
          setError(null);
          onLeave().then(closeEditor, fail).finally(() => setBusy(false));
        }}>Leave</button>
        <button type="button" className={quiet} autoFocus disabled={busy} onClick={closeEditor}>Cancel</button>
      </div>}
      {error && <p role="alert" className="pb-2 text-[12.5px] text-fail">{error}</p>}
      {edit?.was && <div className="pb-2"><ConflictNote was={edit.was} now={edit.base} /></div>}
    </header>
  );
}
