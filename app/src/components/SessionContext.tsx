/* The selected session's short goal and progress, above its milestones
   and the Sessions tree (card B in calm.html). GoalPanel
   compact carries the PR step: at Ready for PR its
   Review & open PR opens the session's sheet, at PR open it links to the
   PR, and at Done its Close session closes the session and moves on. There
   is no separate PR entry, so a Done goal never sits beside a
   PR banner. Nothing here about what waits
   on the person either: that is the Inbox's (the entry at the sidebar's
   top, the page in the main area). */

import { useContext, type CSSProperties } from "react";
import type { DaemonClient } from "../api/client";
import { DaemonContext } from "../api/context";
import { DaemonError } from "../api/errors";
import { chatChanged } from "../api/events";
import type { OpenUrl } from "../api/open";
import type { ChatSessionDTO } from "../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../store/chatAccount";
import type { Route, SessionRef } from "../routes";
import type { AppStore } from "../store/store";
import { useGoal } from "../screens/Session/GoalPanel";
import { useSessionDiff } from "../screens/Session/review";
import { GoalPanel, SessionGoal } from "../screens/Session/GoalPanel";
import { pausedNow } from "../store/overview";
import { useCloseSession, useSessions } from "../store/sessions";
import { useAppState, useStore } from "../store/useStore";
import { useEffect, useRef, useState } from "react";

export interface SessionContextProps {
  /* The session whose context shows; null when none is selected. */
  session: SessionRef | null;
  route: Route;
  navigate(route: Route): void;
  /* Fetch the snapshot and inbox again (Sync.refresh). */
  refresh: () => Promise<void>;
  /* Opens the session's PR page in the system browser. */
  openUrl?: OpenUrl;
  style?: CSSProperties;
}

export function SessionContext({ session, route, navigate, openUrl, style }: SessionContextProps) {
  // No engine (a plain browser tab), or nothing selected: a quiet pane, and nothing asked for.
  const client = useContext(DaemonContext);
  if (!session || !client) {
    return (
      <section className="flex min-h-0 flex-col overflow-auto px-s1 text-xs text-ink-3" aria-label="Session context" data-testid="session-context" style={style}>
        <p className="py-1">{client ? "Pick a session below to see its goal and where it stands." : "No engine to show a session from."}</p>
      </section>
    );
  }
  return <Context key={session.root} client={client} session={session} route={route} navigate={navigate} openUrl={openUrl} style={style} />;
}

