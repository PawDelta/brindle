/* The person card (UC-71; docs/design/team-chat/mock.html, `data-act="person"`): who wrote a message, from
   their name on it: their name, @handle and place in the channel, and Message, which opens the direct
   conversation with them. It closes on Escape or a click outside. */

import { useContext, useEffect, useLayoutEffect, useRef,useState, type ReactElement } from "react";
import { PageOnTop, useTopEffect } from "../../lib/inFront";
import { createPortal } from "react-dom";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import { button } from "../../components/ui";
import type { Route } from "../../routes";
import { chatAccountFresh, chatCreationFresh, verifiedChatAccount } from "../../store/chatAccount";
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

const WIDTH = 240;

/* The roster and the person card open a DM the same way. Closing the surface while it is
   being created still lists the conversation, but the reply no longer owns navigation. */
export function MessagePerson({ client, sub, onOpen, label = "Message" }: { client: DaemonClient; sub: string; onOpen(conv: string): void; label?: string }): ReactElement | null {
  const store = useStore();
  const chat = useAppState((s) => s.chat);
  const [account] = useState(() => verifiedChatAccount(chat));
  const active = account && chatAccountFresh(chat, account);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const open = useRef(false);
  const pending = useRef(false);
  useLayoutEffect(() => {
    open.current = true;
    return () => { open.current = false; };
  }, []);

  const message = () => {
    const before = store.getState().chat;
    if (pending.current || !account || !chatAccountFresh(before, account)) return;
    pending.current = true;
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
      if (open.current) onOpen(made.conv);
    }, (e: unknown) => {
      if (!open.current || !chatAccountFresh(store.getState().chat, account)) return;
      setError(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }).finally(() => { pending.current = false; });
  };

  if (!active || account.sub === sub) return null;
  return <>
    <button type="button" className={`${button} px-2 text-xs`} disabled={busy} onClick={message}>{label}</button>
    {error && <p role="alert" className="basis-full break-words text-xs text-fail">{error}</p>}
  </>;
}

export function PersonCard({ client, navigate, sub, name, handle, role, ai, presence, conv, anchor, onClose }: PersonCardProps): ReactElement {
  const chat = useAppState((s) => s.chat);
  const you = chat.me?.sub === sub;
  const [account] = useState(() => verifiedChatAccount(chat));
  const active = account && chatAccountFresh(chat, account);
  const [read, setRead] = useState<PersonCardProps["presence"]>();
  const version = useRef(0);
  useMemberReads(client, conv, account, version, (members) => setRead(members.find((m) => m.sub === sub)?.presence), true);
  const card = useRef<HTMLDivElement>(null);

  const close = useRef(onClose);
  close.current = onClose;
  // Drawn on the body, so a covered page doesn't hide it: it closes, as a click elsewhere closes it.
  const onTop = useContext(PageOnTop);
  useEffect(() => {
    if (!onTop) close.current();
  }, [onTop]);
  useTopEffect(() => {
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

  // Under the name, or above it near the window's foot.
  const at = anchor.getBoundingClientRect();
  const left = Math.max(8, Math.min(at.left, window.innerWidth - WIDTH - 8));
  const place = at.bottom > window.innerHeight - 160 ? { left, bottom: window.innerHeight - at.top + 4 } : { left, top: at.bottom + 4 };
  return createPortal(
    <div ref={card} role="dialog" aria-label={name} tabIndex={-1} data-testid="person-card" style={{ ...place, width: WIDTH }}
      className="fixed z-30 grid justify-items-start gap-2 rounded-[var(--r)] border border-line-strong bg-surface p-3 text-sm shadow-xl outline-none">
      <div className="flex w-full min-w-0 items-center gap-2.5">
        <PersonAvatar name={name} sub={sub} kind={ai ? "brindle" : "person"} quiet you={you} />
        <div className="min-w-0">
          <b className="flex min-w-0 items-center gap-1.5 font-semibold text-ink"><span className="truncate">{name}</span>{active && <PresenceDot presence={presence ?? read} />}</b>
          <small className="block break-words text-xs text-ink-3">
            {ai ? <><span className="font-mono">@brindle</span> · AI agent · a member of every channel</> : (
              <>
                {handle && <span className="font-mono">@{handle}</span>}
                {handle && role ? " · " : ""}{role}
              </>
            )}
          </small>
        </div>
      </div>
      {!ai && <MessagePerson client={client} sub={sub} onOpen={(conv) => {
        close.current();
        navigate({ screen: "chat", conv });
      }} />}
    </div>,
    document.body,
  );
}
