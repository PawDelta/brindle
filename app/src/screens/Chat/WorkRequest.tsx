/* A work request: the card in a message (`compact`) or its page, with Accept, Reject and the
   exchange (Team chat card a3; docs/design/team-chat/spec.md, section 5.8). The request's text is
   the sender's words, shown as they wrote them and never as the person's: accepting starts a session
   under the restricted preset, whose first message is brindle's own (spec.md 5.12). */

import { formatTime, useTimeFormat } from "../../lib/timeFormat";
import { useContext, useEffect, useRef, useState, useSyncExternalStore, type ReactElement } from "react";
import { DaemonError, type AnalysisDocDetail, type DaemonClient, type SharedDesign } from "../../api/client";
import { CHAT_CHANGED } from "../../api/events";
import { ReasonForm } from "../../components/ReasonForm";
import { button, main, quiet, field, alert, notice, pill } from "../../components/ui";
import { machine } from "../../lib/platform";
import type { Route } from "../../routes";
import type { ChatBy, ChatRequestDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { useStay } from "../../stay";
import { libraryChanged } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import { stageOf } from "../Library/libraryStages";
import { personName, useChatFeature, usePerson } from "./people";
import { datedTime } from "./messageTime";
import { StopRequest } from "./StopRequest";
import { ItemActionLink } from "../Inbox/ItemLinks";

export interface WorkRequestProps {
  request: ChatRequestDTO;
  client: DaemonClient;
  /* null until the checkouts have been read. */
  repos: string[] | null;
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

export const SENT_WHEN_IT_CAN = "The server can't be reached; your answer is sent when it can.";

/* An answer queued offline that the server then refused. A Stop is sent as the assignee's `fail`. */
export const refusedSays = (request: ChatRequestDTO) =>
  `The server refused your ${request.refused_action === "fail" ? "stop" : request.refused_action}${request.refused_code ? ` (${request.refused_code})` : ""}: it did not happen.`;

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
export const CANT_HAND_OVER = "This plan can't be handed over.";

/* Why a plan offer stopped, with who holds the plan where that is known. */
export const stoppedSays = (code: string | null | undefined, holder?: string | null) =>
  code === "taken" && holder ? `${holder} has the plan.` : code === "claimed" && holder ? `${holder} is building the plan.`
    : (code && offerStops.get(code)) || "You need edit access to accept this plan.";

/* The code that stopped a plan offer for this person, if one did: of the accept just refused on this row,
   else of the one the row was read back with. "forbidden" leaves the offer to be declined. */
export function offerStop(request: ChatRequestDTO, refused?: { code: string } | null): string | null {
  const code = refused?.code ?? (request.refused_action === "accept" ? request.refused_code : null);
  return code && (offerStops.has(code) || code === "forbidden") ? code : null;
}

/* A queued accept refused only because the offer had moved on: what is read back says where it stands. */
export const readAgain = (request: ChatRequestDTO) => request.refused_action === "accept" && refreshOffer.has(request.refused_code ?? "");

/* The accept of a plan offer was refused: the offer is over for this person, it changed and is to be read
   again, or the server's reason is shown. */
export function offerRefusal(e: DaemonError): "reload" | { code: string; holder?: string } | { error: string } {
  // A plan that isn't there for this person, whatever the server calls it (a queued accept is told the same).
  if (e.status === 404) return { code: "not_found" };
  if (offerStops.has(e.code) || e.code === "forbidden") return { code: e.code, holder: e.holder?.name ?? undefined };
  if (e.status !== 409) return { error: e.message };
  if (refreshOffer.has(e.code)) return "reload";
  const prefix = `${e.code} (HTTP 409)`;
  const reason = e.message.startsWith(prefix) ? e.message.slice(prefix.length).replace(/^: /, "") : e.message;
  return { error: reason || CANT_HAND_OVER };
}

async function sessionCheckout(client: DaemonClient, session: string): Promise<string | undefined> {
  // The daemon may have learned about a checkout since the card was opened.
  const repos = await client.repos();
  const lists = await Promise.allSettled(repos.map(({ repo_root }) => client.sessions(repo_root)));
  const index = lists.findIndex((list) => list.status === "fulfilled" && list.value.some((row) => row.id === session));
  return repos[index]?.repo_root;
}

export function WorkRequest({ request, client, repos: loaded, onDone, compact = false, inboxShowsBrindle, inboxTitle, holdInboxRow, navigate, onOpen, openLabel = "Open", onStarted }: WorkRequestProps): ReactElement {
  useTimeFormat();
  const repos = loaded ?? [];
  const store = useContext(StoreContext);
  const stay = useStay();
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
  const inboxPlan = plan && inboxTitle !== undefined;
  const answered = answer?.before === request ? answer.after : request;
  const code = offerStop(answered, refusal?.before === request ? refusal : null);
  const stopped = plan && answered.state === "submitted" && !!code && code !== "forbidden";
  const state = stopped ? "unavailable" : answered.state ?? "submitted";
  const settledPlan = plan && state !== "submitted";
  // A queued Stop is of a request already being worked on.
  const pending = queued === request || (state === "submitted" && !!request.pending_decision);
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
  const sender = (shown || (!request.from?.name && !request.from?.handle && request.from?.kind !== "agent"))
    && personName(from) || senderName(request.from);
  const decision = state === "rejected" ? "rejected" : ["accepted", "working", "completed", "failed"].includes(state) ? "accepted" : null;
  const decidedAt = decision && answered.exchange?.find((e) => e.type === decision)?.at;
  const at = decidedAt ? ` at ${formatTime(new Date(decidedAt * 1000), { hour: "numeric", minute: "2-digit" })}` : "";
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
  const planLine = [stage, design && (!inboxPlan || design.split.length > 0) && `${design.split.length} ${design.split.length === 1 ? "step" : "steps"}`,
    ownership ? owner ? owner.id === me ? "yours" : `with ${owner.name || ownerName || "a teammate"}` : "nobody has it" : null].filter(Boolean).join(", ");
  const viewPlan = planId && navigate ? () => {
    if (fresh(generation.current)) navigate({ screen: "shared-design", doc: planId, workRequest: request.request,
      ...(plan && { planOffer: true }) });
  } : undefined;
  // An explicit checkout overrides the daemon's lookup of the sender's repository.
  const target = !plan && !legacyPlan && typeof request.about?.repo === "string" ? request.about.repo : null;
  // Parts of a plan change hands on the Library: the accept starts no session of its own to place.
  const part = request.offer === "part" && !request.via;
  const chooseCheckout = !plan && !part && !legacyPlan && !target;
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

  const act = (body: { action: "accept" | "reject" | "delete" | "stop"; expect?: "working"; reason?: string; repo?: string }) => {
    const current = generation.current;
    if (busy) return;
    if (!fresh(current)) return setError("The Team chat account changed.");
    const here = stay();
    holdInboxRow?.("acting");
    setBusy(true);
    setError(null);
    setRefusal(undefined);
    const result = account ? client.chatAct(request.request, body, account) : client.chatAct(request.request, body);
    result.then(async (acted) => {
      // The plan may have a new owner: the board and the plan read it again.
      if ((plan || part) && body.action === "accept") libraryChanged();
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
      if (acted.session && checkout && here()) onStarted?.(acted.session, checkout);
      if (plan && acted.request.state === "completed") holdInboxRow?.("completed");
      else if (!acted.session || checkout) holdInboxRow?.("release");
      if (!acted.pending) onDone();
    }, (e: unknown) => {
      if (!fresh(current)) return;
      // The offer may have settled elsewhere meanwhile, so the Inbox places it where the feed now does.
      if (plan) holdInboxRow?.("completed");
      if (plan && body.action === "accept" && e instanceof DaemonError) {
        const refused = offerRefusal(e);
        if (refused === "reload") onDone();
        else if ("code" in refused) setRefusal({ before: request, ...refused });
        else setError(refused.error);
      } else {
        setError(e instanceof Error ? e.message : String(e));
      }
    }).finally(() => { if (fresh(current)) setBusy(false); });
  };

  const openSession = async (session: string) => {
    const current = generation.current;
    if (busy || !fresh(current)) return;
    const here = stay();
    setBusy(true);
    setError(null);
    const root = await sessionCheckout(client, session).catch(() => undefined);
    if (!fresh(current)) return;
    setBusy(false);
    if (root) {
      if (here()) onStarted?.(session, root);
      holdInboxRow?.("release");
    }
    else setError(`Couldn't find the session's checkout on this ${machine()}.`);
  };

  const planOutcome = state === "completed" ? `Accepted by ${mine ? "you" : to}${at}. ${mine ? "The plan is yours" : `${to} has the plan`}`
    : state === "rejected" ? `Declined by ${mine ? "you" : to}${at}` : STATES[state];
  const noteAbove = plan && compact && !inboxPlan;
  const note = !settledPlan && request.text && <blockquote data-remote="request-text" className={noteAbove
    ? "mb-2 whitespace-pre-wrap text-sm leading-[21px] text-ink [overflow-wrap:anywhere]"
    : "whitespace-pre-wrap break-words text-sm text-ink-2"}>{request.text}</blockquote>;
  const spacing = plan && canAnswer ? "gap-2" : plan || compact ? "gap-[3px]" : "gap-3";
  const inset = canAnswer && (plan ? !inboxPlan : compact && inboxShowsBrindle === undefined);
  return <>
    {noteAbove && note}
    <article className={`grid ${spacing}${inset ? " rounded-md bg-surface-2 px-4 py-3" : ""}`} data-testid="work-request" data-kind={plan ? "plan" : "work"} data-request={request.request} data-state={state}>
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
        {inboxPlan ? <>
          {viewPlan && <div className="iq-links"><ItemActionLink label="View the plan" onOpen={viewPlan} /></div>}
          {canAnswer && planLine && <p className="text-xs text-ink-3">{planLine}</p>}
        </> : plan ? <div className="flex items-start justify-between gap-2">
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
        {stoppedSays(code, holder)}
      </p>}
      {plan && !pending && !stopped && (state !== "submitted" || (!canAnswer && !noEdit)) &&
        <p className="text-xs text-ink-2" data-request-state={state}>{settledPlan ? planOutcome : `Waiting for ${to}`}</p>}
      {!settledPlan && request.open_question && <p className={notice} data-testid="request-open-question">A question is waiting for its sender's answer.</p>}
      {!plan && !compact && mine && request.from?.kind === "agent" && <AgentRequest request={request} state={state} sender={sender} session={!legacyPlan} />}
      {!settledPlan && !compact && !!request.exchange?.length && (
        <ol className="grid gap-1.5" data-testid="request-exchange">
          {request.exchange.map((e, i) => (
            <li key={i} className="text-[13px]" data-exchange={e.type}>
              <time className="font-mono text-[11px] text-ink-3">{clock(e.at)}</time>{" "}
              <b className="font-semibold text-ink-2">{senderName(e.by)}</b> <span className="text-ink-3">{SAID[e.type] ?? e.type}</span>
              {/* The sender's words are theirs, shown as data (as the request's text is). */}
              {e.text && <span className="whitespace-pre-wrap text-ink" data-remote={e.by?.kind === "agent" ? "exchange-text" : undefined}> {e.text}</span>}
            </li>
          ))}
        </ol>
      )}
      {!settledPlan && request.session && (onStarted || state === "working") && <p className="text-xs text-ink-2" data-testid="request-session">{onStarted
        ? <button type="button" className="text-ink underline" disabled={busy} onClick={() => void openSession(request.session!)}>Open the session</button>
        : "A session on this machine works on it."}</p>}
      {pending && <p className={notice} data-state="pending">{SENT_WHEN_IT_CAN}</p>}
      {!settledPlan && !pending && request.refused_action && !noEdit
        && !(plan && readAgain(answered)) && (
        <p className={alert} role="alert" data-state="refused" data-code={request.refused_code ?? undefined}>
          {plan && request.refused_action === "accept" ? request.refused_detail || CANT_HAND_OVER : refusedSays(request)}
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
        : part ? "Accept makes this part of the plan yours."
        : legacyPlan ? "Accepting sends your answer. The plan's owner does not change."
        : <>Accept starts an agent on your {machine()}, on its own branch{(target || checkout) && <> of <bdi>{target || checkout}</bdi></>}. {!request.allow?.write_files && "It can use local Git and run configured checks, but can’t edit files directly. "}It never pushes or merges.</>}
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
              {/* A plan offer, or one @brindle passed on, is declined in one click. */}
              {actions.includes("reject") && <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy}
                onClick={() => plan || passed ? act({ action: "reject" }) : setRejecting(true)}>{no}</button>}
            </>
          )}
          {!plan && viewPlan && <button type="button" className="ml-1 shrink-0 text-xs text-ink underline underline-offset-2" onClick={viewPlan}>View the plan</button>}
          {/* Its sender's, while it waits (UC-53): the assignee's card then shows it withdrawn. */}
          {canDelete && <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy} data-action="request-delete"
            onClick={() => act({ action: "delete" })}>Withdraw</button>}
          {open && <button type="button" className={`${quiet} px-[9px] text-xs`} onClick={open}>{openLabel}</button>}
          {canAccept && chooseCheckout && loaded?.length === 0 && <span className="text-xs text-ink-3" data-testid="request-no-checkout">Open a project to accept this.</span>}
          {canAccept && showVia && !waitingForYou &&<span className="basis-full text-xs text-ink-3">Only you can accept: your session would run the work.</span>}
        </div>
      )}
      {actions.includes("stop") && (
        <StopRequest label="Stop this session" sender={sender} busy={busy}
          onStop={() => act({ action: "stop", expect: "working" })} />
      )}
      {rejecting && actions.includes("reject") && (!passed || mine) && (
        <div className="grid gap-1 text-[13px] text-ink-2" data-testid="request-reject">
          {why}
          <ReasonForm label={why} placeholder="Your reason goes back to the sender" required={request.from?.kind !== "agent"} max={280}
            submit={no} field="request-reject-form" action="request-reject-confirm" disabled={busy} busy={busy}
            onSubmit={(reason) => act({ action: "reject", reason })} onCancel={() => setRejecting(false)} />
        </div>
      )}
    </article>
  </>;
}