function Context({ client, session, route, navigate, openUrl, style }: Pick<SessionContextProps, "route" | "navigate" | "openUrl" | "style"> & { client: DaemonClient; session: SessionRef }) {
  const store = useStore();
  const feed = useSessions();
  const { root, repo } = session;
  const row = feed.find(root);
  const goal = useGoal(client, repo, root, store);
  // Paused as the session bar and the sidebar row read it: the row, or the snapshot's root.
  const rootAgent = useAppState((s) => s.workspaces.flatMap((ws) => ws.agents ?? []).find((a) => a.id === root) ?? null);
  const paused = row ? pausedNow(row, rootAgent) : false;
  const closeSession = useCloseSession(navigate);
  // The session route needs the bootstrapped account, even for a session that is never offered.
  const chatAccount = verifiedChatAccount(useAppState((s) => s.chat));
  const [renaming, setRenaming] = useState(false);
  const [renameError, setRenameError] = useState<string | null>(null);
  const saving = useRef(false);
  // A refused rename keeps the editor and what was typed, and says why.
  const commit = (name: string) => {
    if (saving.current) return;
    if (name.trim() === (row?.name ?? "")) {
      setRenaming(false);
      return;
    }
    saving.current = true;
    feed
      .rename(root, name)
      .then(
        () => {
          setRenaming(false);
          setRenameError(null);
        },
        (err: unknown) => setRenameError(`Couldn't rename: ${err instanceof Error ? err.message : String(err)}`),
      )
      .finally(() => {
        saving.current = false;
      });
  };

  const here = route.screen === "session" && route.root === root;
  const heading = row?.name || goal?.summary || row?.goal || goal?.goal;
  return (
    <section className="side-context flex min-h-0 min-w-0 flex-col overflow-hidden" aria-label="Session context" data-testid="session-context" style={style}>
      <GoalPanel
        client={client}
        repo={repo}
        root={root}
        store={store}
        paused={paused}
        compact
        loadingTitle={row?.name || row?.goal}
        request={row?.request}
        title={(onOpen) => (
          <div className="flex min-w-0 flex-1 items-center gap-1">
            {renaming ? (
              <input
                autoFocus
                aria-label="Session name"
                className="min-w-0 w-full rounded border border-line bg-surface px-1 text-[12.5px] font-semibold text-ink"
                defaultValue={row?.name ?? ""}
                placeholder={row?.goal || goal?.goal || "Name this session"}
                onFocus={(e) => e.currentTarget.select()}
                onKeyDown={(e) => {
                  if (e.key === "Enter") commit(e.currentTarget.value);
                  if (e.key === "Escape") {
                    setRenaming(false);
                    setRenameError(null);
                  }
                }}
                onBlur={(e) => commit(e.currentTarget.value)}
              />
            ) : (
              <>
                <SessionGoal key={`${repo}:${root}:${row?.request}`} text={row?.request || goal?.goal || row?.goal} title={row?.name || goal?.goal || row?.goal || undefined} className={`w-full ${row?.name ? "block truncate" : "line-clamp-2 break-words"} text-left text-[13px] font-medium ${here ? "text-ink" : "text-ink/90 hover:text-ink"}`} onOpen={onOpen}>
                  {heading || <span className="italic text-ink-3">No goal set</span>}
                </SessionGoal>
                <button type="button" className="shrink-0 text-[11px] text-ink-3 hover:text-ink" aria-label="Rename session" title="Rename session" onClick={() => setRenaming(true)}>
                  ✎
                </button>
              </>
            )}
          </div>
        )}
        onReview={() => navigate({ screen: "session", root, repo, agent: root, sheet: { kind: "review" } })}
        openUrl={openUrl}
        onCloseSession={closeSession && (() => closeSession(root))}
        onOpenDocs={() => navigate({ screen: "knowledge", view: "docs", session: root, from: { root, repo } })}
      />
      {renameError && (
        <p role="alert" className="shrink-0 text-[11px] text-sap">
          {renameError}
        </p>
      )}
      {chatAccount && <ChatTag key={JSON.stringify([root, chatAccount])} client={client} root={root} account={chatAccount} />}
      {sidebarChanges.shown && (
        <ChangesRow
          client={client}
          root={root}
          store={store}
          open={here && route.screen === "session" && route.sheet?.kind === "changes"}
          onOpen={(open) => navigate({ screen: "session", root, repo, agent: here && route.screen === "session" ? route.agent : undefined, sheet: open ? { kind: "changes" } : undefined })}
        />
      )}
    </section>
  );
}

/* Hidden for now: the row, its sheet and its tests stay, below the milestones;
   set `shown` to bring it back. */
export const sidebarChanges = { shown: false };

/* The session's changes against its PR base, in one line: the files and lines,
   coloured. Clicking it puts the diff in the chat's place, and again (or ← Chat)
   takes it away. */
function ChangesRow({ client, root, store, open, onOpen }: { client: DaemonClient; root: string; store: AppStore; open: boolean; onOpen(open: boolean): void }) {
  const { diff, files } = useSessionDiff(client, root, store);
  const added = files.reduce((n, f) => n + f.added, 0);
  const removed = files.reduce((n, f) => n + f.removed, 0);
  return (
    <div className="mx-s1 flex items-center gap-1">
      <button
        type="button"
        aria-pressed={open}
        className="flex min-w-0 flex-1 items-baseline gap-s1 rounded-md px-s1 py-1 text-left text-[13px] hover:bg-surface-2 aria-pressed:bg-surface-2"
        onClick={() => onOpen(!open)}
        data-testid="changes-row"
      >
        <span className="font-medium text-ink">Changes</span>
        {!diff ? (
          <span className="text-xs text-ink-3">…</span>
        ) : files.length === 0 ? (
          <span className="text-xs text-ink-3">none yet</span>
        ) : (
          <span className="truncate font-mono text-xs" data-testid="changes-count">
            <span className="text-ink-3">
              {files.length} {files.length === 1 ? "file" : "files"}
            </span>{" "}
            <span className="text-pass">+{added}</span> <span className="text-sap">−{removed}</span>
          </span>
        )}
        <span className="flex-1" />
        <span className="text-ink-3" aria-hidden>
          {open ? "‹" : "›"}
        </span>
      </button>
    </div>
  );
}

