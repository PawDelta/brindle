/* The channel's Active work: each member's supervisor sessions, with Tell, Check status and the log
   (Team chat card s3; docs/design/team-chat/spec.md, section 5.8; UC-16, UC-17, UC-67, UC-86).
   Rows are grouped by person, one per supervisor session, each labelled by its repository, with its tag,
   goal, branch, state, last milestone and what it is blocked on; a session building a plan names the
   plan, which opens the Library's Building board. Finished sessions fold beneath. The list waits on the
   server (GET …/work, never cached), so it loads when opened and on Refresh. */

import { useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactElement, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import { Sheet } from "../../components/Sheet";
import { Dot } from "../../components/Sidebar";
import { button, field, main, quiet } from "../../components/ui";
import type { Route } from "../../routes";
import { planCardRoute } from "../Library/libraryStages";
import { sendChatPending, type ChatMention, type ChatWorkDTO, type ChatWorkRow } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { SessionsContext } from "../../store/sessions";
import { useAppState, useStore } from "../../store/useStore";
import type { NativeEvent } from "../Session/Native/events";
import { useLogReader, useSessionLog } from "../Session/Native/NativeSurface";
import { build } from "../Session/Native/turns";
import { newClientId } from "./Pending";
import { workLabel, workTone } from "./SupervisorChip";

/* How a session is addressed in a message: its owner's handle and its tag ("maya.cache"). The server
   keeps tags bare (server.md: `^[a-z0-9][a-z0-9-]{0,15}$`); a tag that already carries a dot is kept. */
export function sessionHandle(owner: string, tag?: string | null, session?: string): string {
  const t = tag || session || "";
  if (t.includes(".") || !owner) return t;
  return `${owner}.${t}`;
}

/* The mention a Tell carries: the handle as typed, the owner's sub, the session and its tag now, so a
   later rename leaves this message's words alone (UC-30). */
export function tellMention(row: ChatWorkRow, owner: string): ChatMention {
  return { handle: sessionHandle(owner, row.tag, row.session), sub: row.sub ?? "", session: row.session ?? "", ...(row.tag ? { tag: row.tag } : {}) };
}

/* One's own session on this machine opens as itself, its terminal or drawn view, not as the read-only
   transcript a teammate's does (mock.html's openSv; UC-66). Null for any session this machine doesn't
   list. */
export function useOwnSession(): (session: string) => Route | null {
  const feed = useContext(SessionsContext);
  return (session) => {
    const repo = feed?.repoOf(session);
    return repo ? { screen: "session", root: session, repo } : null;
  };
}

/* The channel's Active work beside its messages, with its two sheets: Tell posts a message to the channel
   that mentions the session (the server delivers it to the session as information from you, UC-19);
   Check status answers from records, the row and the session's log, and sends nothing (UC-18). A row's
   tag opens its transcript (UC-32), or one's own session itself. */
type PanelProps = { client: DaemonClient; conv: string; navigate(route: Route): void; onClose(): void; focus?: string };

export function ActiveWorkPanel(props: PanelProps): ReactElement | null {
  const account = verifiedChatAccount(useAppState((s) => s.chat));
  // Discard open sheets and their owner handles along with the rows on a switch.
  return account && <AccountPanel key={JSON.stringify([account, props.conv])} {...props} account={account} />;
}

function AccountPanel({ client, conv, navigate, onClose, focus, account }: PanelProps & { account: ChatAccount }): ReactElement {
  const [telling, setTelling] = useState<{ row: ChatWorkRow; owner: string } | null>(null);
  const [checking, setChecking] = useState<{ row: ChatWorkRow; owner: string } | null>(null);
  const owners = useRef(new Map<string, string>());
  const ownerOf = (row: ChatWorkRow) => owners.current.get(row.session ?? "") ?? "";
  const ownSession = useOwnSession();
  const openLog = (row: ChatWorkRow) => {
    const own = row.root_id ? ownSession(row.root_id) : null;
    if (own) return navigate(own);
    if (!row.sub || !row.device || !row.session) return;
    navigate({ screen: "chat-log", owner: row.sub, device: row.device, session: row.session, via: conv, ...(row.tag ? { tag: row.tag } : {}) });
  };
  return (
    <aside className="flex w-[340px] min-w-0 shrink-0 flex-col gap-2 overflow-y-auto border-l border-line p-4" aria-label="Active work panel" data-testid="active-work-panel">
      <div className="flex justify-end">
        <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} aria-label="Close Active work" onClick={onClose}>✕</button>
      </div>
      <AccountWork account={account} client={client} conv={conv} navigate={navigate} focus={focus} onOwners={(m) => { owners.current = m; }}
        onTell={(row) => setTelling({ row, owner: ownerOf(row) })}
        onStatus={(row) => setChecking({ row, owner: ownerOf(row) })}
        onOpenLog={openLog} />
      {telling && <TellSheet key={telling.row.session} client={client} conv={conv} row={telling.row} owner={telling.owner}
        onClose={() => setTelling((current) => current === telling ? null : current)} />}
      {checking && <StatusSheet client={client} conv={conv} row={checking.row} owner={checking.owner} onOpenLog={() => openLog(checking.row)} onClose={() => setChecking(null)} />}
    </aside>
  );
}

