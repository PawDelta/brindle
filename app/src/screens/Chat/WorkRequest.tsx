/* A work request: the card in a message (`compact`) or its page, with Accept, Reject and the
   exchange (Team chat card a3; docs/design/team-chat/spec.md, section 5.8). The request's text is
   the sender's words, shown as they wrote them and never as the person's: accepting starts a session
   under the restricted preset, whose first message is brindle's own (spec.md 5.12). */

import { useEffect, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { main, quiet, field, alert, notice } from "../../components/ui";
import type { Route } from "../../routes";
import type { ChatBy, ChatRequestDTO } from "../../store/chat";

export interface WorkRequestProps {
  request: ChatRequestDTO;
  client: DaemonClient;
  repos: string[];
  onDone(): void;
  compact?: boolean;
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

export function WorkRequest({ request, client, repos, onDone, compact = false, onStarted }: WorkRequestProps): ReactElement {
  const [repo, setRepo] = useState(repos[0] ?? "");
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  useEffect(() => { if (!repo && repos[0]) setRepo(repos[0]); }, [repos, repo]);
  const state = request.state ?? "submitted";
  const actions = request.actions ?? [];

  const act = (body: { action: "accept" | "reject"; reason?: string; repo?: string }) => {
    setBusy(true);
    setError(null);
    client.chatAct(request.request, body).then((acted) => {
      setPending(!!acted.pending);
      if (acted.session && body.repo) onStarted?.(acted.session, body.repo);
      if (!acted.pending) onDone();
    }, (e: unknown) => setError(e instanceof Error ? e.message : String(e))).finally(() => setBusy(false));
  };

  return (
    <article className={compact ? "grid gap-2" : "grid gap-3"} data-testid="work-request" data-request={request.request} data-state={state}>
      <header className="grid gap-0.5">
        <div className="text-xs text-ink-3"><b className="font-semibold text-ink-2">{senderName(request.from)}</b> asks for work · <span data-request-state={state}>{STATES[state] ?? state}</span></div>
        <h3 className="text-[15px] font-semibold text-ink">{request.title || "A work request"}</h3>
      </header>
      {request.text && (
        <blockquote className="whitespace-pre-wrap border-l-2 border-line pl-3 text-[13.5px] text-ink-2" data-remote="request-text">{request.text}</blockquote>
      )}
      {!compact && (
        <p className="text-xs text-ink-3">
          Accepting starts a session under the restricted preset: its own worktree, local git and tests{request.allow?.write_files ? ", and writing files there" : ""}. It never pushes, merges, deploys, installs or fetches from the network; anything else asks you once.
        </p>
      )}
      {!compact && !!request.exchange?.length && (
        <ol className="grid gap-1.5" data-testid="request-exchange">
          {request.exchange.map((e, i) => (
            <li key={i} className="text-[13px]" data-exchange={e.type}>
              <b className="font-semibold text-ink-2">{senderName(e.by)}</b> <span className="text-ink-3">{e.type}</span>
              {e.text && <span className="whitespace-pre-wrap text-ink"> {e.text}</span>}
            </li>
          ))}
        </ol>
      )}
      {request.session && <p className={notice} data-testid="request-session">A session on this machine works on it.</p>}
      {pending && <p className={notice} data-state="pending">The server can't be reached; your answer is sent when it can.</p>}
      {error && <p className={alert} role="alert">{error}</p>}
      {actions.includes("accept") && !rejecting && (
        <div className="flex flex-wrap items-center gap-2">
          {repos.length > 1 && (
            <select className={field} aria-label="Checkout to work in" value={repo} onChange={(e) => setRepo(e.target.value)}>
              {repos.map((r) => <option key={r} value={r}>{r}</option>)}
            </select>
          )}
          <button type="button" className={main} disabled={busy || !repo} onClick={() => act({ action: "accept", repo })}>Accept</button>
          {actions.includes("reject") && <button type="button" className={quiet} disabled={busy} onClick={() => setRejecting(true)}>Reject</button>}
        </div>
      )}
      {rejecting && (
        <form className="grid gap-2" onSubmit={(e) => { e.preventDefault(); if (reason.trim()) act({ action: "reject", reason: reason.trim() }); }}>
          <label className="grid gap-1 text-[13px] text-ink-2">Why are you rejecting it?
            <input className={field} value={reason} maxLength={2000} autoFocus onChange={(e) => setReason(e.target.value)} />
          </label>
          <div className="flex gap-2">
            <button type="submit" className={main} disabled={busy || !reason.trim()}>Reject</button>
            <button type="button" className={quiet} onClick={() => setRejecting(false)}>Cancel</button>
          </div>
        </form>
      )}
    </article>
  );
}

/* The request read and kept fresh, with this machine's checkouts to start in. */
export function useWorkRequest(client: DaemonClient, request: string | null | undefined) {
  const [got, setGot] = useState<ChatRequestDTO | null>(null);
  const [repos, setRepos] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [turn, setTurn] = useState(0);
  useEffect(() => {
    if (!request) return;
    let live = true;
    client.chatRequest(request).then((r) => { if (live) setGot(r); }, (e: unknown) => { if (live) setError(e instanceof Error ? e.message : String(e)); });
    return () => { live = false; };
  }, [client, request, turn]);
  useEffect(() => {
    let live = true;
    client.repos().then((rs) => { if (live) setRepos(rs.map((r) => r.repo_root)); }, () => undefined);
    return () => { live = false; };
  }, [client]);
  return { request: got, repos, error, reload: () => setTurn((t) => t + 1) };
}

/* The card in a message of kind `work_request` (MessageRow): read when shown; its title until then. */
export function WorkRequestCard({ client, request, title, navigate }: { client: DaemonClient; request: string; title: string; navigate(route: Route): void }): ReactElement {
  const got = useWorkRequest(client, request);
  return (
    <div className="mt-1 rounded-md border border-line p-3" data-kind="work_request">
      {got.request
        ? <WorkRequest compact request={got.request} client={client} repos={got.repos} onDone={got.reload}
            onStarted={(root, repo) => navigate({ screen: "session", root, repo })} />
        : <p className="text-[14px] text-ink">{title}</p>}
      <button type="button" className={`${quiet} mt-1 px-1.5 py-0.5 text-xs`} onClick={() => navigate({ screen: "chat-request", request })}>Open</button>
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
        <WorkRequest request={got.request} client={client} repos={got.repos} onDone={got.reload}
          onStarted={(root, repo) => navigate({ screen: "session", root, repo })} />
      )}
    </main>
  );
}
