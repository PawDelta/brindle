import { useEffect, useMemo, useState, type ReactNode } from "react";
import type { AnalysisDoc, DaemonClient, DocHistoryEntry } from "../../api/client";
import { ArrowLeftIcon, CloseIcon } from "../../components/icons";
import { PersonAvatar } from "../../components/PersonAvatar";
import { useLibraryDocs } from "../../components/useLibraryDocs";
import type { Route } from "../../routes";
import { chatDraftKey, type ChatConvDTO, type ChatPostDTO } from "../../store/chat";
import { useLibraryChanges } from "../../store/libraryReader";
import { useAppState, useStore } from "../../store/useStore";
import { itemKey } from "../Inbox/items";
import { useInboxActions } from "../Inbox/useInboxActions";
import { useBoardOrder } from "../Library/LibraryBoard";
import { refusalText, useOwnership } from "../Library/PlanOwnership";
import { cardMove, changedAgo, docQueue, orderedColumn, stageOf, type DesignRecord } from "../Library/libraryStages";
import { useLibraryChat } from "../Library/useLibraryChat";
import { seedDraftText } from "../Session/Chat/Composer";
import { RailShell, railIconButton } from "../Session/Visuals/ReviewRail";
import { channelBoardRows, channelPlanLinks, groupChannelPlans, planQuestions, planTitle, stuckPlan, waitingReason, type ChannelPlansInput } from "./channelPlans";
import { isLinkablePlan } from "./LibraryLink";
import { personName, useChatPeople } from "./people";
import { HeldLine, PlanDetail, PlanMark, planTint, progressText } from "./PlanDetail";
import { useChannelPlanFeed } from "./useChannelPlanFeed";

const NO_HISTORY = new Map<string, DocHistoryEntry[]>();
const noRefresh = async () => {};
const titleClass = "text-left hover:underline";
const linkClass = "text-xs text-ink-3 hover:text-ink hover:underline";

interface PlansPanelProps {
  client: DaemonClient;
  channel: ChatConvDTO;
  messages?: readonly ChatPostDTO[];
  folded: boolean;
  onClose(): void;
  navigate(route: Route): void;
  refresh?(): Promise<void>;
  onLink?(doc: AnalysisDoc): void;
}

export function PlansPanel(props: PlansPanelProps) {
  const key = useAppState((s) => JSON.stringify([s.chat.gen, s.chat.org, s.chat.me?.sub, s.chat.rejoins.get(props.channel.conv)]));
  return <ChannelPlansPanel key={`${props.channel.conv}:${key}`} {...props} />;
}

