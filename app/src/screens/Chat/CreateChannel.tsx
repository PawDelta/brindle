/* A new channel or direct conversation, from the sidebar (Team chat card c1; docs/design/team-chat/spec.md,
   section 5.8; UC-11, UC-35, UC-70): a channel's name, open or private (when the organization allows
   private channels), and its first members; a direct conversation is its people. From a suggested
   channel, its name is filled in and the project is linked once it exists. Creating waits on the server:
   there is nothing to show until it exists. */

import { useCallback, useEffect, useRef, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { PrincipalPicker } from "../../components/PrincipalPicker";
import { Sheet } from "../../components/Sheet";
import { field, main, quiet } from "../../components/ui";
import type { ChatConvDTO, ChatState, Who } from "../../store/chat";
import { chatCreationFresh } from "../../store/chatAccount";
import { useStore } from "../../store/useStore";

export interface CreateChannelProps {
  client: DaemonClient;
  account: { org: string; sub: string };
  currentAccount(): boolean;
  onCreated(conv: ChatConvDTO): void;
  onClose(): void;
  canPrivate: boolean;
  suggested?: { name: string; repo: string; address: string };
  /* A direct conversation in place of a channel. */
  direct?: boolean;
}

const said = (e: unknown) => (e instanceof Error ? e.message : String(e));
/* A channel name as the server keeps it: lower case, words joined by dashes. */
export const channelName = (text: string) => text.trim().toLowerCase().replace(/^#/, "").replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 80);

export function CreateChannel({ client, account, currentAccount, onCreated, onClose, canPrivate, suggested, direct = false }: CreateChannelProps): ReactElement {
  const store = useStore();
  const [name, setName] = useState(suggested?.name ?? "");
  const [visibility, setVisibility] = useState<"open" | "private">("open");
  const [members, setMembers] = useState<Who[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The channel exists but its project could not be linked: the sheet stays to say so, and leaving it
  // opens the channel.
  const [unlinked, setUnlinked] = useState<{ row: ChatConvDTO; why: string; rejoins: ChatState["rejoins"] } | null>(null);
  const { org, sub } = account;
  const load = useCallback(async (q: string) => {
    if (!currentAccount()) return [];
    const got = await client.chatPeople(q, undefined, { org, sub });
    return currentAccount() ? got.people : [];
  }, [client, currentAccount, org, sub]);
  const clean = channelName(name);
  const ready = direct ? members.length > 0 : clean.length > 0;

  // A dismissed sheet has nothing to say it on: the conversation it made is still handed on.
  const shown = useRef(true);
  useEffect(() => {
    shown.current = true;
    return () => { shown.current = false; };
  }, []);
  const leave = () => {
    if (!unlinked) return onClose();
    const { row, rejoins } = unlinked;
    if (!currentAccount() || !chatCreationFresh(store.getState().chat, rejoins, row.conv)) return onClose();
    onCreated(store.getState().chat.convs[row.conv] ?? row);
  };

  const create = async () => {
    if (!ready || busy || unlinked || !currentAccount()) return;
    const { rejoins } = store.getState().chat;
    const current = (conv: string) => currentAccount() && chatCreationFresh(store.getState().chat, rejoins, conv);
    setBusy(true);
    setError(null);
    try {
      const conv = await client.chatCreate(direct ? { type: "dm", members } : { type: "channel", name: clean, visibility, members }, account);
      if (!current(conv.conv)) return;
      if (!suggested) return onCreated(conv);

      let linked: ChatConvDTO | undefined;
      let why: string | undefined;
      try {
        linked = await client.chatLinks(conv.conv, [suggested.repo], conv.version ?? undefined, account);
      } catch (e) {
        why = said(e);       // the channel exists: its project can be linked from Members
      }
      if (!current(conv.conv)) return;
      // A refresh during the PUT can bring both channel edits and independent unread marks.
      const row = store.getState().chat.convs[conv.conv] ?? conv;
      const made = linked && row.version === conv.version
        ? { ...row, links: linked.links, version: linked.version }
        : row;
      if (why !== undefined && shown.current) return setUnlinked({ row: made, why, rejoins });
      onCreated(made);
    } catch (e) {
      if (currentAccount()) setError(said(e));
    } finally {
      if (currentAccount()) setBusy(false);
    }
  };

  return (
    <Sheet label={direct ? "New message" : "Create a channel"} title={direct ? "New message" : "Create a channel"} onClose={leave} testId="create-channel" fixed
      footer={<div className="flex justify-end gap-2">
        {unlinked ? <button type="button" className={main} data-testid="open-made-channel" onClick={leave}>Open #{unlinked.row.name}</button> : <>
          <button type="button" className={quiet} onClick={onClose}>Cancel</button>
          <button type="button" className={main} disabled={!ready || busy} onClick={() => void create()}>{direct ? "Start" : "Create"}</button>
        </>}
      </div>}>
      <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); void create(); }}>
        {!direct && (
          <label className="grid gap-1 text-[13px] text-ink-2">
            Name
            <input className={field} value={name} autoFocus placeholder="e.g. search" onChange={(e) => setName(e.target.value)} />
            {name && clean !== name.trim() && <span className="font-mono text-[12px] text-ink-3">#{clean}</span>}
          </label>
        )}
        {!direct && (
          <fieldset className="grid gap-1.5">
            <legend className="mb-1 text-[13px] text-ink-2">Who can read it</legend>
            <label className="flex items-center gap-2 text-[13px] text-ink">
              <input type="radio" name="visibility" checked={visibility === "open"} onChange={() => setVisibility("open")} />
              Open: everyone in the organization can find and join it
            </label>
            {canPrivate && (
              <label className="flex items-center gap-2 text-[13px] text-ink">
                <input type="radio" name="visibility" checked={visibility === "private"} onChange={() => setVisibility("private")} />
                Private: only its members
              </label>
            )}
          </fieldset>
        )}
        {suggested && <p className="text-[12.5px] text-ink-3">Links {suggested.address} to the channel once it exists.</p>}
        <PrincipalPicker label={direct ? "People" : "Members"} value={members} onChange={setMembers} load={load} kinds={direct ? ["person"] : ["person", "team"]} />
        {error && <p role="alert" className="text-[12.5px] text-sap">{error}</p>}
        {unlinked && suggested && (
          <p role="alert" data-state="unlinked" className="text-[12.5px] text-sap">
            #{unlinked.row.name} was created, but {suggested.address} couldn't be linked: {unlinked.why}. Link it from Members.
          </p>
        )}
      </form>
    </Sheet>
  );
}
