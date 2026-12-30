/* The Library's designs (library-redesign option A, states 1 and 2): a title naming what the
   sidebar picked (All designs, a stage, a repo or a folder) with a List / Board switch, one search
   box, one filter row (scope, author, reviewer, when it changed) and then the designs, as a table
   (screens/Library/LibraryList) or as columns by stage (LibraryBoard). Both views are the same
   Library: switching keeps the search, the filters and the folder picked, and the view is
   remembered on this device. Stage lives only in the sidebar, scope only in the filter row. A
   search also reaches repo decisions, indexed document passages and kept visuals, listed under
   the designs. The foot says in one line what the docs did. A row or card opens the design's
   saved text beside its record (Reader). */

import { memo, Profiler, useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { DaemonError, type AnalysisDoc, type AnalysisDocDetail, type DaemonClient, type DocResults, type DocScope, type FolderGroup, type LocalPlanDraft } from "../../api/client";
import { sharedDocs, sharedFolders, sharedScopes } from "../../api/libraryReads";
import { libraryTiming, libraryTimingEnabled } from "../../api/libraryTiming";
import type { PickFolder } from "../../api/open";
import type { RepoDTO } from "../../api/schema";
import { plain } from "../../api/wording";
import { shortcut } from "../../lib/platform";
import { BrindleAvatar } from "../../components/BrindleAvatar";
import { button, card, h2, label, notice, pill, quiet } from "../../components/ui";
import { ChevronDownIcon, SearchIcon, ShareIcon } from "../../components/icons";
import { ExportMenu, type ExportClient } from "./ExportMenu";
import { Markdown } from "./Markdown";
import { docMatch, useLibrarySearch, type LibraryHit, type SearchClient } from "./librarySearch";
import { ReaderChrome } from "../Session/Visuals/VisualReader";
import { useDocZoom } from "../Session/Visuals/DocZoom";
import { libraryChanged, setReaderDoc, useLibraryChanges, useLibraryPicks, useLibraryPlanChanges, useLibrarySignIn } from "../../store/libraryReader";
import { LIBRARY_STAGES, type LibraryStage } from "../../routes";
import { atStage, boardChannel, boardChannels, folderOf, folderPlacement, groupDocs, inBoardScope, placedFolders, repoName, scopeName, scopeSpec, signOffRows, withScopes, type DesignRecord, type GroupBy, type Queue } from "../Library/libraryStages";
import { useLibraryRecords } from "../../components/useLibraryRecords";
import { useLibraryDocs } from "../../components/useLibraryDocs";
import type { ChatConvDTO } from "../../store/chat";
import { lastConv } from "../../store/storage";
import { StoreContext } from "../../store/useStore";
import { LibraryList, type LibraryListClient } from "../Library/LibraryList";
import { LibraryBoard, localCardIds } from "../Library/LibraryBoard";
import type { TaskClient, TaskDraft } from "../Library/BoardTaskWindow";
import { useOwnership } from "../Library/PlanOwnership";
import { useAskTeammate } from "../Library/AskTeammate";   // l2
import { useLibraryChat } from "../Library/useLibraryChat";
import { channelBoardRows, channelPlanLinks } from "../Chat/channelPlans";
import { useChatWindow } from "../Chat/useChat";
import { useChannelPlanFeed, type ChannelPlanFeedClient } from "../Chat/useChannelPlanFeed";
import { detailPeople, givenName, peopleOptions, usePeople, useWho, WhoContext, type PlanPeople } from "../Library/people";

export type DocsClient = Pick<DaemonClient, "docs" | "docScopes" | "doc" | "docResults" | "shareDoc" | "unshareDoc" | "deleteDoc"> & Partial<Pick<DaemonClient, "libraryFolders">> & ExportClient & SearchClient & LibraryListClient & TaskClient
  & Partial<Pick<DaemonClient, "meta" | "account" | "takePlan" | "assignPlan" | "buildFromBoard" | "releasePlan" | "adminReleasePlan" | "designPeople">>
  & Partial<ChannelPlanFeedClient & Pick<DaemonClient, "chatAskTeammate" | "chatMessages">>;   // l2: Ask a teammate

const ReaderMarkdown = memo(Markdown);

function ReaderTiming({ label, children }: { label: "plan-render" | "design-render"; children: ReactNode }) {
  const root = useRef<HTMLDivElement>(null);
  const logged = useRef(false);
  const body = label === "plan-render" ? '[data-testid="doc-body"]' : '[data-testid="plan-doc"]';
  return <Profiler id={label} onRender={(_id, _phase, elapsed, _base, started) => {
    if (logged.current || !root.current?.querySelector(body)) return;
    logged.current = true;
    libraryTiming(label, started, elapsed, 0, 0);
  }}><div className="contents" ref={root}>{children}</div></Profiler>;
}

function profileReader(id: string, label: "plan-render" | "design-render", reader: ReactNode) {
  return libraryTimingEnabled() ? <ReaderTiming key={id} label={label}>{reader}</ReaderTiming> : reader;
}

function RecordAuthor({ author, name }: { author: string; name?: string | null }) {
  const who = useWho();
  if (author !== "supervisor") return <>{author && (givenName(author, name) ?? who(author))}</>;
  return <span className="inline-flex items-center gap-1 align-middle" data-author="brindle"><BrindleAvatar small />brindle</span>;
}

export interface DocsViewProps {
  client: DocsClient;
  /* The repo whose account reads the Library (the docs themselves are every repo's). */
  repo?: string;
  /* Only this session's docs (its root agent id). */
  session?: string;
  /* A doc to open in the reader on arrival. */
  doc?: string;
  pickFolder?: PickFolder;
  /* Team chat r2: the channel whose board order the board shows and saves, and a card to bring into view. */
  conv?: string;
  channelPlans?: string;
  onPickChannel?(conv: string | undefined): void;
  onOpenTaskLink?(url: string): void;
  refresh?(): Promise<void>;
  card?: string;
  /* A part of that card's plan, to open it at. */
  part?: string;
  /* What the sidebar picked: a stage, a folder (libraryStages.folderKey) or a repo (its root). */
  stage?: LibraryStage;
  archived?: boolean;
  folder?: string;
  inRepo?: string;
  /* What the person's own queue says of each design (libraryStages.docQueue). */
  queue?: Queue;
  /* The repos the app knows, for their names. */
  repos?: Pick<RepoDTO, "name" | "repo_root">[] | null;
  /* Back to the session the person came from; the filter's chip clears only the filter. */
  onBack?(): void;
  /* A design opens in the design reader (Session/Visuals/SharedDesignReader), here in the Library:
     Back comes back to this list as it was. `design`: `doc` is one, before the list says so.
     `version`: an archived version picked in the list, which the reader opens read-only. */
  designReader?(id: string, title: string | undefined, onBack: () => void, repo: string | undefined,
    options?: { draft?: LocalPlanDraft; initialShare?: boolean; version?: ArchivedVersion }): ReactNode;
  design?: boolean;
}

const message = (e: unknown) => plain(e instanceof Error ? e.message : String(e));

const VIEW_KEY = "brindle.library.view";
type Layout = "list" | "board";
/* An archived version, as the Library's list opens it (LibraryList's onOpen): by its number, read-only. */
type ArchivedVersion = { version: number; readOnly: true };
/* List or Board, as the person last left it on this device: the board until they pick the list (UC-45, the
   Library opens on its board). */
function readLayout(): Layout {
  try {
    return localStorage.getItem(VIEW_KEY) === "list" ? "list" : "board";
  } catch {
    return "board";
  }
}

const NO_CONVS: Record<string, ChatConvDTO> = {};
const NO_ORDER: string[] = [];

/* The person's Team chat conversations and the channels a board can order by (libraryStages.boardChannels),
   from the app's store; none where there is no store (Team chat off, or a screen shown on its own). */
function useBoardChannels(repo?: string | null) {
  const store = useContext(StoreContext);
  const subscribe = useCallback((listener: () => void) => (store ? store.subscribe(listener) : () => undefined), [store]);
  const convs = useSyncExternalStore(subscribe, () => store?.getState().chat.convs ?? NO_CONVS);
  const order = useSyncExternalStore(subscribe, () => store?.getState().chat.order ?? NO_ORDER);
  return useMemo(() => ({
    convs, channels: boardChannels(convs, order, repo),
    allChannels: order.flatMap((id) => {
      const row = convs[id];
      return row?.type === "channel" && !row.ended_at && row.state !== "archived" ? [{ conv: id, name: row.name || id }] : [];
    }),
  }), [convs, order, repo]);
}

/* "Oct 12": a server time (seconds, milliseconds or an ISO string) as a short date. */
export function shortDate(v: number | string | undefined): string | null {
  if (v === undefined || v === null || v === "") return null;
  const ms = typeof v === "number" ? (v < 1e12 ? v * 1000 : v) : Date.parse(v);
  return Number.isNaN(ms) ? null : new Date(ms).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

const notEntitled = (e: unknown) => e instanceof DaemonError && e.code === "not_entitled";

/* Whether a listed doc is a design, which opens in the design reader (the author's plan, a
   reviewer's Approve, comments and decisions), the same one the Inbox opens it in: the daemon
   marks it, the Library gives this reader's grants on designs alone, and a design's record carries
   its review state (`ready`). Anything else opens in the doc reader, which has no review actions. */
function isDesign(doc: AnalysisDoc | undefined, record: DesignRecord | null | undefined): boolean {
  return doc?.kind === "design" || doc?.can_edit !== undefined || doc?.can_comment !== undefined || typeof record?.design?.ready === "boolean";
}

/* The results panel: what the docs did, or that there isn't enough to say yet. */
export function ResultsPanel({ results, error, docs }: { results: DocResults | null; error: string | null; docs: AnalysisDoc[] }) {
  const top = docs
    .filter((d) => (d.used_in_briefs ?? 0) > 0)
    .sort((a, b) => (b.used_in_briefs ?? 0) - (a.used_in_briefs ?? 0))
    .slice(0, 3);
  return (
    <section className={`${card} flex flex-col gap-s2 px-s2 py-s2`} aria-label="Results" data-testid="results">
      <header className="flex flex-wrap items-baseline gap-s1">
        <span className={label}>What your plans did{results ? ` · last ${results.days} days` : ""}</span>
      </header>
      {error && <p className="text-sm text-ink-3">Could not work out the results: {error}</p>}
      {!error && !results && <p className="text-sm text-ink-3">Working it out…</p>}
      {results && !results.enough && (
        <p className="text-sm text-ink-2" data-testid="results-not-enough">
          Not enough data yet. Results show once at least {results.minimum} finished tasks started from a brief and {results.minimum} similar tasks without one can be compared; so far {results.compared} and {results.similar}.
        </p>
      )}
      {results && results.enough && results.with_brief !== null && results.without_brief !== null && (
        <>
          <div className="grid gap-s1 sm:grid-cols-2">
            <div className="flex flex-col gap-0.5 rounded-md border border-line bg-canvas px-s2 py-s1">
              <span className="font-mono text-2xl tabular-nums">{results.briefed}</span>
              <span className="text-sm text-ink-2">tasks started from a brief</span>
              <span className="text-xs text-ink-3">of {plural(results.large, "large task")}</span>
            </div>
            <div className="flex flex-col gap-0.5 rounded-md border border-line bg-canvas px-s2 py-s1">
              <span className="font-mono text-2xl tabular-nums">{results.without_brief > 0 ? `${Math.round(((results.with_brief - results.without_brief) / results.without_brief) * 100)}%` : "—"}</span>
              <span className="text-sm text-ink-2">review rounds</span>
              <span className="text-xs text-ink-3">
                {results.with_brief.toFixed(1)} vs {results.without_brief.toFixed(1)} for similar tasks without one
              </span>
            </div>
          </div>
          <div className="flex flex-col gap-1 text-sm text-ink-2">
            <span className={label}>Review rounds per task</span>
            {[
              ["With a brief", results.with_brief, "bg-fawn"],
              ["Similar tasks, no brief", results.without_brief, "bg-ink-3"],
            ].map(([name, v, tone]) => (
              <div key={name as string} className="grid grid-cols-[10rem_minmax(0,1fr)_3rem] items-center gap-s1">
                <span>{name}</span>
                <span className="h-2.5 rounded-sm bg-line">
                  <span className={`block h-full rounded-sm ${tone}`} style={{ width: `${Math.min(100, ((v as number) / Math.max(results.with_brief!, results.without_brief!, 1)) * 100)}%` }} />
                </span>
                <span className="text-right font-mono text-xs">{(v as number).toFixed(1)}</span>
              </div>
            ))}
            <span className="text-xs text-ink-3">"Similar" means the same kind and size of task, in the same repo.</span>
          </div>
        </>
      )}
      {top.length > 0 && (
        <div className="flex flex-col gap-0.5">
          <span className={label}>Plans used most</span>
          {top.map((d) => (
            <div key={d.id} className="flex justify-between gap-s1 text-sm text-ink-2">
              <span>{d.title || d.id}</span>
              <span className="font-mono text-xs text-ink-3">used in {plural(d.used_in_briefs!, "brief")}</span>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

interface ReaderProps {
  client: DocsClient;
  repo?: string;
  id: string;
  /* Scopes the person can share into (their own is left out). */
  targets: DocScope[];
  /* Titles of the docs listed, for its connected docs (by id). */
  titles: Map<string, string>;
  pickFolder?: PickFolder;
  onBack(): void;
  onDeleted(): void;
  onOpen(id: string): void;
  /* The scopes the doc turned out to be in, so the view learns teams from it. */
  onScopes(scopes: DocScope[]): void;
  /* A locally indexed document, shown from its own text rather than fetched as an analysis doc; it can't be shared, exported or deleted. */
  local?: { title: string; markdown: string };
  /* The people the doc turned out to show, for the view's lookup (Library/people). */
  onRead?(people: PlanPeople): void;
}

/* The doc as written, and beside it what the server read from it. */
export function Reader({ client, repo, id, targets, titles, pickFolder, onBack, onDeleted, onOpen, onScopes, local, onRead }: ReaderProps) {
  const who = useWho();
  const [doc, setDoc] = useState<AnalysisDocDetail | null>(
    local ? ({ id, title: local.title, files: [{ name: "", md: local.markdown }], shared_with: [] } as unknown as AnalysisDocDetail) : null,
  );
  const [error, setError] = useState<string | null>(null);
  const [menu, setMenu] = useState<"share" | "export" | "delete" | null>(null);
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<string | null>(null);
  const [stranded, setStranded] = useState<string | null>(null);
  const [readVersion, setReadVersion] = useState(0);
  const reload = () => setReadVersion((version) => version + 1);
  const zoom = useDocZoom("library");

  useEffect(() => {
    if (local) return;
    let live = true;
    let shown = false;
    const show = (d: AnalysisDocDetail) => {
      if (!live) return;
      setDoc(d);
      setError(null);
      onRead?.(detailPeople(id, d));
      if (!shown) {
        shown = true;
        onScopes([...(d.scope ? [d.scope] : []), ...d.shared_with]);
      }
    };
    client.doc(id, repo, show).then(
      show,
      (e: unknown) => live && setError(message(e)),
    );
    return () => { live = false; };
  }, [client, id, repo, onScopes, onRead, local, readVersion]);

  /* `what` answers what to say, or null to keep its menu open for a further step. */
  const act = async (what: () => Promise<string | null>) => {
    setBusy(true);
    setSaid(null);
    try {
      const said = await what();
      if (said === null) return;
      setSaid(said);
      setMenu(null);
    } catch (e) {
      setSaid(message(e));
    } finally {
      setBusy(false);
    }
  };

  const share = (s: DocScope, on: boolean) =>
    act(async () => {
      if (on) await client.shareDoc(id, scopeSpec(s));
      else await client.unshareDoc(id, scopeSpec(s));
      reload();
      return on ? `Shared with ${scopeName(s)}.` : `No longer shared with ${scopeName(s)}.`;
    });

  /* A doc an open plan is shared through comes back refused with why; the second press confirms. */
  const remove = () =>
    act(async () => {
      try {
        await client.deleteDoc(id, stranded !== null);
      } catch (e) {
        if (!(e instanceof DaemonError && e.code === "shared_plan")) throw e;
        setStranded(e.message);
        return null;     // the delete card stays open, now asking to stop sharing
      }
      onDeleted();
      return "Deleted.";
    });

  const files = doc?.files ?? [];
  const shared = new Set((doc?.shared_with ?? []).map(scopeSpec));
  /* Where it can go (the scopes list's can_share) and where it already is, never its owner's scope. */
  const shareTo = withScopes(targets, doc?.shared_with ?? []).filter(
    (s) => s.kind !== "user" && (!doc?.scope || scopeSpec(doc.scope) !== scopeSpec(s)) && (s.can_share || shared.has(scopeSpec(s))),
  );
  const connected: [string, string][] = [
    ...(doc?.supersedes ?? []).map((d): [string, string] => ["Replaces", d]),
    ...(doc?.superseded_by ? [["Replaced by", doc.superseded_by] as [string, string]] : []),
    ...(doc?.related ?? []).map((d): [string, string] => ["Related", d]),
  ];
  const mentions = doc?.mentions ?? [];
  const taken = doc?.verdict?.approved ? (doc.decisions ?? []).flatMap((d) => {
    const pick = doc.verdict?.picks?.[d.id] || d.mine;
    return pick ? [{ decision: d, pick }] : [];
  }) : [];

  return (
    <div {...zoom.rootProps} className="outline-none">
    <section className="flex flex-col gap-s2" aria-label="Plan" data-testid="reader">
      <div className="flex flex-wrap items-center justify-between gap-s1">
        <button type="button" className={quiet} onClick={onBack}>
          ← Library
        </button>
        <div className="flex flex-wrap items-center gap-s1">
        {zoom.controls}
        {!local && <div className="relative flex flex-wrap gap-1">
          <button type="button" className={button} disabled={!doc || busy} aria-expanded={menu === "share"} onClick={() => setMenu(menu === "share" ? null : "share")}>
            Share
          </button>
          <button type="button" className={`${button} pl-2.5 pr-2`} disabled={!doc || busy} aria-haspopup="true" aria-expanded={menu === "export"} onClick={() => setMenu(menu === "export" ? null : "export")}>
            <ShareIcon size={15} className="text-ink-2" />
            Export
            <ChevronDownIcon size={14} className={`text-ink-3 transition-transform duration-150 ${menu === "export" ? "rotate-180" : ""}`} />
          </button>
          <button type="button" className={`${quiet} text-ink`} disabled={!doc || busy} onClick={() => setMenu(menu === "delete" ? null : "delete")}>
            Delete
          </button>
        </div>}
        </div>
      </div>
      {menu === "share" && (
        <div className={`${card} flex flex-wrap items-center gap-1 px-s2 py-s1 text-sm`} role="group" aria-label="Share with">
          {shareTo.length === 0 && <span className="text-ink-2">There's no team or organization you can share into.</span>}
          {shareTo.map((s) => {
            const on = shared.has(scopeSpec(s));
            return (
              <button key={scopeSpec(s)} type="button" className={button} disabled={busy} onClick={() => void share(s, !on)}>
                {on ? `Stop sharing with ${scopeName(s)}` : `Share with ${scopeName(s)}`}
              </button>
            );
          })}
        </div>
      )}
      {menu === "export" && <ExportMenu client={client} id={id} title={doc?.title} repo={repo} pickFolder={pickFolder} onSaid={setSaid} />}
      {menu === "delete" && (
        <div role="alert" className={`${notice} flex flex-wrap items-center justify-between gap-s1`}>
          <span>{stranded ?? "Delete this plan from the library? Briefs stop using it. This can't be undone."}</span>
          <button type="button" className={button} disabled={busy} data-state={stranded ? "shared-plan" : undefined} onClick={() => void remove()}>
            {stranded ? "Stop sharing and delete" : "Delete for good"}
          </button>
        </div>
      )}
      {said && (
        <p role="status" className={notice}>
          {said}
        </p>
      )}
      {error && (
        <div role="alert" className={`${notice} flex items-center justify-between gap-s2`}>
          <span>Could not open the plan: {error}</span>
          <button type="button" className={button} onClick={reload}>
            Try again
          </button>
        </div>
      )}
      {!doc && !error && <p className="text-sm text-ink-3">Opening…</p>}
      {doc && (
        <div className="grid gap-s2 lg:grid-cols-[minmax(0,1fr)_16rem]">
          <article className={`${card} flex min-w-0 flex-col gap-s2 px-s3 py-s2`} data-testid="doc-body" data-zoom={zoom.zoom} style={zoom.bodyStyle}>
            <h2 className="text-xl font-semibold tracking-tight">{doc.title || doc.id}</h2>
            {files.map((f, i) => (
              <div key={`${f.name}${i}`} className="flex flex-col gap-s1">
                {files.length > 1 && f.name && <span className={`${label} border-t border-line pt-s1`}>{f.name}</span>}
                <ReaderMarkdown text={f.md} />
              </div>
            ))}
          </article>
          <aside className="flex min-w-0 flex-col gap-s1 text-sm" aria-label="Plan record">
            {!!doc.revisions?.length && <section className={`${card} flex flex-col gap-1 px-s2 py-s1`} aria-label="Revisions">
              <h3 className={label}>Revisions</h3>
              {doc.revisions.map((r) => <div key={r.rev} data-revision={r.rev}><b>rev {r.rev}</b><span className="text-ink-3"> · <RecordAuthor author={r.author} /> · {shortDate(r.at)}</span><p>{r.source}{r.changed.length > 0 && ` · ${r.changed.join(", ")}`}</p></div>)}
            </section>}
            {taken.length > 0 && <section className={`${card} flex flex-col gap-1 px-s2 py-s1`} aria-label="Decisions taken">
              <h3 className={label}>Decisions taken</h3>
              {taken.map(({ decision: d, pick }) => <div key={d.id} data-decision={d.id}><b>{d.title}</b><p>{d.options.find((o) => o.id === pick)?.label ?? pick}</p></div>)}
            </section>}
            {signOffRows(doc.design).length > 0 && <section className={`${card} flex flex-col gap-1 px-s2 py-s1`} aria-label="Approvals">
              <h3 className={label}>Approvals</h3>
              {signOffRows(doc.design).map((r) => <div key={`${r.sub}@${r.rev ?? "waiting"}`} data-signoff={r.sub} data-signed={r.signed ? "yes" : "no"} data-rev={r.rev ?? ""}><b>{who(r.sub)}</b><span className="text-ink-3"> · {r.role}{r.rev !== undefined ? ` · approved rev ${r.rev}${r.signed ? "" : " (earlier)"}` : " · waiting"}</span></div>)}
            </section>}
            {!!doc.threads?.length && <section className={`${card} flex flex-col gap-1 px-s2 py-s1`} aria-label="Comments">
              <h3 className={label}>Comments</h3>
              {doc.threads.map((t) => <div key={t.id}><b><RecordAuthor author={t.author} name={t.author_name} /></b><p>{t.text}</p>{t.replies.map((r, i) => <p key={i} className="pl-s2 text-ink-2">{r.text}</p>)}</div>)}
            </section>}
            {doc.summary && (
              <div className={`${card} flex flex-col gap-1 border-line-strong px-s2 py-s1`}>
                <span className="flex items-center justify-between">
                  <span className={label}>At a glance</span>
                  <span className="font-mono text-[10.5px] uppercase text-ink-3">Generated</span>
                </span>
                <p className="text-ink-2">{doc.summary}</p>
              </div>
            )}
            {(doc.findings?.length ?? 0) > 0 && (
              <div className={`${card} flex flex-col gap-1 px-s2 py-s1`}>
                <span className={label}>Findings</span>
                <ul className="flex list-disc flex-col gap-0.5 pl-s2 text-ink-2">
                  {doc.findings!.map((f, i) => (
                    <li key={i}>{f}</li>
                  ))}
                </ul>
              </div>
            )}
            {(doc.open_questions?.length ?? 0) > 0 && (
              <div className={`${card} flex flex-col gap-1 px-s2 py-s1`}>
                <span className={label}>{doc.open_questions!.length === 1 ? "Open question" : "Open questions"}</span>
                <ul className="flex list-disc flex-col gap-0.5 pl-s2 text-ink">
                  {doc.open_questions!.map((q, i) => (
                    <li key={i}>{q}</li>
                  ))}
                </ul>
              </div>
            )}
            {(connected.length > 0 || mentions.length > 0) && (
              <div className={`${card} flex flex-col gap-1 px-s2 py-s1`}>
                <span className={label}>Connected</span>
                {connected.length > 0 && (
                  <ul className="flex flex-col gap-0.5 text-ink-2">
                    {connected.map(([relation, other]) => (
                      <li key={`${relation}${other}`}>
                        {relation}:{" "}
                        <button type="button" className="text-left text-ink underline decoration-line-strong hover:decoration-ink" data-connected={other} onClick={() => onOpen(other)}>
                          {titles.get(other) ?? other}
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
                {mentions.length > 0 && <span className="text-xs text-ink-3">Mentions: {mentions.join(" · ")}</span>}
              </div>
            )}
            {doc.used_in_briefs !== undefined && <div className={`${card} flex flex-col gap-1 px-s2 py-s1`}>
              <span className={label}>Used in briefs</span>
              <span className="text-xs text-ink-3">{(doc.used_in_briefs ?? 0) === 0 ? "Not yet" : plural(doc.used_in_briefs!, "time")}</span>
            </div>}
          </aside>
        </div>
      )}
    </section>
    </div>
  );
}

type Listing = { state: "loading" } | { state: "loaded"; docs: AnalysisDoc[]; asked: string } | { state: "unavailable"; error: string } | { state: "failed"; error: string };
const EMPTY_DOCS: AnalysisDoc[] = [];
const EMPTY_QUEUE: Queue = new Map();
const NO_FOLDERS: FolderGroup[] = [];

/* A filter as a chip: its name, or what is picked (then in the accent), over a native select
   laid on top unseen, so the chip is as wide as what it says rather than its longest option. */
function ChipSelect({ name, value, options, onChange }: { name: string; value: string; options: [string, string][]; onChange(value: string): void }) {
  const shown = options.find(([id]) => id === value)?.[1];
  return (
    <span className={`relative inline-flex items-center gap-[5px] rounded-full border px-[9px] py-0.5 text-xs focus-within:outline-2 focus-within:outline-ink ${value ? "border-transparent bg-here text-ink" : "border-line text-ink-2 hover:bg-surface-2"}`}>
      <span className="max-w-[14rem] truncate">{shown ?? name}</span>
      <ChevronDownIcon size={14} className={value ? "text-ink" : "text-ink-3"} />
      <select aria-label={name} value={value} onChange={(e) => onChange(e.target.value)} className="absolute inset-0 cursor-pointer appearance-none opacity-0">
        <option value="">{value ? `Any ${name.toLowerCase()}` : name}</option>
        {options.map(([id, text]) => <option key={id} value={id}>{text}</option>)}
      </select>
    </span>
  );
}

/* A segmented choice: one button pressed. */
function Seg<T extends string>({ name, value, options, onChange }: { name: string; value: T; options: [T, string][]; onChange(value: T): void }) {
  return (
    <span role="group" aria-label={name} className="inline-flex overflow-hidden rounded border border-line-strong text-xs">
      {options.map(([id, text]) => (
        <button key={id || "all"} type="button" aria-pressed={value === id} className={`px-2.5 py-0.5 ${value === id ? "bg-here font-medium text-ink" : "text-ink-3 hover:text-ink"}`} onClick={() => onChange(id)}>
          {text}
        </button>
      ))}
    </span>
  );
}

const signed = (n: number) => `${n < 0 ? "−" : "+"}${Math.abs(n)}%`;

export function DocsView(props: DocsViewProps) {
  const signIn = useLibrarySignIn();
  const chat = useLibraryChat();
  const filtered = props.channelPlans;
  // Drop the old listing, learned scopes, reader and pending effects together.
  return <>
    {filtered && chat?.fresh(filtered) && props.client.chatMessages && <ChannelBoardWindow client={props.client as DaemonClient} conv={filtered} />}
    <SignedInDocs key={JSON.stringify([signIn.key, !!props.archived])} {...props} signIn={signIn} />
  </>;
}

function ChannelBoardWindow({ client, conv }: { client: DaemonClient; conv: string }) {
  useChatWindow(client, conv);
  return null;
}

function SignedInDocs({ client, repo, session: initialSession, doc, pickFolder, stage, archived, folder, inRepo, queue = EMPTY_QUEUE, repos, onBack, designReader, design, conv, channelPlans, onPickChannel, onOpenTaskLink, refresh, card: focusCard, part: focusPart, signIn }: DocsViewProps & { signIn: ReturnType<typeof useLibrarySignIn> }) {
  const taskDraftState = useState(() => new Map<string, TaskDraft>());
  // Opened from a channel (its header) or for a card (a source): its board, whatever was last picked.
  // Archived plans are a list only.
  const [layout, setLayout] = useState<Layout>(() => (archived ? "list" : channelPlans || conv || focusCard ? "board" : readLayout()));
  // r2 (UC-46): the channel whose order the board shows, and the channels the person may switch it to.
  // Only channels that link the repository this Library is for: the one picked in the sidebar, else the one it
  // opened on (the session's, else the first); an order written here is that repository's channel's.
  const { convs: chatConvs, channels, allChannels } = useBoardChannels(inRepo ?? repo);
  const chat = useLibraryChat();
  const store = useContext(StoreContext);
  const messages = useSyncExternalStore(store?.subscribe ?? (() => () => undefined),
    () => channelPlans ? store?.getState().chat.open[channelPlans]?.messages : undefined);
  const activeChannel = channelPlans && chat?.fresh(channelPlans) ? chatConvs[channelPlans] : undefined;
  const { denied: channelFeedDenied, teamIds, openableIds, titles: titleOnly } = useChannelPlanFeed(client, channelPlans, chat);
  const [lastChannel] = useState(lastConv);
  const boardConv = boardChannel(channelPlans, channelPlans ?? conv, lastChannel, channels);
  const choices = inRepo || repo ? channels : allChannels;
  const boardChannelOf = boardConv || choices.length ? {
    conv: boardConv ?? "",
    name: boardConv ? chatConvs[boardConv]?.name || boardConv : "",
    channels: boardConv && !choices.some((c) => c.conv === boardConv)
      ? [{ conv: boardConv, name: chatConvs[boardConv]?.name || boardConv }, ...choices] : choices,
    filter: channelPlans,
    pick: (id: string) => onPickChannel?.(id || undefined),
  } : null;
  const pickLayout = (next: Layout) => {
    setLayout(next);
    try {
      localStorage.setItem(VIEW_KEY, next);
    } catch {
      // No storage: the view stays as picked for this window.
    }
  };
  const [scope, setScope] = useState("");
  const [query, setQuery] = useState("");
  const [author, setAuthor] = useState("");
  const [changed, setChanged] = useState("");
  const [groupBy, setGroupBy] = useState<GroupBy>("folder");
  const [showResults, setShowResults] = useState(false);
  const [sourceOpen, setSourceOpen] = useState<LibraryHit | null>(null);
  const [session, setSession] = useState(initialSession);
  const [listing, setListing] = useState<Listing>({ state: "loading" });
  const [results, setResults] = useState<DocResults | null>(null);
  const [resultsError, setResultsError] = useState<string | null>(null);
  const [opened, setOpened] = useState<{ id: string; draft?: LocalPlanDraft; initialShare?: boolean; version?: ArchivedVersion } | null>(doc ? { id: doc } : null);
  const open = opened?.id ?? null;
  const setOpen = useCallback((id: string | null) => setOpened(id ? { id } : null), []);
  // A row picked in the sidebar (a stage, a repo, a folder, All designs, even the one already picked)
  // closes whatever is open here and shows what was picked; the search and filters stay. Going to
  // Settings and back is not a pick: the design stays open.
  const picks = useLibraryPicks();
  const [seenPicks, setSeenPicks] = useState(picks);
  if (picks !== seenPicks) {
    setSeenPicks(picks);
    setOpen(null);
    setSourceOpen(null);
  }
  // The Library rail moves the design that is open here, so it is told which, and when none.
  useEffect(() => {
    setReaderDoc(sourceOpen || opened?.draft ? null : open);
  }, [open, opened?.draft, sourceOpen]);
  useEffect(() => () => setReaderDoc(null), []);
  /* The scopes the person reads (GET /analysis-docs/scopes: theirs, their teams', their
     org's, named, with can_share), plus any other a listed or opened doc is in; a chip
     stays while another is picked. */
  const [scopes, setScopes] = useState<DocScope[]>([]);
  const learn = useCallback((more: DocScope[]) => setScopes((had) => withScopes(had, more)), []);

  useEffect(() => {
    let live = true;
    sharedScopes(client, repo, signIn.key).then(
      (got) => { if (live && signIn.current()) learn(got.scopes); },
      () => undefined, // without them the chips are just All and Mine
    );
    return () => { live = false; };
  }, [client, repo, learn, signIn]);

  const includeDrafts = !!designReader;
  const boardScope = layout === "board" ? scope : "";
  // The full listing keeps an author's local copy of a team share, with its own repo and folder.
  const listingScope = boardScope && boardScope !== "user" ? undefined : scope || undefined;
  /* The changes the reads below were asked at: the Library's rail reads the same at the same one, and
     they share each read (api/libraryReads). */
  const changes = useLibraryChanges();
  const planChanges = useLibraryPlanChanges(includeDrafts || !!archived);
  const filteredListing = !!(listingScope || session);
  const fullLibrary = useLibraryDocs(client, layout === "board" && filteredListing, changes);
  const readRecords = useLibraryRecords(client, includeDrafts || !!archived, repo);
  const generation = useRef("");
  generation.current = signIn.generation(changes, planChanges);
  /* The records of a listing, read as soon as it is answered: with the rail's own, as the rail reads
     them, rather than a render later when the rail's have already come back. */
  const recordReads = useRef(new WeakMap<AnalysisDoc[], { asked: string; read: Promise<Map<string, DesignRecord>> }>());
  const load = useCallback(() => {
    let live = true;
    const asked = generation.current;
    sharedDocs(client, { repo, scope: listingScope, session, drafts: includeDrafts || undefined, archived }, asked).then(
      (got) => {
        if (!live || !signIn.current()) return;
        if (got.docs.length) recordReads.current.set(got.docs, { asked, read: readRecords(got.docs, asked) });
        setListing({ state: "loaded", docs: got.docs, asked });
        learn(got.docs.flatMap((d) => (d.scope ? [d.scope] : [])));
      },
      (e: unknown) => live && signIn.current() && setListing((last) => notEntitled(e)
        ? { state: "unavailable", error: message(e) }
        : last.state === "loaded" ? last : { state: "failed", error: message(e) }),
    );
    return () => {
      live = false;
    };
  }, [client, repo, listingScope, session, includeDrafts, archived, readRecords, signIn]);

  /* The folders, for the groups' names and the folder or repo the sidebar picked; read again with
     every design's record when the sidebar makes a folder or moves a design (libraryChanged). */
  useEffect(() => setListing({ state: "loading" }), [client, repo, signIn.key, listingScope, session, includeDrafts, archived]);
  useEffect(load, [load, changes, planChanges]);
  const reload = () => {
    libraryChanged();
  };
  const [folderGroups, setFolderGroups] = useState<FolderGroup[]>(NO_FOLDERS);
  useEffect(() => {
    let live = true;
    (client.libraryFolders ? sharedFolders(client as Pick<DaemonClient, "libraryFolders">, signIn.generation(changes)) : undefined)?.then(
      (got) => live && signIn.current() && setFolderGroups(Array.isArray(got?.scopes) ? got.scopes : NO_FOLDERS),
      () => live && signIn.current() && setFolderGroups(NO_FOLDERS),
    );
    return () => {
      live = false;
    };
  }, [client, changes, signIn]);

  useEffect(() => {
    let live = true;
    client.docResults(repo).then(
      (r) => {
        if (!live) return;
        setResults(r);
        setResultsError(null);
      },
      (e: unknown) => {
        if (!live) return;
        setResults(null);
        setResultsError(e instanceof DaemonError && e.status === 404 ? null : message(e));
      },
    );
    return () => {
      live = false;
    };
  }, [client, repo]);

  const docs = listing.state === "loaded" ? listing.docs : EMPTY_DOCS;
  const localIds = useMemo(() => localCardIds(docs), [docs]);
  /* What each listed design's detail says (its review, its plan's tasks, its folder): read once per
     listing, and again after a change in the sidebar. */
  const [{ records, recordedDocs, recordsAsked }, setRecords] = useState(() => ({ records: new Map<string, DesignRecord>(), recordedDocs: EMPTY_DOCS, recordsAsked: "" }));
  useEffect(() => {
    let live = true;
    if (docs.length === 0) { setRecords({ records: new Map(), recordedDocs: docs, recordsAsked: generation.current }); return; }
    // The listing's own read, once and only at the changes it was asked at; read again after a later
    // change (the same listing, or one answered the same).
    const early = recordReads.current.get(docs);
    recordReads.current.delete(docs);
    const asked = generation.current;
    (early?.asked === asked ? early.read : readRecords(docs, asked)).then((got) => live && signIn.current() && setRecords({ records: got, recordedDocs: docs, recordsAsked: asked }));
    return () => {
      live = false;
    };
  }, [readRecords, docs, changes, signIn]);
  // From before the last change until both are read again, and after a listing that failed.
  const refreshing = listing.state !== "loaded" || listing.asked !== generation.current || recordedDocs !== docs || recordsAsked !== generation.current;
  // Who owns each approved shared plan, and the board's actions on it, from a daemon that has the routes.
  // Its requests and replies are kept here, by document, so a card changing column or a re-listed board keeps them.
  const ownership = useOwnership(client, repo, (id) => records.get(id)?.design?.ownership);
  const ask = useAskTeammate(client);
  const placed = useMemo(() => placedFolders(folderGroups), [folderGroups]);
  const placements = useMemo(() => {
    const place = folderPlacement(placed);
    return new Map(docs.map((d) => [d.id, place(d, records.get(d.id))]));
  }, [docs, records, placed]);
  /* A scoped board places each design by its record, so a fresh listing waits for its records. While
     it does, a board already showing that scope stays as it was (a re-list after a change here, such
     as a plan taken from the board), rather than blanking and losing what its cards were doing. */
  const lastScoped = useRef<{ scope: string; docs: AnalysisDoc[] } | null>(null);
  const reloadingBoardScope = !!boardScope && docs.length > 0 && recordedDocs !== docs;
  const keptScoped = reloadingBoardScope && lastScoped.current?.scope === boardScope && lastScoped.current.docs.length > 0 ? lastScoped.current.docs : null;
  const loadingBoardScope = reloadingBoardScope && !keptScoped;
  const scopedDocs = useMemo(() => {
    if (!boardScope) return docs;
    if (keptScoped) return keptScoped;
    if (loadingBoardScope) return EMPTY_DOCS;
    return docs.filter((d) => inBoardScope(boardScope, d, records.get(d.id)));
  }, [boardScope, docs, keptScoped, loadingBoardScope, records]);
  // Only a re-list of the same listing keeps it: a new scope, session or repo (or a failed read) goes through "loading" and drops it.
  if (listing.state !== "loaded") lastScoped.current = null;
  else if (boardScope && !reloadingBoardScope) lastScoped.current = { scope: boardScope, docs: scopedDocs };
  const channelRows = useMemo(() => activeChannel && !channelFeedDenied && chat ? channelBoardRows({
    channel: activeChannel, teamIds, titleOnly, org: chat.account.org, ...channelPlanLinks(messages, openableIds),
    docs: scopedDocs, records, queue, now: Date.now() / 1000,
  }) : undefined, [activeChannel, channelFeedDenied, teamIds, titleOnly, chat, messages, openableIds, scopedDocs, records, queue]);
  const viewDocs = channelPlans ? channelRows?.visible ?? EMPTY_DOCS : scopedDocs;
  // Everyone the list, the board and the open reader name; asked about once the records are in.
  const [readPeople, setReadPeople] = useState<PlanPeople | null>(null);
  const who = usePeople(client, repo, listing.state !== "loading" && recordedDocs === docs ? docs : null, [
    ...(open && readPeople?.id === open ? [readPeople] : []),
    ...docs.map((d): PlanPeople => {
      const design = records.get(d.id)?.design;
      return { id: d.id, design,
        ids: [d.created_by, ...(design?.reviewers ?? []).map((r) => r.sub), ...(design?.sign_offs ?? []).map((s) => s.sub)] };
    }),
  ], planChanges);
  const [reviewer, setReviewer] = useState("");
  const reviewers = [...new Set(viewDocs.flatMap((d) => (records.get(d.id)?.design?.reviewers ?? []).map((x) => x.sub)))];
  const q = query.trim().toLowerCase();
  const unavailable = channelRows?.unavailable.filter(({ title }) => !q || title.toLowerCase().includes(q));
  const narrowed = !!(scope || session || stage || folder || inRepo || archived || channelPlans);
  // The Sources are searched only for a query, over the whole Library.
  const search = useLibrarySearch(client, viewDocs, repo, q, !narrowed && !!q);
  const authors = [...new Set(viewDocs.flatMap((d) => d.created_by ? [d.created_by] : []))];
  const recent = (at: number | undefined) => !changed || (at !== undefined && at >= Date.now() / 1000 - Number(changed) * 86400);
  const docRepo = (d: AnalysisDoc) => placements.get(d.id)?.repo ?? d.draft?.repo ?? d.plan_repo;
  const drafts = new Map(docs.flatMap((d) => d.draft ? [[d.id, d.draft] as const] : []));
  const inPlace = (d: AnalysisDoc) => (!folder || (placements.get(d.id)?.key ?? folderOf(records.get(d.id))) === folder)
    && (!inRepo || docRepo(d) === inRepo);
  const matches = new Map(viewDocs.map((d) => [d.id, docMatch(d, search.details?.get(d.id), q)]));
  const shown = viewDocs.filter((d) => (!author || d.created_by === author) && (!stage || atStage(stage, d, queue, records.get(d.id))) && (!reviewer || !!records.get(d.id)?.design?.reviewers?.some((r) => r.sub === reviewer)) && recent(d.updated_at ?? d.created_at) && inPlace(d) && matches.get(d.id) !== null);
  // Decisions, imported passages and kept visuals show only for a search, over the whole Library.
  const sourceHits = q && !channelPlans ? search.hits.filter((d) => !reviewer && (!author || author === d.author) && recent(d.changed)) : [];
  const groups = groupDocs(shown, groupBy, queue, records, placed, repos);
  const chips: [string, string][] = [["", "Everyone's"], ["user", "Mine"], ...scopes.filter((s) => s.kind !== "user").map((s): [string, string] => [scopeSpec(s), scopeName(s)])];
  const filtered = !!(scope || author || reviewer || changed || query);
  const clear = () => { setQuery(""); setScope(""); setAuthor(""); setReviewer(""); setChanged(""); setSession(undefined); };

  const picked = folder ? placed.find((f) => f.key === folder) : undefined;
  const heading = channelPlans ? `# ${activeChannel?.name ?? channelPlans}` : archived ? "Archived plans" : picked ? picked.name : inRepo ? repoName(inRepo, repos) : stage ? LIBRARY_STAGES.find((s) => s.id === stage)!.label : "All plans";
  const repoCount = new Set(shown.flatMap((d) => docRepo(d) ?? [])).size;
  const counted = `${shown.length}${repoCount > 1 ? ` in ${repoCount} repos` : ""}`;
  const openListed = (id: string, initialShare = false, version?: ArchivedVersion) => setOpened({ id, draft: drafts.get(id), initialShare, version });

  // ⌘K (Ctrl+K) finds: it goes to the search box.
  const box = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const find = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k" && box.current) {
        e.preventDefault();
        box.current.focus();
      }
    };
    window.addEventListener("keydown", find);
    return () => window.removeEventListener("keydown", find);
  }, []);

  const scroll = (node: ReactNode) => <div className="flex min-h-0 flex-1 flex-col overflow-auto p-s3">{node}</div>;
  if (sourceOpen?.kept) return <div className="flex min-h-0 flex-1 flex-col p-s3"><ReaderChrome title={sourceOpen.title} meta={sourceOpen.kept.from_session_name} source={{ kind: "kept", id: sourceOpen.kept.id }} onBack={() => setSourceOpen(null)} backLabel="Library" /></div>;
  if (sourceOpen) return scroll(<Reader client={client} repo={repo} id={sourceOpen.id} targets={[]} titles={new Map()} local={{ title: sourceOpen.title, markdown: sourceOpen.text }} onBack={() => setSourceOpen(null)} onDeleted={() => undefined} onOpen={setOpen} onScopes={learn} />);

  const listed = open ? docs.find((d) => d.id === open) : undefined;
  const draft = opened?.draft ?? listed?.draft;
  // The design's project: the repo picked in the sidebar, else the one its own folder is in.
  if (open && designReader && (draft || isDesign(listed, records.get(open)) || (design && open === doc))) {
    const back = () => {
      setOpen(null);
      if (draft) libraryChanged();
    };
    const version = opened?.version;
    return <WhoContext.Provider value={who}>{profileReader(open, "design-render", designReader(open, listed?.title, back,
      draft?.repo ?? inRepo ?? placements.get(open)?.repo ?? undefined,
      draft || version ? { ...(draft ? { draft, initialShare: !!opened?.initialShare } : {}), ...(version ? { version } : {}) } : undefined))}</WhoContext.Provider>;
  }
  if (open) {
    return scroll(
      <WhoContext.Provider value={who}>{profileReader(JSON.stringify([open, repo]), "plan-render", <Reader
        key={JSON.stringify([open, repo])}
        client={client}
        repo={repo}
        id={open}
        targets={scopes}
        titles={new Map(docs.map((d) => [d.id, d.title || d.id]))}
        pickFolder={pickFolder}
        onOpen={setOpen}
        onScopes={learn}
        onRead={setReadPeople}
        onBack={() => setOpen(null)}
        onDeleted={() => {
          setOpen(null);
          reload();
        }}
      />)}</WhoContext.Provider>,
    );
  }

  // The board: with designs to show, or a channel's before its first plan (UC-45: its columns and proposals).
  const boardShown = layout === "board" && (shown.length > 0 || (!!boardChannelOf && listing.state === "loaded" && !loadingBoardScope));

  return (
    <WhoContext.Provider value={who}>
    <section className={`ink-controls flex min-h-0 flex-1 flex-col ${boardShown ? "overflow-hidden" : "overflow-auto"}`} aria-label="Plans" data-testid="docs" data-layout={layout}>
      {(session || onBack) && (
        <div className="flex flex-wrap items-center gap-s1 px-8 pt-s2" data-testid="session-filter">
          {session && (
            <span className={`${pill} inline-flex items-center gap-1 bg-here text-ink`}>
              Session {session}
              <button type="button" className="rounded-sm hover:text-ink" aria-label="Clear session filter" onClick={() => setSession(undefined)}>
                ×
              </button>
            </span>
          )}
          {session && <span className="text-xs text-ink-3">Showing the plans one session wrote or used.</span>}
          <span className="flex-1" />
          {onBack && (
            <button type="button" className={`${quiet} text-xs`} onClick={onBack}>
              Back to session
            </button>
          )}
        </div>
      )}
      <div className="flex items-center gap-3 px-8 pt-5">
        <h2 className="text-[22px] font-semibold tracking-[-0.015em]">{heading}</h2>
        {listing.state === "loaded" && !loadingBoardScope && <span className="text-xs text-ink-3" data-testid="library-count">{counted}</span>}
        {picked?.private && <span className="text-xs text-ink-3">only you see this folder</span>}
        <span className="flex-1" />
        {!archived && <Seg<Layout> name="View" value={layout} options={[["list", "List"], ["board", "Board"]]} onChange={pickLayout} />}
      </div>
      <label className="mx-8 mt-3.5 flex items-center gap-2.5 border-b border-line-strong px-0.5 py-1.5 text-ink-3">
        <SearchIcon size={14} />
        <input ref={box} type="search" className="flex-1 border-0 bg-transparent text-sm text-ink outline-none placeholder:text-ink-3" aria-label="Search the library" placeholder="Search plans, comments, decisions and imported docs" value={query} onChange={(e) => setQuery(e.target.value)} />
        <kbd className="rounded-[3px] border border-line-strong px-1 font-mono text-[10.5px] text-ink-3">{shortcut("⌘K")}</kbd>
      </label>
      <div className="flex flex-wrap items-center gap-1.5 px-8 pb-3.5 pt-3" role="group" aria-label="Library filters">
        <Seg name="Scope" value={scope} options={chips} onChange={setScope} />
        {authors.length > 0 && <ChipSelect name="Author" value={author} options={peopleOptions(authors, who)} onChange={setAuthor} />}
        {reviewers.length > 0 && <ChipSelect name="Reviewer" value={reviewer} options={peopleOptions(reviewers, who)} onChange={setReviewer} />}
        <ChipSelect name="Changed" value={changed} options={[["1", "Last day"], ["7", "Last week"], ["30", "Last month"]]} onChange={setChanged} />
        {filtered && <button type="button" className={`${quiet} text-xs`} onClick={clear}>Clear</button>}
        <span className="flex-1" />
        {layout === "list" ? (
          <>
            <span className="text-xs text-ink-3">Newest first · group by</span>
            <Seg<GroupBy> name="Group by" value={groupBy} options={archived ? [["folder", "Folder"], ["none", "None"]] : [["folder", "Folder"], ["stage", "Stage"], ["none", "None"]]} onChange={setGroupBy} />
          </>
        ) : (
          <span className="text-xs text-ink-3">Newest first in each column</span>
        )}
      </div>
      {(q || search.searching || search.incomplete) && <p role="status" className="px-8 pb-2 text-xs text-ink-3">{search.searching ? "Searching…" : `${shown.length + sourceHits.length + (boardShown ? unavailable?.length ?? 0 : 0)} matches`}{search.incomplete && " · Some sources could not be searched."}</p>}
      {listing.state === "unavailable" && (
        <div className={`${card} mx-8 flex flex-col gap-1 py-s2 text-sm`} data-testid="docs-unavailable">
          <h2 className={h2}>No plans available</h2>
          <p className="text-ink-2">Plans you approve or share are saved here, with the record of what was agreed and why.</p>
          <p className="text-xs text-ink-3">{listing.error}</p>
        </div>
      )}
      {listing.state === "failed" && (
        <div role="alert" className={`${notice} mx-8 flex items-center justify-between gap-s2`}>
          <span>Could not load the library: {listing.error}</span>
          <button type="button" className={button} onClick={reload}>
            Try again
          </button>
        </div>
      )}
      {(listing.state === "loading" || loadingBoardScope) && <p className="px-8 text-sm text-ink-3">Loading…</p>}
      {/* A channel's empty board stands in for the empty Library's text. */}
      {listing.state === "loaded" && docs.length === 0 && sourceHits.length === 0 && !search.searching && !q && !boardShown && (
        <div data-testid="library-empty" className={`${card} mx-8 flex flex-col gap-s1 py-s3`}>
          <h2 className={h2}>{archived ? "No archived plans" : "No plans saved yet"}</h2>
          {!archived && <><p className="text-sm text-ink-2">Plans you approve or share are saved here, with the record of what was agreed and why.</p>
          <ol className="list-decimal pl-s2 text-sm text-ink-2">
            <li>Ask for a plan in a session.</li>
            <li>Open it and press Share to get comments and approvals.</li>
            <li>Press Build when it's ready.</li>
          </ol></>}
        </div>
      )}
      {listing.state === "loaded" && !loadingBoardScope && (docs.length > 0 || q) && shown.length === 0 && sourceHits.length === 0 && !(boardShown && unavailable?.length) && !search.searching && <p className="px-8 text-sm text-ink-2">No plan matches.</p>}
      {layout === "list" && (
        <LibraryList
          key={JSON.stringify([repo, scope, session, picks, stage, folder, inRepo, q, author, reviewer, changed])}
          client={client}
          repo={repo}
          groups={groups}
          queue={queue}
          records={records}
          scopes={scopes}
          folders={placed}
          repos={repos}
          matches={q ? matches : undefined}
          onOpen={openListed}
        />
      )}
      {boardShown && (
        <LibraryBoard docs={shown} refreshing={refreshing} unavailable={unavailable} localIds={localIds} queue={queue} records={records} ownership={ownership} ask={ask} onOpen={openListed} archiveClient={client}
          takes={ask && "chatRequests" in client && "chatAct" in client ? client as unknown as DaemonClient : null}
          questionSource={filteredListing ? fullLibrary : { docs: recordedDocs, records }}
          taskClient={client} taskDraftState={taskDraftState} taskRepo={(id) => inRepo ?? placements.get(id)?.repo ?? undefined} onOpenTaskLink={onOpenTaskLink} refresh={refresh}
          order={boardConv && "chatOrder" in client ? { conv: boardConv, client: client as DaemonClient } : null}
          channel={chat && boardChannelOf && (onPickChannel || "chatOrder" in client) ? boardChannelOf : null}
          proposals={ask && "chatProposals" in client ? { conv: channelPlans ?? conv, client: client as DaemonClient } : null}
          card={focusCard} part={focusPart} folderOf={(id) => {
          const f = placements.get(id);
          if (f) return { label: f.repo ? `${repoName(f.repo, repos)} / ${f.name}` : f.name, private: f.private };
          const draft = drafts.get(id);
          return draft && { label: repoName(draft.repo, repos), private: true };
        }} />
      )}
      {sourceHits.length > 0 && (
        <section aria-label="Also in the Library" className="px-8 pt-s2">
          <h3 className={`${label} pb-1`}>Also in the Library</h3>
          <ul className="flex flex-col divide-y divide-line">{sourceHits.map((hit) => <li key={hit.id} data-library-hit={hit.id}><button type="button" className="flex w-full flex-col gap-1 py-s1 text-left hover:bg-surface-2" onClick={() => setSourceOpen(hit)}><b className="text-[13.5px] font-semibold">{hit.title}</b><span className="text-xs text-ink-3">{hit.type === "imported" ? "Imported doc · matching passage" : hit.type === "kept" ? "Kept visual" : "Decision"}{hit.changed && ` · ${shortDate(hit.changed)}`}</span><span className="line-clamp-2 text-[12.5px] text-ink-2">{hit.text}</span></button></li>)}</ul>
        </section>
      )}
      {(results || resultsError) && (
        <>
          {showResults && <div className="px-8 pt-s2"><ResultsPanel results={results} error={resultsError} docs={docs} /></div>}
          <div className="mx-8 mt-auto flex flex-wrap items-center gap-[18px] border-t border-line bg-canvas pb-3.5 pt-3 text-[12.5px] text-ink-3" data-testid="results-line">
            {results && <span className={label}>Last {results.days} days</span>}
            {results?.enough && results.with_brief !== null && results.without_brief !== null ? (
              <>
                <span><b className="font-mono text-sm font-semibold text-ink">{results.briefed}</b> tasks started from a plan's brief</span>
                {results.without_brief > 0 && <span><b className="font-mono text-sm font-semibold text-ink">{signed(Math.round(((results.with_brief - results.without_brief) / results.without_brief) * 100))}</b> review rounds against similar tasks without one</span>}
              </>
            ) : (
              <span>{resultsError ? "Could not work out what your plans did." : "Not enough finished tasks yet to say what your plans did."}</span>
            )}
            <span className="flex-1" />
            <button type="button" className={`${quiet} text-xs`} aria-expanded={showResults} onClick={() => setShowResults(!showResults)}>What your plans did {showResults ? "▾" : "▸"}</button>
          </div>
        </>
      )}
    </section>
    </WhoContext.Provider>
  );
}
