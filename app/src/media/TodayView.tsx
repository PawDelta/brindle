import { useEffect, useRef, useState, type ReactNode } from "react";
import { PageHeader } from "../components/PageHeader";
import { CheckIcon, ChevronRightIcon } from "../components/icons";
import { ImageIcon, LinkGlyph, MoonIcon, ReturnIcon, TextIcon, ThreadIcon } from "./icons";
import { MarkLink } from "./PostLinks";
import { PLATFORM_NAMES, type PostKind, type TodayData, type TodayIssue, type TodayPost } from "./types";
import { button, CARD, EMPTY, FlaggedMark, main, MarkSlots, PAGE_HEAD, PlatformMark, PREVIEWED, quiet, SectionHead } from "./parts";
import { LaunchNavIcon } from "./launch/icons";
import type { LaunchOffer } from "./launch/made";

/* Today: an agenda led by time. Posts and replies on the left, what comes up through the day on the right. */

const KIND_LABEL: Record<PostKind, string> = { image: "Image", text: "Text", link: "Link", thread: "Thread" };

function KindIcon({ kind }: { kind: PostKind }) {
  if (kind === "image") return <ImageIcon size={14} />;
  if (kind === "link") return <LinkGlyph size={14} />;
  if (kind === "thread") return <ThreadIcon size={14} />;
  return <TextIcon size={14} />;
}

/* The row's columns: its time or state, its picture, the title and preview, the platform marks in their slots, a note. */
const ROW = "grid w-full grid-cols-[72px_52px_minmax(0,1fr)_72px] items-center min-[1280px]:grid-cols-[72px_52px_minmax(0,1fr)_72px_120px] gap-x-4 rounded-2xl px-4 py-3.5 text-left";

function IssueRow({ issue, pending, failed, onAction }: {
  issue: TodayIssue; pending: boolean; failed: boolean; onAction: () => void;
}) {
  const drafting = issue.kind === "drafting";
  const message = drafting
    ? pending ? "Encore is trying to draft your posts again."
      : failed ? "Encore couldn't start another draft pass." : "Encore couldn't finish drafting your posts."
    : issue.kind === "account"
      ? `${issue.handle} ${issue.disconnected ? "was disconnected from" : "needs to sign in again on"} ${PLATFORM_NAMES[issue.platform]}.`
      : issue.uncertain ? `Encore couldn't confirm whether “${issue.title}” was posted.` : `“${issue.title}” was held before publishing.`;
  const action = drafting ? "Try again" : issue.kind === "account" ? "Reconnect" : "Open";
  return (
    <li className={ROW} data-issue={issue.kind}>
      <span className="flex items-center gap-2 text-[13px] text-ink">
        <span aria-hidden className="size-1.5 rounded-full bg-sap" />
        {drafting ? "Drafts" : issue.kind === "account" ? "Account" : "Send"}
      </span>
      <span className="grid size-[52px] place-items-center rounded-xl bg-surface-2 text-ink-3">
        {drafting ? <TextIcon size={14} /> : <PlatformMark platform={issue.platform} size={20} />}
      </span>
      <p className="min-w-0 text-sm leading-5 text-ink-2 [overflow-wrap:anywhere]" role={pending || failed ? "status" : undefined}>{message}</p>
      <button type="button" className={`${button} col-start-4 justify-self-end whitespace-nowrap !px-2 text-[13px] min-[1280px]:col-start-5`}
        disabled={pending} onClick={onAction}>{action}</button>
    </li>
  );
}