const TAG = /^[a-z0-9][a-z0-9-]{0,15}$/;

/* What the daemon holds of the person's privacy for a session: the stored switch, apart from whether the
   session is offered to the team now, and the delete of its uploaded log that a private session owes. */
function heldShare(got: ChatSessionDTO) {
  return typeof got.private === "boolean" ? { private: got.private, offered: !!got.offered, logDelete: got.log_delete ?? null } : null;
}

/* Team chat (s3, UC-30): the session's chat tag, renamed inline. Teammates address the session as
   "@<handle>.<tag>"; messages that used the old tag keep it. A tag another live session of the person's
   holds is refused with one that is free, offered in place. The daemon answers with the tag it keeps. */
function ChatTag({ client, root, account }: { client: DaemonClient; root: string; account: ChatAccount }) {
  const store = useStore();
  const fresh = () => chatAccountFresh(store.getState().chat, account);
  const [tag, setTag] = useState<string | null>(null);
  // The person's stored private switch, whether the session is offered to the team now, and the log delete
  // it owes, as the daemon holds them; null until read.
  const [share, setShare] = useState<{ private: boolean; offered: boolean; logDelete: "waiting" | "unconfirmed" | null } | null>(null);
  const [privState, setPrivState] = useState<{ kind: "idle" | "busy" | "error"; text?: string }>({ kind: "idle" });
  // The tag the server keeps for this session, read again when the daemon says the session changed (a
  // session not yet offered to the team has none). A rename makes any read still out stale.
  const reads = useRef(0);
  useEffect(() => {
    let current = true;
    const read = () => {
      if (!current || !fresh()) return;
      const mine = ++reads.current;
      client.chatSession(root, account).then((got) => {
        if (!current || mine !== reads.current || !fresh()) return;
        if (got.tag) setTag(got.tag);
        const held = heldShare(got);
        if (held) setShare(held);
      }, () => {});
    };
    read();
    const stop = client.onBus((e) => {
      const changed = chatChanged(e);
      if (e.kind === "resnapshot" || (changed?.what === "session" && changed.session === root)) read();
    });
    return () => { current = false; stop(); };
  }, [client, root]);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ text: string; suggest?: string } | null>(null);
  const save = (want: string) => {
    const next = want.trim().toLowerCase();
    if (busy || !fresh()) return;
    if (!next || next === tag) {
      setEditing(false);
      setError(null);
      return;
    }
    if (!TAG.test(next)) {
      setError({ text: "A tag is up to 16 lowercase letters, digits and hyphens." });
      return;
    }
    setBusy(true);
    client.chatSessionTag(root, next, account).then((got) => {
      if (!fresh()) return;
      reads.current++;
      setTag(got.tag ?? next);
      setEditing(false);
      setError(null);
    }, (e: unknown) => {
      if (!fresh()) return;
      const taken = e instanceof DaemonError && e.code === "tag_taken";
      setError({ text: taken ? `Another of your sessions is ${next}.` : `Couldn't rename the tag: ${e instanceof Error ? e.message : String(e)}`,
        ...(taken && e.suggest ? { suggest: e.suggest } : {}) });
    }).finally(() => { if (fresh()) setBusy(false); });
  };
  // Private stops the session's status and log at once and has the daemon delete what was uploaded. The
  // daemon keeps the switch before it asks the server to delete, so a refusal is read again: what it holds
  // is what shows, and a delete that waits on the server (offline) is told apart from a switch that failed.
  const switchPrivate = (want: boolean) => {
    if (privState.kind === "busy" || !fresh()) return;
    setPrivState({ kind: "busy" });
    reads.current++;
    client.chatSessionPrivate(root, want, account).then((got) => {
      if (!fresh()) return;
      reads.current++;
      const held = heldShare(got);
      if (held) setShare(held);
      setPrivState({ kind: "idle" });
    }, async (e: unknown) => {
      if (!fresh()) return;
      // A partial delete can leave the switch applied. Never read another account's switch after a mismatch.
      const held = e instanceof DaemonError && e.code === "account_changed" ? null
        : await client.chatSession(root, account).then(heldShare, () => null);
      if (!fresh()) return;
      reads.current++;
      if (held) setShare(held);
      // Not an error when the daemon did keep the switch asked for: the delete's state says the rest.
      setPrivState(held && held.private === want ? { kind: "idle" }
        : { kind: "error", text: `Couldn't switch ${want ? "private" : "back"}: ${e instanceof Error ? e.message : String(e)}` });
    });
  };
  const logDelete = share?.private ? share.logDelete : null;
  const privControl = share && (
    <div className="mx-s1 flex shrink-0 flex-wrap items-center gap-1 px-s1 text-[11.5px] text-ink-3" data-testid="chat-private"
      data-state={privState.kind === "idle" && logDelete ? `delete-${logDelete}` : privState.kind} data-offered={share.offered}
      title="A private session shares no status or log with teammates, and what it uploaded is deleted.">
      <button type="button" role="switch" aria-checked={share.private} aria-label="Keep this session private" disabled={privState.kind === "busy"}
        className="rounded border border-line px-1 text-ink-2 hover:text-ink aria-checked:bg-surface-2" onClick={() => switchPrivate(!share.private)}>
        {share.private ? "Private ✓" : "Private"}
      </button>
      <span data-testid="chat-offer">{share.offered ? "Shared with the team" : "Not shared with the team"}</span>
      {logDelete === "waiting" && (
        <span role="status">The uploaded log is deleted as soon as the server answers.</span>
      )}
      {logDelete === "unconfirmed" && (
        <span role="alert" className="text-sap">
          The uploaded log may not be deleted yet.
          <button type="button" className="ml-1 underline" disabled={privState.kind === "busy"} onClick={() => switchPrivate(true)}>Delete again</button>
        </span>
      )}
      {privState.kind === "error" && (
        <span role="alert" className="text-sap">{privState.text}</span>
      )}
    </div>
  );
  return (<>
    {privControl}
    <div className="mx-s1 flex shrink-0 flex-wrap items-center gap-1 px-s1 text-[11.5px] text-ink-3" data-testid="chat-tag" data-state={editing ? "editing" : "shown"}
      title="What teammates call this session in Team chat. Messages that used an old tag keep it.">
      <span>Chat tag</span>
      {editing ? (
        <input autoFocus aria-label="Chat tag" disabled={busy} defaultValue={tag ?? ""} placeholder="cache"
          className="w-28 rounded border border-line bg-surface px-1 font-mono text-[11.5px] text-ink"
          onKeyDown={(e) => {
            if (e.key === "Enter") save(e.currentTarget.value);
            if (e.key === "Escape") { setEditing(false); setError(null); }
          }}
          onBlur={(e) => save(e.currentTarget.value)} />
      ) : (
        <button type="button" className="font-mono text-ink-2 hover:text-ink" aria-label="Rename chat tag" onClick={() => setEditing(true)}>
          {tag ?? "set"} ✎
        </button>
      )}
      {error && (
        <span role="alert" className="text-sap">
          {error.text}
          {error.suggest && (
            <button type="button" className="ml-1 font-mono underline" onMouseDown={(e) => e.preventDefault()} onClick={() => save(error.suggest!)}>
              Use {error.suggest}
            </button>
          )}
        </span>
      )}
    </div>
  </>);
}
