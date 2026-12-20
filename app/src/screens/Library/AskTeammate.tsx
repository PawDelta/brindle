/* Ask a teammate (Team chat card l2, UC-48; docs/design/team-chat/spec.md, section 2): on a board card's
   footer, beside the plan-ownership controls, a request to take the plan sent to one teammate in a Team chat
   conversation they share. Only the message: the plan's owner does not change in this build. The request is a
   work request (about.plan) whose Accept, or Reject with a reason, comes back on its card in that conversation. */

import { useContext, useEffect, useMemo, useState, useSyncExternalStore, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { button, field, main, quiet } from "../../components/ui";
import { chatConvs, type ChatConvDTO, type ChatMemberDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { StoreContext, useStore } from "../../store/useStore";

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

export function AskTeammate({ client, docId, title, convs, account }: AskTeammateProps): ReactElement | null {
  const store = useStore();
  const me = account.sub;
  const [open, setOpen] = useState(false);
  const [conv, setConv] = useState("");
  const [members, setMembers] = useState<ChatMemberDTO[] | "loading" | null>(null);
  const [to, setTo] = useState("");
  const [state, setState] = useState<"idle" | "sending" | "queued">("idle");
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!conv) { setMembers(null); return; }
    let live = true;
    setMembers("loading");
    setTo("");
    client.chatMembers(conv).then((got) => { if (live) setMembers(got.members.filter((m) => (m.kind ?? "person") === "person" && !!m.sub && m.sub !== me)); },
      (e: unknown) => { if (live) { setMembers([]); setError(e instanceof Error ? e.message : String(e)); } });
    return () => { live = false; };
  }, [client, conv, me]);
  if (!convs.length) return null;
  if (state === "queued") return <span className="text-xs text-ink-2" role="status" data-state="queued">Request queued. Check the conversation for updates.</span>;
  if (!open) {
    return <button type="button" data-action="ask-teammate" className={`${button} px-2 py-0.5 text-xs`} onClick={() => setOpen(true)}>Ask a teammate…</button>;
  }
  const send = async () => {
    const fresh = () => chatAccountFresh(store.getState().chat, account);
    if (!fresh()) return;
    setState("sending");
    setError(null);
    const request = { to, doc: docId, title: `Take the plan: ${title}`.slice(0, 200), client_id: newKey() };
    try {
      const pending = await client.chatAskTeammate(conv, request, account);
      if (!fresh()) return;
      // A channel refresh may already have reported the refusal before the 202 arrived.
      const rows = store.getState().chat.open[conv]?.pending;
      if (!rows?.some((p) => p.client_id === pending.client_id)) {
        store.dispatch({ type: "chat_pending", pending: { ...pending, conv, operation: "request", text: request.title } });
      }
      setState("queued");
    } catch (e) {
      if (!fresh()) return;
      setState("idle");
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  return (
    <span className="flex basis-full flex-wrap items-center gap-1.5 text-xs" data-field="ask-teammate-form">
      <select aria-label="Conversation to ask in" className={field} value={conv} disabled={state === "sending"} onChange={(e) => setConv(e.target.value)}>
        <option value="">Ask in…</option>
        {convs.map((c) => <option key={c.conv} value={c.conv}>{c.type === "channel" ? `#${c.name ?? c.conv}` : (c.name ?? c.conv)}</option>)}
      </select>
      <select aria-label="Teammate to ask" className={field} value={to} disabled={state === "sending" || !Array.isArray(members)} onChange={(e) => setTo(e.target.value)}>
        <option value="">{members === "loading" ? "Loading…" : "Teammate…"}</option>
        {Array.isArray(members) && members.map((m) => <option key={m.sub} value={m.sub!}>{m.name || (m.handle ? `@${m.handle}` : m.sub)}</option>)}
      </select>
      <button type="button" data-action="ask-teammate-send" className={main} disabled={!conv || !to || state === "sending"} onClick={send}>Ask</button>
      <button type="button" className={quiet} disabled={state === "sending"} onClick={() => setOpen(false)}>Cancel</button>
      {error && <span role="alert" className="text-sap">{error}</span>}
    </span>
  );
}
