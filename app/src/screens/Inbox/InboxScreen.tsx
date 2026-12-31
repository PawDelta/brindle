/* The Inbox page: what the team needs from you, in one place, as a queue you
   clear (InboxQueue.tsx, design inbox-redesign.html): Needs you first
   (stopped work and other items that need action), with stopped work open by
   default; then From the team; then the day's
   Done, folded away. Every row acts where it is read, one click sent at once
   (POST /inbox/{id}/{action}); the engine's refusal, if any, comes back as
   one line on the row.

   Permission requests are rows of the same sorted queue (PermissionAsks.tsx
   fills the opened row): Allow, Deny, Allow ▾ for a request brindle's
   hook holds, a note and a way to the agent's window for a prompt only that
   window can take. Requests brindle's hook holds come grouped: one row per
   kind and general form, decided at once for every request in it.

   Above the queue, the app's own item (AppUpdateItem.tsx): an update the
   app installed by itself, with Restart to update, then "Updated to
   brindle X" once. On the whole Inbox, a quiet line (StorageNudge.tsx)
   when brindle could give back over 5 GB of disk, to Settings › Storage. */

import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTimeFormat } from "../../lib/timeFormat";
import { PageOnTop } from "../../lib/inFront";
import type { DaemonClient } from "../../api/client";
import { openExternal, type OpenUrl } from "../../api/open";
import type { AppUpdates } from "../../api/tauri";
import type { InboxItemDTO } from "../../api/schema";
import { PageHeader } from "../../components/PageHeader";
import type { SheetRef } from "../../routes";
import { button, panel, quiet } from "../../components/ui";
import { useDismiss } from "../../media/useDismiss";
import { agentName, rootOf } from "../../store/overview";
import { useSessions, useWorkingCounts } from "../../store/sessions";
import { useAppState } from "../../store/useStore";
import type { Route } from "../../routes";
import { appUpdateItem } from "../../store/appUpdates";
import { AppUpdateCard } from "./AppUpdateItem";
import { RequestPlanPanel } from "../Chat/PlanDetail";
import { verifiedChatAccount } from "../../store/chatAccount";
import { useRailWidth } from "../Session/Visuals/ReviewRail";
import { InboxQueue, type QueueContext } from "./InboxQueue";
import { InboxShelf } from "./InboxShelf";
import { inboxPlace } from "./inboxDrafts";
import { useRemind } from "./Remind";
import { ShelfDetail, type ShelfItem } from "./ShelfDetail";
import { AskBody, PermissionItemCard, useAskDecisions, usePermissionAsks, pushCommand } from "./PermissionAsks";
import { QuotaWaits } from "./QuotaWaits";
import { StorageNudge } from "./StorageNudge";
import { askKey, forgetGone, inboxLine, isSentWork, isShelfOnly, isWaitingApproval, itemKey, markShown, opensVisual, pruneShown, seenKey, shownKeys, unseenKeys, type SentWorkItem } from "./items";
import { heldKey, isChatOnly, reopenGroups } from "./queue";
import { useInboxActions } from "./useInboxActions";

export interface InboxScreenProps {
  client: DaemonClient;
  /* Fetch the snapshot and inbox again (Sync.refresh). */
  refresh: () => Promise<void>;
  /* Open an item's agent in its session: its provider screen, nothing over it unless `sheet` says
     (a prepared PR's item opens Review & open PR). */
  onOpen?(root: string, repo: string, agent?: string, sheet?: SheetRef): void;
  onNavigate?(route: Route): void;
  /* Only what waits in this session (its root agent id), from its bar's count; null for everything. */
  session?: string | null;
  workRequest?: string;
  visit?: number;
  /* Back to everything. */
  onShowAll?(): void;
  /* Settings › Permissions with a rule's editor open (none: the unmatched setting). */
  onOpenRule?(rule?: string): void;
  /* The app's own updates (AppUpdateItem.tsx): the shell's in the app, none in a browser tab. */
  appUpdates?: AppUpdates;
  /* Opens a page in the system browser (an update's What's new). */
  openUrl?: OpenUrl;
}

