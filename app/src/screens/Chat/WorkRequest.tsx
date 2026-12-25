/* A work request: the card in a message (`compact`) or its page, with Accept, Reject and the
   exchange (Team chat card a3; docs/design/team-chat/spec.md, section 5.8). The request's text is
   the sender's words, shown as they wrote them and never as the person's: accepting starts a session
   under the restricted preset, whose first message is brindle's own (spec.md 5.12). */

import { useContext, useEffect, useRef, useState, useSyncExternalStore, type ReactElement } from "react";
import { DaemonError, type AnalysisDocDetail, type DaemonClient, type SharedDesign } from "../../api/client";
import { CHAT_CHANGED } from "../../api/events";
import { ReasonForm } from "../../components/ReasonForm";
import { button, main, quiet, field, alert, notice, pill } from "../../components/ui";
import type { Route } from "../../routes";
import type { ChatBy, ChatRequestDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { StoreContext } from "../../store/useStore";
import { stageOf } from "../Library/libraryStages";
import { personName, useChatFeature, usePerson } from "./people";

export interface WorkRequestProps {
  request: ChatRequestDTO;
  client: DaemonClient;
  repos: string[];
  onDone(): void;
  compact?: boolean;
  /* The Inbox row gives the sender, and may already say it came via @brindle. */
  inboxShowsBrindle?: boolean;
  inboxTitle?: string;
  holdInboxRow?(state: "acting" | "completed" | "release"): void;
  navigate?(route: Route): void;
  onOpen?(): void;
  openLabel?: string;
  /* After an accept: the session started for it, in the checkout picked. */
  onStarted?(session: string, repo: string): void;
}

/* Who sent it: an outside agent by its name (the server names one by its id alone), a person by @handle. */
export function senderName(by?: ChatBy | null): string {
  if (!by) return "Someone";
  const agent = (by as ChatBy & { agent?: string }).agent;
  if (by.kind === "agent") return by.name || agent || "An outside agent";
  return by.handle ? `@${by.handle}` : by.name || "Someone";
}

const STATES: Record<string, string> = {
  submitted: "Waiting for you", working: "Being worked on", completed: "Finished", failed: "Failed",
  canceled: "Withdrawn by its sender", rejected: "Rejected",
};

/* What an exchange entry is, in a word (server.md's exchange types). */
const SAID: Record<string, string> = {
  question: "asks", answer: "answers", rejected: "rejected it:", accepted: "accepted it", deleted: "withdrew it",
  summary: "reports",
};

const offerStops = new Map([
  ["taken", "Someone else has the plan."],
  ["not_approved", "The plan is no longer approved."],
  ["claimed", "The plan is already being built."],
  ["shipped", "The plan has shipped."],
  ["not_found", "The plan can't be opened."],
]);
const refreshOffer = new Set(["conflict", "request_settled", "pending_decision"]);

async function sessionCheckout(client: DaemonClient, session: string): Promise<string | undefined> {
  // The daemon may have learned about a checkout since the card was opened.
  const repos = await client.repos();
  const lists = await Promise.allSettled(repos.map(({ repo_root }) => client.sessions(repo_root)));
  const index = lists.findIndex((list) => list.status === "fulfilled" && list.value.some((row) => row.id === session));
  return repos[index]?.repo_root;
}

export function WorkRequest({ request, client, repos, onDone, compact = false, inboxShowsBrindle, inboxTitle, holdInboxRow, navigate, onOpen, openLabel = "Open", onStarted }: WorkRequestProps): ReactElement {
  const store = useContext(StoreContext);
  // useWorkRequest unmounts this card when the account that read it changes.
  const [account] = useState(() => store && verifiedChatAccount(store.getState().chat));
  const [repo, setRepo] = useState(repos[0] ?? "");
  const [rejecting, setRejecting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [queued, setQueued] = useState<ChatRequestDTO | null>(null);
  const [answer, setAnswer] = useState<{ before: ChatRequestDTO; after: ChatRequestDTO }>();
  const [refusal, setRefusal] = useState<{ before: ChatRequestDTO; code: string; holder?: string }>();
  const plan = request.offer === "plan" && !request.via;
  const answered = answer?.before === request ? answer.after : request;
  const code = refusal?.before === request ? refusal.code : answered.refused_action === "accept" ? answered.refused_code : null;
  const stopped = plan && answered.state === "submitted" && code ? offerStops.get(code) : undefined;
  const state = stopped ? "unavailable" : answered.state ?? "submitted";
  const settledPlan = plan && state !== "submitted";
  const pending = state === "submitted" && (!!request.pending_decision || queued === request);
  const actions = pending || settledPlan ? [] : answered.actions ?? [];
  /* A request @brindle passed on: it goes to the person named, and only they can answer it, since their
     session would run the work. */
  const passed = request.via === "brindle";
  // What says so is shown only where the server offers @brindle; who may answer and where holds either way.
  const shown = useChatFeature("brindle") && passed;
  const me = useSyncExternalStore(store ? store.subscribe : noSubscribe, () => store?.getState().chat.me?.sub);
  const mine = request.mine === "assignee" || (!!me && request.to?.sub === me);
  const named = personName(usePerson(request.to?.sub));
  const to = named || "a teammate";
  // In the channel everyone reads where it stands, the addressee by name too; their Inbox shows only its answers.
  const status = passed && (!mine || (shown && !!named));
  const from = usePerson(request.from?.sub);
  const sender = (shown && personName(from)) || senderName(request.from);
  const decision = state === "rejected" ? "rejected" : ["accepted", "working", "completed", "failed"].includes(state) ? "accepted" : null;
  const decidedAt = decision && answered.exchange?.find((e) => e.type === decision)?.at;
  const at = decidedAt ? ` at ${new Date(decidedAt * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}` : "";
  const no = "Decline";
  const why = "Why are you declining it?";
  const planId = typeof request.about?.plan === "string" && request.about.plan ? request.about.plan : null;
  const legacyPlan = request.offer == null && !request.via && !!planId;
  const [details, setDetails] = useState<{ request: ChatRequestDTO; design?: SharedDesign; doc?: AnalysisDocDetail }>();
  const design = details?.request === request ? details.design : undefined;
  useEffect(() => {
    if (!plan || !planId || typeof client.sharedDesign !== "function") return;
    let live = true;
    void Promise.all([client.sharedDesign(planId).catch(() => undefined), typeof client.doc === "function" ? client.doc(planId).catch(() => undefined) : undefined]).then(([design, doc]) => {
      if (live && (!store || (account && chatAccountFresh(store.getState().chat, account)))) setDetails({ request, design, doc });
    });
    return () => { live = false; };
  }, [client, plan, planId, request, account, store]);
  const noEdit = plan && state === "submitted" && code === "forbidden";
  const doc = details?.request === request ? details.doc : undefined;
  const ownership = doc?.design?.ownership;
  const owner = ownership?.owner;
  const ownerName = personName(usePerson(owner?.id));
  const holder = refusal?.before === request && refusal.holder
    || (owner?.id !== request.from?.sub ? owner?.name || ownerName : null);
  const phase = design?.phase ?? (doc && stageOf(doc, new Map(), doc));
  const stage = phase === "shipped" ? "Shipped"
    : ownership?.build || phase === "building" ? "Building"
      : phase === "approved" || (!phase && design?.state === "approved") ? "Approved" : null;
  const planLine = [stage, design && `${design.split.length} ${design.split.length === 1 ? "step" : "steps"}`,
    ownership ? owner ? owner.id === me ? "yours" : `with ${owner.name || ownerName || "a teammate"}` : "nobody has it" : null].filter(Boolean).join(", ");
  const viewPlan = planId && navigate ? () => {
    if (fresh(generation.current)) navigate({ screen: "shared-design", doc: planId, workRequest: request.request,
      ...(plan && { planOffer: true }) });
  } : undefined;
  // An explicit checkout overrides the daemon's lookup of the sender's repository.
  const target = !plan && !legacyPlan && typeof request.about?.repo === "string" ? request.about.repo : null;
  const chooseCheckout = !plan && !legacyPlan && !target;
  const showState = (inboxShowsBrindle === undefined || state !== "submitted") && (!decision || state === "failed" || state === "completed" || (!mine && !status))
    && (!passed || mine || state !== "submitted");
  const showSender = inboxShowsBrindle === undefined || legacyPlan;
  const showVia = shown && !inboxShowsBrindle;
  const canAnswer = actions.includes("accept") && (!passed || mine);
  const canAccept = canAnswer && !rejecting;
  const canDelete = actions.includes("delete");
  const waitingForYou = compact && inboxShowsBrindle === undefined && state === "submitted" && (mine || actions.includes("accept"));
  const open = plan || waitingForYou || request.session ? undefined : onOpen;
  const title = design?.title || request.title || "A work request";
  const checkout = repos.includes(repo) ? repo : repos[0];

  /* The card goes when its access does (useWorkRequest): an answer that lands after that starts and navigates nothing. */
  const generation = useRef(0);
  const fresh = (current: number) => current === generation.current && (!store || (account && chatAccountFresh(store.getState().chat, account)));
  useEffect(() => {
    setBusy(false);
    return () => { generation.current++; };
  }, [client, request.request]);

  const act = (body: { action: "accept" | "reject" | "delete"; reason?: string; repo?: string }) => {
    const current = generation.current;
    if (busy || !fresh(current)) return;
    holdInboxRow?.("acting");
    setBusy(true);
    setError(null);
    setRefusal(undefined);
    const result = account ? client.chatAct(request.request, body, account) : client.chatAct(request.request, body);
    result.then(async (acted) => {
      if (!fresh(current)) return;
      let checkout = body.repo;
      if (acted.session && onStarted && target && body.action === "accept") {
        // A failed lookup must not turn an accepted request into a failed action.
        checkout = await sessionCheckout(client, acted.session).catch(() => undefined);
        if (!fresh(current)) return;
      }
      setQueued(acted.pending ? request : null);
      if (plan && !acted.pending) setAnswer({ before: request, after: acted.request });
      setRejecting(false);
      if (acted.session && checkout) onStarted?.(acted.session, checkout);
      if (plan && acted.request.state === "completed") holdInboxRow?.("completed");
      else if (!acted.session || checkout) holdInboxRow?.("release");
      if (!acted.pending) onDone();
    }, (e: unknown) => {
      if (!fresh(current)) return;
      // The offer may have settled elsewhere meanwhile, so the Inbox places it where the feed now does.
      if (plan) holdInboxRow?.("completed");
      if (plan && body.action === "accept" && e instanceof DaemonError) {
        if (offerStops.has(e.code) || e.code === "forbidden") {
          setRefusal({ before: request, code: e.code, holder: e.holder?.name ?? undefined });
        } else if (e.status === 409 && refreshOffer.has(e.code)) {
          onDone();
        } else if (e.status === 409) {
          const prefix = `${e.code} (HTTP 409)`;
          const reason = e.message.startsWith(prefix) ? e.message.slice(prefix.length).replace(/^: /, "") : e.message;
          setError(reason || "This plan can't be handed over.");
        } else {
          setError(e.message);
        }
      } else {
        setError(e instanceof Error ? e.message : String(e));
      }
    }).finally(() => { if (fresh(current)) setBusy(false); });
  };

  const openSession = async (session: string) => {
    const current = generation.current;
    if (busy || !fresh(current)) return;
    setBusy(true);
    setError(null);
    const root = await sessionCheckout(client, session).catch(() => undefined);
    if (!fresh(current)) return;
    setBusy(false);
    if (root) {
      onStarted?.(session, root);
      holdInboxRow?.("release");
    }
    else setError("Couldn't find the session's checkout on this Mac.");
  };

  const planOutcome = state === "completed" ? `Accepted by ${mine ? "you" : to}${at}. ${mine ? "The plan is yours" : `${to} has the plan`}`
    : state === "rejected" ? `Declined by ${mine ? "you" : to}${at}` : STATES[state];
  const blockedPlan = code === "taken" && holder ? `${holder} has the plan.`
    : code === "claimed" && holder ? `${holder} is building the plan.` : stopped || "You need edit access to accept this plan.";
  const noteAbove = plan && compact;
  const note = !settledPlan && request.text && <blockquote data-remote="request-text" className={noteAbove
    ? "mb-2 whitespace-pre-wrap text-sm leading-[21px] text-ink [overflow-wrap:anywhere]"
    : "whitespace-pre-wrap break-words text-sm text-ink-2"}>{request.text}</blockquote>;
  return <>
    {noteAbove && note}
    <article className={plan ? canAnswer ? "grid gap-2 rounded-md bg-surface-2 px-4 py-3" : "grid gap-[3px]"
      : compact ? `grid gap-[3px]${inboxShowsBrindle === undefined && canAnswer ? " rounded-md bg-surface-2 px-4 py-3" : ""}` : "grid gap-3"} data-testid="work-request" data-kind={plan ? "plan" : "work"} data-request={request.request} data-state={state}>
      <header className="grid gap-[3px]">
        {!plan && !waitingForYou && (showSender || showVia || showState) && (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-ink-3">
            {(showSender || showVia) && <span>
              {showSender && <><b className="font-semibold text-ink-2">{sender}</b> {legacyPlan ? "asks you to take a plan" : "asks for work"}</>}
              {showVia && <span data-via="brindle">{showSender && " · "}via @brindle</span>}
            </span>}
            {showState && <span className={pill} data-request-state={state}>{STATES[state] ?? state}</span>}
          </div>
        )}
        {plan ? <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <h3 className="break-words text-sm font-semibold text-ink">{viewPlan
              ? <button type="button" className="text-left underline decoration-line underline-offset-2" onClick={viewPlan}>{title}</button> : title}</h3>
            {canAnswer && planLine && <p className="text-xs text-ink-3">{planLine}</p>}
          </div>
          {viewPlan && canAnswer && <button type="button" className={`${button} shrink-0 px-2 py-0.5 text-xs`} onClick={viewPlan}>View the plan</button>}
        </div> : (inboxTitle === undefined || (request.title && request.title !== inboxTitle)) && <h3 className="break-words text-sm font-semibold text-ink">{!open && onOpen
          ? <button type="button" className="max-w-full break-words text-left hover:underline" onClick={onOpen}>{title}</button>
          : title}</h3>}
        {target && !canAnswer && inboxShowsBrindle === undefined && <p className="break-all text-xs text-ink-2">Repository: <bdi>{target}</bdi></p>}
      </header>
      {!noteAbove && !stopped && note}
      {plan && canAnswer && design?.lede && <p className="whitespace-pre-wrap break-words text-sm text-ink-2">{design.lede}</p>}
      {plan && !pending && (stopped || noEdit) && <p role="status" className="text-xs text-ink-2" data-state="refused" data-code={code}>
        {blockedPlan}
      </p>}
      {plan && !pending && !stopped && (state !== "submitted" || (!canAnswer && !noEdit)) &&
        <p className="text-xs text-ink-2" data-request-state={state}>{settledPlan ? planOutcome : `Waiting for ${to}`}</p>}
      {!settledPlan && request.open_question && <p className={notice} data-testid="request-open-question">A question is waiting for its sender's answer.</p>}
      {!settledPlan && !compact && !!request.exchange?.length && (
        <ol className="grid gap-1.5" data-testid="request-exchange">
          {request.exchange.map((e, i) => (
            <li key={i} className="text-[13px]" data-exchange={e.type}>
              <b className="font-semibold text-ink-2">{senderName(e.by)}</b> <span className="text-ink-3">{SAID[e.type] ?? e.type}</span>
              {/* The sender's words are theirs, shown as data (as the request's text is). */}
              {e.text && <span className="whitespace-pre-wrap text-ink" data-remote={e.by?.kind === "agent" ? "exchange-text" : undefined}> {e.text}</span>}
            </li>
          ))}
        </ol>
      )}
      {!settledPlan && request.session && <p className="text-xs text-ink-2" data-testid="request-session">{onStarted
        ? <button type="button" className="text-ink underline" disabled={busy} onClick={() => void openSession(request.session!)}>Open the session</button>
        : "A session on this machine works on it."}</p>}
      {pending && <p className={notice} data-state="pending">The server can't be reached; your answer is sent when it can.</p>}
      {!settledPlan && !pending && request.refused_action && !noEdit && !(plan && code && refreshOffer.has(code)) && (
        <p className={alert} role="alert" data-state="refused" data-code={request.refused_code ?? undefined}>
          {plan && request.refused_action === "accept" ? request.refused_detail || "This plan can't be handed over."
            : <>The server refused your {request.refused_action}{request.refused_code ? ` (${request.refused_code})` : ""}: it did not happen.</>}
        </p>
      )}
      {error && !settledPlan && <p className={alert} role="alert">{error}</p>}
      {!waitingForYou && status && state === "submitted" && (
        <p className="flex gap-1 text-xs text-ink-2" data-state="waiting-for"><span aria-hidden="true" className="text-ink-3">↳</span>
          <span>Waiting for {to}, whose session would run the work · it does not expire</span></p>
      )}
      {status && decision && (
        <p className="flex gap-1 text-xs text-ink-2" data-state={decision}><span aria-hidden="true" className="text-ink-3">↳</span>
          <span>{decision === "rejected" ? `Declined by ${to}${at} · @brindle told ${sender}`
            : `Accepted by ${to}${at}${state === "working" ? ` · it starts as a session of theirs · @brindle tells ${sender} how it goes` : ""}`}</span>
        </p>
      )}
      {!plan && decision && mine && <p className="text-xs font-medium text-ink-2" data-field="yours">{decision === "accepted" ? "Accepted" : "Declined"} by you</p>}
      {canAnswer && <p className="mt-2 break-words text-xs text-ink-3">{plan
        ? "Accept makes the plan yours. Nothing starts until you build it."
        : legacyPlan ? "Accepting sends your answer. The plan's owner does not change."
        : <>Accept starts an agent on your Mac, on its own branch{(target || checkout) && <> of <bdi>{target || checkout}</bdi></>}. {!request.allow?.write_files && "It can use local Git and run configured checks, but can’t edit files directly. "}It never pushes or merges.</>}
      </p>}
      {(canAccept || canDelete || open || (!plan && viewPlan)) && (
        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
          {canAccept && (
            <>
              {chooseCheckout && repos.length > 1 && (
                <select className={`${field} max-w-full text-xs!`} aria-label="Checkout to work in" value={checkout} onChange={(e) => setRepo(e.target.value)}>
                  {repos.map((r) => <option key={r} value={r}>{r}</option>)}
                </select>
              )}
              <button type="button" className={`${main} px-[9px] text-xs`} disabled={busy || noEdit || (chooseCheckout && !checkout)}
                onClick={() => act(chooseCheckout ? { action: "accept", repo: checkout } : { action: "accept" })}>Accept</button>
              {actions.includes("reject") && <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy}
                onClick={() => plan ? act({ action: "reject" }) : setRejecting(true)}>{no}</button>}
            </>
          )}
          {!plan && viewPlan && <button type="button" className="ml-1 shrink-0 text-xs text-ink underline underline-offset-2" onClick={viewPlan}>View the plan</button>}
          {/* Its sender's, while it waits (UC-53): the assignee's card then shows it withdrawn. */}
          {canDelete && <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy} data-action="request-delete"
            onClick={() => act({ action: "delete" })}>Withdraw</button>}
          {open && <button type="button" className={`${quiet} px-[9px] text-xs`} onClick={open}>{openLabel}</button>}
          {canAccept && showVia && !waitingForYou && <span className="basis-full text-xs text-ink-3">Only you can accept: your session would run the work.</span>}
        </div>
      )}
      {rejecting && actions.includes("reject") && (!passed || mine) && (
        <div className="grid gap-1 text-[13px] text-ink-2" data-testid="request-reject">
          {why}
          <ReasonForm label={why} placeholder="Your reason goes back to the sender" required max={2000}
            submit={no} field="request-reject-form" action="request-reject-confirm" disabled={busy} busy={busy}
            onSubmit={(reason) => act({ action: "reject", reason })} onCancel={() => setRejecting(false)} />
        </div>
      )}
    </article>
  </>;
}

const noSubscribe = () => () => undefined;

/* Who the request is read for: null while chat is off (signed out, turned off) or has no person yet (the
   daemon's connecting answer, which refuses reads), else the store's account generation with the person
   and organization, so a person arriving through connecting is read for afresh. Outside the app's store
   (a preview) nothing revokes it. */
function useRequestAccess(): string | null {
  const store = useContext(StoreContext);
  return useSyncExternalStore(store ? store.subscribe : noSubscribe, () => {
    if (!store) return "open";
    const account = verifiedChatAccount(store.getState().chat);
    return account && JSON.stringify(account);
  });
}

/* Whether the person is still in the conversation the request was made in (false once the daemon's state
   no longer lists it, with no request event to say so). A request with no conversation has no membership to lose. */
function useInConversation(conv: string | undefined): boolean {
  const store = useContext(StoreContext);
  return useSyncExternalStore(store ? store.subscribe : noSubscribe, () => !store || !conv || store.getState().chat.convs[conv] !== undefined);
}

/* The request read and kept fresh, with this machine's checkouts to start in. What is read belongs to the
   account it was read for: when access goes (the account changes, chat goes off) or a read is refused, the
   request is dropped at once, and an answer to a read begun under an earlier account is never shown. */
export function useWorkRequest(client: DaemonClient, request: string | null | undefined, loadRepos = true) {
  const store = useContext(StoreContext);
  const access = useRequestAccess();
  const [read, setRead] = useState<{ key: string; turn: number; dto: ChatRequestDTO } | null>(null);
  const [repos, setRepos] = useState<string[]>([]);
  const [error, setError] = useState<{ key: string; message: string } | null>(null);
  const [turn, setTurn] = useState(0);
  const key = `${access ?? ""}|${request ?? ""}`;
  useEffect(() => {
    if (!request || access === null) { setRead(null); setError(null); return; }
    const account = store && verifiedChatAccount(store.getState().chat);
    // The store may have advanced between rendering this request and running the effect.
    if (store && (!account || JSON.stringify(account) !== access)) return;
    let live = true;
    const fresh = () => live && (!store || (account && chatAccountFresh(store.getState().chat, account)));
    const result = account ? client.chatRequest(request, account) : client.chatRequest(request);
    result.then(
      (r) => { if (fresh()) { setRead({ key, turn, dto: r }); setError(null); } },
      (e: unknown) => { if (fresh()) { setRead(null); setError({ key, message: e instanceof Error ? e.message : String(e) }); } },
    );
    return () => { live = false; };
  }, [client, request, turn, access, key, store]);
  const member = useInConversation(read?.dto.conv);
  // Out of the conversation: dropped, and an answer still in flight is dropped as it lands (the same check).
  useEffect(() => { if (read && !member) setRead(null); }, [read, member]);
  const got = read?.key === key && member ? read.dto : null;
  const mayBePending = !got || read?.turn !== turn || !!got.pending_decision;
  /* Read again when the daemon says this request changed (the server's `request` person event: its sender
     withdrew it, answered a question, ...), or the bus lost events. A newer read's answer wins: the one
     before it is dropped above. */
  useEffect(() => {
    if (!request) return;
    return client.onBus((e) => {
      const named = e.payload.request;
      // A refused replay emits only a conversation drain. Even the first read can already
      // contain a stale waiting row before we know its conversation or decision.
      const drained = mayBePending && e.payload.what === "pending" && !e.payload.client_id &&
        (!got?.conv || e.payload.conv === got.conv);
      if (e.kind === "resnapshot" || (e.kind === CHAT_CHANGED &&
          (drained || (e.payload.what === "request" && (typeof named !== "string" || named === request))))) {
        setTurn((t) => t + 1);
      }
    });
  }, [client, request, got?.conv, mayBePending]);
  useEffect(() => {
    if (!loadRepos) return;
    let live = true;
    client.repos().then((rs) => { if (live) setRepos(rs.map((r) => r.repo_root)); }, () => undefined);
    return () => { live = false; };
  }, [client, loadRepos]);
  return { request: got, repos, error: error?.key === key ? error.message : null, reload: () => setTurn((t) => t + 1) };
}

/* The card in a message of kind `work_request` (MessageRow): read when shown; its title until then. */
export function WorkRequestCard({ client, request, title, navigate }: { client: DaemonClient; request: string; title: string; navigate(route: Route): void }): ReactElement {
  const got = useWorkRequest(client, request);
  const open = () => navigate({ screen: "chat-request", request });
  return (
    <div className="mt-1" data-kind="work_request">
      {got.request
        ? <WorkRequest compact request={got.request} client={client} repos={got.repos} onDone={got.reload} onOpen={open} navigate={navigate}
            onStarted={(root, repo) => navigate({ screen: "session", root, repo })} />
        : <button type="button" className="max-w-full break-words text-left text-sm font-semibold text-ink hover:underline" onClick={open}>{title || "A work request"}</button>}
    </div>
  );
}

export interface WorkRequestPageProps {
  client: DaemonClient;
  request: string;
  navigate(route: Route): void;
}

export function WorkRequestPage({ client, request, navigate }: WorkRequestPageProps): ReactElement {
  const got = useWorkRequest(client, request);
  return (
    <main className="mx-auto grid w-full max-w-2xl gap-4 p-6" data-testid="work-request-page">
      {got.error && <p className={alert} role="alert">{got.error}</p>}
      {got.request && (
        <WorkRequest request={got.request} client={client} repos={got.repos} onDone={got.reload} navigate={navigate}
          onStarted={(root, repo) => navigate({ screen: "session", root, repo })} />
      )}
    </main>
  );
}