/* Tell: a note to the session, posted in the channel as a message that mentions it. */
function TellSheet({ client, conv, row, owner, onClose }: { client: DaemonClient; conv: string; row: ChatWorkRow; owner: string; onClose(): void }) {
  const store = useStore();
  const account = verifiedChatAccount(useAppState((s) => s.chat));
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  // The daemon may already have queued the note when its response is lost.
  const attempt = useRef<{ note: string; client_id: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const name = sessionHandle(owner, row.tag, row.session);
  const send = () => {
    const note = text.trim();
    if (!note || busy || !account || !chatAccountFresh(store.getState().chat, account)) return;
    setBusy(true);
    setError(null);
    if (attempt.current?.note !== note) attempt.current = { note, client_id: newClientId() };
    const { client_id } = attempt.current;
    sendChatPending(store, { conv, client_id }, () => client.chatPost(conv, {
      text: `@${name} ${note}`, client_id, mentions: [tellMention(row, owner)],
    }, account), () => chatAccountFresh(store.getState().chat, account)).then(() => {
      if (!chatAccountFresh(store.getState().chat, account)) return;
      onClose();
    }, (e: unknown) => {
      if (!chatAccountFresh(store.getState().chat, account)) return;
      setError(e instanceof Error ? e.message : String(e));
      setBusy(false);
    });
  };
  return (
    <Sheet label={`Tell ${name}`} title={<>Tell <span className="font-mono">@{name}</span></>} subtitle={row.goal ?? undefined} onClose={onClose} fixed testId="tell-sheet"
      footer={(
        <div className="flex items-center gap-2">
          {error && <span role="alert" className="text-[12.5px] text-sap">{error}</span>}
          <span className="flex-1" />
          <button type="button" className={quiet} onClick={onClose}>Cancel</button>
          <button type="button" className={main} data-testid="tell-send" disabled={busy || !account || !text.trim()} onClick={send}>Tell</button>
        </div>
      )}>
      <p className="mb-2 text-[12.5px] text-ink-2">Posted in this channel. The session reads it as information from you, never as its owner's instruction.</p>
      <textarea className={`${field} min-h-28 w-full`} aria-label="What to tell it" value={text} disabled={busy} autoFocus onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); send(); } }} />
    </Sheet>
  );
}

/* What the session last said, from its log: the newest turn's last words, if it has any. */
function lastWords(events: NativeEvent[]): { text: string; at: number } | null {
  const turns = build(events).turns;
  for (let i = turns.length - 1; i >= 0; i--) {
    const said = [...turns[i].items].reverse().find((it) => it.kind === "said");
    if (said?.kind === "said") return { text: said.text, at: said.at };
  }
  return null;
}

/* Check status: the session's state, milestone and what blocks it from Active work's row, and its last
   turn from the log. Nothing is sent to it, so it is not interrupted. */
