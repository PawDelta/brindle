import type { ReactNode } from "react";
import type { MediaCustomerInsightsDTO, MediaInsightIdeaDTO, MediaInsightPostDTO, MediaNetworkInsightDTO } from "../../api/schema";
import { ArrowUpRightIcon, ImageIcon, LinkGlyph, SparkleIcon, TextIcon, ThreadIcon } from "../icons";
import { CARD, PAGE_HEAD, PlatformMark, quiet } from "../parts";
import { MarkLink } from "../PostLinks";
import { PLATFORM_NAMES, type Platform } from "../types";
import * as words from "./words";

/* Insights: what the person's posts teach them, as cards. How they are doing, their best time, what works on each
   network (with "Post more like this"), the ideas from Media that became posts, and what else is worth knowing. */

const SOFT = "inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-xl bg-[color-mix(in_srgb,var(--ink)_6%,transparent)] px-3.5 py-2 text-[13px] font-medium text-ink enabled:hover:bg-[color-mix(in_srgb,var(--ink)_10%,transparent)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-branch disabled:cursor-default disabled:opacity-60";

function Sure({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <span className={`text-[12.5px] text-ink-3 ${className}`}>{children}</span>;
}

function Head({ children, aside }: { children: ReactNode; aside?: ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-s2">
      <h2 className="text-[13px] font-medium text-ink-2">{children}</h2>
      {aside && <Sure>{aside}</Sure>}
    </div>
  );
}

function Net({ id, size = 14, url }: { id: string; size?: number; url?: string | null }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <MarkLink platform={id} url={url}><PlatformMark platform={id as Platform} size={size} /></MarkLink>
      {PLATFORM_NAMES[id as Platform] ?? id}
    </span>
  );
}

const SHAPES = { text: TextIcon, image: ImageIcon, video: ImageIcon, link: LinkGlyph, thread: ThreadIcon };

/* The post's own picture, or a quiet tile saying what shape of post it was. */
function Picture({ post, className }: { post: MediaInsightPostDTO; className: string }) {
  if (post.picture) return <img alt="" src={post.picture} className={`block object-cover ${className}`} />;
  const Shape = SHAPES[post.format];
  return (
    <span aria-hidden="true" className={`grid place-items-center bg-[color-mix(in_srgb,var(--ink)_6%,transparent)] text-ink-3 ${className}`}>
      <Shape size={18} />
    </span>
  );
}

/* Bars against a dashed "usual" line at 1×; the best one says its figure and has its label in bold. */
function Bars({ items, height, values = true }: { items: { label: string; value: number | null }[]; height: number; values?: boolean }) {
  const top = Math.max(2, ...items.map((i) => i.value ?? 0));
  const most = Math.max(...items.map((i) => i.value ?? 0));
  const best = most > 0 ? items.map((i) => i.value).lastIndexOf(most) : -1;
  const unit = (height * (values ? 0.82 : 1)) / top;
  return (
    <div>
      <div className="relative flex items-end gap-2" style={{ height }}>
        {items.map(({ label, value }, i) => (
          <div key={label} data-bar={label} data-value={value ?? "none"} className="relative flex h-full flex-1 flex-col items-center justify-end">
            {values && i === best && <span className="mb-1 text-[12px] font-medium tabular-nums text-ink">{words.times(most)}</span>}
            {value === null
              ? <span className="mb-0.5 h-1 w-1 rounded-full bg-line-strong" />
              : <span className="w-full max-w-[34px] rounded-t-[var(--m-r-xs)] bg-[var(--m-chart)]" style={{ height: Math.max(6, value * unit) }} />}
          </div>
        ))}
        <span className="absolute inset-x-0 border-t border-dashed border-[color-mix(in_srgb,var(--ink-3)_55%,transparent)]" style={{ bottom: unit }} />
      </div>
      <div className="mt-2 flex gap-2 text-[12px] text-ink-3">
        {items.map(({ label }, i) => <span key={label} className={`flex-1 text-center ${i === best ? "font-medium text-ink" : ""}`}>{label}</span>)}
      </div>
    </div>
  );
}