function PostRow({ post, selected, onSelect }: { post: TodayPost; selected: boolean; onSelect: () => void }) {
  const scheduled = post.scheduled && !post.held;
  const sent = post.sent && !post.held;
  const first = post.slots[0]?.time;
  const slots = sent ? post.slots.map((s, i) => ({ ...s, url: s.url ?? (i === 0 ? post.url : undefined) })) : post.slots;
  const linked = slots.some((s) => s.url);
  return (
    <li className="relative">
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        data-held={post.held || undefined}
        data-scheduled={scheduled || undefined}
        data-sent={sent || undefined}
        className={`${ROW} ${selected ? "bg-[var(--m-selected-row)]" : "hover:bg-[var(--m-hover)]"}`}
      >
        <span className="flex flex-col gap-0.5 text-ink-2">
          {post.held ? (
            <span className="flex items-center gap-2 text-[13px] text-ink">
              <span aria-hidden className="size-1.5 rounded-full bg-sap" />
              Held
            </span>
          ) : (
            <span className="flex items-center gap-1.5 font-mono text-sm text-ink">
              {first}
              {(scheduled || sent || post.previewed) && <span className="text-pass"><CheckIcon size={14} /></span>}
            </span>
          )}
          <span className="flex items-center gap-1.5 whitespace-nowrap text-xs text-ink-3">
            <KindIcon kind={post.kind} />
            {KIND_LABEL[post.kind]}
            {post.parts ? ` ${post.parts}` : ""}
          </span>
        </span>
        {post.image
          ? <img src={post.image} alt="" className="size-[52px] rounded-xl object-cover" />
          : <span aria-hidden className="grid size-[52px] place-items-center rounded-xl bg-surface-2 text-ink-3"><KindIcon kind={post.kind} /></span>}
        <span className="min-w-0">
          <span className="block text-[15px] font-semibold leading-5 min-[1440px]:truncate">{post.title}</span>
          <span className="mt-0.5 block text-sm leading-5 text-ink-2 min-[1440px]:truncate">{post.body}</span>
        </span>
        {/* linked marks are drawn over these, which then only keep their room */}
        <span aria-hidden={linked || undefined} className={linked ? "invisible" : undefined}><MarkSlots slots={post.slots} /></span>
        <span className="hidden whitespace-nowrap text-right text-[13px] text-ink-2 min-[1280px]:block">{post.previewed ? PREVIEWED : sent ? "Sent" : scheduled ? "Scheduled" : post.note}</span>
      </button>
      {/* a link cannot sit in a button: the linked marks are laid over the row's own, on the same columns */}
      {linked && (
        <div className={`${ROW} pointer-events-none absolute inset-0`}>
          <MarkSlots slots={slots} className="col-start-4" wrap={(s, mark) => <MarkLink platform={s.platform} url={s.url}>{mark}</MarkLink>} />
        </div>
      )}
    </li>
  );
}

/* A row of Coming up: its time, its mark, what it is. */
const TIMED = "grid grid-cols-[44px_14px_minmax(0,1fr)] gap-x-3";
const TIME = "text-[13px] leading-5 tabular-nums";

/* Everything coming up, evenly spaced in time order. "Now" has its own row, after what was due. */
function ComingUp({ data }: { data: TodayData }) {
  const events = [...data.events].sort((a, b) => a.time.localeCompare(b.time));
  const next = events.findIndex((e) => e.time > data.now);
  const passed = next < 0 ? events.length : next;
  const eventRow = (e: TodayData["events"][number]) => (
    <li key={e.id} data-event={e.id} className={TIMED}>
      <span className={`${TIME} text-ink-2`}>{e.time}</span>
      <span
        aria-hidden
        className={`mt-[3px] grid size-3.5 place-items-center rounded-full border ${e.done ? "border-pass bg-pass-soft text-pass" : "border-line-strong bg-canvas"}`}
      >
        {(e.done || e.previewed) && <CheckIcon size={9} />}
      </span>
      <div className="min-w-0">
        <p className="truncate text-[13px] font-medium leading-5" title={e.title}>{e.title}</p>
        <p className="mt-1 flex items-center gap-x-3 whitespace-nowrap text-[11px] text-ink-3">
          {(e.done || e.previewed) && (
            <span className="flex items-center gap-2">
              <MarkLink platform={e.slots[0].platform} url={e.url}><PlatformMark platform={e.slots[0].platform} size={14} /></MarkLink>
              {e.previewed ? PREVIEWED : e.stat}
            </span>
          )}
          {!e.done && !e.previewed &&
            e.slots.map((s) => (
              <span key={s.platform} className="flex items-center gap-1.5">
                <FlaggedMark slot={s} size={14} />
                {s.time && <span className="tabular-nums">{s.time}</span>}
              </span>
            ))}
          {e.extra && <span>{e.extra}</span>}
        </p>
      </div>
    </li>
  );
  return (
    <aside aria-label="Coming up" className="px-10 pb-s3 pt-2 min-[1100px]:overflow-y-auto min-[1100px]:pl-0">
      <div className={`${CARD} px-6 py-5`}>
        <SectionHead>Coming up</SectionHead>
        <ol className="mt-s3 space-y-4">
          {events.slice(0, passed).map(eventRow)}
          <li data-now={data.now} className={`${TIMED} items-center`}>
            <span className={`${TIME} font-semibold text-ink`}>{data.now}</span>
            <span aria-hidden className="size-2 justify-self-center rounded-full bg-ink-3" />
            <span aria-hidden className="h-px bg-line-strong" />
          </li>
          {events.slice(passed).map(eventRow)}
        </ol>
        {data.quietUntil && (
          <div className="-mx-3 mt-4 flex items-center gap-2 rounded-xl bg-surface-2 px-3 py-2.5 text-[12.5px] text-ink-2">
            <span className="flex text-ink-3"><MoonIcon size={16} /></span>
            <span>Quiet until {data.quietUntil}</span>
          </div>
        )}
      </div>
    </aside>
  );
}

