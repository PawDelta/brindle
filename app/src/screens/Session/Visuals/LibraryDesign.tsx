/* A design opened from the Library (Knowledge/DocsView), in the one reader. Whose design it is
   decides which side of it opens: one shared from this machine is the author's own (its plan
   here, PlanReader: sharing, Freeze and Reopen, the build); anyone else's is a teammate's
   (SharedDesignReader: what the Library lets this account do, Editing where it may write). */

import { useCallback, useEffect, useState, type ReactNode } from "react";
import { ReaderOwnership } from "../../Library/PlanOwnership";
import { DaemonError, type DaemonClient, type LocalPlanDraft, type Plan, type VisualDTO } from "../../../api/client";
import type { PlanLastReleaseDTO } from "../../../api/schema";
import { LastRelease } from "./DocHistory";
import { OrgSwitchPrompt } from "../../../components/OrgSwitchPrompt";
import { BackButton, message, useMarkVisualRead } from "./chrome";
import { button } from "../../../components/ui";
import { PlanLoading } from "./PlanLoading";
import { PlanReader } from "./PlanReader";
import { SharedDesignReader } from "./SharedDesignReader";
import { sharedPlanUnavailable } from "./docSource";
import { appReaderClient } from "./readerClient";
import { SessionPlan, VisualReader } from "./VisualReader";
import { VisualLinkContext } from "./link";
import { useWork } from "./WorkPanel";

type Whose = { kind: "asking" } | { kind: "author"; visual: VisualDTO } | { kind: "teammate" } | { kind: "failed"; error: string };

function LinkedVisual({ client, root, id, repo, back }: {
  client: DaemonClient; root: string; id: string; repo?: string; back(): void;
}) {
  const [visual, setVisual] = useState<VisualDTO | null>();
  useEffect(() => {
    let live = true;
    client.visuals(root).then((rows) => {
      if (live) setVisual(rows.find((row) => row.id === id && row.kind !== "plan") ?? null);
    }, () => { if (live) setVisual(null); });
    return () => { live = false; };
  }, [client, root, id]);
  return <VisualReader client={client} repo={repo} visual={visual ?? null} loading={visual === undefined} onBack={back} onAnswered={setVisual} />;
}