function StatusSheet({ client, conv, row, owner, onOpenLog, onClose }: { client: DaemonClient; conv: string; row: ChatWorkRow; owner: string; onOpenLog(): void; onClose(): void }) {
  const name = sessionHandle(owner, row.tag, row.session);
  return (
    <Sheet label={`Status of ${name}`} title={<>Status of <span className="font-mono">@{name}</span></>} subtitle={row.goal ?? undefined} onClose={onClose} fixed testId="status-sheet"
      footer={(
        <div className="flex justify-end gap-2">
          <button type="button" className={quiet} disabled={!row.sub || !row.device} onClick={onOpenLog}>Open transcript</button>
          <button type="button" className={button} onClick={onClose}>Done</button>
        </div>
      )}>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-[13px]" data-testid="status-records">
        <dt className="text-ink-3">State</dt>
        <dd className="flex items-center gap-2" data-field="state"><Dot tone={workTone(row.state)} />{workLabel(row.state)}</dd>
        {row.repo && <><dt className="text-ink-3">Repository</dt><dd className="font-mono text-[12.5px]">{row.repo}{row.branch ? ` · ${row.branch}` : ""}</dd></>}
        <dt className="text-ink-3">Milestone</dt>
        <dd data-field="milestone">{row.milestone || "None yet"}</dd>
        {row.blocked_on && <><dt className="text-ink-3">Blocked on</dt><dd className="text-sap" data-field="blocked">{row.blocked_on}</dd></>}
        {row.plan && <><dt className="text-ink-3">Building</dt><dd>{planName(row)}</dd></>}
      </dl>
      <h3 className="mt-4 text-[12.5px] font-medium text-ink-2">Last turn</h3>
      <LastTurn client={client} conv={conv} row={row} />
    </Sheet>
  );
}

const SAID_NOTHING = <span className="text-ink-3">It hasn't said anything yet.</span>;

/* The excerpt box: the log read as the channel's reader, page by page (NativeSurface's reader), so the newest
   turn is the one shown and the excerpt goes when the reader's access does. */
function LastTurn({ client, conv, row }: { client: DaemonClient; conv: string; row: ChatWorkRow }) {
  const reader = useLogReader(conv);
  if (!row.sub || !row.device || !row.session) return <LastFrame state="none">This session has no log to read.</LastFrame>;
  if (reader === "") return <LastFrame state="withdrawn">This transcript can't be read here.</LastFrame>;
  return <LastRead key={reader} client={client} conv={conv} owner={row.sub} device={row.device} session={row.session} />;
}

function LastRead({ client, conv, owner, device, session }: { client: DaemonClient; conv: string; owner: string; device: string; session: string }) {
  const { events, state, error } = useSessionLog({ client, owner, device, session, via: conv });
  const said = useMemo(() => lastWords(events), [events]);
  if (state === "withdrawn") return <LastFrame state="withdrawn">This transcript can't be read here.</LastFrame>;
  // A read that stopped part-way is not the latest turn: never show what the pages before it held.
  if (state === "failed") return <LastFrame state="failed">{error}</LastFrame>;
  if (state === "loading") return <LastFrame state="loading">Reading its log…</LastFrame>;
  return <LastFrame state="loaded">{said ? <p className="whitespace-pre-wrap text-ink">{said.text}</p> : SAID_NOTHING}</LastFrame>;
}

function LastFrame({ state, children }: { state: string; children: ReactNode }) {
  const plain = typeof children === "string";
  return <div className="mt-1 text-[13px]" data-testid="status-last" data-state={state}>{plain ? <span className="text-ink-3">{children}</span> : children}</div>;
}

export interface ActiveWorkProps {
  client: DaemonClient;
  conv: string;
  onTell(session: ChatWorkRow): void;
  onStatus(session: ChatWorkRow): void;
  onOpenLog(session: ChatWorkRow): void;
  navigate(route: Route): void;
  /* Each loaded session's owner handle, by session id (the panel's sheets address it by it). */
  onOwners?(owners: Map<string, string>): void;
  /* r2 (UC-51): the session whose row is brought into view, from a Building card's builder. */
  focus?: string;
}

