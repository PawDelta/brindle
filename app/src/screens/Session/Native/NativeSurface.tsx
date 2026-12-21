/* A native agent's session as brindle draws it (agent.surface "native"): the
   live conversation (useNativeConversation), its permission card answered in
   place (permission.permissionPort), the request brindle is resending with
   Retry now (POST /agents/{id}/resend), and Continue when the runner exits.
   Stop is the message box's (ChatBox onStop). The terminal pane is still
   there behind "Show raw" in the ⋯ menu. */

import { useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../../api/client";
import { DaemonContext } from "../../../api/context";
import { DaemonError } from "../../../api/errors";
import type { AgentDTO, InboxItemDTO } from "../../../api/schema";
import type { ChatState } from "../../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../../store/chatAccount";
import { StoreContext } from "../../../store/useStore";
import { quiet } from "../../../components/ui";
import type { Recovery } from "../useContinue";
import { Conversation } from "./Conversation";
import type { NativeEvent } from "./events";
import { permissionPort } from "./permission";
import { build, isOpen, pendingPermission, resendingOf } from "./turns";
import { useNativeConversation } from "./useNativeConversation";

export interface NativeSurfaceProps {
  agent: AgentDTO;
  /* What the header calls it: "developer". */
  name: string;
  recovery: Pick<Recovery, "resume" | "busy">;
  /* The Inbox, for a request held by the Inbox card rather than the app (permission.ts). */
  inbox?: InboxItemDTO[];
  /* "ledger · fix/rollup-rounding": where its commands run. */
  where?: string;
}

/* Team chat (s3, UC-25, UC-32): a teammate's supervisor session, read through a channel the reader is in
   (`via`). Its uploaded log (masked on the owner's machine) is drawn as the owner sees it, read-only: no
   answer buttons, no keys, none of brindle's behind-the-scenes messages (the lead's view). The log is read
   in pages from the server until it has no more; Refresh reads what came after. */
interface ReadOnlyProps { client: DaemonClient; owner: string; device: string; session: string; via: string; title: string }

const noUnsubscribe = () => () => {};

function channelAllowsLog(chat: ChatState, via: string): boolean {
  return chat.settings?.transcripts !== false && chat.convs[via] !== undefined;
}

/* Who is reading, and whether the channel still lets them: "" once the reader is signed out, chat is off,
   or the channel is gone from their list (removed, or it went private); else the identity this transcript
   was read as (sign-out and an organization switch bump `gen`). Supervisor transcripts switched off
   (settings.transcripts explicitly false) withdraws it too; settings that don't say leave it to the daemon.
   With no store (a screen on its own) the daemon alone decides. */
function readerOf(chat: ChatState, via: string): string {
  if (!channelAllowsLog(chat, via)) return "";
  const account = verifiedChatAccount(chat);
  return account ? JSON.stringify([via, account]) : "";
}

/* The transcript is read only while the reader's access holds, and is keyed by that access: when it is lost
   what was read is dropped (not just hidden), a read still on its way is abandoned, and another reader
   starts from nothing and reads as themselves. */
export function useLogReader(via: string): string {
  const store = useContext(StoreContext);
  return useSyncExternalStore(store?.subscribe ?? noUnsubscribe, () => (store ? readerOf(store.getState().chat, via) : "open"));
}

export function ReadOnlySurface(props: ReadOnlyProps) {
  const reader = useLogReader(props.via);
  if (reader === "") return <ReadOnlyFrame title={props.title} state="withdrawn" events={[]} error={null} refresh={null} />;
  return <ReadOnlyTranscript key={reader} {...props} />;
}

function ReadOnlyFrame({ title, state, events, error, refresh }: { title: string; state: "loading" | "loaded" | "failed" | "withdrawn"; events: NativeEvent[]; error: string | null; refresh: (() => void) | null }) {
  const conversation = useMemo(() => build(events), [events]);
  return (
    <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden" data-testid="read-only-surface" data-state={state}>
      <div className="flex shrink-0 items-center gap-2 border-b border-line px-5 py-2 text-[13px]">
        <span className="font-mono text-ink">{title}</span>
        <span className="text-ink-3">· read-only transcript</span>
        <span className="flex-1" />
        {error && <span role="alert" className="text-[12.5px] text-sap">{error}</span>}
        <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} disabled={!refresh || state === "loading"} onClick={() => refresh?.()}>Refresh</button>
      </div>
      {state === "withdrawn" || (state === "failed" && events.length === 0) ? (
        <p className="m-auto max-w-[480px] text-center text-[13px] text-ink-2" role="status">This transcript can't be read here.</p>
      ) : (
        <Conversation conversation={conversation} agent={title} role="lead" readOnly />
      )}
    </div>
  );
}

export type LogState = "loading" | "loaded" | "failed" | "withdrawn";

/* A session's log read in pages until it has no more, as one reader: use it under a component keyed by
   `useLogReader`'s answer (and rendered only while that is not ""), so that losing access, or another
   reader, drops what was read and abandons a page still on its way. A refusal part-way (401/403/404)
   clears what was read so far and reads "withdrawn". */