/* `onReview` is the Review button, `onOpen` a post row: both open the morning review (the row, at its story).
   `onResults` opens the list of everything that went out. */
/* A story with a future date: Media offers to set up a launch for it, and makes nothing until the person says so. */
function LaunchOfferCard({ offer, busy, onAnswer }: { offer: LaunchOffer; busy: boolean; onAnswer(answer: "setup" | "dismiss"): void }) {
  const at = new Date(offer.launchAt);
  const day = `${at.toLocaleDateString("en-GB", { weekday: "short" })} ${at.getDate()} ${at.toLocaleDateString("en-GB", { month: "short" })}`;
  return (
    <li data-offer={offer.id} className={`${CARD} flex items-center gap-4 py-3 pl-5 pr-3`}>
      <span className="grid size-9 shrink-0 place-items-center rounded-full bg-[var(--pass-soft)] text-ink"><LaunchNavIcon size={16} /></span>
      <span className="min-w-0 flex-1">
        <span className="block text-sm font-medium">Looks like a launch on {day}. Set it up?</span>
        <span className="block truncate text-[13px] text-ink-2">{offer.name}{offer.about && ` · ${offer.about}`}</span>
      </span>
      <button type="button" className={quiet} disabled={busy} onClick={() => onAnswer("dismiss")}>Not a launch</button>
      <button type="button" className={main} disabled={busy} onClick={() => onAnswer("setup")}>Set up</button>
    </li>
  );
}

