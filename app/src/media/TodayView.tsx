import { useEffect, useRef, useState, type ReactNode } from "react";
import { PageHeader } from "../components/PageHeader";
import { CheckIcon, ChevronRightIcon } from "../components/icons";
import { ImageIcon, LinkGlyph, MoonIcon, TextIcon, ThreadIcon } from "./icons";
import { MarkLink } from "./PostLinks";
import { PLATFORM_NAMES, type PostKind, type TodayData, type TodayIssue, type TodayPost } from "./types";
import { button, EMPTY, LIST, main, MarkSlots, PAGE_HEAD, PlatformMark, PREVIEWED, quiet, ROW_PAD, rowTone, SectionHead } from "./parts";
import type { LaunchOffer } from "./launch/made";

/* Today: an agenda led by time. Posts and other events share one list. */

const KIND_LABEL: Record<PostKind, string> = { image: "Image", text: "Text", link: "Link", thread: "Thread" };

function KindIcon({ kind }: { kind: PostKind }) {
  if (kind === "image") return <ImageIcon size={14} />;
  if (kind === "link") return <LinkGlyph size={14} />;
  if (kind === "thread") return <ThreadIcon size={14} />;
  return <TextIcon size={14} />;
}

/* The post and its overlaid links share columns. */
const ROW = `grid min-h-[68px] w-full grid-cols-[56px_minmax(0,1fr)_72px_70px] items-center gap-x-2 @min-[650px]:grid-cols-[72px_minmax(0,1fr)_72px_104px] @min-[650px]:gap-x-4 ${ROW_PAD} text-left`;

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
      <p className="col-span-2 flex min-w-0 items-center gap-2 text-sm leading-5 text-ink-2 [overflow-wrap:anywhere]" role={pending || failed ? "status" : undefined}>
        {!drafting && <PlatformMark platform={issue.platform} size={20} />}
        {message}
      </p>
      <button type="button" className={`${button} col-start-4 justify-self-end whitespace-nowrap !px-2 text-[13px]`}
        disabled={pending} onClick={onAction}>{action}</button>
    </li>
  );
}

function PostRow({ post, events, selected, tail, onSelect }: {
  post: TodayPost; events: TodayData["events"]; selected: boolean; tail?: string; onSelect: () => void;
}) {
  const scheduled = post.scheduled && !post.held;
  const sent = post.sent && !post.held;
  const first = post.slots[0]?.time;
  const slots = sent ? post.slots.map((slot, i) => {
    const event = events.find((e) => e.time === slot.time && e.slots.some((s) => s.platform === slot.platform));
    const url = slot.url ?? (i === 0 ? post.url : undefined)
      ?? event?.slots.find((s) => s.platform === slot.platform)?.url
      ?? (event?.slots[0]?.platform === slot.platform ? event.url : undefined);
    return { ...slot, url };
  }) : post.slots;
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
        className={`${ROW} ${rowTone(selected)}`}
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
          <span className="flex items-center gap-1.5 whitespace-nowrap text-[13px] text-ink-3">
            <KindIcon kind={post.kind} />
            {KIND_LABEL[post.kind]}
            {post.parts ? ` ${post.parts}` : ""}
          </span>
        </span>
        <span className="flex min-w-0 items-center gap-3">
          {post.image && <img src={post.image} alt="" className="m-photo hidden h-12 w-16 shrink-0 rounded-[var(--m-r-sm)] object-cover @min-[520px]:block" />}
          <span className="min-w-0">
            <span className={`block text-[15px] font-semibold leading-5 [overflow-wrap:anywhere] ${sent ? "text-ink-2" : ""}`}>{post.title}</span>
            <span className="mt-0.5 block text-sm leading-5 text-ink-2 [overflow-wrap:anywhere]">{post.held && post.note ? post.note : post.body}</span>
          </span>
        </span>
        {/* linked marks are drawn over these, which then only keep their room */}
        <span aria-hidden={linked || undefined} className={linked ? "invisible" : undefined}><MarkSlots slots={post.slots} /></span>
        <span className="text-right text-[13px] text-ink-2">{post.held ? "Check it →" : post.previewed ? PREVIEWED : tail ?? (sent ? "Sent" : undefined)}</span>
      </button>
      {/* a link cannot sit in a button: the linked marks are laid over the row's own, on the same columns */}
      {linked && (
        <div className={`${ROW} pointer-events-none absolute inset-0`}>
          <MarkSlots slots={slots} className="col-start-3" wrap={(s, mark) => <MarkLink platform={s.platform} url={s.url}>{mark}</MarkLink>} />
        </div>
      )}
    </li>
  );
}

const toMinutes = (time: string) => Number(time.slice(0, 2)) * 60 + Number(time.slice(3));
const A_MINUTE = 60_000;