export function useSessionLog({ client, owner, device, session, via }: Omit<ReadOnlyProps, "title">) {
  const store = useContext(StoreContext);
  const [account] = useState(() => store && verifiedChatAccount(store.getState().chat));
  const [events, setEvents] = useState<NativeEvent[]>([]);
  const [state, setState] = useState<LogState>("loading");
  const [error, setError] = useState<string | null>(null);
  const head = useRef(0);
  const reading = useRef(0);
  const read = useCallback(async () => {
    // The newest read wins: an older one still running stops at its next page and adds nothing.
    const n = ++reading.current;
    const fresh = () => {
      if (n !== reading.current) return false;
      if (!store) return true;
      const chat = store.getState().chat;
      return account && chatAccountFresh(chat, account) && channelAllowsLog(chat, via);
    };
    if (!fresh()) return;
    setState("loading");
    setError(null);
    try {
      for (;;) {
        const query = { via, ...(head.current ? { after: head.current } : {}) };
        const page = account
          ? await client.chatSessionLog(owner, device, session, query, account)
          : await client.chatSessionLog(owner, device, session, query);
        if (!fresh()) return;
        // A delete and recreation between reads can succeed with a smaller head.
        // Discard the old turns before reading the replacement from the beginning.
        if (page.head != null && page.head < head.current) {
          head.current = 0;
          setEvents([]);
          if (page.head > 0) continue;
          break;
        }
        const got = (page.events ?? []) as unknown as NativeEvent[];
        if (got.length) setEvents((was) => [...was, ...got.filter((e) => typeof e.seq !== "number" || e.seq > (was[was.length - 1]?.seq ?? 0))]);
        const next = page.head ?? head.current;
        const moved = next > head.current;
        head.current = Math.max(head.current, next);
        if (!page.more || !moved) break;
      }
      setState("loaded");
    } catch (e) {
      if (!fresh()) return;
      if (e instanceof DaemonError && DENIED.has(e.status)) {
        // The daemon no longer lets this reader read it: what was read before goes with the access.
        head.current = 0;
        setEvents([]);
        setError(null);
        setState("withdrawn");
        return;
      }
      setError(e instanceof Error ? e.message : String(e));
      setState("failed");
    }
  }, [client, owner, device, session, via, store, account]);
  useEffect(() => {
    head.current = 0;
    setEvents([]);
    void read();
    // Leaving (access lost, another reader) abandons a read still on its way.
    return () => { reading.current++; };
  }, [read]);
  return { events, state, error, refresh: () => void read() };
}

function ReadOnlyTranscript({ title, ...at }: ReadOnlyProps) {
  const { events, state, error, refresh } = useSessionLog(at);
  return <ReadOnlyFrame title={title} state={state} events={events} error={error} refresh={refresh} />;
}

/* The statuses that say the reader may not read this, as against one that merely failed. */
const DENIED = new Set([401, 403, 404]);

/* The time now in Unix seconds, ticking each second while `running` (a call's time, a resend's countdown). */
function useNow(running: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!running) return;
    setNow(Date.now() / 1000);
    const tick = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(tick);
  }, [running]);
  return now;
}

/* Retry now's progress, kept for the agent and the wait (the backoff event's id) it was for. */
interface Release {
  agent: string;
  id: string;
  state: "sending" | "sent" | "unconfirmed" | "failed";
}

export function NativeSurface({ agent, name, recovery, inbox = [], where }: NativeSurfaceProps) {
  const client = useContext(DaemonContext);
  const { conversation, error } = useNativeConversation(client, agent.id);
  const last = conversation.turns[conversation.turns.length - 1];
  const now = useNow(!!last && isOpen(last));
  const asked = pendingPermission(conversation);
  const permission = client && asked ? permissionPort(client, agent.id, asked, inbox) : null;
  const canContinue = agent.status === "paused" || agent.status === "failed" || agent.status === "exited";
  const waiting = resendingOf(conversation, agent.route ?? name, now);
  const resendId = waiting?.id ?? null;
  const [release, setRelease] = useState<Release | null>(null);
  // Only for this wait: the next backoff has its own id, so an old answer never speaks for it.
  const released = release && release.agent === agent.id && release.id === resendId ? release.state : null;
  const resending = waiting && { ...waiting, release: released };
  const resendNow = (id: string) => {
    if (!client || released === "sending" || released === "sent" || released === "unconfirmed") return;    // one at a time
    const target = agent.id;
    setRelease({ agent: target, id, state: "sending" });
    const settle = (state: Release["state"]) =>
      setRelease((cur) => (cur && cur.agent === target && cur.id === id ? { ...cur, state } : cur));
    // delivered: the wait is released and the request is going now. Not delivered: brindle holds no
    // such wait (it lost it, or the wait ended first), so the runner keeps its own deadline.
    client.resendNative(target, id).then(({ delivered }) => settle(delivered ? "sent" : "unconfirmed"), () => settle("failed"));
  };
  return (
    <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden" data-testid="provider-surface" data-card="native">
      {error ? (
        <p className="m-auto max-w-[480px] text-center text-[13px] text-ink-2" role="status" data-state={error}>
          This conversation can't be followed here. Show raw, in the ⋯ menu, opens its terminal.
        </p>
      ) : (
        <Conversation
          conversation={conversation}
          agent={name}
          role={agent.parent_id ? "worker" : "lead"}
          where={where}
          now={now}
          permission={permission}
          resending={resending}
          onResendNow={client && resendId ? () => resendNow(resendId) : undefined}
          onContinue={canContinue ? () => void recovery.resume() : undefined}
          continuing={recovery.busy}
        />
      )}
    </div>
  );
}