/* The last four weeks of one network; a week with nothing measured is stepped over. */
function Line({ values }: { values: (number | null)[] }) {
  const W = 300, H = 46;
  const known = values.filter((v): v is number => v != null);
  if (known.length < 2) return <div className="h-[46px]" />;
  const low = Math.min(...known), span = Math.max(...known) - low || 1;
  const points = values.flatMap((v, i) => v == null ? [] : [[4 + (i * (W - 10)) / (values.length - 1), H - 6 - ((v - low) / span) * (H - 14)]]);
  const path = points.map(([x, y], i) => `${i ? "L" : "M"}${x} ${y}`).join(" ");
  const [x, y] = points[points.length - 1];
  return (
    <svg aria-hidden="true" viewBox={`0 0 ${W} ${H}`} className="block w-full max-w-[360px]">
      <path d={`${path} L${x} ${H} L${points[0][0]} ${H}Z`} fill="var(--m-track)" />
      <path d={path} fill="none" stroke="var(--m-chart)" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
      <circle cx={x} cy={y} r="4" fill="var(--m-chart)" />
    </svg>
  );
}

export interface More {
  onMore(post: MediaInsightPostDTO): void;
  /* The post a draft is being written from, while it is. */
  drafting?: string;
  /* False until a draft can be kept. */
  ready?: boolean;
}

function NetworkCard({ network, onMore, drafting, ready = true }: { network: MediaNetworkInsightDTO } & More) {
  const { platform, measure, best } = network;
  const { say, sure } = words.networkSays(network);
  return (
    <section aria-label={PLATFORM_NAMES[platform as Platform] ?? platform} data-network={platform} className={`${CARD} flex flex-col overflow-hidden`}>
      <div className="px-s3 pt-s3">
        <p className="text-[13px] font-medium text-ink-2"><Net id={platform} url={best?.url} /></p>
        <p className="mt-s2 min-h-[56px] text-[19px] font-medium leading-7 tracking-tight @max-[860px]:min-h-0">{say}</p>
        <Sure className="mt-1 block">{sure}</Sure>
        <div className="mt-s2"><Line values={network.line} /></div>
        <p className="mt-1 text-[12.5px] text-ink-3">{measure === "likes" ? `Likes per post. ${PLATFORM_NAMES[platform as Platform] ?? platform} does not report reach.` : "Reach, last four weeks"}</p>
      </div>
      {best && (
        <div className="mt-auto pt-s2">
          <div className="border-t border-line px-s3 py-s2">
            <div className="flex items-center gap-3">
              <Picture post={best} className="h-12 w-[72px] shrink-0 rounded-[var(--m-r-sm)]" />
              <div className="min-w-0">
                <p className="truncate text-[13.5px] font-medium">{best.title}</p>
                <Sure>{words.bestHere(best, measure)}</Sure>
              </div>
            </div>
            <button type="button" className={`${SOFT} mt-s2 w-full`} disabled={!ready || !!drafting} aria-busy={drafting === best.id} onClick={() => onMore(best)}>
              <SparkleIcon size={16} className={drafting === best.id ? "motion-safe:animate-pulse" : ""} />
              Post more like this
            </button>
          </div>
        </div>
      )}
    </section>
  );
}

function Idea({ post, score }: MediaInsightIdeaDTO) {
  const well = (score ?? 0) > 1.1;
  return (
    <li data-idea={post.id} className="flex items-center gap-3 py-3">
      <Picture post={post} className="h-11 w-16 shrink-0 rounded-[var(--m-r-sm)]" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-[14px] font-medium">{post.title}</p>
        <p className="text-[12.5px] text-ink-3"><Net id={post.platform} size={11} url={post.url} /> · {words.postDay(post.sentAt)}</p>
      </div>
      <div className="w-[190px] shrink-0 @max-[560px]:w-[130px]">
        <p className={`text-[13px] ${well ? "font-medium text-ink" : "text-ink-2"}`}>{words.ideaResult(post, score)}</p>
        <div className="mt-1.5 h-1.5 rounded-full bg-[var(--m-track)]">
          {score != null && <div className="h-full rounded-full bg-[var(--m-chart)]" style={{ width: `${Math.min(1, score / 2.7) * 100}%` }} />}
        </div>
      </div>
    </li>
  );
}

const COLUMNS: Record<number, string> = { 1: "grid-cols-1", 2: "grid-cols-2", 3: "grid-cols-3" };

