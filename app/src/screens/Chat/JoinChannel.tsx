/* The open channels the person is not in, each to join (Team chat; UC-11). The list waits on the server:
   only it knows them. */

import { useEffect, useRef, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { Sheet } from "../../components/Sheet";
import { quiet } from "../../components/ui";
import type { ChatConvDTO } from "../../store/chat";
import { chatCreationFresh } from "../../store/chatAccount";
import { useStore } from "../../store/useStore";

export interface JoinChannelProps {
  client: DaemonClient;
  account: { org: string; sub: string };
  currentAccount(): boolean;
  onJoined(conv: ChatConvDTO): void;
  onClose(): void;
}

const said = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function JoinChannel({ client, account, currentAccount, onJoined, onClose }: JoinChannelProps): ReactElement {
  const store = useStore();
  const [rows, setRows] = useState<ChatConvDTO[] | null>(null);
  const [joining, setJoining] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const { org, sub } = account;
  const shown = useRef(true);
  useEffect(() => {
    shown.current = true;
    client.chatOpenChannels({ org, sub }).then(
      (got) => { if (shown.current && currentAccount()) setRows(got.conversations); },
      (e: unknown) => { if (shown.current && currentAccount()) setError(said(e)); },
    );
    return () => { shown.current = false; };
  }, [client, currentAccount, org, sub]);

  const join = async (conv: string) => {
    if (joining || !currentAccount()) return;
    const { rejoins, removed } = store.getState().chat;
    const left = !!removed.get(org)?.has(conv);
    setJoining(conv);
    setError(null);
    try {
      const row = await client.chatJoin(conv, account);
      // A channel left before the press is still marked lost, or this join has just cleared that; neither
      // counts. A loss after the press does.
      const chat = store.getState().chat;
      const fresh = !left ? chatCreationFresh(chat, rejoins, row.conv)
        : chat.rejoins.get(row.conv) === (chat.removed.get(org)?.has(row.conv) ? rejoins.get(row.conv) : (rejoins.get(row.conv) ?? 0) + 1);
      // A dismissed sheet still joined: the channel is handed on.
      if (currentAccount() && fresh) onJoined(row);
    } catch (e) {
      if (currentAccount()) setError(said(e));
    } finally {
      if (currentAccount()) setJoining(null);
    }
  };

  return (
    <Sheet label="Join a channel" title="Join a channel" onClose={onClose} testId="join-channel" fixed
      footer={<div className="flex justify-end"><button type="button" className={quiet} onClick={onClose}>Close</button></div>}>
      <ul className="grid gap-2">
        {rows?.map((r) => (
          <li key={r.conv} className="flex items-center gap-2 text-[13px] text-ink">
            <span className="min-w-0 flex-1 truncate">#{r.name || r.conv}</span>
            <button type="button" className={quiet} disabled={joining !== null} onClick={() => void join(r.conv)}>Join</button>
          </li>
        ))}
      </ul>
      {rows === null && !error && <p role="status" className="text-[12.5px] text-ink-3">Looking…</p>}
      {rows?.length === 0 && <p className="text-[12.5px] text-ink-3">You are in every open channel.</p>}
      {error && <p role="alert" className="text-[12.5px] text-sap">{error}</p>}
    </Sheet>
  );
}