export function LibraryDesign({ client, docId, title, repo, draft, localPlan, initialShare, version, onBack, onOpenAccount, refresh, backLabel = "Library", hideSidebar = false, fromWorkRequest }: {
  client: DaemonClient;
  docId: string;
  title?: string;
  repo?: string;
  draft?: LocalPlanDraft;
  localPlan?: boolean;
  initialShare?: boolean;
  /* An archived version picked in the Library: the author's reader opens on it, read-only. */
  version?: { version: number; readOnly: true };
  onBack(): void;
  onOpenAccount?(): void;
  refresh?(): Promise<void>;
  /* Where Back goes, in words. */
  backLabel?: string;
  /* Use the full page width when the route hides the app sidebar. */
  hideSidebar?: boolean;
  fromWorkRequest?: boolean;
}) {
  const draftSession = draft?.session;
  const localOnly = !!draftSession || !!localPlan;
  const work = useWork(client, localOnly ? undefined : docId, repo);
  const [loaded, setLoaded] = useState<{ id: string; whose: Whose } | null>(null);
  const [linked, setLinked] = useState<{ doc: string; id: string } | null>(null);
  // A teammate's earlier version was asked for, and the person chose the latest instead.
  const [latestFor, setLatestFor] = useState<string | null>(null);
  const asked = version ? `${docId}:${version.version}` : null;
  const latest = asked !== null && latestFor === asked;
  // The first render for another doc precedes its effect: never hand the previous plan to it.
  const whose: Whose = loaded?.id === docId ? loaded.whose : { kind: "asking" };
  useMarkVisualRead(client, whose.kind === "author" ? whose.visual : null);
  // Who owns a shared approved plan, with the board's actions on it; a local draft has none. While
  // that strip offers a Build, it is the plan's only one: the author's reader hides its own button.
  const [ownedHere, setOwnedHere] = useState(false);
  const [shippedThere, setShippedThere] = useState(true);     // the same of its Mark and Undo shipped, until it is read
  // The author's own copy's state, as its reader last read it: a copy that changed hands is `taken`.
  const [local, setLocal] = useState<{ plan: string; state: Plan["state"]; phase?: Plan["phase"]; rev?: number | null } | null>(null);
  const onPlanState = useCallback((plan: string, state: Plan["state"], phase?: Plan["phase"], _doc?: string | null, rev?: number | null) => setLocal((had) => (had?.plan === plan && had.state === state && had.phase === phase && had.rev === rev ? had : { plan, state, phase, rev })), []);
  const [lastRelease, setLastRelease] = useState<PlanLastReleaseDTO | null>(null);
  const authorPlan = whose.kind === "author" ? whose.visual.id : null;
  // The author's reader changes versions itself, so it says which is on screen; `version` is only where it opens.
  const [shownVersion, setShownVersion] = useState<{ doc: string; archived: boolean } | null>(null);
  const onArchived = useCallback((archived: boolean) => setShownVersion({ doc: docId, archived }), [docId]);
  const archived = whose.kind === "author" && (shownVersion?.doc === docId ? shownVersion.archived : !!version);
  const owned = (reader: ReactNode) => localOnly ? reader : (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <ReaderOwnership client={client} docId={docId} repo={repo} readOnly={archived} onActive={setOwnedHere} onShips={setShippedThere} onLastRelease={setLastRelease}
        localState={local && local.plan === authorPlan ? local.state : undefined} localPhase={!authorPlan ? undefined : local?.plan === authorPlan ? local.phase : null} localRev={local?.plan === authorPlan ? local?.rev : undefined} />
      <LastRelease.Provider value={lastRelease}>{reader}</LastRelease.Provider>
    </div>
  );
  useEffect(() => {
    let live = true;
    setLoaded(null);
    const read = localOnly ? (async () => {
      const session = draftSession ?? (await client.plan(docId)).session;
      const visuals = await client.visuals(session);
      const plan = visuals.find((visual) => visual.id === docId && visual.kind === "plan");
      if (!plan) throw new Error("This plan is no longer available.");
      return plan;
    })() : client.libraryDesignPlan(docId);
    read.then(
      (visual) => { if (live) setLoaded({ id: docId, whose: { kind: "author", visual } }); },
      (e) => {
        if (!live) return;
        const shared = !localOnly && e instanceof DaemonError && (e.status === 404 || (fromWorkRequest && sharedPlanUnavailable(e)));
        setLoaded({ id: docId, whose: shared ? { kind: "teammate" } : { kind: "failed", error: message(e) } });
      },
    );
    return () => { live = false; };
  }, [client, docId, draftSession, localOnly, fromWorkRequest]);
  if (whose.kind === "author") {
    if (linked?.doc === docId) return <LinkedVisual key={`${docId}:${linked.id}`} client={client} root={whose.visual.session} id={linked.id} repo={draft?.repo ?? repo} back={() => setLinked(null)} />;
    const plan = { client: appReaderClient(client), visual: whose.visual, repo: draft?.repo ?? repo, onBack, backLabel, hideSidebar, work, initialShare, initialVersion: version?.version,
      onChanged: (visual: VisualDTO) => setLoaded({ id: docId, whose: { kind: "author", visual } }) };
    const key = version?.version ?? "current";
    const reader = <VisualLinkContext.Provider value={(id) => setLinked({ doc: docId, id })}>
      {/* A draft's row stands for its saved copy too, which its reader asks the Library about. */}
      {localOnly ? <SessionPlan key={key} {...plan} />
        : <PlanReader key={key} {...plan} buildElsewhere={ownedHere} shipElsewhere={shippedThere} onPlanState={onPlanState} onArchived={onArchived} />}
    </VisualLinkContext.Provider>;
    // A plan shared from here that the Library of the org signed in now doesn't list: the author still
    // has it, and the prompt (shown only while they're in another org) switches back to the org it was shared under.
    if (!draft?.shared) return owned(reader);
    return (
      <div className="flex min-h-0 flex-1 flex-col">
        <OrgSwitchPrompt key={docId} client={client} surface="share" org={draft.org} className="mx-s3" refresh={refresh} onOpenAccount={onOpenAccount} />
        {reader}
      </div>
    );
  }
  // A teammate's earlier version: this reader has no read-only view of it, and the live latest
  // (with its sign-off) must never stand in for the version picked. Said so, with the way to the latest.
  if (whose.kind === "teammate" && version && !latest) {
    return (
      <div className={`flex min-h-0 min-w-0 flex-1 flex-col ${hideSidebar ? "w-full" : ""}`}>
        <div className="flex items-center gap-1 border-b border-line px-s2 py-1.5">
          <BackButton onBack={onBack} label={backLabel} />
        </div>
        <div role="alert" data-state="version-unavailable" data-version={version.version} className="grid justify-items-start gap-2 p-s3 text-sm text-ink-2">
          <p className="m-0">{`Version ${version.version} of a teammate's plan opens only for its author. You can read the latest version.`}</p>
          <button type="button" className={button} data-testid="plan-version-current" onClick={() => setLatestFor(asked)}>Open the latest</button>
        </div>
      </div>
    );
  }
  if (whose.kind === "teammate") return owned(<SharedDesignReader client={appReaderClient(client)} docId={docId} title={title} repo={repo} onBack={onBack} onOpenAccount={onOpenAccount} refresh={refresh} backLabel={backLabel} hideSidebar={hideSidebar} fromWorkRequest={fromWorkRequest} work={work} />);
  if (whose.kind === "failed") return <p className="p-s3 text-sm text-ink-3" role="alert">{`Couldn't open this plan: ${whose.error}`}</p>;
  return (
    <div className={`flex min-h-0 min-w-0 flex-1 flex-col ${hideSidebar ? "w-full" : ""}`}>
      <PlanLoading title={title ?? "Plan"} lead={<>
        <BackButton onBack={onBack} label={backLabel} />
        <span className="mx-1 h-5 w-px bg-line" aria-hidden />
      </>} />
    </div>
  );
}