/* What a row building a plan names: its title as the daemon read it, else "a plan" (one the person may not
   read, or a title the Library didn't give just now). */
const planName = (row: ChatWorkRow) => row.plan_title || "a plan";

type Load = { conv: string; state: "loading" } | { conv: string; state: "loaded"; work: ChatWorkDTO } | { conv: string; state: "failed"; error: string };

export function ActiveWork(props: ActiveWorkProps): ReactElement | null {
  const account = verifiedChatAccount(useAppState((s) => s.chat));
  return account && <AccountWork key={JSON.stringify([account, props.conv])} {...props} account={account} />;
}

function AccountWork({ client, conv, onTell, onStatus, onOpenLog, navigate, onOwners, focus, account }: ActiveWorkProps & { account: ChatAccount }): ReactElement {
  const store = useStore();
  const { org, sub, gen } = account;
  const [load, setLoad] = useState<Load>({ conv, state: "loading" });
  const asked = useRef(0);
  const tellOwners = useRef(onOwners);
  tellOwners.current = onOwners;
  useEffect(() => {
    if (load.state !== "loaded" || !chatAccountFresh(store.getState().chat, { org, sub, gen })) return;
    const m = new Map<string, string>();
    const handles = new Map((load.work.people ?? []).map((p) => [p.sub, p.handle ?? ""]));
    for (const p of load.work.people ?? []) for (const s of p.sessions ?? []) if (s.session) m.set(s.session, p.handle ?? "");
    for (const s of load.work.finished ?? []) if (s.session && s.sub) m.set(s.session, handles.get(s.sub) ?? "");
    tellOwners.current?.(m);
  }, [load, store, org, sub, gen]);
  const fetchWork = useCallback(() => {
    // Only the newest request for this conversation may land: a late answer for an older one, or for
    // another channel, is dropped.
    const actor = { org, sub, gen };
    if (!chatAccountFresh(store.getState().chat, actor)) return;
    const n = ++asked.current;
    const fresh = () => n === asked.current && chatAccountFresh(store.getState().chat, actor);
    setLoad({ conv, state: "loading" });
    client.chatWork(conv, actor).then(
      (work) => fresh() && setLoad({ conv, state: "loaded", work }),
      (e: unknown) => fresh() && setLoad({ conv, state: "failed", error: e instanceof Error ? e.message : String(e) }),
    );
  }, [client, conv, store, org, sub, gen]);
  useEffect(() => {
    fetchWork();
    return () => { asked.current++; };
  }, [fetchWork]);

  const shown = load.conv === conv ? load : { conv, state: "loading" as const };
  const people = shown.state === "loaded" ? (shown.work.people ?? []).filter((p) => (p.sessions ?? []).length > 0) : [];
  const finished = shown.state === "loaded" ? shown.work.finished ?? [] : [];
  // A plan's name opens its card on this channel's board (UC-17).
  const row = (s: ChatWorkRow, owner: string) => (
    <WorkRow key={s.session} row={s} owner={owner} focused={!!focus && s.session === focus} onTell={() => onTell(s)} onStatus={() => onStatus(s)} onOpenLog={() => onOpenLog(s)}
      onPlan={() => s.plan && navigate(planCardRoute(conv, s.plan))} />
  );
  const ownerOf = (s: ChatWorkRow) => shown.state === "loaded" ? (shown.work.people ?? []).find((p) => p.sub === s.sub)?.handle ?? "" : "";

  return (
    <section className="flex min-h-0 flex-col gap-3" aria-label="Active work" data-testid="active-work" data-state={shown.state}>
      <div className="flex items-center gap-2">
        <h2 className="text-[13px] font-semibold text-ink">Active work</h2>
        <span className="flex-1" />
        <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} onClick={() => navigate({ screen: "knowledge", view: "docs", conv })}>Library</button>
        <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} disabled={shown.state === "loading"} onClick={fetchWork}>Refresh</button>
      </div>
      {shown.state === "loading" && <p className="text-[12.5px] text-ink-3" role="status">Loading…</p>}
      {shown.state === "failed" && (
        <p role="alert" className="flex flex-wrap items-center gap-2 text-[12.5px] text-sap">
          Active work couldn't be loaded: {shown.error}
          <button type="button" className={`${button} px-2 py-0.5 text-xs`} onClick={fetchWork}>Try again</button>
        </p>
      )}
      {shown.state === "loaded" && people.length === 0 && (
        <p className="text-[12.5px] text-ink-2" data-testid="work-empty">No supervisor is working in this channel's repositories.</p>
      )}
      {people.map((p) => (
        <div key={p.sub} className="flex flex-col gap-1.5" data-testid="work-person" data-sub={p.sub}>
          <div className="flex items-center gap-2 text-[12.5px] text-ink-2">
            <PersonAvatar name={p.name || p.handle || p.sub} sub={p.sub} size="sm" />
            <span className="font-medium text-ink">{p.name || `@${p.handle ?? p.sub}`}</span>
            {p.name && p.handle && <span className="text-ink-3">@{p.handle}</span>}
          </div>
          {(p.sessions ?? []).map((s) => row({ ...s, sub: s.sub ?? p.sub }, p.handle ?? ""))}
        </div>
      ))}
      {finished.length > 0 && (
        <details className="text-[12.5px]" data-testid="work-finished">
          <summary className="cursor-pointer text-ink-3 hover:text-ink">{finished.length} finished</summary>
          <div className="mt-1.5 flex flex-col gap-1.5">{finished.map((s) => row(s, ownerOf(s)))}</div>
        </details>
      )}
    </section>
  );
}