function ChannelPlansPanel({ client, channel, messages, folded, onClose, navigate, refresh = noRefresh, onLink }: PlansPanelProps) {
  const store = useStore();
  const chat = useLibraryChat();
  const inbox = useAppState((s) => s.inbox);
  const people = useChatPeople();
  const org = chat?.account.org ?? null;
  const me = chat?.account.sub ?? "";
  const changes = useLibraryChanges();
  const { denied, teamIds, openableIds, titles: titleOnly } = useChannelPlanFeed(client, channel.conv, chat);
  const active = !denied;
  const { docs, records: read, failed } = useLibraryDocs(client, active && !!client.docs && !!client.doc, changes);
  const means = useOwnership(client, undefined, (id) => read.get(id)?.design?.ownership);
  const board = useBoardOrder(chat, active && typeof client.chatOrder === "function" && typeof client.chatPutOrder === "function"
    ? { conv: channel.conv, client } : null);
  const actions = useInboxActions(client, refresh);
  const queue = useMemo(() => docQueue(inbox), [inbox]);
  const [opened, setOpened] = useState<string>();
  const [draftsChosen, showDrafts] = useState<boolean>();
  const [linking, setLinking] = useState(false);
  const [drag, setDrag] = useState<string>();
  const records = useMemo(() => new Map([...read].map(([id, record]) => {
    const ownership = record.design?.ownership;
    const effective = means?.effective(id, ownership);
    return [id, effective && effective !== ownership && record.design
      ? { ...record, design: { ...record.design, ownership: effective } } : record];
  })), [read, means]);
  const links = useMemo(() => channelPlanLinks(messages, openableIds), [messages, openableIds]);
  const now = Date.now() / 1000;
  const source = { channel, teamIds, titleOnly, org, ...links, docs: active ? docs : [], records, queue, now };
  const { visible } = channelBoardRows(source);
  const stage = (doc: AnalysisDoc) => stageOf(doc, queue, records.get(doc.id));
  const reviewIds = JSON.stringify(visible.filter((doc) => stage(doc) === "in-review").map((doc) => doc.id).sort());
  const history = usePlanHistory(client, reviewIds, read);
  const questions = planQuestions(source.docs, records, inbox.filter((item) => !actions.hidden.has(itemKey(item))), me);
  const input: ChannelPlansInput = { ...source, history, questionDocIds: new Set(questions.keys()), me };
  const groups = groupChannelPlans(input);
  const approved = orderedColumn(groups.approved, board.order?.columns?.approved ?? []);
  // Folded under the count beside other plans; shown at once when drafts are all there is.
  const drafts = draftsChosen ?? !(groups.waiting.length || groups.stuck.length || groups.building.length || groups.review.length || approved.length);
  const activePlans = visible.filter((doc) => stage(doc) !== "shipped");
  const open = activePlans.find((doc) => doc.id === opened);
  const openRecord = open && records.get(open.id);
  const openOwnership = openRecord?.design?.ownership;
  const mine = !!me && (openOwnership?.build?.by.id ?? openOwnership?.author.id ?? open?.created_by) === me;
  const openWait = open ? waitingReason(open, queue, openRecord, me) : null;
  const nameOf = (id?: string, known?: string | null) => known || (id && personName(people?.rows.get(id))) || "Someone";
  const message = (conv: string, doc: AnalysisDoc) => {
    if (!chat?.fresh(channel.conv)) return;
    seedDraftText(chatDraftKey(store.getState().chat, conv), `About “${planTitle(doc)}”: `);
    if (folded) onClose();
    navigate({ screen: "chat", conv });
  };
  const linkable = linking && active ? docs.filter((doc) => records.has(doc.id) && isLinkablePlan(doc, records.get(doc.id))) : [];
  const boardRoute: Route = { screen: "knowledge", view: "docs", conv: channel.conv, channelPlans: channel.conv };
  const move = (id: string, to: number) => {
    if (!board.order) return;
    const shown = approved.map((doc) => doc.id);
    if (!shown.includes(id) || to < 0 || to >= shown.length || shown.indexOf(id) === to) return;
    const move = cardMove(board.order, id, "approved", "approved", to, shown);
    if (move) board.save({ ...move, local: new Set(docs.filter((doc) => doc.draft || doc.local_only).map((doc) => doc.id)) });
  };
  const openPlan = (doc: AnalysisDoc) => setOpened(doc.id);
  const moving = (doc: AnalysisDoc, building: boolean) => (
    <button key={doc.id} type="button" onClick={() => openPlan(doc)} className="grid w-full grid-cols-[20px_minmax(0,1fr)_auto] items-baseline gap-2 rounded-md px-2 py-[5px] text-left text-ink-2 hover:bg-surface-2 hover:text-ink">
      <PlanMark className="mt-[3px] self-start" record={records.get(doc.id)} building={building} />
      <span className="line-clamp-2">{planTitle(doc)}</span>
      <span className="text-xs text-ink-3">{progressText(records.get(doc.id), building)}</span>
    </button>
  );
  return (
    <RailShell label="Plans" testId="plans-panel" folded={folded} replaceWhenFolded railStyle="w-[300px] bg-canvas-2">
      {open && openRecord ? <PlanDetail key={open.id} client={client} plan={open} record={openRecord} source={read.get(open.id)!} mine={mine}
        question={questions.get(open.id)} actions={actions} held={openWait === "review" ? undefined : stuckPlan(open, input)} me={me} wait={openWait}
        history={history.get(open.id)} means={means} nameOf={nameOf} onMessage={(conv) => message(conv, open)}
        related={activePlans} building={stage(open) === "building"} approved={stage(open) === "approved"}
        conversation={channel.conv} onBack={() => setOpened(undefined)} onClose={onClose}
        onSelect={openPlan} onOpen={() => navigate({ screen: "shared-design", doc: open.id, repo: open.plan_repo, title: open.title })} /> : <>
        <header className="flex min-h-[52px] shrink-0 items-center gap-2 pl-4 pr-2">
          {folded && <button type="button" className={railIconButton} aria-label="Back to conversation" onClick={onClose} autoFocus><ArrowLeftIcon size={16} /></button>}
          <h2 className="mr-auto text-sm font-semibold text-ink">Plans</h2>
          {onLink && channel.state !== "archived" && (linking
            ? <select aria-label="Plan to link" autoFocus className="max-w-48 rounded border border-line bg-canvas text-xs" value=""
                onBlur={() => setLinking(false)} onKeyDown={(event) => { if (event.key === "Escape") setLinking(false); }}
                onChange={(event) => {
                  const doc = linkable.find(({ id }) => id === event.target.value);
                  if (doc && chat?.fresh(channel.conv)) onLink({ ...doc, kind: "plan" });
                  setLinking(false);
                }}>
              <option value="">{linkable.length ? "Choose a plan…" : "No plans to link"}</option>
              {linkable.map((doc) => <option key={doc.id} value={doc.id}>{planTitle(doc)}</option>)}
            </select>
            : <button type="button" className={linkClass} onClick={() => setLinking(true)}>Link a plan</button>)}
          <button type="button" className={railIconButton} aria-label="Hide plans" onClick={onClose}><CloseIcon size={13} /></button>
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-6 text-sm [mask-image:linear-gradient(black_calc(100%-20px),transparent)]">
          {failed && <p role="alert" className="mx-2 mt-2 text-xs text-ink-2">Couldn't read the plans.</p>}
          {groups.waiting.length > 0 && <PlanGroup title="Needs you" yours>
            <div className={`divide-y divide-line rounded-md ${planTint}`}>
              {groups.waiting.map((doc) => {
                const question = questions.get(doc.id);
                const review = waitingReason(doc, queue, records.get(doc.id), me) === "review";
                const author = records.get(doc.id)?.design?.ownership?.author;
                return <div key={doc.id} className="grid grid-cols-[20px_minmax(0,1fr)_auto] items-start gap-x-2 gap-y-1 p-2">
                  <PlanMark className="mt-0.5" record={records.get(doc.id)} building={stage(doc) === "building"} waiting />
                  <button type="button" className={`col-span-2 font-semibold text-ink ${titleClass}`} onClick={() => openPlan(doc)}>{planTitle(doc)}</button>
                  <p className="col-start-2 line-clamp-3 self-center text-xs leading-[18px] text-ink-2">
                    {question ? question.detail || question.reason : review
                      ? `${nameOf(author?.id ?? doc.created_by, author?.name)} needs your approval` : "Sent back for changes"}
                  </p>
                  <button type="button" className="btn btn-secondary self-end text-xs" onClick={() => openPlan(doc)}>{question ? "Answer" : review ? "Review" : "Open"}</button>
                </div>;
              })}
            </div>
          </PlanGroup>}
          {groups.stuck.length > 0 && <PlanGroup title="Stuck">
            {groups.stuck.map((doc) => {
              const held = stuckPlan(doc, input)!;
              const name = nameOf(held.who, held.name);
              return <button key={doc.id} type="button" onClick={() => openPlan(doc)}
                className="grid w-full grid-cols-[20px_minmax(0,1fr)] items-start gap-x-2 rounded-md px-2 py-[5px] text-left hover:bg-surface-2">
                {held.who ? <PersonAvatar size="sm" quiet name={name} sub={held.who} /> : <span />}
                <span className="font-medium text-ink">{planTitle(doc)}</span>
                <HeldLine held={held} name={name} me={me} now={now} className="col-start-2" />
              </button>;
            })}
          </PlanGroup>}
          {groups.building.length > 0 && <PlanGroup title="Building">{groups.building.map((doc) => moving(doc, true))}</PlanGroup>}
          {groups.review.length > 0 && <PlanGroup title="In review">{groups.review.map((doc) => moving(doc, false))}</PlanGroup>}
          {approved.length > 0 && <PlanGroup title="Next" note={board.order?.changed_by
            ? `Order changed by ${board.order.changed_by === me ? "you" : personName(people?.rows.get(board.order.changed_by)) || board.order.changed_by}${board.order.changed_at ? `, ${changedAgo(board.order.changed_at, now)}` : ""}` : undefined}>
            {approved.map((doc, index) => {
              const ownership = records.get(doc.id)?.design?.ownership;
              const owner = ownership?.owner;
              const request = means?.request(doc.id);
              return <div key={doc.id} draggable={!!board.order}
                onDragStart={(event) => { setDrag(doc.id); event.dataTransfer.effectAllowed = "move"; event.dataTransfer.setData("text/plain", doc.id); }}
                onDragEnd={() => setDrag(undefined)}
                onDragOver={(event) => { if (drag && drag !== doc.id) event.preventDefault(); }}
                onDrop={(event) => { if (!drag) return; event.preventDefault(); move(drag, index); setDrag(undefined); }}
                className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-2 gap-y-1 rounded-md py-[5px] pl-9 pr-2 hover:bg-surface-2">
                <button type="button" className={titleClass}
                  aria-description={board.order ? "Use Up and Down arrow keys to move this plan." : undefined}
                  onKeyDown={(event) => {
                    if (!board.order || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
                    event.preventDefault();
                    move(doc.id, index + (event.key === "ArrowUp" ? -1 : 1));
                  }} onClick={() => openPlan(doc)}>{planTitle(doc)}</button>
                {owner ? <span className="shrink-0 text-xs text-ink-3">{nameOf(owner.id, owner.name).split(/\s+/)[0]}</span>
                  : ownership?.can?.take && means && <button type="button" data-action="take" disabled={!!request?.busy}
                    className="shrink-0 text-xs text-ink underline underline-offset-2"
                    onClick={() => means.run(doc.id, "take", () => client.takePlan(doc.id))}>Take it</button>}
                {request?.refused && <p role="alert" className="basis-full text-xs text-ink-2">{refusalText(request.refused)}</p>}
              </div>;
            })}
          </PlanGroup>}
          {board.note && <p role="status" className="mx-2 mt-2 text-xs text-ink-2">{board.note}</p>}
          {drafts && groups.drafting.length > 0 && <PlanGroup title="Drafting">
            {groups.drafting.map((doc) => <button key={doc.id} type="button" onClick={() => openPlan(doc)} className={`block w-full py-[5px] pl-9 pr-2 ${titleClass}`}>{planTitle(doc)}</button>)}
          </PlanGroup>}
          {groups.unavailable.length > 0 && <ul className="mt-5 pl-9 pr-2 text-ink-3">
            {groups.unavailable.map(({ id, title }) => <li key={id} className="py-[5px]">{title}</li>)}
          </ul>}
        </div>
        <footer className="mx-4 flex shrink-0 items-baseline gap-4 border-t border-line py-4 text-xs text-ink-3">
          {groups.drafting.length > 0 && <button type="button" className={linkClass} aria-expanded={drafts}
            onClick={() => showDrafts(!drafts)}>{groups.drafting.length} drafting</button>}
          {groups.shipped > 0 && <span>{groups.shipped} shipped</span>}
          <button type="button" className={`ml-auto ${linkClass}`} onClick={() => navigate(boardRoute)}>Board</button>
        </footer>
      </>}
    </RailShell>
  );
}
function usePlanHistory(client: DaemonClient, ids: string, records: Map<string, DesignRecord>) {
  const [read, setRead] = useState<{ ids: string; records: Map<string, DesignRecord>; history: Map<string, DocHistoryEntry[]> }>();
  useEffect(() => {
    const review: string[] = JSON.parse(ids);
    if (!review.length || !client.sharedDesignHistory) return;
    let live = true;
    void Promise.all(review.map(async (id) => {
      const result = await client.sharedDesignHistory(id).catch(() => null);
      return [id, result?.events ?? []] as const;
    })).then((got) => { if (live) setRead({ ids, records, history: new Map(got) }); });
    return () => { live = false; };
  }, [client, ids, records]);
  return read?.ids === ids && read.records === records ? read.history : NO_HISTORY;
}

function PlanGroup({ title, yours, note, children }: { title: string; yours?: boolean; note?: string; children: ReactNode }) {
  return <section aria-label={title} className="mt-5 first:mt-2">
    <h3 className={`mx-2 mb-1 flex justify-between gap-2 text-xs font-semibold ${yours ? "text-ink" : "text-ink-3"}`}>
      {title}{note && <span className="text-right font-normal">{note}</span>}
    </h3>
    {children}
  </section>;
}