function useAgendaTime(base: string) {
  const [clock, setClock] = useState({ base, minutes: 0 });
  useEffect(() => {
    const started = Date.now();
    setClock({ base, minutes: 0 });
    const timer = window.setInterval(() => setClock({ base, minutes: Math.floor((Date.now() - started) / A_MINUTE) }), A_MINUTE);
    return () => window.clearInterval(timer);
  }, [base]);
  const minutes = Math.min(1439, toMinutes(base) + (clock.base === base ? clock.minutes : 0));
  return `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
}

function EventRow({ event, tail }: { event: TodayData["events"][number]; tail?: string }) {
  return (
    <li data-event={event.id} className={ROW}>
      <span className="font-mono text-sm text-ink-2">{event.time}</span>
      <span className="min-w-0 text-sm [overflow-wrap:anywhere]">{event.title}{event.extra && <span className="block text-[13px] text-ink-3">{event.extra}</span>}</span>
      <MarkSlots slots={event.slots} wrap={(slot, mark) => <MarkLink platform={slot.platform} url={slot.url ?? (slot === event.slots[0] ? event.url : undefined)}>{mark}</MarkLink>} />
      <span className="text-right text-[13px] text-ink-2">{event.previewed ? PREVIEWED : event.done ? event.stat ?? "Sent" : tail}</span>
    </li>
  );
}

/* `onReview` is the Review button, `onOpen` a post row: both open the morning review (the row, at its story).
   `onResults` opens the list of everything that went out. */
/* A story with a future date: Media offers to set up a launch for it, and makes nothing until the person says so. */
function LaunchOfferCard({ offer, busy, onAnswer }: { offer: LaunchOffer; busy: boolean; onAnswer(answer: "setup" | "dismiss"): void }) {
  const at = new Date(offer.launchAt);
  const day = `${at.toLocaleDateString("en-GB", { weekday: "short" })} ${at.getDate()} ${at.toLocaleDateString("en-GB", { month: "short" })}`;
  return (
    <li data-offer={offer.id} className={`flex items-center gap-2 ${ROW_PAD}`}>
      <span className="mr-2 min-w-0 flex-1">
        <span className="block text-sm font-medium leading-5">Looks like a launch on {day}. Set it up?</span>
        <span className="mt-0.5 block truncate text-[13px] leading-5 text-ink-2">{offer.name}{offer.about && ` · ${offer.about}`}</span>
      </span>
      <button type="button" className={quiet} disabled={busy} onClick={() => onAnswer("dismiss")}>Not a launch</button>
      {/* Review is the screen's one main action */}
      <button type="button" className={button} disabled={busy} onClick={() => onAnswer("setup")}>Set up</button>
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
  const now = useAgendaTime(data.now);
  const held = data.posts.filter((post) => post.held).length;
  const waiting = data.posts.filter((post) => !post.held && !post.sent && !post.scheduled && !post.previewed).length;
  const matches = (post: TodayPost, event: TodayData["events"][number]) =>
    event.postId ? event.postId === post.id :
      !post.held && post.title === event.title && post.slots.some((slot) => slot.time === event.time && event.slots.some((s) => s.platform === slot.platform));
  const agenda = [
    ...data.posts.map((post) => ({ post, events: data.events.filter((event) => matches(post, event)), time: post.held ? "" : post.slots[0]?.time ?? "" })),
    ...data.events.filter((event) => !data.posts.some((post) => matches(post, event))).map((event) => ({ post: undefined, events: [event], time: event.time })),
  ].sort((a, b) => (a.time || "24:00").localeCompare(b.time || "24:00"));
  const next = agenda.find(({ time, post, events }) => time > now && !post?.sent && !post?.previewed &&
    (post?.scheduled || events.some((event) => event.time === time && !event.done && !event.previewed)));
  const nowAt = agenda.findIndex((row) => !row.time || row.time > now);
  const boundary = nowAt < 0 ? agenda.length : nowAt;
  const agendaRow = (row: typeof agenda[number]) => {
    const { post, events, time } = row;
    const event = events.find((entry) => entry.time === time);
    const tail = row === next ? `in ${toMinutes(time) - toMinutes(now)} min` : event?.stat;
    return post
      ? <PostRow key={`post:${post.id}`} post={post} events={events} tail={tail} selected={selected === post.id} onSelect={() => { setSelected(post.id); onOpen?.(post.id); }} />
      : event && <EventRow key={`event:${event.id}`} event={event} tail={tail} />;
  };
  const reviewCount = waiting + held + replyCount;
  const summary = [
    data.sentToday > 0 && `${data.sentToday} sent`,
    next && `Next at ${next.time}`,
    waiting > 0 && `${waiting} to review`,
    held > 0 && `${held} held`,
    replyCount > 0 && `${replyCount} ${replyCount === 1 ? "reply" : "replies"}`,
  ].filter(Boolean).join(" · ");
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (known) setSelected(focus);
  }, [known, focus, visit]);
  useEffect(() => {
    if (known && selected === focus) root.current?.querySelector("[aria-current]")?.scrollIntoView?.({ block: "nearest" });
  }, [known, focus, selected, visit]);
  return (
    <div ref={root} className="@container min-w-0 flex min-h-0 flex-1 flex-col">
      <div className={`${PAGE_HEAD} !px-6 @min-[650px]:!px-10`}>
        <PageHeader title={data.dateLabel || "Today"} lede={summary || "Nothing waiting for review."}>
          <button type="button" className={main} onClick={onReview}>{reviewCount > 0 ? `Review ${reviewCount}` : "Review"}</button>
        </PageHeader>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-6 pb-s4 pt-2 @min-[650px]:px-10">
        {report}
        {onLaunchOffer && !!data.launchOffers?.length && (
          <ul aria-label="Launch offers" className={`${LIST} mb-s4`}>
            {data.launchOffers.map((offer) => (
              <LaunchOfferCard key={offer.id} offer={offer} busy={!!offerBusy} onAnswer={(answer) => onLaunchOffer(offer, answer)} />
            ))}
          </ul>
        )}
        <section aria-label="Posts">
          <div className="pb-2">
            <SectionHead count={agenda.length}>{data.drafting && data.posts.length > 0 ? "Posts · Drafting…" : "Posts"}</SectionHead>
          </div>
          {data.drafting && data.posts.length === 0 && <p role="status" className={EMPTY}>Encore is working on your first drafts…</p>}
          {agenda.length === 0 && !data.issues?.length
            ? !data.drafting && <p data-empty className={EMPTY}>No posts waiting for you. New drafts show up here when your sources have something new.</p>
            : <ul className={`${LIST} [&>[data-now]+li]:!border-t-0`}>
                {data.issues?.map((issue) => (
                  <IssueRow key={issue.kind === "drafting" ? issue.kind : issue.kind === "account" ? `account:${issue.accountId}` : `delivery:${issue.deliveryId}`}
                    issue={issue} pending={issue.kind === "drafting" && !!draftPending} failed={issue.kind === "drafting" && !!draftFailed}
                    onAction={() => onIssue?.(issue)} />
                ))}
                {agenda.slice(0, boundary).map(agendaRow)}
                <li data-now={now} aria-label={`Now, ${now}`} className="flex items-center gap-3 !border-t-0 py-1 text-ink-2">
                  <time className="font-mono text-[13px]">{now}</time>
                  <span aria-hidden className="size-1.5 rounded-full bg-ink-3" />
                  <span aria-hidden className="h-px flex-1 bg-line-strong" />
                </li>
                {agenda.slice(boundary).map(agendaRow)}
              </ul>}
        </section>
        {data.quietUntil && <p className="mt-3 flex items-center gap-2 text-[13px] text-ink-3"><MoonIcon size={14} />Quiet until {data.quietUntil}</p>}
        <section aria-label="Replies" className="mt-s4">
          <div className="pb-2">
            <SectionHead count={replyCount}>Replies</SectionHead>
          </div>
          {data.replies.length === 0 ? <p data-empty className={EMPTY}>Nobody is waiting for an answer. New replies show up here.</p> : <ul className={LIST}>
            {data.replies.map((r) => (
              <li key={r.id} aria-current={selected === r.id || undefined} className={`${ROW} ${selected === r.id ? rowTone(true) : ""}`}>
                <span className="text-[13px] text-ink-2">{r.when}</span>
                <span className="min-w-0">
                  <span className="block text-[15px] font-semibold leading-5 [overflow-wrap:anywhere]">{r.title}</span>
                  <span className="mt-0.5 block text-sm leading-5 text-ink-2 [overflow-wrap:anywhere]">{r.body}</span>
                </span>
                <MarkSlots slots={r.platforms.map((platform) => ({ platform }))} />
              </li>
            ))}
          </ul>}
        </section>
        {suggestedTopics}
        {data.sentToday === 0
          ? <p className="mt-s4 text-sm text-ink-3">Nothing has gone out yet today.</p>
          : <button type="button" onClick={onResults} className="-mx-2 mt-s4 flex items-center gap-2 rounded-[var(--m-r-sm)] px-2 py-1.5 text-sm text-ink-2 hover:bg-[var(--m-hover)] hover:text-ink">
              Sent today <span className="font-mono text-xs text-ink-3">{data.sentToday}</span>
              <span className="text-ink-3">· See everything that went out</span>
              <ChevronRightIcon size={14} />
            </button>}
      </div>
    </div>
  );
}