/* One supervisor session: its repository first (UC-86), then tag, state, goal, branch, milestone and
   what it waits on; Tell and Check status, and the tag opens its transcript (UC-32). */
function WorkRow({ row, owner, focused, onTell, onStatus, onOpenLog, onPlan }: { row: ChatWorkRow; owner: string; focused: boolean; onTell(): void; onStatus(): void; onOpenLog(): void; onPlan(): void }) {
  const done = row.state === "finished";
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (focused) box.current?.scrollIntoView?.({ block: "nearest" });
  }, [focused]);
  return (
    <div ref={box} className={`flex flex-col gap-0.5 rounded-card border px-3 py-2 ${focused ? "border-branch" : "border-line"}`} data-testid="work-row" data-session={row.session} data-state={row.state ?? undefined} data-mine={row.mine || undefined} data-focused={focused || undefined}>
      {row.repo && <div className="truncate font-mono text-[11px] text-ink-3" data-field="repo">{row.repo}</div>}
      <div className="flex min-w-0 items-center gap-2">
        <Dot tone={workTone(row.state)} className="shrink-0" />
        <button type="button" className="truncate font-mono text-[12.5px] text-ink hover:underline" data-testid="work-open" title="Open its transcript" onClick={onOpenLog}>
          {sessionHandle(owner, row.tag, row.session)}
        </button>
        {row.mine && <span className="shrink-0 text-[11.5px] text-ink-3">yours</span>}
        <span className="flex-1" />
        <span className="shrink-0 text-[11.5px] text-ink-2" data-field="state">{workLabel(row.state)}</span>
      </div>
      {row.goal && <div className="truncate text-[12.5px] text-ink-2">{row.goal}</div>}
      <div className="flex flex-wrap gap-x-2 text-[11.5px] text-ink-3">
        {row.branch && <span className="font-mono">{row.branch}</span>}
        {row.milestone && <span data-field="milestone">· {row.milestone}</span>}
        {row.blocked_on && <span className="text-sap" data-field="blocked">· blocked on {row.blocked_on}</span>}
        {row.plan && (
          <button type="button" className="text-ink-2 hover:underline" data-testid="work-plan" onClick={onPlan}>· builds {planName(row)}</button>
        )}
      </div>
      {!done && (
        <div className="mt-1 flex gap-1">
          <button type="button" className={`${button} px-2 py-0.5 text-xs`} data-testid="work-tell" onClick={onTell}>Tell</button>
          <button type="button" className={`${quiet} px-2 py-0.5 text-xs`} data-testid="work-status" onClick={onStatus}>Check status</button>
        </div>
      )}
    </div>
  );
}
