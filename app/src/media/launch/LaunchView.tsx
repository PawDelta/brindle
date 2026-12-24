import { useEffect, useState, type ReactNode } from "react";
import { PageHeader } from "../../components/PageHeader";
import { ImageIcon, GithubMark, LinkGlyph, TextIcon, ThreadIcon } from "../icons";
import { brandCardStyle, button, CARD, MarkSlots, PhotoBackdrop, PAGE_HEAD, PersonFace, PlatformMark, PREVIEWED, SectionHead, segment, SEGMENTS, WorkspaceLogo } from "../parts";
import { MarkLink } from "../PostLinks";
import type { Platform, PostKind } from "../types";
import { PLATFORM_NAMES } from "../types";
import { BookmarkGlyph, CommentGlyph, HeartGlyph, LockIcon, PinIcon, RefreshIcon, RepostGlyph, ShareGlyph } from "./icons";
import { clockTime, untilNextCheck, type LaunchData, type LaunchPost, type LaunchPreview, type LaunchStatus } from "./model";

/* Launches: a launch that posts wait for. A pinned rule holds every post about it until it is out; the posts
   wait with their times, and one action sends them by hand. The posts of the launch day sit on the left, the
   selected one as each platform will show it on the right. */

const KIND_LABEL: Record<PostKind, string> = { image: "Image", text: "Text", link: "Link", thread: "Thread" };

function KindGlyph({ kind }: { kind: PostKind }) {
  if (kind === "image") return <ImageIcon size={13} />;
  if (kind === "link") return <LinkGlyph size={13} />;
  if (kind === "thread") return <ThreadIcon size={13} />;
  return <TextIcon size={13} />;
}

/* held and scheduled posts are in hand (green); a draft still waits for a read. */
const STATUS: Record<LaunchStatus, { label: string; ready: boolean }> = {
  held: { label: "Ready", ready: true },
  scheduled: { label: "Scheduled", ready: true },
  sent: { label: "Sent", ready: true },
  previewed: { label: PREVIEWED, ready: true },
  draft: { label: "To check", ready: false },
};

const ROW = "grid w-full grid-cols-[80px_minmax(0,1fr)_72px_104px] items-center gap-x-4 rounded-2xl px-4 py-3.5 text-left";

function StatusDot({ status }: { status: LaunchStatus }) {
  const { label, ready } = STATUS[status];
  return (
    <span className="flex items-center justify-end gap-2 whitespace-nowrap text-[13px] text-ink">
      <span aria-hidden className={`size-1.5 rounded-full ${ready ? "bg-pass" : "bg-ink-3"}`} />
      {label}
    </span>
  );
}