/* The queue's keys (InboxQueue.tsx), behind "?". */
function KeyHints() {
  const [open, setOpen] = useState(false);
  const host = useRef<HTMLDivElement>(null);
  useDismiss(open, () => setOpen(false), host);
  return (
    <div ref={host} className="relative">
      <button type="button" aria-label="Keyboard shortcuts" title="Keyboard shortcuts" aria-expanded={open}
        className="grid size-7 place-items-center rounded-md border border-line text-xs text-ink-2 hover:text-ink"
        onClick={() => setOpen(!open)}>?</button>
      {open && (
        <div data-popover role="group" aria-label="Keys" className={`${panel} iq-keys absolute right-0 top-full z-20 mt-1 w-max p-s2 shadow-lg`}>
          <span><kbd>J</kbd><kbd>K</kbd> move</span><span><kbd>⏎</kbd> send or open</span><span><kbd>E</kbd> done</span><span><kbd>H</kbd> later</span><span><kbd>U</kbd> put back</span>
        </div>
      )}
    </div>
  );
}

export function InboxScreen({ client, refresh, onOpen, onNavigate, session = null, workRequest, visit, onShowAll, onOpenRule, appUpdates, openUrl = openExternal }: InboxScreenProps) {
  useTimeFormat();
  const updateStatus = useAppState((s) => s.appUpdate);
  // The app's own item belongs to no session: shown on the whole Inbox only.
  const update = session === null && appUpdates ? appUpdateItem(updateStatus) : null;
  const inbox = useAppState((s) => s.inbox);
  const chat = useAppState((s) => s.chat);
  const accountGeneration = useAppState((s) => s.chatAccount.generation);
  const [openedPlan, setOpenedPlan] = useState<{ route: Extract<Route, { screen: "shared-design" }>; account: string; conv: string }>();
  const chatAccount = verifiedChatAccount(chat);
  const account = JSON.stringify(chatAccount);
  const { setHost, folded } = useRailWidth(740);
  const [lastVisit, setLastVisit] = useState(visit);
  if (lastVisit !== visit) {
    setLastVisit(visit);
    if (folded) setOpenedPlan(undefined);
  }
  const requestPlan = openedPlan?.account === account && chat.convs[openedPlan.conv] ? openedPlan.route : undefined;
  const workspaces = useAppState((s) => s.workspaces);
  const pastWorkers = useAppState((s) => s.pastWorkers);
  const synced = useAppState((s) => s.synced);
  const error = useAppState((s) => s.error);
  const { find, repoOf, hidden, repos, sessions } = useSessions();
  const actions = useInboxActions(client, refresh);
  const remind = useRemind(client, session);
  const asks = usePermissionAsks(client, inbox);
  const decisions = useAskDecisions(() => {
    void asks.reload();
    void refresh();
  });
  const queue = useRef<HTMLDivElement>(null);
  const planReturn = useRef<{ scroll: number; focus: HTMLElement | null } | null>(null);
  const planCoversInbox = folded && !!requestPlan;
  useLayoutEffect(() => {
    if (planCoversInbox || !planReturn.current) return;
    const { scroll, focus } = planReturn.current;
    planReturn.current = null;
    if (queue.current) queue.current.scrollTop = scroll;
    if (focus?.isConnected) focus.focus({ preventScroll: true });
  }, [planCoversInbox]);
  const owner = actions.draftOwner;
  const place = inboxPlace(client, owner, session);
  const [queueView, setQueueView] = useState(() => ({ client, session, owner, key: place.id }));
  if (queueView.client !== client || queueView.session !== session || queueView.owner !== owner) {
    const accountLoaded = queueView.client === client && queueView.session === session && queueView.owner === null;
    setQueueView({ client, session, owner, key: accountLoaded ? queueView.key : place.id });
  }
  useLayoutEffect(() => {
    const list = queue.current;
    return () => { if (list) place.scroll = list.scrollTop; };
  }, [place]);
  const editor = useRef<HTMLTextAreaElement | null>(null);
  const [permissionVisit, setPermissionVisit] = useState<{ key: string; card: string; scroll: number; focus: HTMLTextAreaElement | null } | null>(null);

  useEffect(() => forgetGone(inbox), [inbox]);

  const agents = useMemo(() => workspaces.flatMap((ws) => ws.agents ?? []), [workspaces]);
  const rootFor = useCallback((i: InboxItemDTO) => i.root_id ?? (i.agent_id ? rootOf(agents, i.agent_id, hidden) : null), [agents, hidden]);

  // On one session: the items of any of its agents (the whole tree), none from elsewhere.
  // A request the permission items hold is theirs, not a row of its own.
  const inSession = useCallback((i: InboxItemDTO) => session === null || rootFor(i) === session, [rootFor, session]);
  const eligible = useMemo(() => inbox.filter((i) => !actions.hidden.has(itemKey(i)) && !asks.held(i)), [inbox, actions.hidden, asks.held]);
  const here = useMemo(() => eligible.filter(inSession), [eligible, inSession]);
  const availableAsks = useMemo(() => asks.groups
    .map((g) => ({ ...g, items: g.items.filter((a) => !pastWorkers.includes(a.agent_id)) }))
    .filter((g) => g.items.length > 0), [asks.groups, pastWorkers]);
  // A session's filter keeps a whole group: its answer covers every request in it.
  const askGroups = availableAsks.filter((g) => g.items.some((a) => session === null || a.root_id === session || askKey(a) === permissionVisit?.key));
  useLayoutEffect(() => reopenGroups(availableAsks.map((g) => g.items.map((a) => heldKey(a.agent_id, a.request_id)))), [availableAsks]);
  // A Team chat permission row (c2) mirrors a hold on the session's own machine: it is a chat row here,
  // answered where the hold is, not a local permission card.
  const availablePermissions = eligible.filter((i) => i.kind === "permission" && !i.chat);
  const permissions = availablePermissions.filter((i) => inSession(i) || seenKey(i) === permissionVisit?.key);
  // A held request is a queue item too: its item_key names its group first, so a group is one row.
  const askItems = askGroups.flatMap((g) => {
    const waiting = new Set(g.items.map((a) => a.agent_id)).size;
    return g.items.map((a): InboxItemDTO => ({
      kind: "permission", reason: g.title, detail: g.title, item_key: `ask-group:${g.key}\n${askKey(a)}`,
      agent_id: a.agent_id, root_id: a.root_id, created_at: a.waiting_since, held_tasks: waiting, inbox_group: "needs_you",
      permission: { via: "hook", request_id: a.request_id },
      // A title marks a push row, headed by its session; the list shows this under it.
      ...(g.kind === "push" ? { title: pushCommand(a) } : {}),
    }));
  });
  const queued = [...here.filter((i) => !isShelfOnly(i) && (i.kind !== "permission" || !!i.chat)), ...permissions, ...askItems];
  // A feed update can remove the editor before its send confirms. Keep it beside its surviving neighbors.
  for (const { item, before, after } of actions.sending) {
    if (!inSession(item) || inbox.some((i) => itemKey(i) === itemKey(item))) continue;
    const positions = new Map(queued.map((i, at) => [itemKey(i), at]));
    const following = after.find((key) => positions.has(key));
    const previous = before.find((key) => positions.has(key));
    const at = following !== undefined ? positions.get(following)! : previous !== undefined ? positions.get(previous)! + 1 : 0;
    queued.splice(at, 0, item);
  }
  const shelf = useMemo(() => here.filter((i): i is ShelfItem | SentWorkItem =>
    isSentWork(i) || (isWaitingApproval(i) && !!i.waiting_approval)), [here]);

  /* What this page showed before it opened is not new; the rest is marked "new" until the person leaves,
     and what leaves the inbox meanwhile is forgotten, so it is new again if it returns. Only what this
     view drew is marked shown on leaving (not other sessions' items a filter hid), and not what reached
     it while another page covered it. */
  const before = useRef(shownKeys());
  const drawn = useRef<string[]>([]);
  const onTop = useContext(PageOnTop);
  if (onTop) drawn.current = [...here.filter((i) => !isChatOnly(i)).map(seenKey), ...askGroups.flatMap((g) => g.items.map(askKey))];
  useEffect(() => () => markShown(drawn.current), []);
  const fresh = useMemo(() => {
    // Before the first snapshot nothing is known to be gone.
    const inboxKeys = synced ? inbox.map(seenKey) : [...before.current].filter((k) => !k.startsWith("ask:"));
    // Held requests not read yet are not "gone".
    const askKeys = asks.loaded ? asks.groups.flatMap((g) => g.items.map(askKey)) : [...before.current].filter((k) => k.startsWith("ask:"));
    return unseenKeys([...inboxKeys, ...askKeys], before.current);
  }, [inbox, synced, asks.groups, asks.loaded]);
  useEffect(() => {
    if (synced) pruneShown(inbox.map(seenKey));
    if (synced && asks.loaded) pruneShown([...inbox.map(seenKey), ...asks.groups.flatMap((g) => g.items.map(askKey))], true);
  }, [inbox, asks.groups, asks.loaded]);
  const readableName = (text?: string | null) => text && !/^[?@\s]+$/.test(text) ? inboxLine(text) || null : null;
  const untitledSessionName = (root: string) => `Untitled session · ${root.slice(-8)}`;
  const inboxSessions = new Map(inbox.filter((item) => item.root_id && item.session_title)
    .map((item) => [item.root_id!, item.session_title]));
  const sessionName = (root: string) => {
    const entry = find(root);
    return readableName(entry?.name) ?? readableName(inboxSessions.get(root)) ?? readableName(entry?.goal)
      ?? untitledSessionName(root);
  };
  const sessionTitle = session === null ? null : sessionName(session);
  const sessionOptions = new Map(Object.values(sessions).flat().map((entry) => [entry.id, sessionName(entry.id)]));
  if (session !== null && sessionTitle) sessionOptions.set(session, sessionTitle);

  const sessionOf = (item: InboxItemDTO) => {
    const root = rootFor(item);
    const repo = root ? repoOf(root) ?? item.session_repo : null;
    return root && repo ? { root, repo } : null;
  };
  /* A visual decision opens its reader; other items open the agent or the requested sheet. */
  const goTo = (item: InboxItemDTO, sheet?: SheetRef) => {
    const where = sessionOf(item);
    if (!sheet && opensVisual(item) && item.visual_id) {
      sheet = { kind: "visual", id: item.visual_id };
    }
    if (where && onOpen) onOpen(where.root, where.repo, item.agent_id ?? undefined, ...(sheet ? [sheet] : []));
  };

  const repoRoot = (item: InboxItemDTO) => {
    const root = rootFor(item);
    return (root ? repoOf(root) : null) ?? item.session_repo ?? repos?.[0]?.repo_root ?? null;
  };
  const working = useWorkingCounts();
  const ctx: QueueContext = {
    who: (item) => item.worker_name || (item.agent_id === rootFor(item) && item.agent_id ? "brindle"
      : item.agent_id && agents.some((agent) => agent.id === item.agent_id) ? readableName(agentName(workspaces, item.agent_id)) : null),
    branch: (item) => readableName(workspaces.find((ws) => ws.id === item.workspace_id)?.branch),
    sessionTitle: (item) => {
      const root = rootFor(item);
      return root ? sessionName(root) : null;
    },
    repo: repoRoot,
    sessionRoot: rootFor,
    repoName: (item) => {
      const root = rootFor(item);
      const repo = root ? repoOf(root) ?? item.session_repo : null;
      return repo ? repos?.find((r) => r.repo_root === repo)?.name ?? repo.split(/[\\/]/).pop() ?? repo : null;
    },
    goTo: (item) => (sessionOf(item) && onOpen ? () => goTo(item) : undefined),
    review: (item) => (sessionOf(item) && onOpen ? () => goTo(item, { kind: "review" }) : undefined),
    onNavigate: (route) => {
      if (route.screen === "shared-design" && route.workRequest && route.planOffer) {
        const conv = inbox.find((item) => item.chat?.org === chat.org && item.chat?.request === route.workRequest)?.chat?.conv;
        if (conv && chat.convs[conv]) {
          planReturn.current = { scroll: queue.current?.scrollTop ?? 0, focus: document.activeElement as HTMLElement | null };
          setOpenedPlan({ route, account, conv });
          return;
        }
      }
      onNavigate?.(route);
    },
    openUrl,
    working,
    permission: (row) => {
      const item = row.items[0];
      const g = askGroups.find((group) => row.key === `ask-group:${group.key}`);
      if (g) return <AskBody client={client} g={g} groups={askGroups} decisions={decisions} onOpenRule={onOpenRule} sessionName={sessionName}
        requests={new Map(inbox.filter((i) => i.permission?.via === "hook").map((i) => [seenKey(i), i]))}
        onOpenSession={onOpen && ((ask) => onOpen(ask.root_id, ask.repo, ask.root_id))} />;
      return <PermissionItemCard item={item} actions={actions} who={ctx.who(item) ?? "An agent"} isRoot={!!item.agent_id && item.agent_id === rootFor(item)} onGo={ctx.goTo(item)}
        onOpenSession={ctx.goTo({ ...item, agent_id: rootFor(item) })} />;
    },
  };

  const permissionTargets = [
    ...availableAsks.flatMap((group) => group.blocked ? [] : group.items.map((ask) => ({
      key: askKey(ask), card: `ask-group:${group.key}`, title: sessionName(ask.root_id),
    }))),
    ...availablePermissions.map((item) => ({ key: seenKey(item), card: itemKey(item), title: ctx.sessionTitle(item) })),
  ];
  const incoming = permissionTargets.find((target) => target.key !== permissionVisit?.key && fresh.has(target.key));
  const visiting = permissionTargets.some((target) => target.key === permissionVisit?.key);
  useLayoutEffect(() => {
    if (!permissionVisit || visiting) return;
    setPermissionVisit(null);
    const active = document.activeElement;
    if (active !== document.body && !active?.closest('[data-kind="permission"]')) return;
    if (queue.current) queue.current.scrollTop = permissionVisit.scroll;
    if (permissionVisit.focus?.isConnected) permissionVisit.focus.focus({ preventScroll: true });
  }, [permissionVisit, visiting]);

  const content = (
    <section hidden={planCoversInbox} className={planCoversInbox ? "hidden" : "inbox-page relative flex min-h-0 min-w-0 flex-1 flex-col gap-[18px]"} aria-label="Inbox">
      <PageHeader title="Inbox">
        {incoming && (
          <button type="button" className={quiet} data-testid="permission-notice"
            onClick={() => setPermissionVisit((current) => ({ ...incoming,
              scroll: current?.scroll ?? queue.current?.scrollTop ?? 0, focus: current ? current.focus : editor.current,
            }))}>
            Permission needed{incoming.title ? ` in ${incoming.title}` : ""}
          </button>
        )}
        {onNavigate ? (
          <select aria-label="Filter Inbox by session" className="iq-session-filter rounded-md border border-line-strong bg-canvas px-2 py-1 text-sm"
            value={session ?? ""} onChange={(event) => {
              const next = event.currentTarget.value;
              if (!next && onShowAll) onShowAll();
              else onNavigate(next ? { screen: "inbox", session: next } : { screen: "inbox" });
            }}>
            <option value="">All sessions</option>
            {[...sessionOptions].map(([id, title]) => <option key={id} value={id}>{title}</option>)}
          </select>
        ) : sessionTitle && (
          <p className="flex items-center gap-s1 text-sm text-ink-2" data-testid="inbox-session">
            <span>
              Only <span className="font-medium text-ink">{sessionTitle}</span>
            </span>
            {onShowAll && (
              <button type="button" className={quiet} onClick={onShowAll}>
                Show every session{inbox.filter((i) => !isChatOnly(i)).length > here.filter((i) => !isChatOnly(i)).length ? ` (${inbox.filter((i) => !isChatOnly(i)).length})` : ""}
              </button>
            )}
          </p>
        )}
        <KeyHints />
      </PageHeader>
      {error && (
        <div role="alert" className="flex items-center justify-between gap-s2 rounded-md bg-surface-2 px-s2 py-s1 text-sm text-fail">
          <span>{error}</span>
          <button type="button" className={button} onClick={() => void refresh()}>
            Retry
          </button>
        </div>
      )}
      <div ref={queue} className="flex min-h-0 min-w-0 flex-1 flex-col gap-[18px] overflow-y-auto" aria-label="Queue"
        onScroll={(event) => {
          if (planReturn.current && !planCoversInbox) planReturn.current.scroll = event.currentTarget.scrollTop;
        }}
        onFocusCapture={(event) => {
          if (event.target instanceof HTMLTextAreaElement) editor.current = event.target;
          else if (!event.target.closest('[data-kind="permission"]')) editor.current = null;
        }}>
        {update && appUpdates && (
          <section className="flex flex-col gap-s1" aria-label="This app">
            <AppUpdateCard key={`${update.kind}:${update.version}`} item={update} updates={appUpdates} openUrl={openUrl} />
          </section>
        )}
        {session === null && <StorageNudge client={client} onNavigate={onNavigate} />}
        <QuotaWaits session={session} sessionName={sessionName} />
        {decisions.resolution}
        {(synced || !error) && (
          <InboxQueue
            key={JSON.stringify([queueView.key, workRequest])}
            items={queued}
            synced={synced}
            fresh={fresh}
            actions={actions}
            client={client}
            refresh={refresh}
            ctx={ctx}
            workRequest={workRequest}
            place={place}
            scrollRef={queue}
            visit={permissionVisit}
          />
        )}
      </div>
      <p aria-live="polite" data-testid="remind-status" className={remind.notice.stopped ? "text-xs text-sap" : "sr-only"}>{remind.notice.text}</p>
      {synced && <InboxShelf key={JSON.stringify([session, accountGeneration, chat.gen])} items={shelf} queue={queue}
        sessionTitle={ctx.sessionTitle}
        chat={chatAccount ? { client, account: chatAccount, refresh, navigate: onNavigate } : undefined}
        unavailable={eligible.some((item) => item.kind === "team_waits_unavailable")}
        openWork={onNavigate && ((request) => onNavigate({ screen: "chat-request", request }))}
        renderDetail={(item) => <ShelfDetail item={item} ctx={ctx} />} remind={remind.shelf} />}
    </section>
  );
  return <div ref={setHost} className="flex min-h-0 min-w-0 flex-1 gap-s2" data-testid="inbox-layout">
    {content}
    {requestPlan && <RequestPlanPanel key={requestPlan.doc} client={client} doc={requestPlan.doc} folded={folded} backLabel="Back to Inbox"
      onClose={() => setOpenedPlan(undefined)} onOpen={() => onNavigate?.(requestPlan)} />}
  </div>;
}
