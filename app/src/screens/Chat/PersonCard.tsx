/* The person card (UC-71; docs/design/team-chat/mock.html, `data-act="person"`): who wrote a message, from
   their name on it: their name, @handle and place in the channel, and Message, which opens the direct
   conversation with them. It closes on Escape or a click outside. */

import { useEffect, useRef, useState, type ReactElement } from "react";
import { createPortal } from "react-dom";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import { button } from "../../components/ui";
import type { Route } from "../../routes";
import { chatAccountFresh, chatCreationFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { PresenceDot } from "./people";
import { useMemberReads } from "./presence";

export interface PersonCardProps {
  client: DaemonClient;
  navigate(route: Route): void;
  sub: string;
  name: string;
  handle?: string;
  /* "you", or "member of # search". */
  role?: string;
  /* @brindle: an AI agent, in every channel, that isn't messaged directly. */
  ai?: boolean;
  /* The person's presence, from an opener that reads the conversation's members itself. */
  presence?: "active" | "away" | null;
  /* The conversation to read it from, where the opener doesn't: at once, and every minute while open. */
  conv?: string;
  /* The name the card opened from: the card sits under it, and a click on it closes the card itself. */
  anchor: HTMLElement;
  onClose(): void;
}

const WIDTH = 300;

/* Message: opens the direct conversation with a person, for the account that asked. `opened` takes the
   screen there, and isn't called once what asked has closed. */
export function useDirectMessage(client: DaemonClient, account: ChatAccount | null, opened: (route: Route) => void) {
  const store = useStore();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A conversation made after the asker closed is listed, but doesn't take the screen.
  const open = useRef(true);
  useEffect(() => {
    open.current = true;
    return () => { open.current = false; };
  }, []);

  const message = (sub: string) => {
    const before = store.getState().chat;
    if (!account || !chatAccountFresh(before, account)) return;
    setBusy(true);
    setError(null);
    client.chatCreate({ type: "dm", members: [{ kind: "person", id: sub }] }, account).then((made) => {
      const current = store.getState().chat;
      if (!chatAccountFresh(current, account)) return;
      if (!chatCreationFresh(current, before.rejoins, made.conv)) {
        if (open.current) setBusy(false);
        return;
      }
      store.dispatch({ type: "chat_conv", conv: made.conv, row: { ...made, ...current.convs[made.conv] } });
      if (!open.current) return;
      opened({ screen: "chat", conv: made.conv });
    }, (e: unknown) => {
      if (!open.current || !chatAccountFresh(store.getState().chat, account)) return;
      setError(e instanceof Error ? e.message : String(e));
      setBusy(false);
    });
  };
  return { message, busy, error };
}

export function PersonCard({ client, navigate, sub, name, handle, role, ai, presence, conv, anchor, onClose }: PersonCardProps): ReactElement {
  const chat = useAppState((s) => s.chat);
  const [account] = useState(() => verifiedChatAccount(chat));
  const active = account && chatAccountFresh(chat, account);
  const [read, setRead] = useState<PersonCardProps["presence"]>();
  const version = useRef(0);
  useMemberReads(client, conv, account, version, (members) => setRead(members.find((m) => m.sub === sub)?.presence), true);
  const card = useRef<HTMLDivElement>(null);

  const close = useRef(onClose);
  close.current = onClose;
  useEffect(() => {
    card.current?.focus();
    const outside = (e: Event) => {
      const at = e.target as Node;
      if (!card.current?.contains(at) && !anchor.contains(at)) close.current();
    };
    const keys = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      close.current();
      anchor.focus();
    };
    document.addEventListener("mousedown", outside);
    document.addEventListener("keydown", keys, true);
    return () => {
      document.removeEventListener("mousedown", outside);
      document.removeEventListener("keydown", keys, true);
    };
  }, [anchor]);

  const dm = useDirectMessage(client, account, (route) => { close.current(); navigate(route); });

  // Under the name, or above it near the window's foot.
  const at = anchor.getBoundingClientRect();
  const left = Math.max(8, Math.min(at.left, window.innerWidth - WIDTH - 8));
  const place = at.bottom > window.innerHeight - 160 ? { left, bottom: window.innerHeight - at.top + 4 } : { left, top: at.bottom + 4 };
  return createPortal(
    <div ref={card} role="dialog" aria-label={name} tabIndex={-1} data-testid="person-card" style={{ ...place, width: WIDTH }}
      className="fixed z-30 grid gap-2.5 rounded-[var(--r)] border border-line-strong bg-surface p-3.5 text-[14px] shadow-xl outline-none">
      <div className="flex items-center gap-2.5">
        <PersonAvatar name={name} sub={sub} kind={ai ? "brindle" : "person"} />
        <div className="min-w-0">
          <b className="flex items-center gap-1.5 truncate font-semibold text-ink">{name}{active && <PresenceDot presence={presence ?? read} />}</b>
          <small className="block text-[12px] text-ink-2">
            {ai ? <><span className="font-mono">@brindle</span> · AI agent · a member of every channel</> : (
              <>
                {handle && <span className="font-mono">@{handle}</span>}
                {handle && role ? " · " : ""}{role}
              </>
            )}
          </small>
        </div>
      </div>
      {!ai && active && account.sub !== sub && <div><button type="button" className={`${button} px-2 py-0.5 text-xs`} disabled={dm.busy} onClick={() => dm.message(sub)}>Message</button></div>}
      {active && dm.error && <p role="alert" className="text-[12.5px] text-sap">{dm.error}</p>}
    </div>,
    document.body,
  );
}