export function InsightsView({ data, onWentOut, failed, ...more }: {
  data: MediaCustomerInsightsDTO;
  /* Opens the list of everything that went out. */
  onWentOut(): void;
  failed?: boolean;
} & More) {
  const { bestTime, networks, ideas, notes } = data;
  const [lead, marked, after] = words.headline(data);
  return (
    <div className="@container min-h-0 flex-1 overflow-y-auto">
      <div className={`${PAGE_HEAD} pb-s6`}>
        <div className="flex min-h-9 flex-wrap items-center justify-between gap-s2">
          <div className="flex items-baseline gap-2">
            <h1 className="text-[22px] font-semibold tracking-tight">Insights</h1>
            <p className="text-[13px] text-ink-2">The last 30 days, up to yesterday</p>
          </div>
          <button type="button" onClick={onWentOut} className={`${quiet} gap-1.5 text-[13px]`}>
            Everything that went out <ArrowUpRightIcon size={14} />
          </button>
        </div>
        {failed && <p role="alert" className="mt-s2 text-[13px] text-fail">Couldn't start a draft. Try again.</p>}

        <div className="mt-s3 grid grid-cols-12 gap-s2">
          <section aria-label="How you’re doing" className={`${CARD} col-span-7 flex flex-col p-s3 @max-[860px]:col-span-12`}>
            <Head>How you’re doing</Head>
            <p data-weeks-above={data.weeksAbove} className="mt-s2 max-w-[520px] text-[28px] font-semibold leading-9 tracking-[-0.02em]">
              {lead}{marked}{after}
            </p>
            <div className="mt-auto pt-s3">
              <Bars height={104} items={data.weeks.map((w) => ({ label: `Week of ${words.shortDate(w.start)}`, value: w.ratio }))} />
            </div>
          </section>

          <section aria-label="Your best time" className={`${CARD} col-span-5 flex flex-col p-s3 @max-[860px]:col-span-12`}>
            <Head aside={bestTime && words.sureLine(bestTime)}>Your best time</Head>
            {bestTime ? (
              <>
                <p data-best-time={`${bestTime.weekday} ${bestTime.hour}`} className="mt-s2 text-[28px] font-semibold leading-9 tracking-[-0.02em]">
                  {words.DAY_NAMES[bestTime.weekday]},<br />{words.hourWords(bestTime.hour)}
                </p>
                <p className="mt-1 text-[14px] text-ink-2">
                  About {words.times(bestTime.ratio)} your usual reach.{bestTime.nextWeekday != null && ` ${words.DAY_NAMES[bestTime.nextWeekday]} is next.`}
                </p>
                <div className="mt-auto pt-s3">
                  <Bars height={78} values={false} items={bestTime.days.map((value, i) => ({ label: words.DAY_NAMES[i].slice(0, 3), value }))} />
                </div>
              </>
            ) : (
              <p className="mt-s2 text-[14px] text-ink-2">Post on a few different days and your best one will show here.</p>
            )}
          </section>

          {networks.length > 0 && (
            <div className={`col-span-12 grid gap-s2 ${COLUMNS[Math.min(networks.length, 3)]} @max-[860px]:grid-cols-1`}>
              {networks.map((network) => <NetworkCard key={network.platform} network={network} {...more} />)}
            </div>
          )}

          <section aria-label="Ideas from Encore that became posts" className={`${CARD} col-span-7 p-s3 @max-[860px]:col-span-12`}>
            <Head aside={data.ideasJudged > 0 && `${data.ideasDidWell} of your last ${data.ideasJudged} ${data.ideasJudged === 1 ? "idea" : "ideas"} did well`}>
              Ideas from Encore that became posts
            </Head>
            {ideas.length > 0
              ? <ul className="mt-1 divide-y divide-line">{ideas.map((idea) => <Idea key={idea.post.id} {...idea} />)}</ul>
              : <p className="mt-s2 text-[14px] text-ink-2">Ideas you accept on Today show here once they go out.</p>}
          </section>

          <section aria-label="Also worth knowing" className={`${CARD} col-span-5 p-s3 @max-[860px]:col-span-12`}>
            <Head>Also worth knowing</Head>
            {notes.length > 0 ? (
              <ul className="mt-1 divide-y divide-line">
                {notes.map((note) => (
                  <li key={`${note.feature}:${note.bucket}`} className="py-3.5">
                    <p className="text-[14.5px] leading-[22px]">{words.findingSentence(note)}</p>
                    <Sure className="mt-0.5 block">{words.sureLine(note)}</Sure>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-s2 text-[14px] text-ink-2">Nothing else stands out yet.</p>
            )}
          </section>
        </div>
        <p className="mt-s3 text-center text-[12.5px] text-ink-3">{words.USUAL_NOTE}</p>
      </div>
    </div>
  );
}
