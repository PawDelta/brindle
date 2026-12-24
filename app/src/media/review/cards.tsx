import type { ReactNode } from "react";
import { splitAtLimit } from "../emoji/count";
import { brandCardStyle, CARD, PhotoBackdrop,PlatformMark, WorkspaceLogo } from "../parts";
import { PLATFORM_NAMES, type Platform } from "../types";
import type { Tile } from "./fixtures";

/* How a post looks on each platform: a plain drawing, not the platform's own pixels. What is over the limit
   is washed in the fail tint so it can be seen where the cut falls. */

export function Words({ text, limit, mark, platform = "linkedin" }: { text: string; limit?: number; mark?: string; platform?: Platform }) {
  // the cut falls where the platform's own count runs out, and never inside an emoji
  const [ok, over] = limit === undefined ? [text, ""] : splitAtLimit(platform, text, limit);
  const marked = (t: string): ReactNode =>
    mark && t.includes(mark)
      ? t.split(mark).flatMap((piece, i) => (i ? [<mark key={i} data-mark className="rounded-sm bg-sap-soft px-0.5 text-ink underline decoration-dotted decoration-sap">{mark}</mark>, piece] : [piece]))
      : t;
  return (
    <span className="whitespace-pre-wrap break-words">
      {marked(ok)}
      {over && <span data-over className="rounded-sm bg-fail-soft">{marked(over)}</span>}
    </span>
  );
}

/* The picture that goes with an announcement. Its colours are the brand's own, the same in every theme. */
export function ReleaseTile({ tile }: { tile: Tile }) {
  return (
    <div data-tile className={`m-photo relative rounded-2xl px-5 pb-4 pt-4 ${tile.photo ? "flex aspect-[1.9] flex-col justify-between" : ""}`} style={brandCardStyle(tile.photo)}>
      <PhotoBackdrop photo={tile.photo} />
      <div className="relative flex items-center justify-between text-[11px]">
        <span className="flex items-center gap-1.5 font-medium"><WorkspaceLogo size={16} />Fernhill Coffee</span>
        <span className="opacity-70">{tile.tag}</span>
      </div>
      <div className="relative mt-6 flex flex-wrap items-end justify-between gap-x-3 gap-y-1">
        <span className="text-[44px] font-semibold leading-none tracking-[-0.04em]">{tile.big}</span>
        <span className="ml-auto flex flex-col items-end gap-0.5 text-right text-[10px] leading-[14px] opacity-70">
          {tile.lines.map((l) => <span key={l}>{l}</span>)}
        </span>
      </div>
    </div>
  );
}

function Handle({ platform }: { platform: Platform }) {
  const handle = platform === "bluesky" ? "@fernhill.bsky.social" : "@fernhillcoffee";
  return (
    <p className="text-[13px] leading-5">
      <span className="font-semibold text-ink">Fernhill Coffee</span> <span className="text-ink-3">{handle} · now</span>
    </p>
  );
}

export function PostPreview({ platform, text, limit, tile, mark, clamp, live, handle }: {
  platform: Platform; text: string; limit?: number; tile?: Tile; mark?: string; clamp?: boolean; live?: boolean; handle?: string | null;
}) {
  const account = handle || PLATFORM_NAMES[platform];
  if (platform === "linkedin") {
    return (
      <div data-preview="linkedin" className={`${CARD} overflow-hidden`}>
        <div className="flex items-start gap-3 px-4 pt-4">
          {live ? <PlatformMark platform={platform} size={24} /> : <WorkspaceLogo size={36} />}
          <div className="text-[13px] leading-[18px]">
            <p className="font-semibold">{live ? account : "Fernhill Coffee"}</p>
            {!live && <p className="text-ink-3">4,812 followers</p>}
            {!live && <p className="text-ink-3">Now</p>}
          </div>
        </div>
        <div className="px-4 pb-3 pt-3">
          <p className={`text-[13px] leading-5 ${clamp ? "line-clamp-3" : ""}`}>
            <Words text={text} limit={limit} mark={mark} platform={platform} />
          </p>
        </div>
        {tile && <div className="px-0"><ReleaseTile tile={tile} /></div>}
        <div aria-hidden className="flex justify-between border-t border-line px-4 py-2.5 text-xs text-ink-3">
          <span>Like</span><span>Comment</span><span>Repost</span><span>Send</span>
        </div>
      </div>
    );
  }
  return (
    <div data-preview={platform} className={`${CARD} p-4`}>
      <div className="flex gap-3">
        {live ? <PlatformMark platform={platform} size={24} /> : <WorkspaceLogo size={32} />}
        <div className="min-w-0 flex-1">
          {live ? <p className="text-[13px] font-semibold leading-5">{account}</p> : <Handle platform={platform} />}
          <p className="mt-0.5 text-[13px] leading-5">
            <Words text={text} limit={limit} mark={mark} platform={platform} />
          </p>
          {tile && <div className="mt-3"><ReleaseTile tile={tile} /></div>}
        </div>
      </div>
    </div>
  );
}
