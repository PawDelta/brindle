/* A design someone else shared, opened from the Inbox's "Review requested" card: the doc screen
   (PlanReader.tsx) on the Library's copy. Read, comment, suggest,
   vote and approve as far as the Library lets this account. The author starts the build. Editing is
   offered only where the doc's text is live and the Library lets this account write: the live
   text, never a revision of its own. The document lives in memory and access is checked again
   while open. The daemon holds pending review changes for this account. */

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { LibraryPerson, PlanDeliveryItem, SharedDesign } from "../../../api/client";
import { DaemonError } from "../../../api/errors";
import { OrgSwitchPrompt } from "../../../components/OrgSwitchPrompt";
import { designLinkTarget } from "./ShareLink";
import { ReaderClientContext, reviewChannel, type DesignReaderClient } from "./readerClient";
import { BackButton, useEscBack } from "./chrome";
import { sharedPlanUnavailable, sharedSource } from "./docSource";
import { ReaderBar } from "./DocBar";
import { PlanLoading } from "./PlanLoading";
import { DesignDoc, MODES, useDoc, type Mode, type Teammate } from "./PlanReader";
import type { Work } from "./WorkPanel";
import { displayName, OwnName } from "./PlanCards";
import { AccessRequest } from "./AccessRequest";
import { PlanDeliveryProvider, UnattachedSentNotes } from "./PlanDelivery";

/* How often a design open here is read again: what teammates wrote, and whether it can still be opened. */
const READ_EVERY_MS = 30_000;

function observeVisibleReads(read: () => void) {
  let timer: ReturnType<typeof setInterval> | undefined;
  const update = (event?: Event) => {
    clearInterval(timer);
    timer = undefined;
    if (document.visibilityState === "hidden") return;
    // Recheck permissions and review changes as soon as the reader returns to view.
    if (event) read();
    timer = setInterval(read, READ_EVERY_MS);
  };
  update();
  document.addEventListener("visibilitychange", update);
  window.addEventListener("online", update);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", update);
    window.removeEventListener("online", update);
  };
}

const changeNames: Record<string, string> = { "/votes": "Pick", "/comments": "Comment", "/suggestions": "Suggestion", "/sign-offs": "Approval" };

/* Who wrote and voted, by name where the org's directory knows them. */
function named(doc: SharedDesign, directory: LibraryPerson[]): SharedDesign {
  const names = { ...doc.teammate_names };
  for (const person of directory) {
    const saved = names[person.sub];
    // A directory row may carry only an email as its name: a real name saved with the plan wins.
    const known = [displayName({ ...person, email: null }), saved !== "A teammate" ? saved : "", person.email].filter((n): n is string => !!n);
    names[person.sub] = known.find((n) => !n.includes("@")) ?? known[0] ?? "A teammate";
  }
  const name = (who: string, label?: string | null) => who === "person" ? null
    : (names[who] !== "A teammate" && names[who]) || (label !== "A teammate" && label) || "A teammate";
  return {
    ...doc,
    signed_off: doc.signed_off || doc.outbox?.some(item => item.state === "waiting" && item.tail === "/sign-offs" && item.body.rev === doc.rev),
    decisions: doc.decisions.map(d => {
      const pick = doc.outbox?.filter(item => item.tail === "/votes" && item.body.rev === doc.rev && item.body.decision === d.id).at(-1);
      if (!pick || pick.state === "sent" || pick.state === "unconfirmed") return d;
      return { ...d, confirmed: pick.state === "refused" ? null : pick.body.option };
    }),
    teammate_names: names,
    threads: doc.threads?.map((t) => ({ ...t, author_name: name(t.author, t.author_name), replies: t.replies?.map((r) => ({ ...r, author_name: name(r.author, r.author_name) })) })),
  };
}