export function TodayView({ data, onReview, onOpen, onResults, focus, visit, report, suggestedTopics, onIssue, draftPending, draftFailed, onLaunchOffer, offerBusy }: {
  data: TodayData; onReview?: () => void; onOpen?: (id: string) => void; onResults?: () => void; focus?: string; visit?: number;
  report?: ReactNode; suggestedTopics?: ReactNode;
  onIssue?: (issue: TodayIssue) => void; draftPending?: boolean; draftFailed?: boolean;
  onLaunchOffer?: (offer: LaunchOffer, answer: "setup" | "dismiss") => void; offerBusy?: boolean;
}) {
  // `focus` is the post or reply a search opened: it is selected on each visit and brought into view
  const known = data.posts.some((p) => p.id === focus) || data.replies.some((r) => r.id === focus);
  const [selected, setSelected] = useState(known ? focus : undefined);
  const replyCount = data.replies.reduce((n, r) => n + r.count, 0);
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (known) setSelected(focus);
  }, [known, focus, visit]);
  useEffect(() => {
    if (known && selected === focus) root.current?.querySelector("[aria-current]")?.scrollIntoView?.({ block: "nearest" });
  }, [known, focus, selected, visit]);
  return (
    <div ref={root} className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title={<>Today <span className="ml-1 text-[13px] font-normal text-ink-2">{data.dateLabel}</span></>}>
          <button type="button" className={`${main} gap-2`} onClick={onReview}>
            Review
            <ReturnIcon size={14} />
          </button>
        </PageHeader>
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto min-[1100px]:grid min-[1100px]:grid-cols-[minmax(0,1fr)_360px] min-[1100px]:grid-rows-[minmax(0,1fr)] min-[1100px]:gap-x-6 min-[1100px]:overflow-hidden">
        <div className="px-10 pb-s4 pt-2 min-[1100px]:overflow-y-auto min-[1100px]:pr-0">
          {report}
          {onLaunchOffer && !!data.launchOffers?.length && (
            <ul aria-label="Launch offers" className="mb-s4 space-y-2">
              {data.launchOffers.map((offer) => (
                <LaunchOfferCard key={offer.id} offer={offer} busy={!!offerBusy} onAnswer={(answer) => onLaunchOffer(offer, answer)} />
              ))}
            </ul>
          )}
          <section aria-label="Posts">
            <div className="pb-3">
              <SectionHead count={data.posts.length}>{data.drafting && data.posts.length > 0 ? "Posts · Drafting…" : "Posts"}</SectionHead>
            </div>
            {data.posts.length === 0 && !data.issues?.length
              ? <p data-empty role={data.drafting ? "status" : undefined} className={EMPTY}>
                  {data.drafting ? "Encore is working on your first drafts…" : "No posts waiting for you. New drafts show up here when your sources have something new."}
                </p>
              : <ul className={`${CARD} space-y-0.5 p-2`}>
                  {data.issues?.map((issue) => (
                    <IssueRow key={issue.kind === "drafting" ? issue.kind : issue.kind === "account" ? `account:${issue.accountId}` : `delivery:${issue.deliveryId}`}
                      issue={issue} pending={issue.kind === "drafting" && !!draftPending} failed={issue.kind === "drafting" && !!draftFailed}
                      onAction={() => onIssue?.(issue)} />
                  ))}
                  {data.posts.map((p) => (
                    <PostRow key={p.id} post={p} selected={selected === p.id} onSelect={() => { setSelected(p.id); onOpen?.(p.id); }} />
                  ))}
                </ul>}
          </section>
          <section aria-label="Replies" className="mt-s4">
            <div className="pb-3">
              <SectionHead count={replyCount}>Replies</SectionHead>
            </div>
            {data.replies.length === 0 ? <p data-empty className={EMPTY}>Nobody is waiting for an answer. New replies show up here.</p> : <ul className={`${CARD} space-y-0.5 p-2`}>
              {data.replies.map((r) => (
                <li key={r.id} aria-current={selected === r.id || undefined} className={`${ROW} ${selected === r.id ? "bg-[var(--m-selected-row)]" : ""}`}>
                  <span className="whitespace-nowrap text-[13px] text-ink-2">{r.when}</span>
                  <span />
                  <span className="min-w-0">
                    <span className="block text-[15px] font-semibold leading-5 min-[1440px]:truncate">{r.title}</span>
                    <span className="mt-0.5 block text-sm leading-5 text-ink-2 min-[1440px]:truncate">{r.body}</span>
                  </span>
                  <MarkSlots slots={r.platforms.map((platform) => ({ platform }))} />
                  <span className="hidden min-[1280px]:block" />
                </li>
              ))}
            </ul>}
          </section>
          {suggestedTopics}
          {data.sentToday === 0
            ? <p className="mt-s4 px-3 text-sm text-ink-3">Nothing has gone out yet today.</p>
            : <button type="button" onClick={onResults} className="mt-s4 flex items-center gap-2 rounded-xl px-3 py-2 text-sm text-ink-2 hover:bg-[var(--m-hover)] hover:text-ink">
                Sent today <span className="font-mono text-xs text-ink-3">{data.sentToday}</span>
                <span className="text-ink-3">· See everything that went out</span>
                <ChevronRightIcon size={14} />
              </button>}
        </div>
        <ComingUp data={data} />
      </div>
    </div>
  );
}
