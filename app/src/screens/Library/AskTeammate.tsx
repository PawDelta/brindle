/* Ask a teammate (Team chat card l2, UC-48; docs/design/team-chat/spec.md, section 2): on a board card's
   footer, beside the plan-ownership controls, a request to take the plan sent to one teammate in a Team chat
   conversation they share. The request is a work request (about.plan) whose Accept, or Reject with a reason,
   comes back on its card in that conversation. Accepting makes them the plan's owner (the server moves it);
   nothing is built until they press Build. */

import { useContext, useEffect, useId, useMemo, useRef, useState, useSyncExternalStore, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { button, field, main, quiet } from "../../components/ui";
import { CheckIcon } from "../../components/icons";
import { PersonAvatar } from "../../components/PersonAvatar";
import { CHAT_CHANGED } from "../../api/events";
import { chatConvs, sendChatPending, type ChatConvDTO, type ChatMemberDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { StoreContext, useAppState, useStore } from "../../store/useStore";
import { personName, useChatPeople } from "../Chat/people";

export type AskClient = Pick<DaemonClient, "chatMembers" | "chatAskTeammate"> & Partial<Pick<DaemonClient, "chatRequests" | "onBus">>;

type RecentOffer = { conv: string; clientId: string; sent: boolean };

export interface AskTeammateProps {
  client: AskClient;
  docId: string;
  title: string;
  /* The conversations the request may go in (the person's active channels and direct conversations). */
  convs: ChatConvDTO[];
  account: ChatAccount;
  conversation?: string;
  panel?: boolean;
  onShare?(): void;
  /* One part of the plan, held by this person, in place of the whole plan: `offer` sends the request, and
     says itself (in the part's row) why one was refused. `running`: its worker stops for it. */
  part?: { id: string; running?: boolean; offer(conv: string, to: string): Promise<{ client_id: string; conv: string; state: "waiting" | "sent" }> };
  partTitleId?: string;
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

/* An action in a part's row (PlanParts): quiet, as the row is one of many. */
export const partLink = "text-xs text-ink underline underline-offset-2 disabled:text-ink-3";

const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");

export function AskTeammate(props: AskTeammateProps): ReactElement {
  return <AskForm key={JSON.stringify([props.account, props.docId, props.conversation, props.part?.id])} {...props} />;
}

function AskForm({ client, docId, title, convs, account, conversation, panel, onShare, part, partTitleId }: AskTeammateProps): ReactElement | null {
  const store = useStore();
  const partId = part?.id;
  const offerKind = part ? "part" : "plan";
  const takeFlag = part ? "can_take_part" : "can_take_plan";
  // Membership changes arrive as chat.changed messages, even outside the open channel.
  const reread = useAppState((s) => s.chat.reread);
  const { org, sub: me, gen } = account;
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const form = useRef<HTMLDivElement>(null);
  const wasOpen = useRef(false);
  useEffect(() => {
    if (open) {
      wasOpen.current = true;
      (form.current?.querySelector<HTMLElement>("select, input:not(:disabled), textarea") ?? form.current)?.focus();
    } else if (wasOpen.current) {
      wasOpen.current = false;
      trigger.current?.focus();
    }
  }, [open]);
  const recipientGroup = useId();
  const [conv, setConv] = useState(conversation ?? "");
  const [members, setMembers] = useState<ChatMemberDTO[] | "loading" | null>(null);
  const [to, setTo] = useState("");
  const [note, setNote] = useState("");
  const [state, setState] = useState<"idle" | "sending" | "queued" | "sent">("idle");
  const [openOffers, setOpenOffers] = useState(new Map<string, string | undefined>());
  const [recent, setRecent] = useState(new Map<string, RecentOffer>());
  const drained = useAppState((s) => [...recent.values()].filter((offer) => {
    const window = s.chat.open[offer.conv];
    return !offer.sent && window?.loaded && !window.pending.some((row) => row.client_id === offer.clientId && row.state !== "refused");
  }).map((offer) => offer.clientId).join(","));
  const knownNames = useRef(new Map<string, string>());
  const refreshOffers = useRef<(() => void) | null>(null);
  const directory = useChatPeople();
  const attempts = useRef(new Map<string, string>());
  const [error, setError] = useState<string | null>(null);
  const active = convs.some((c) => c.conv === conv);
  const refresh = useRef<(() => Promise<ChatMemberDTO[] | null>) | null>(null);
  useEffect(() => {
    if (!panel || !client.chatRequests) return;
    const list = client.chatRequests.bind(client);
    let turn = 0;
    const actor = { org, sub: me, gen };
    const read = async () => {
      const current = ++turn;
      const fresh = () => turn === current && chatAccountFresh(store.getState().chat, actor);
      const offers = new Map<string, string | undefined>();
      const seen = new Set<string>();
      let cursor: string | undefined;
      do {
        const page = await list({ role: "sender", open: true, cursor }, actor);
        if (!fresh()) return;
        for (const request of page.requests) {
          const to = request.to;
          const asks = partId === undefined ? request.offer === "plan"
            : request.offer === "part" && !!request.about?.parts?.includes(partId);
          if (asks && !request.via && request.state === "submitted" && request.about?.plan === docId && to?.sub) {
            offers.set(to.sub, personName({ name: to.name ?? undefined, handle: to.handle ?? undefined }));
          }
        }
        cursor = page.more ? page.cursor ?? undefined : undefined;
        if (page.more && !cursor) return;
        if (cursor && seen.has(cursor)) return;
        if (cursor) seen.add(cursor);
      } while (cursor);
      setOpenOffers(offers);
      setTo((selected) => offers.has(selected) ? "" : selected);
      setRecent((before) => {
        const chat = store.getState().chat;
        return new Map([...before].filter(([sub, offer]) => {
          // A queued send stays visible until the server lists it or the conversation's
          // outbox shows that it no longer waits. A confirmed send is already on the server.
          if (offer.sent || offers.has(sub)) return false;
          const window = chat.open[offer.conv];
          return !window?.loaded || window.pending.some((row) => row.client_id === offer.clientId && row.state !== "refused");
        }));
      });
    };
    const refresh = () => { void read().catch(() => undefined); };
    refreshOffers.current = refresh;
    const unsubscribe = client.onBus?.((event) => {
      if (event.kind === "resnapshot" || (event.kind === CHAT_CHANGED && event.payload.org === org
        && (event.payload.what === "request" || (event.payload.what === "pending" && !event.payload.client_id)))) refresh();
    });
    refresh();
    return () => { turn++; refreshOffers.current = null; unsubscribe?.(); };
  }, [client, docId, gen, me, org, panel, partId, store]);
  useEffect(() => { if (drained) refreshOffers.current?.(); }, [drained]);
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
      const got = await client.chatMembers(conv, actor, docId);
      if (!current()) return null;
      const people = got.members.filter((m) =>
        m.member !== false && (m.kind ?? "person") === "person" && !!m.sub && m.sub !== me);
      setMembers(people);
      const eligible = people.filter((m) => m[takeFlag] === true);
      setTo((selected) => eligible.some((m) => m.sub === selected) ? selected : "");
      return eligible;
    };
    refresh.current = read;
    setMembers("loading");
    read().catch((e: unknown) => {
      if (current()) { setMembers([]); setTo(""); setError(e instanceof Error ? e.message : String(e)); }
    });
    return () => { live = false; refresh.current = null; };
  }, [client, conv, docId, org, me, gen, store, open, active, reread, takeFlag]);
  if (!convs.length) return null;
  if (state === "queued") return <span className="text-xs text-ink-2" role="status" data-state="queued">Request queued. Check the conversation for updates.</span>;
  if (state === "sent") return <span className="text-xs text-ink-2" role="status" data-state="sent">{part ? "Part offered." : "Plan offered."}</span>;
  const asked = new Set([...openOffers.keys(), ...recent.keys()]);
  if (!open) {
    const names = [...asked].map((sub) => {
      const name = openOffers.get(sub) || personName(directory?.rows.get(sub)) || knownNames.current.get(sub) || "";
      return name.trim().split(/\s+/)[0] || "a teammate";
    });
    return <>
      <button ref={trigger} type="button" aria-describedby={partTitleId} data-action="ask-teammate" className={part ? partLink : panel ? button : `${button} px-2 py-0.5 text-xs`}
        onClick={() => setOpen(true)}>{panel ? "Ask a teammate" : "Ask a teammate…"}</button>
      {names.length > 0 && <span className="order-last mt-0.5 basis-full text-xs text-ink-3" role="status">Asked {new Intl.ListFormat("en").format(names)}</span>}
    </>;
  }
  const eligible = Array.isArray(members) ? members.filter((m) => m[takeFlag] === true) : [];
  const cannotTake = Array.isArray(members) ? members.length - eligible.length : 0;
  const unknown = Array.isArray(members) && members.some((m) => typeof m[takeFlag] !== "boolean");
  const canSend = active && !asked.has(to) && eligible.some((m) => m.sub === to)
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
      const recipient = people.find((m) => m.sub === to);
      const offered = (clientId: string, sent: boolean) => {
        const name = personName(recipient);
        if (name) knownNames.current.set(to, name);
        setRecent((before) => new Map(before).set(to, { conv, clientId, sent }));
        setState("idle");
        refreshOffers.current?.();
      };
      if (part) {
        let result: { client_id: string; conv: string; state: "waiting" | "sent" };
        try { result = await part.offer(conv, to); }
        catch { if (fresh()) setState("idle"); return; }
        if (!fresh()) return;
        if (result.state === "waiting") {
          store.dispatch({ type: "chat_pending", pending: { client_id: result.client_id, conv: result.conv,
            state: "waiting", operation: "request", text: title.slice(0, 200) } });
        }
        setOpen(false);
        return offered(result.client_id, result.state === "sent");
      }
      const subject = title.slice(0, 200);
      const text = note;
      // This form is scoped to one account and plan. A different recipient can also lose a reply.
      const key = JSON.stringify([conv, to, subject, text]);
      const client_id = attempts.current.get(key) ?? newKey();
      attempts.current.set(key, client_id);
      const request = { to, doc: docId, title: subject, text, client_id };
      let sent = false;
      await sendChatPending(store, { conv, client_id: request.client_id, operation: "request", text: request.title },
        async () => {
          const result = await client.chatAskTeammate(conv, request, account);
          sent = result.state === "sent";
          return result;
        }, fresh);
      if (!fresh()) return;
      setOpen(false);
      if (panel) {
        attempts.current.delete(key);
        setNote("");
        offered(client_id, sent);
      } else {
        setState(sent ? "sent" : "queued");
      }
    } catch (e) {
      if (!fresh()) return;
      setState("idle");
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  return (
    <div ref={form} tabIndex={-1} role="group" aria-label="Ask a teammate to take it" className={`grid basis-full gap-2 text-xs${panel
      ? " mt-2 rounded-md bg-[color-mix(in_srgb,var(--here)_50%,var(--canvas-2))] p-3" : ""}`} data-field="ask-teammate-form">
      {panel && <h3 className="text-sm font-semibold text-ink">Ask a teammate to take it</h3>}
      {!conversation && <select aria-label="Conversation to ask in" className={field} value={conv} disabled={state === "sending"} onChange={(e) => {
        setConv(e.target.value);
        setTo("");
        setError(null);
      }}>
        <option value="">Ask in…</option>
        {convs.map((c) => <option key={c.conv} value={c.conv}>{c.type === "channel" ? `#${c.name ?? c.conv}` : (c.name ?? c.conv)}</option>)}
      </select>}
      {panel || conversation ? <span className="-mx-1.5 grid" role="radiogroup" aria-label="Teammate to ask">
        {eligible.map((m) => {
          const name = m.name || (m.handle ? `@${m.handle}` : "A teammate");
          return <label key={m.sub} className="flex h-8 cursor-pointer items-center gap-2 rounded px-1.5 text-sm text-ink-2 hover:text-ink has-checked:bg-here has-checked:font-medium has-checked:text-ink has-focus-visible:outline-2 has-focus-visible:-outline-offset-1 has-focus-visible:outline-ink has-disabled:cursor-default has-disabled:text-ink-3">
            <input type="radio" className="sr-only" name={recipientGroup} value={m.sub!} checked={to === m.sub}
              disabled={state === "sending" || asked.has(m.sub!)} onChange={() => setTo(m.sub!)} />
            <PersonAvatar name={name} sub={m.sub!} size="sm" quiet />
            <span className="min-w-0 flex-1 truncate">{name}</span>
            {asked.has(m.sub!) ? <span className="text-xs text-ink-3">Asked</span>
              : to === m.sub && <span aria-hidden="true"><CheckIcon size={14} /></span>}
          </label>;
        })}
      </span> : <select aria-label="Teammate to ask" className={field} value={to} disabled={state === "sending" || !eligible.length} onChange={(e) => setTo(e.target.value)}>
        <option value="">{members === "loading" ? "Loading…" : "Teammate…"}</option>
        {eligible.map((m) => <option key={m.sub} value={m.sub!}>{m.name || (m.handle ? `@${m.handle}` : "A teammate")}</option>)}
      </select>}
      {Array.isArray(members) && !error && (!eligible.length || cannotTake > 0) && <span className="text-ink-3" role="status">
        {unknown && !eligible.length ? `This server doesn't say who can take the ${offerKind}.`
          : !eligible.length ? `Nobody else here can take this ${offerKind}.` : cannotTake > 0 && `${cannotTake} other ${cannotTake === 1 ? "person" : "people"} here can't take this ${offerKind}.`}
        {!eligible.length && onShare && <> <button type="button" className="underline" onClick={onShare}>Open the plan to share it</button></>}
      </span>}
      {part ? part.running && <span className="text-ink-3">Its worker stops, and its work so far goes with it.</span>
        : <textarea aria-label="Add a note" placeholder="Add a note"
          className={panel ? "min-h-16 w-full rounded border border-line bg-canvas px-2 py-1.5 text-sm text-ink" : field}
          value={note} maxLength={16384} disabled={state === "sending"} onChange={(e) => setNote(e.target.value)} />}
      <span className="flex gap-1.5">
        <button type="button" data-action="ask-teammate-send" className={main} disabled={!canSend} onClick={send}>Ask</button>
        <button type="button" className={quiet} disabled={state === "sending"} onClick={() => { setOpen(false); setError(null); }}>Cancel</button>
      </span>
      {error && <span role="alert" className="text-fail">{error}</span>}
    </div>
  );
}
