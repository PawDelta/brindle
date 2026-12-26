/* A new direct conversation, from the sidebar (Team chat card c1; docs/design/team-chat/spec.md, section 5.8;
   UC-35): it is its people. Creating waits on the server: there is nothing to show until it exists.
   Channels are made on their own page (ChannelsPage). */

import { useCallback, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { PrincipalPicker } from "../../components/PrincipalPicker";
import { Sheet } from "../../components/Sheet";
import { main, quiet } from "../../components/ui";
import type { ChatConvDTO, Who } from "../../store/chat";
import { chatCreationFresh } from "../../store/chatAccount";
import { useStore } from "../../store/useStore";

export interface NewMessageProps {
  client: DaemonClient;
  account: { org: string; sub: string };
  currentAccount(): boolean;
  /* Also called once the sheet is dismissed: the conversation was made all the same. */
  onCreated(conv: ChatConvDTO): void;
  onClose(): void;
}

export function NewMessage({ client, account, currentAccount, onCreated, onClose }: NewMessageProps): ReactElement {
  const store = useStore();
  const [members, setMembers] = useState<Who[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { org, sub } = account;
  const load = useCallback(async (q: string) => {
    if (!currentAccount()) return [];
    const got = await client.chatPeople(q, undefined, { org, sub });
    return currentAccount() ? got.people : [];
  }, [client, currentAccount, org, sub]);
  const ready = members.length > 0;

  const create = async () => {
    if (!ready || busy || !currentAccount()) return;
    const { rejoins } = store.getState().chat;
    setBusy(true);
    setError(null);
    try {
      const conv = await client.chatCreate({ type: "dm", members }, account);
      if (currentAccount() && chatCreationFresh(store.getState().chat, rejoins, conv.conv)) onCreated(conv);
    } catch (e) {
      if (currentAccount()) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (currentAccount()) setBusy(false);
    }
  };

  return (
    <Sheet label="New message" title="New message" onClose={onClose} testId="create-channel" fixed
      footer={<div className="flex justify-end gap-2">
        <button type="button" className={quiet} onClick={onClose}>Cancel</button>
        <button type="button" className={main} disabled={!ready || busy} onClick={() => void create()}>Start</button>
      </div>}>
      <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); void create(); }}>
        <PrincipalPicker label="People" value={members} onChange={setMembers} load={load} kinds={["person"]} quietAvatars />
        {error && <p role="alert" className="text-xs text-sap">{error}</p>}
      </form>
    </Sheet>
  );
}
