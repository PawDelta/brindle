/* Ask a teammate (Team chat card l2, UC-48; docs/design/team-chat/spec.md, section 2): on a board card's
   footer, beside the plan-ownership controls, a request to take the plan sent to one teammate in a Team chat
   conversation they share. The request is a work request (about.plan) whose Accept, or Reject with a reason,
   comes back on its card in that conversation. Accepting makes them the plan's owner (the server moves it);
   nothing is built until they press Build. */

import { useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { button, field, main, quiet } from "../../components/ui";
import { chatConvs, sendChatPending, type ChatConvDTO, type ChatMemberDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { StoreContext, useAppState, useStore } from "../../store/useStore";

export type AskClient = Pick<DaemonClient, "chatMembers" | "chatAskTeammate">;

export interface AskTeammateProps {
  client: AskClient;
  docId: string;
  title: string;
  /* The conversations the request may go in (the person's active channels and direct conversations). */
  convs: ChatConvDTO[];
  account: ChatAccount;
}

const none = () => () => undefined;

/* What the board needs to offer Ask a teammate, or null while Team chat is off (or there is no store, as in a
   test that renders the Library alone, or the client lacks the routes). */
export function useAskTeammate(client: Partial<AskClient>): Omit<AskTeammateProps, "docId" | "title"> | null {
  const store = useContext(StoreContext);
  const chat = useSyncExternalStore(store?.subscribe ?? none, () => store?.getState().chat ?? null);
  return useMemo(() => {
    if (!chat || !client.chatMembers || !client.chatAskTeammate) return null;
    const account = verifiedChatAccount(chat);
    if (!account) return null;
    const convs = chatConvs(chat).filter((c) => (c.state ?? "active") === "active" && (c.type === "channel" || c.type === "dm"));
    return { client: client as AskClient, convs, account };
  }, [chat, client]);
}

const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");

export function AskTeammate(props: AskTeammateProps): ReactElement {
  return <AskForm key={JSON.stringify([props.account, props.docId])} {...props} />;
}

function AskForm({ client, docId, title, convs, account }: AskTeammateProps): ReactElement | null {
  const store = useStore();
  // Membership changes arrive as chat.changed messages, even outside the open channel.
  const reread = useAppState((s) => s.chat.reread);
  const { org, sub: me, gen } = account;
  const [open, setOpen] = useState(false);
  const [conv, setConv] = useState("");
  const [members, setMembers] = useState<ChatMemberDTO[] | "loading" | null>(null);
  const [to, setTo] = useState("");
  const [state, setState] = useState<"idle" | "sending" | "queued">("idle");
  const attempts = useRef(new Map<string, string>());
  const [error, setError] = useState<string | null>(null);
  const active = convs.some((c) => c.conv === conv);
  const refresh = useRef<(() => Promise<ChatMemberDTO[] | null>) | null>(null);
  useEffect(() => {
    if (!open || !active) { setMembers(null); setTo(""); return; }
    let live = true;
    const actor = { org, sub: me, gen };
    const current = () => {
      const chat = store.getState().chat;
      return live && chat.reread === reread && chatAccountFresh(chat, actor);
    };
    if (!current()) return;
    const read = async () => {
      const got = await client.chatMembers(conv, actor);
      if (!current()) return null;
      const people = got.members.filter((m) =>
        m.member !== false && (m.kind ?? "person") === "person" && !!m.sub && m.sub !== me);
      setMembers(people);
      setTo((selected) => people.some((m) => m.sub === selected) ? selected : "");
      return people;
    };
    refresh.current = read;
    setMembers("loading");
    read().catch((e: unknown) => {
      if (current()) { setMembers([]); setTo(""); setError(e instanceof Error ? e.message : String(e)); }
    });
    return () => { live = false; refresh.current = null; };
  }, [client, conv, org, me, gen, store, open, active, reread]);
  if (!convs.length) return null;
  if (state === "queued") return <span className="text-xs text-ink-2" role="status" data-state="queued">Request queued. Check the conversation for updates.</span>;
  if (!open) {
    return <button type="button" data-action="ask-teammate" className={`${button} px-2 py-0.5 text-xs`} onClick={() => setOpen(true)}>Ask a teammate…</button>;
  }
  const canSend = active && Array.isArray(members) && members.some((m) => m.sub === to)
    && state !== "sending";
  const send = async () => {
    const fresh = () => chatAccountFresh(store.getState().chat, account);
    if (!canSend || !fresh()) return;
    setState("sending");
    setError(null);
    try {
      const read = refresh.current;
      const people = await read?.();
      if (!fresh()) return;
      const chat = store.getState().chat;
      if (read !== refresh.current || chat.reread !== reread || !chat.convs[conv]
        || (chat.convs[conv].state ?? "active") !== "active" || !people?.some((m) => m.sub === to)) {
        setState("idle");
        setError("The teammate list changed. Check your selection and ask again.");
        return;
      }
      const subject = `Take the plan: ${title}`.slice(0, 200);
      // This form is scoped to one account and plan. A different recipient can also lose a reply.
      const key = JSON.stringify([conv, to, subject]);
      const client_id = attempts.current.get(key) ?? newKey();
      attempts.current.set(key, client_id);
      const request = { to, doc: docId, title: subject, client_id };
      await sendChatPending(store, { conv, client_id: request.client_id, operation: "request", text: request.title },
        () => client.chatAskTeammate(conv, request, account), fresh);
      if (!fresh()) return;
      setOpen(false);
      setState("queued");
    } catch (e) {
      if (!fresh()) return;
      setState("idle");
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  return (
    <span className="flex basis-full flex-wrap items-center gap-1.5 text-xs" data-field="ask-teammate-form">
      <select aria-label="Conversation to ask in" className={field} value={conv} disabled={state === "sending"} onChange={(e) => {
        setConv(e.target.value);
        setTo("");
        setError(null);
      }}>
        <option value="">Ask in…</option>
        {convs.map((c) => <option key={c.conv} value={c.conv}>{c.type === "channel" ? `#${c.name ?? c.conv}` : (c.name ?? c.conv)}</option>)}
      </select>
      <select aria-label="Teammate to ask" className={field} value={to} disabled={state === "sending" || !Array.isArray(members)} onChange={(e) => setTo(e.target.value)}>
        <option value="">{members === "loading" ? "Loading…" : "Teammate…"}</option>
        {Array.isArray(members) && members.map((m) => <option key={m.sub} value={m.sub!}>{m.name || (m.handle ? `@${m.handle}` : m.sub)}</option>)}
      </select>
      <button type="button" data-action="ask-teammate-send" className={main} disabled={!canSend} onClick={send}>Ask</button>
      <button type="button" className={quiet} disabled={state === "sending"} onClick={() => { setOpen(false); setError(null); }}>Cancel</button>
      {error && <span role="alert" className="text-sap">{error}</span>}
    </span>
  );
}