function PostRow({ post, selected, onSelect }: { post: LaunchPost; selected: boolean; onSelect: () => void }) {
  return (
    <li className={selected ? "rounded-2xl bg-surface-2" : ""}>
      <button type="button" onClick={onSelect} aria-current={selected || undefined} data-status={post.status} className={`${ROW} ${selected ? "" : "hover:bg-[var(--m-hover)]"}`}>
        <span className="flex flex-col gap-0.5">
          <span className="font-mono text-sm text-ink">{post.time}</span>
          <span className="flex items-center gap-1.5 whitespace-nowrap text-xs text-ink-3">
            <KindGlyph kind={post.kind} />
            {KIND_LABEL[post.kind]}
          </span>
        </span>
        <span className="min-w-0">
          <span className="block truncate text-sm font-medium leading-5">{post.title}</span>
          <span className="block truncate text-[13px] leading-[19px] text-ink-2">{post.body}</span>
        </span>
        <MarkSlots slots={post.slots} />
        <StatusDot status={post.status} />
      </button>
      {selected && (
        <ul aria-label="Where it goes" className="pb-s1 pl-[92px] pr-3">
          {post.slots.map((s) => (
            <li key={s.platform} className="grid grid-cols-[24px_minmax(0,1fr)_104px_104px] items-center gap-x-3 border-t border-line py-[11px] text-sm first:border-t-0">
              <span className="grid place-items-center"><MarkLink platform={s.platform} url={s.url}><PlatformMark platform={s.platform} size={18} /></MarkLink></span>
              <span className="truncate text-ink-2">{s.summary}</span>
              <span className="text-right font-mono text-[13px] text-ink-3">{s.length} / {s.limit}</span>
              <span data-slot-state={post.status} className="flex items-center justify-end gap-2 text-[13px] text-ink-2">
                {post.status === "held" && <><LockIcon size={13} /> Waits</>}
                {post.status === "scheduled" && <span className="font-mono text-ink">{post.time}</span>}
                {post.status === "draft" && "To check"}
              </span>
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

/* The rule in the person's words, with the release's tag set in mono where it appears. */
function Rule({ rule, tag }: { rule: string; tag: string }) {
  const at = rule.indexOf(tag);
  return (
    <p className="max-w-[34ch] text-[26px] font-medium leading-[1.3] tracking-[-0.015em]">
      {at < 0 ? rule : <>{rule.slice(0, at)}<span className="font-mono text-[0.92em]">{tag}</span>{rule.slice(at + tag.length)}</>}
    </p>
  );
}

function LockCard({ data, now, onRelease, busy, failed }: { data: LaunchData; now: number; onRelease: () => void; busy: boolean; failed: string | null }) {
  const { release } = data;
  const out = release.state === "out";
  const soon = untilNextCheck(release, now);
  const held = !!data.rule && data.posts.some((post) => post.status === "held");
  return (
    <section aria-label="Launch hold" data-release={release.state} className={`${CARD} px-6 py-5`}>
      <header className="flex items-center gap-2 text-[13px] text-ink-2">
        {data.pinnedBy && <>
          <PinIcon size={15} />
          <PersonFace name={data.pinnedBy} size={20} tone={0} />
          <span>{data.pinnedBy}</span>
          <span className="text-ink-3">pinned {data.pinnedOn}</span>
        </>}
        <span className="flex-1" />
        <span className="flex items-center gap-1.5 rounded-full border border-line-strong px-2.5 py-[3px] text-[13px] text-ink-2">
          <LockIcon size={13} />
          {out ? "Launched" : "Waiting"}
        </span>
      </header>
      <div className="mt-s2">
        {data.rule && <Rule rule={data.rule} tag={release.tag} />}
        <div className="mt-s1 flex flex-wrap items-center justify-between gap-s1">
          {!out && held && <p className="text-[15px] text-ink-2">If the launch moves, posts on hold wait with it.</p>}
          {held && <button type="button" className={button} disabled={busy} onClick={onRelease}>Lift the hold</button>}
        </div>
        {/* lifting only queues what passes its checks: say so beside the button, before it is pressed */}
        {held && <p className="mt-s1 text-[13px] text-ink-3">Lifting it queues each post that passes its checks for the next open time. Any that don't stay held.</p>}
      </div>
      <footer className="mt-s2 flex flex-wrap items-center gap-x-s3 gap-y-s1 border-t border-line pt-s2 text-[13px] text-ink-2">
        {/* a GitHub project names itself and its version; anything else is just named */}
        <span className="flex items-center gap-2 text-sm text-ink-2">
          {release.repo.includes("/") ? <><GithubMark size={16} />{release.repo} <span className="text-ink-3">{release.tag}</span></> : <><LinkGlyph size={15} />Waiting for: {release.repo}</>}
        </span>
        <span className="flex-1" />
        {!out && (
          <span data-countdown={soon}>
            {release.checkedAt !== null && <>Checked at <span className="font-mono text-ink">{clockTime(release.checkedAt)}</span> <span className="text-ink-3">·</span> </>}
            {soon > 0 ? `checks again in ${soon} min` : "checking soon"}
          </span>
        )}
        {out && <span>It's live</span>}
        {failed && <span role="alert" data-failed className="text-fail">{failed}</span>}
      </footer>
    </section>
  );
}

/* The brand's launch picture: its photograph, or a drawn card when there is none. */
function CardImage({ card }: { card: NonNullable<LaunchPreview["card"]> }) {
  return (
    <div data-card className="m-photo relative mt-2 flex aspect-[1.9] flex-col gap-3 rounded-2xl p-5" style={brandCardStyle(card.photo)}>
      <PhotoBackdrop photo={card.photo} />
      <div className="relative flex items-center justify-between text-[13px] font-medium">
        <span className="flex items-center gap-2"><WorkspaceLogo size={18} initial={card.name[0]} />{card.name}</span>
        <span className="text-[10px] opacity-60">Launch</span>
      </div>
      <div className="relative mt-auto flex flex-wrap items-end justify-between gap-x-3 gap-y-1">
        <span className="font-sans text-[84px] font-semibold leading-[0.85] tracking-[-0.04em]">{card.big}</span>
        <span className="ml-auto pb-1 text-right text-[11px] leading-[1.6] opacity-90">{card.lines.map((l) => <span key={l} className="block">{l}</span>)}</span>
      </div>
    </div>
  );
}

function Preview({ post, handles, brand, day }: { post: LaunchPost; handles: LaunchData["handles"]; brand?: string; day: string }) {
  const platforms = post.previews.map((p) => p.platform);
  const [picked, setPicked] = useState<Platform | undefined>();
  const platform = platforms.includes(picked as Platform) ? picked! : platforms[0];
  const preview = post.previews.find((p) => p.platform === platform);
  const slot = post.slots.find((s) => s.platform === platform);
  if (!preview || !platform) return null;
  return (
    <aside aria-label="Preview" className="min-w-0">
      <div className="flex items-center gap-2 pb-s2 text-[13px] text-ink-2">
        <span className="text-sm font-medium text-ink">Preview</span>
        <span data-preview-state={post.status} className="flex items-center gap-1.5">
          {post.status === "held" && <><LockIcon size={13} /> Stays off {PLATFORM_NAMES[platform]} until the launch</>}
          {post.status === "scheduled" && <>Goes out at <span className="font-mono text-ink">{post.time}</span></>}
          {post.status === "draft" && "Waiting for you to check it"}
        </span>
        <span className="flex-1" />
        {platforms.length > 1 && (
          <div role="group" aria-label="Platform" className={SEGMENTS}>
            {platforms.map((p) => (
              <button key={p} type="button" aria-label={PLATFORM_NAMES[p]} aria-pressed={p === platform} onClick={() => setPicked(p)} className={`${segment(p === platform)} !px-2.5`}>
                <PlatformMark platform={p} size={15} />
              </button>
            ))}
          </div>
        )}
      </div>
      <div className={`${CARD} px-5 py-5`}>
        <ol>
          {preview.posts.map((text, i) => {
            const last = i === preview.posts.length - 1;
            return (
              <li key={i} className="relative flex gap-3 pb-s2 last:pb-0">
                {!last && <span aria-hidden className="absolute bottom-0 left-[17px] top-11 w-0.5 bg-line-strong" />}
                <WorkspaceLogo size={36} initial={(brand ?? handles[platform] ?? "M").replace(/^@/, "")[0]} />
                <div className="min-w-0 flex-1 text-[15px] leading-[22px]">
                  <p className="truncate">
                    <span className="font-semibold">{brand ?? handles[platform]}</span>{" "}
                    <span className="text-ink-3">{[brand && handles[platform], day].filter(Boolean).join(" · ")}</span>
                  </p>
                  <p className="whitespace-pre-line">{text}{last && preview.link && <> <span className="text-[var(--post-link)]">{preview.link}</span></>}</p>
                  {i === 0 && preview.card && <CardImage card={preview.card} />}
                  {last && (
                    <div aria-hidden className="mt-s1 flex justify-between pr-2 text-ink-3">
                      <CommentGlyph size={17} /><RepostGlyph size={17} /><HeartGlyph size={17} /><BookmarkGlyph size={17} /><ShareGlyph size={17} />
                    </div>
                  )}
                </div>
              </li>
            );
          })}
        </ol>
      </div>
      <p className="mt-s1 flex items-center justify-between px-1 text-[13px] text-ink-2">
        <span className="flex items-center gap-2"><span aria-hidden className="rounded bg-surface-2 px-1 text-[11px] text-ink-3">Aa</span>{post.from}</span>
        {slot && <span className="font-mono text-ink-3">{slot.length} / {slot.limit}</span>}
      </p>
    </aside>
  );
}

export function LaunchView({ data: shown, clock = Date.now, onRelease, onCheck, focus, visit, picker }: {
  data: LaunchData; clock?: () => number; onRelease?: () => void | Promise<void>;
  onCheck?: () => void | Promise<void>; focus?: string; visit?: number; picker?: ReactNode;
}) {
  const [now, setNow] = useState(clock);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  useEffect(() => {
    if (shown.release.state === "out") return;
    const id = setInterval(() => setNow(clock()), 30_000);
    return () => clearInterval(id);
  }, [clock, shown.release.state]);
  const known = shown.posts.some((p) => p.id === focus);
  const [selectedId, setSelectedId] = useState(known ? focus : shown.posts[0]?.id);
  // a search that opens a launch post selects it again on each visit
  const [seen, setSeen] = useState(visit);
  if (seen !== visit) {
    setSeen(visit);
    if (known) setSelectedId(focus);
  }
  const selected = shown.posts.find((p) => p.id === selectedId) ?? shown.posts[0];
  const update = async (action: (() => void | Promise<void>) | undefined, message: string) => {
    setBusy(true);
    setFailed(null);
    try {
      await action?.();
      setNow(clock());
    } catch {
      setFailed(message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title={<>{shown.title} <span className="ml-1 text-[13px] font-normal text-ink-2">{shown.dateLabel}</span></>}>
          {picker}
          <button type="button" className={button} disabled={busy} onClick={() => void update(onCheck, "Couldn't check. Try again.")}>
            <RefreshIcon size={14} /> Check again
          </button>
        </PageHeader>
      </div>
      <div className="flex min-h-0 flex-1 flex-col gap-s4 overflow-y-auto px-10 pb-s4 pt-2 min-[1100px]:grid min-[1100px]:grid-cols-[minmax(0,1fr)_minmax(0,460px)] min-[1100px]:items-start">
        <div className="min-w-0">
          <LockCard data={shown} now={now} busy={busy} onRelease={() => void update(onRelease, "Couldn't lift the hold. Try again.")} failed={failed} />
          <section aria-label="Launch day" className="mt-s4">
            <div className="pb-3"><SectionHead count={shown.posts.length}>Launch day</SectionHead></div>
            <ul className={`${CARD} space-y-0.5 p-2`}>
              {shown.posts.map((p) => (
                <PostRow key={p.id} post={p} selected={p.id === selected?.id} onSelect={() => setSelectedId(p.id)} />
              ))}
            </ul>
          </section>
        </div>
        {selected && <Preview key={selected.id} post={selected} handles={shown.handles} brand={shown.brand} day={shown.dateLabel.slice(0, 3)} />}
      </div>
    </div>
  );
}