const clock = (at?: number) => (at ? datedTime(new Date(at * 1000), true) : "–");

/* An outside agent's request, to the person it asks: what the session it would start is allowed (the
   restricted preset, permissions.restricted_decision: nothing is said here that it doesn't enforce), how long
   it has waited, and where it stands once answered. Without a `session` (an old plan request, whose answer
   starts none) there are no limits to list and no work to follow. */
function AgentRequest({ request, state, sender, session }: { request: ChatRequestDTO; state: string; sender: string; session: boolean }) {
  useTimeFormat();
  const write = !!request.allow?.write_files;
  const repo = request.about?.repo;
  const restricted = session && (!request.preset || request.preset === "restricted") && ["submitted", "accepted", "working"].includes(state);
  const allowed = [
    `Start one session${typeof repo === "string" ? ` in ${repo}` : ""}, on its own branch`,
    write ? "Read, write and git add files in its own worktree" : "Read files in its own worktree",
    write ? "Commit and run the configured checks, asking you each time" : "Commit with local Git and run the configured checks",
    `Send questions, answers and its result back to ${sender} without asking you`,
  ];
  const refused = [
    ...(write ? [] : ["No editing files directly"]),
    "No reading or writing outside its worktree",
    "No push and no merge",
    "No deploy and no installing packages",
    "No network fetch",
    "No reading SSH, AWS or GnuPG keys, or .env files",
    "No MCP tools but brindle’s own for reading and for reporting on this request",
  ];
  const at = (type: string) => [...request.exchange ?? []].reverse().find((e) => e.type === type)?.at;
  const over = state === "completed" || state === "failed";
  const steps: [string, number | undefined, "did" | "now" | "next"][] = [[`Submitted by ${sender}`, request.created_at, "did"]];
  if (state === "rejected") steps.push(["Declined by you", at("rejected"), "now"]);
  else if (state === "canceled") steps.push(["Withdrawn", at("deleted"), "now"]);
  else steps.push(["Accepted by you", at("accepted"), state === "accepted" ? "now" : "did"],
    ["Working", state === "accepted" ? undefined : at("accepted"), state === "working" ? "now" : over ? "did" : "next"],
    [state === "failed" ? "Failed" : "Finished", over ? at("summary") : undefined, over ? "now" : "next"]);
  return <>
    {restricted && <section className="grid gap-1 text-[13px] text-ink-2" data-testid="request-allowed">
      <h4 className="text-xs font-semibold text-ink">Allowed to do</h4>
      <p className="text-xs text-ink-3">Restricted permissions. The work runs as a session of yours with these limits.</p>
      <ul>
        {allowed.map((line) => <li key={line} data-allowed="yes"><span aria-hidden="true" className="mr-1.5 text-pass">✓</span>{line}</li>)}
        {refused.map((line) => <li key={line} data-allowed="no"><span aria-hidden="true" className="mr-1.5 text-fail">✕</span>{line}</li>)}
      </ul>
      <p className="text-xs text-ink-3">Some actions are refused outright; the rest come to you one at a time. Your own deny rules still apply.</p>
    </section>}
    {state === "submitted" && !!request.created_at && <p className="text-xs text-ink-2" data-testid="request-since">
      <b className="font-semibold text-ink">Waiting since</b> <time dateTime={new Date(request.created_at * 1000).toISOString()}>{clock(request.created_at)}</time>
      {" "}· it does not expire. It stays here until you accept or decline it, or {sender} withdraws it.
    </p>}
    {session && ["accepted", "working", "completed", "failed", "rejected", "canceled"].includes(state) && <section className="grid gap-1 text-[13px] text-ink-2" data-testid="request-steps">
      <h4 className="text-xs font-semibold text-ink">Status · {STATES[state] ?? state}</h4>
      <ol>
        {steps.map(([label, when, step]) => <li key={label} data-step={step} className={step === "next" ? "text-ink-3" : step === "now" ? "font-medium text-ink" : ""}>
          <time className="mr-2 inline-block min-w-12 font-mono text-[11px] text-ink-3">{clock(when)}</time>{label}
        </li>)}
      </ol>
    </section>}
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
  const [repos, setRepos] = useState<string[] | null>(null);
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
      (e: unknown) => {
        if (!fresh()) return;
        // Offline, what was read stays (a queued Stop says so on it); any refusal drops it.
        if (!(e instanceof DaemonError && (e.code === "library_offline" || e.code === "library_slow"))) setRead(null);
        setError({ key, message: e instanceof Error ? e.message : String(e) });
      },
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
    // An empty answer holds only for the load that read it (an Inbox row reopened looks again).
    setRepos((seen) => (seen?.length ? seen : null));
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
