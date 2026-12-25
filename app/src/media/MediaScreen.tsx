import { useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { DaemonClient } from "../api/client";
import type { MediaView } from "../routes";
import { StoreContext } from "../store/useStore";
import { ACCOUNTS, SOURCES, TODAY } from "./fixtures";
import { AccountsView } from "./AccountsView";
import { ConnectStatus } from "./connect/ConnectStatus";
import { useMediaStoreChanging } from "./enabled";
import { accountIdentity, connectedLoginAccount, enterOfficialConnectView, leaveOfficialConnectView, officialAccountsListed, startOfficialConnect, useOfficialConnect, type ConnectTarget, type OfficialAccount } from "./connect/officialConnect";
import { MediaReplies } from "./outreach/RepliesView";
import { ReviewView } from "./review/ReviewView";
import { EngineReview } from "./review/EngineReview";
import { useReview, withReview, type ReviewDispatch, type ReviewState } from "./review/state";
import { CalendarArea } from "./calendar/CalendarArea";
import type { CalendarState } from "./calendar/state";
import { SourcesView } from "./SourcesView";
import { TodayView } from "./TodayView";
import { MediaStoreBoundary, ScreenBoundary, ScreenState, type LoadFailure } from "./ScreenState";
import { isEncoreSignedOut, useCaptureMediaAction, useMediaSessionRevision, type MediaAction } from "./serverSignIn";
import { SuggestedTopics } from "./topics/SuggestedTopics";
import { MissedReportCard } from "./missed/MissedReportCard";
import { PauseView } from "./setup/PauseView";
import { SetupView, type SetupResult } from "./setup/SetupView";
import { TeamView } from "./setup/TeamView";
import type { PauseInfo, SavedSetup, SetupData } from "./setup/types";
import { RESULTS } from "./launch/fixtures";
import { useFixtureResults } from "./launch/fixtureState";
import { useFixtureMadeLaunches } from "./launch/madeFixtures";
import { ResultsView } from "./launch/ResultsView";
import { ConnectedLaunches, ConnectedResults } from "./launch/ConnectedViews";
import { LaunchForm } from "./launch/LaunchForms";
import { blankLaunch, LaunchesView } from "./launch/LaunchesPage";
import type { LaunchFields, LaunchOffer } from "./launch/made";
import { InsightsArea } from "./insights/InsightsArea";
import { quiet } from "./parts";
import { PLATFORM_NAMES, type MediaAccount, type MediaSource, type Platform, type SourcesData, type TodayData, type TodayIssue } from "./types";
import "./palette.css";

/* brindle Encore's screens. Nothing here shows unless the person has turned Encore on: `enabled` is that
   switch (media/enabled.ts; the engine's own setting, read through the DaemonClient; the views read the engine's data too, and the
   fixtures only when there is no client). The view is the route's, and Media's own sidebar (MediaSidebar.tsx, which the app shows
   in the Dev sidebar's place) is what changes it. Set up, Pause and Team keep what they change in the engine's store, and show
   it done only once the engine has saved it. */

/* What the engine holds for a view, read when the view opens, again when `key` changes and on `again`. `data` is null
   until it answers; `failure` holds the error. `stale` says the latest read failed, so `data` is the last one that
   worked. Only the newest read counts, whichever asked for it. */
function useLoaded<T>(load: (() => Promise<T>) | null, key: string | number = 0, client?: DaemonClient) {
  const [data, setData] = useState<T | null>(null);
  const [failure, setFailure] = useState<LoadFailure>();
  const newest = useRef(0);
  const again = async () => {
    if (!load) return;
    const read = ++newest.current;
    if (data === null) setFailure((current) => isEncoreSignedOut(current?.error) ? current : undefined);
    try {
      const answer = await load();
      if (read !== newest.current) return;
      setData(answer);
      setFailure(undefined);
    } catch (error) {
      if (read !== newest.current) return;
      if (isEncoreSignedOut(error)) setData(null);
      setFailure({ error });
    }
  };
  useEffect(() => {
    void again();
    return () => { newest.current++; };
    // The loader is rebuilt on every render; the client and the key are what it depends on.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, client]);
  return { data: load ? data : null, failure: data === null ? failure : undefined, stale: !!failure && data !== null, again, setData };
}

/* A view's title over what stands in for it until what it shows has been read. */
function Waiting({ title, load, client }: {
  title: string; load: { failure?: LoadFailure; again(): Promise<void> }; client?: DaemonClient;
}) {
  return <ScreenState title={title} failure={load.failure} loading={!load.failure} client={client}
    onAgain={() => void load.again()} />;
}

/* Each view's own loader, so it reads its data once, when it opens. Without a client (the demo) the
   fixtures stand in. */
function Topics({ client, onDraft }: { client: DaemonClient; onDraft(draftId: string): void }) {
  const { data: loaded } = useLoaded(() => client.mediaTopics());
  const [decided, setDecided] = useState<Record<string, "accepted" | "dismissed">>({});
  // A dismissed suggestion leaves the card once the daemon has saved it; an accepted one stays, to be drafted.
  const decide = async (id: string, decision: "accepted" | "dismissed") => {
    await client.decideMediaTopic(id, decision);
    setDecided((all) => ({ ...all, [id]: decision }));
  };
  // The composer opens only once the daemon has written the draft, and only if this card is still the one on screen:
  // a card that was left (another visit to Today, another draft opened) no longer replaces what the person is doing.
  const live = useRef(true);
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  const draft = async (id: string) => {
    const made = await client.draftMediaTopic(id);
    if ("status" in made) return made.status;
    if (live.current) onDraft(made.id);
  };
  const suggestions = loaded?.suggestions
    .filter((s) => decided[s.id] !== "dismissed")
    .map((s) => (decided[s.id] === "accepted" ? { ...s, decision: "accepted" as const } : s));
  return suggestions && <SuggestedTopics suggestions={suggestions} onDecide={decide} onDraft={draft} />;
}

/* Today and the morning review it opens, from the Review button or a post's row. */
function Today({ client, focus, visit, review, dispatch, onAccounts, onResults, onReconnect, onLaunch }: {
  client?: DaemonClient; focus?: string; visit: number; review: ReviewState; dispatch: ReviewDispatch;
  onAccounts: () => void; onResults: (id?: string) => void; onReconnect: (issue: Extract<TodayIssue, { kind: "account" }>) => void; onLaunch?: (id: string) => void;
}) {
  const [revision, setRevision] = useState(0);
  const store = useContext(StoreContext);
  useEffect(() => {
    if (!store) return;
    const version = () => {
      const state = store.getState();
      const change = state.recent.reduce((id, event) => event.kind === "media.drafts_changed" ? event.id : id, 0);
      return `${state.connectionOpens}:${change}`;
    };
    let previous = version();
    return store.subscribe(() => {
      const next = version();
      if (next !== previous) {
        previous = next;
        setRevision((r) => r + 1);
      }
    });
  }, [store]);
  const load = useLoaded<TodayData>(client ? () => client.mediaToday() : null, revision, client);
  const loaded = load.data ?? (client ? null : TODAY);
  const [reviewing, setReviewing] = useState<{ open?: string } | null>(null);
  const [draftPass, setDraftPass] = useState<"pending" | "failed">();
  const running = useRef(false);
  const [settingUp, setSettingUp] = useState<LaunchOffer | null>(null);
  const [offerBusy, setOfferBusy] = useState(false);
  // Going to another view (or back to Today from the sidebar) leaves the review.
  useEffect(() => setReviewing(null), [visit]);
  if (!loaded) return <Waiting title="Today" load={load} client={client} />;
  const data = client ? loaded : withReview(loaded, review);
  const refresh = () => setRevision((r) => r + 1);
  const actOnIssue = async (issue: TodayIssue) => {
    if (issue.kind === "account") return onReconnect(issue);
    if (issue.kind === "delivery") return onResults(issue.deliveryId);
    if (!client || running.current) return;
    running.current = true;
    setDraftPass("pending");
    try {
      await client.rerunMediaDrafts();
      setDraftPass(undefined);
    } catch {
      setDraftPass("failed");
    } finally {
      running.current = false;
      refresh();
    }
  };
  if (reviewing) {
    if (client) return <EngineReview client={client} open={reviewing.open} today={data} onClose={() => { setReviewing(null); refresh(); }} onChanged={refresh} onAccounts={onAccounts} />;
    return <ReviewView open={reviewing.open} state={review} dispatch={dispatch} today={data} onClose={() => setReviewing(null)} onAccounts={onAccounts} />;
  }
  /* "Not a launch" puts the offer away for good; "Set up" opens the launch form on the story, and nothing is made
     until it is saved. */
  const answerOffer = async (offer: LaunchOffer, answer: "setup" | "dismiss") => {
    if (answer === "setup") return setSettingUp(offer);
    if (!client || offerBusy) return;
    setOfferBusy(true);
    try {
      await client.dismissMediaLaunchOffer(offer.id);
    } finally {
      setOfferBusy(false);
      refresh();
    }
  };
  return <>
    <TodayView data={data} focus={focus} visit={visit} onReview={() => setReviewing({})} onOpen={(id) => setReviewing({ open: id })} onResults={() => onResults()}
      onIssue={(issue) => void actOnIssue(issue)} draftPending={draftPass === "pending"} draftFailed={draftPass === "failed"}
      onLaunchOffer={client && ((offer, answer) => void answerOffer(offer, answer))} offerBusy={offerBusy}
      report={client && <MissedReportCard client={client} onDrafted={refresh} />}
      suggestedTopics={client && <Topics key={visit} client={client} onDraft={(id) => setReviewing({ open: id })} />} />
    {client && settingUp && (
      <LaunchForm initial={offerFields(settingUp)} onCancel={() => setSettingUp(null)} onSubmit={async (fields) => {
        const made = await client.createMediaLaunch({ ...fields, offerId: settingUp.id });
        setSettingUp(null);
        refresh();
        onLaunch?.(made.id);
      }} />
    )}
  </>;
}

function offerFields(offer: LaunchOffer): LaunchFields {
  return { ...blankLaunch(), name: offer.name, launchAt: offer.launchAt, about: offer.about, pageUrl: offer.pageUrl,
    hold: offer.pageUrl ? "page" : "none" };
}

function Sources({ client, focus, visit }: { client?: DaemonClient; focus?: string; visit: number }) {
  const load = useLoaded<SourcesData>(client ? () => client.mediaSources() : null, 0, client);
  const data = load.data ?? (client ? null : SOURCES);
  if (!data) return <Waiting title="Sources" load={load} client={client} />;
  const added = (source: MediaSource) => load.setData((current) =>
    current && !current.sources.some((s) => s.id === source.id)
      ? { ...current, sources: [...current.sources, source] }
      : current);
  return <SourcesView data={data} focus={focus} visit={visit} client={client} onAdded={added} />;
}

function Team({ client, onSettings }: { client: DaemonClient; onSettings?: () => void }) {
  const load = useLoaded(() => client.mediaTeam(), 0, client);
  const { data } = load;
  const edits = {
    role: (id: string, role: string) => client.setMediaRole(id, role),
    invite: (email: string) => client.inviteMediaPerson(email),
    coverage: (launchId: string, choice: string, personId: string | null) => client.saveMediaCoverage(launchId, choice, personId),
  };
  return data ? <TeamView data={data} edits={edits} onSettings={onSettings} /> : <Waiting title="Team" load={load} client={client} />;
}

/* One account's pause, as the engine holds it. Pausing, resuming and Pause all are written before the page moves on. */
function Pause({ client, account, accounts, onChanged, onOpen, onResumed }: {
  client: DaemonClient;
  account: MediaAccount;
  accounts: MediaAccount[];
  onChanged(): Promise<void>;
  onOpen(id: string): void;
  onResumed(): void;
}) {
  const [rev, setRev] = useState(0);
  const [failed, setFailed] = useState(false);
  const captureAction = useCaptureMediaAction(client);
  const load = useLoaded(() => client.mediaPause(account.id), rev, client);
  const state = load.data;
  if (!state || state.accountId !== account.id) return <Waiting title="Pause" load={load} client={client} />;
  const changed = async () => {
    setRev((r) => r + 1);
    await onChanged();
  };
  /* The alert lives here, not in the page: when part of a bulk change was saved the page is rebuilt from what was. */
  const attempt = async (act: (action: MediaAction) => Promise<void>) => {
    const action = captureAction();
    if (!action.canWrite()) return;
    setFailed(false);
    try {
      await act(action);
    } catch {
      if (await action.acceptReply()) setFailed(true);
    }
  };
  const pause = state.paused ? (state as PauseInfo) : undefined;
  return (
    <PauseView
      key={`${account.id}:${state.paused}`}
      account={account}
      accounts={accounts}
      pause={pause}
      prefs={{ mode: state.mode, askAgain: state.askAgain }}
      failed={failed}
      onResume={(mode, askAgain) => void attempt(async ({ acceptReply }) => {
        await client.setMediaPause(account.id, { paused: false, mode, askAgain });
        if (!(await acceptReply())) return;
        await changed();
        if (await acceptReply()) onResumed();
      })}
      onPause={() => void attempt(async ({ acceptReply }) => {
        await client.setMediaPause(account.id, { paused: true });
        if (await acceptReply()) await changed();
      })}
      onPauseAll={() => void attempt(async ({ canWrite, acceptReply }) => {
        // Some accounts may be paused before one fails: whatever was written is read back, then the failure is shown.
        try {
          for (const a of accounts) {
            if (a.state !== "connected" || a.person) continue;
            if (!canWrite()) throw new Error("Couldn’t pause all accounts.");
            await client.setMediaPause(a.id, { paused: true });
            if (!(await acceptReply())) return;
          }
        } finally {
          if (await acceptReply()) await changed();
        }
      })}
      onOpen={onOpen}
    />
  );
}

const NETWORKS: Platform[] = ["x", "bluesky", "linkedin", "instagram", "facebook", "youtube", "tiktok"];

/* The engine's accounts with what the server says of each, then the ones only the server holds. When the server couldn't
   be asked again (`stale`), the accounts it last listed stay, but not as connected: only `justConnected` are sure. */
function withOfficialAccounts(accounts: MediaAccount[], listed: OfficialAccount[] | null, justConnected: OfficialAccount[], stale: boolean): MediaAccount[] {
  const older = (listed ?? []).filter((a) => !justConnected.some((c) => c.account_id === a.account_id));
  const known = new Map([...older, ...justConnected].map((a) => [a.account_id, a]));
  const state = (a: OfficialAccount): MediaAccount["state"] =>
    stale && !justConnected.includes(a) ? "unknown" : a.status === "connected" ? "connected" : "reconnect";
  const merged = accounts.map((a): MediaAccount => {
    // By the server's id alone: accounts can share a handle, and the Mac's own rows, which have no id, are never the server's.
    const match = a.serverId ? known.get(a.serverId) : undefined;
    if (!match) return { ...a, state: a.state === "invited" ? "invited" : listed === null || stale ? "unknown" : "not-connected" };
    known.delete(match.account_id);
    // Paused here is the person's own pause, which Resume ends. Paused on the server alone is the network locking
    // the account, which signing in again ends.
    // The account may have been renamed on its network since the engine's list was read.
    const handle = accountIdentity(a.platform, a.handle) === accountIdentity(match.platform, match.handle) ? a.handle : match.handle;
    return { ...a, handle, name: a.name === a.handle ? handle : a.name, state: match.status !== "needs_reconnect" && a.state === "paused" ? "paused" : state(match) };
  });
  for (const a of known.values()) {
    if (!NETWORKS.includes(a.platform)) continue;
    const id = accounts.some((local) => local.id === a.account_id) ? `official:${a.account_id}` : a.account_id;
    merged.push({ id, serverId: a.account_id, platform: a.platform, group: PLATFORM_NAMES[a.platform], name: a.handle,
      handle: a.handle, state: state(a), settings: [] });
  }
  return merged;
}

/* What Set up shows against a real engine: the accounts it holds, or Connect for a network with none. */
function ownSetup(saved: SavedSetup, accounts: MediaAccount[], reconnect?: Extract<TodayIssue, { kind: "account" }>): SetupData {
  const row = (id: string, platform: Platform, handle: string, connected = false, serverId?: string) =>
    ({ id, serverId, platform, handle, name: PLATFORM_NAMES[platform], group: PLATFORM_NAMES[platform], connected });
  return {
    typed: true,
    accounts: NETWORKS.flatMap((platform) => {
      const held = accounts.filter((a) => a.platform === platform).map((a) => row(a.id, platform, a.handle, a.state === "connected" || a.state === "paused", a.serverId ?? undefined));
      if (reconnect?.platform === platform && !held.some((a) => a.connected && accountIdentity(platform, a.handle) === accountIdentity(platform, reconnect.handle))) {
        held.unshift(row(reconnect.accountId, platform, reconnect.handle));
      }
      return held.length ? held : [row(`new-${platform}`, platform, "")];
    }),
    sources: saved.sources.map((s) => ({ ...s, detail: "" })),
    samples: [],
    neverSay: saved.neverSay,
  };
}

/* What Set up collected, as the engine saves it. */
function setupBody(result: SetupResult) {
  return {
    accounts: result.accounts.map((a) => ({ platform: a.platform, handle: a.handle })),
    sources: result.sources.map((s) => ({ kind: s.kind, name: s.name })),
    voice: result.voice,
    samples: result.samples.map((s) => s.text),
    neverSay: result.neverSay,
    approve: result.approve,
  };
}

/* `item` is what a search opened and `visit` the shell's count of navigations: the view stays mounted (so a
   source's rule edits survive) and selects the item again on each navigation, even a repeated hit. */
type MediaProps = { client?: DaemonClient; calendar?: CalendarState; view?: MediaView; item?: string; visit?: number; onView?: (view: MediaView, item?: string) => void; onSettings?: () => void };

export function MediaScreen(props: MediaProps & { enabled: boolean }) {
  // kept here so what was done in the review outlasts a visit to another view
  const [review, dispatch] = useReview();
  const changing = useMediaStoreChanging(props.client);
  if (!props.enabled && !changing) return null;
  return <MediaBody {...props} review={review} dispatch={dispatch} />;
}

function DemoLaunchResults({ view, focus, visit, onBack }: { view: MediaView; focus?: string; visit: number; onBack(): void }) {
  const launches = useFixtureMadeLaunches();
  const results = useFixtureResults();
  if (view === "launches") return <LaunchesView key={visit} launches={launches.launches} actions={launches.actions} onSaved={launches.saved} />;
  if (view === "sent") return <ResultsView data={RESULTS} focus={focus} {...results} onBack={onBack} />;
  return null;
}

type BodyProps = MediaProps & { review: ReviewState; dispatch: ReviewDispatch };

function MediaBody(props: BodyProps) {
  const { client, view, visit = 0, onView } = props;
  const connect = useOfficialConnect();
  const sessionRevision = useMediaSessionRevision(client);
  // The first visit can be routed into Set up automatically. That is the same screen for a login.
  const connectView = view === undefined ? "setup" : view;
  useLayoutEffect(() => {
    if (connectView === "accounts" || connectView === "setup") enterOfficialConnectView(client, connectView, visit);
  }, [client, connectView, visit]);
  useLayoutEffect(() => {
    if (connectView === "accounts" || connectView === "setup") {
      return () => leaveOfficialConnectView(client, connectView);
    }
  }, [client, connectView]);
  const progress = connect.phase === "saving-session" && connect.target?.view === connectView
    ? <ConnectStatus login={connect} /> : undefined;
  return (
    <div data-media data-media-root className="flex min-h-0 flex-1">
      <MediaStoreBoundary client={client} title={view === "calendar" ? "Calendar" : view === "drafts" ? "Drafts" : "Encore"} progress={progress}>
        {/* The loaders and editors in Screens all belong to one store. */}
        {/* Back never opens the screen that failed: the calendar stands in for Today. */}
        <ScreenBoundary key={sessionRevision} resetKey={`${view}:${visit}`} onBack={() => onView?.((view ?? "today") === "today" ? "calendar" : "today")}>
          <Screens {...props} connect={connect} />
        </ScreenBoundary>
      </MediaStoreBoundary>
    </div>
  );
}

function Screens({ client, view, item, visit = 0, onView, onSettings, review, dispatch, calendar, connect }: BodyProps & { connect: ReturnType<typeof useOfficialConnect> }) {
  const [rev, setRev] = useState(0);
  const [reconnect, setReconnect] = useState<Extract<TodayIssue, { kind: "account" }>>();
  // Read again after a login, and on each visit to a page that offers one: an account can be disconnected meanwhile.
  const accountsKey = `${connect.revision}:${view === "accounts" || view === "setup" ? `${view}:${visit}` : ""}`;
  const accountsLoad = useLoaded(client ? () => client.mediaAccounts() : null, accountsKey, client);
  const officialLoad = useLoaded(client ? async () => ({ ...await client.mediaOfficialAccounts(), revision: connect.revision }) : null,
    accountsKey, client);
  const engineAccounts = accountsLoad.data?.accounts;
  const accounts = useMemo(() => {
    if (!engineAccounts) return client ? null : ACCOUNTS;
    // A login already confirmed these. They show until a list asked for since then answers. The server saves an account
    // before it confirms the login, so one missing from that later list has been disconnected and must go.
    const confirmed = connect.confirmed.filter((c) => c.revision > (officialLoad.data?.revision ?? -1)).map((c) => c.account);
    return withOfficialAccounts(engineAccounts, officialLoad.data?.accounts ?? null, confirmed, officialLoad.stale);
  }, [client, engineAccounts, officialLoad.data, officialLoad.stale, connect.confirmed]);
  const listed = officialLoad.data;
  useEffect(() => { if (listed) officialAccountsListed(listed.revision); }, [listed]);
  // A finished login says so only while the lists agree.
  const login = connect.phase !== "connected" || !accounts || connectedLoginAccount(accounts, connect.account)?.state === "connected"
    ? connect : { ...connect, phase: "idle" as const, target: undefined, account: undefined };
  const savedLoad = useLoaded<SavedSetup>(client ? () => client.mediaSetup() : null, rev, client);
  const saved = savedLoad.data;
  const beginConnect = client ? (target: ConnectTarget) => { void startOfficialConnect(client, target); } : undefined;
  const connecting = connect.phase === "starting" || connect.phase === "signing-in"
    || connect.phase === "saving-session" || connect.phase === "finishing";
  const connectionWarning = client && (officialLoad.failure || officialLoad.stale) && (
    <div className="mt-s2 flex items-center gap-s2 rounded-xl bg-surface-2 px-s2 py-2 text-sm text-ink-2">
      <p role="alert">Couldn't check which accounts are connected.</p>
      <button type="button" className={quiet} onClick={() => void officialLoad.again()}>Try again</button>
    </div>
  );
  const refresh = async () => {
    setRev((r) => r + 1);
    await accountsLoad.again();
  };
  const setupLoad = saved || isEncoreSignedOut(accountsLoad.failure?.error) ? accountsLoad : savedLoad;

  // Encore opens on Set up until the engine holds a finished one, whether or not the server can be asked which networks
  // are signed in to: signing in connects an account there, and only finishing Set up adds it to the engine.
  const needsSetup = !!client && engineAccounts?.length === 0 && saved !== null && !saved.done;
  const shown = view ?? (needsSetup ? "setup" : "today");
  useEffect(() => {
    if (view === undefined && needsSetup) onView?.("setup");
  }, [view, needsSetup, onView]);

  const go = (v: MediaView, id?: string) => onView?.(v, id);
  const target = engineAccounts?.find((a) => a.id === item) ?? engineAccounts?.find((a) => a.state === "paused") ?? engineAccounts?.[0];

  /* These are drawn from the engine alone: the demo draws its own. */
  const engineOnly = { replies: "Replies", setup: "Set up", team: "Team", pause: "Pause" } as Partial<Record<MediaView, string>>;

  return (
    <>
      {!client && engineOnly[shown] && <ScreenState title={engineOnly[shown]!}>Nothing to show here yet.</ScreenState>}
      {(shown === "calendar" || shown === "drafts") && !calendar && <ScreenState title={shown === "calendar" ? "Calendar" : "Drafts"}>Nothing to show here yet.</ScreenState>}
      {shown === "today" && <Today client={client} focus={item} visit={visit} review={review} dispatch={dispatch} onAccounts={() => go("accounts")}
        onResults={(id) => go("sent", id)} onLaunch={(id) => go("launches", id)} onReconnect={(issue) => {
          if (!issue.disconnected) return go("accounts", issue.accountId);
          setReconnect(issue);
          go("setup", issue.accountId);
        }} />}
      {!client && <DemoLaunchResults view={shown} focus={item} visit={visit} onBack={() => go("insights")} />}
      {client && shown === "launches" && <ConnectedLaunches client={client} focus={item} visit={visit} />}
      {shown === "insights" && <InsightsArea client={client} calendar={calendar} visit={visit} onWentOut={() => go("sent")} onAccounts={() => go("accounts")} />}
      {client && shown === "sent" && <ConnectedResults key={item} client={client} focus={item} onBack={() => go("insights")} />}
      {shown === "sources" && <Sources client={client} focus={item} visit={visit} />}
      {shown === "accounts" && accounts && <AccountsView accounts={accounts} engineAccounts={engineAccounts} client={client} focus={item} visit={visit}
        onAdd={() => go("setup")} onPause={(id) => go("pause", id)}
        onConnect={beginConnect && ((account) => beginConnect({ view: "accounts", accountId: account.id, platform: account.platform, visit }))}
        connecting={connecting} login={login} connectionWarning={connectionWarning} />}
      {shown === "accounts" && !accounts && <Waiting title="Accounts" load={accountsLoad} client={client} />}
      {shown === "setup" && client && (!saved || !accounts) && (
        <Waiting title="Set up" load={setupLoad} client={client} />
      )}
      {shown === "pause" && client && !accounts && <Waiting title="Pause" load={accountsLoad} client={client} />}
      {shown === "pause" && client && accounts && !target && <ScreenState title="Pause">No accounts yet. Add one to start posting.</ScreenState>}
      {shown === "setup" && client && saved && accounts && (
        <SetupView
          data={ownSetup(saved, accounts, reconnect?.accountId === item ? reconnect : undefined)}
          saved={saved}
          focusAccount={item}
          onConnect={beginConnect && ((account) => beginConnect({ view: "setup", accountId: account.id, platform: account.platform }))}
          connecting={connecting}
          login={login}
          connectionWarning={connectionWarning}
          onLater={() => go("today")}
          onFinish={async (result) => {
            // The engine saves all of it first; only then is Set up done and Today shown.
            await client.saveMediaSetup(setupBody(result));
            await refresh();
            go("today");
          }}
        />
      )}
      {shown === "team" && client && <Team client={client} onSettings={onSettings} />}
      {shown === "pause" && client && engineAccounts && target && (
        <Pause key={target.id} client={client} account={target} accounts={engineAccounts} onChanged={refresh} onOpen={(id) => go("pause", id)} onResumed={() => go("accounts", target.id)} />
      )}
      {shown === "replies" && client && <MediaReplies client={client} />}
      {(shown === "calendar" || shown === "drafts") && calendar && <CalendarArea view={shown} calendar={calendar} visit={visit} onAccounts={() => go("accounts")} />}
    </>
  );
}