export function SharedDesignReader({ client, docId, title, repo, onBack, onOpenAccount, refresh, backLabel, hideSidebar = false, fromWorkRequest, work, actions }: {
  /* The design through its host's server (readerClient.ts). */
  client: DesignReaderClient;
  /* The design's work items, when it was opened from the Library. */
  work?: Work;
  docId: string;
  /* The card's title, while the first read is out. */
  title?: string;
  repo?: string;
  onBack(): void;
  onOpenAccount?(): void;
  refresh?(): Promise<void>;
  /* Where Back goes, in words ("Library"). */
  backLabel?: string | ((doc: SharedDesign | null) => string);
  /* Use the full page width when the route hides the app sidebar. */
  hideSidebar?: boolean;
  fromWorkRequest?: boolean;
  /* The host's own toolbar actions, after the reader's (the website's Export). */
  actions?: ReactNode | ((doc: SharedDesign) => ReactNode);
}) {
  useEscBack(onBack);
  const account = useRef<string | undefined>(undefined);
  const [sending, setSending] = useState<{ docId: string; me?: string; item: PlanDeliveryItem } | null>(null);
  const source = useMemo(() => sharedSource(client, docId, repo, item => {
    const pending = item && { docId, me: account.current, item };
    setSending(previous => pending ?? (previous?.docId === docId ? null : previous));
  }), [client, docId, repo]);
  const [mode, setMode] = useState<Mode>("viewing");
  const [directory, setDirectory] = useState<LibraryPerson[]>([]);
  const [orgVersion, setOrgVersion] = useState(0);
  useEffect(() => {
    let live = true;
    client.libraryPeople().then((got) => { if (live) setDirectory(got.people); }, () => {});
    return () => { live = false; };
  }, [client, orgVersion]);
  const [failure, setFailure] = useState<{ source: typeof source; error: DaemonError } | null>(null);
  const { doc, error, writes } = useDoc(source, orgVersion, e => {
    setFailure(e instanceof DaemonError ? { source, error: e } : null);
  }, observeVisibleReads);
  account.current = doc?.me;
  useEffect(() => {
    if (doc?.id !== docId || !doc.me) return;
    const ids = doc.outbox?.filter(item => item.state === "sent").map(item => item.client_id);
    if (ids?.length) void client.acknowledgeDesignReceipts?.(docId, doc.me, ids, repo).catch(() => {});
  }, [client, doc, docId, repo]);
  const shown = useMemo(() => {
    if (!doc) return null;
    const current = sending?.docId === doc.id && sending.me === doc.me
      && !doc.outbox?.some(item => item.client_id === sending.item.client_id)
      ? { ...doc, outbox: [...(doc.outbox ?? []), sending.item] } : doc;
    return { ...named(current, directory), title: title ?? doc.title };
  }, [doc, directory, title, sending]);
  // Editing is the live text, typed with everyone: only on a host that co-edits (readerClient.ts).
  const coEdits = !!client.visualLive;
  const allowed = (m: Mode) => m === "viewing" || (!!shown?.can_suggest && m === "suggesting") || (m === "editing" && !!shown?.can_edit && coEdits);
  const current = allowed(mode) ? mode : "viewing";
  const teammate: Teammate | undefined = shown ? {
    me: shown.me,
    rights: { comment: shown.can_comment ?? false, suggest: shown.can_suggest ?? false, signOff: shown.can_sign_off ?? false },
    signOff: shown.sign_off,
    signOffs: shown.sign_offs,
    signedOff: shown.signed_off ?? false,
    author: shown.author ?? null,
    directory,
  } : undefined;
  const lead = (
    <>
      <BackButton onBack={onBack} label={typeof backLabel === "function" ? backLabel(shown) : backLabel} />
      <UnattachedSentNotes />
      <span className="mx-1 h-5 w-px bg-line" aria-hidden />
    </>
  );
  const heading = title ?? shown?.title ?? "Plan";
  const unavailable = fromWorkRequest && failure?.source === source ? sharedPlanUnavailable(failure.error) : null;
  return (
    <ReaderClientContext.Provider value={client}>
    <OwnName.Provider value={(shown?.me && shown.teammate_names?.[shown.me] !== "A teammate" && shown.teammate_names?.[shown.me]) || ""}>
    <div className={`flex min-h-0 min-w-0 flex-1 flex-col ${hideSidebar ? "w-full" : ""}`} data-testid="shared-design-reader">
      {doc && shown && teammate ? (
        <PlanDeliveryProvider key={shown.id} rev={shown.rev} items={shown.outbox ?? []}><DesignDoc source={source} teammate={teammate} plan={shown} mode={current} writes={writes} work={work}
          shareLink={shown.can_edit ? designLinkTarget(client, docId, repo) : undefined}
          liveClient={reviewChannel(client) ?? undefined}
          chrome={{ lead, title: heading, actions: <><AccessRequest key={docId} client={client} doc={doc} repo={repo} />{typeof actions === "function" ? actions(shown) : actions}</>, modes: MODES.map((m) => m.id === "viewing" && !shown.can_comment ? { ...m, hint: "Read this plan" } : m), allowed, onMode: setMode }} /></PlanDeliveryProvider>
      ) : error ? (
        <>
          <ReaderBar lead={lead} title={heading} />
          {error && failure?.source === source && failure.error.refusedChanges?.map(item =>
            <p key={item.client_id} data-state="refused" className="px-s3 text-sm text-ink-2">
              <strong>Not sent</strong> · {changeNames[item.tail]} · Revision {item.rev}
            </p>)}
          {error && failure?.source === source && failure.error.unconfirmedChanges?.map(item =>
            <p key={item.client_id} data-state="unconfirmed" className="px-s3 text-sm text-ink-2">
              <strong>Delivery unconfirmed</strong> · {changeNames[item.tail]} · Revision {item.rev}. Delivery will be checked when access returns.
            </p>)}
          <div className="mx-s3 max-w-[780px] pt-8">
            {unavailable ? <p className="pb-s3 text-sm text-ink-3" role="status" data-state="plan-unavailable">{unavailable}</p>
              : <p className="pb-s3 text-sm text-ink-3" role="alert">{error}</p>}
            <OrgSwitchPrompt key={docId} client={client} surface="plan" refresh={refresh}
              onOpenAccount={onOpenAccount} onSwitched={() => setOrgVersion(version => version + 1)} />
          </div>
        </>
      ) : (
        <PlanLoading lead={lead} title={heading} history={!!source.history} />
      )}
    </div>
    </OwnName.Provider>
    </ReaderClientContext.Provider>
  );
}
