import { isTauri } from "@tauri-apps/api/core";
import { useRef, useState, type MouseEvent, type ReactNode } from "react";
import { openExternal } from "../api/open";
import { ExternalIcon } from "./launch/icons";
import { PlatformMark } from "./parts";
import { PLATFORM_NAMES, type Platform } from "./types";
import { useDismiss } from "./useDismiss";

/* The ways to a post that is live. A network whose address is not known (an email has none) gets none. */

type Live = { platform: string; url?: string | null };

/* The desktop app's webview opens nothing by itself, so the shell takes the link to the person's browser. */
function inBrowser(e: MouseEvent<HTMLAnchorElement>) {
  if (!isTauri()) return;
  e.preventDefault();
  void openExternal(e.currentTarget.href).catch(() => undefined);
}

export const LIVE_POST_LINK = { target: "_blank", rel: "noopener noreferrer", onClick: inBrowser } as const;
const nameOf = (platform: string) => PLATFORM_NAMES[platform as Platform] ?? platform;
const QUIET = "inline-flex items-center gap-1.5 whitespace-nowrap text-[13px] font-normal text-ink-2 hover:text-ink";

/* A network's mark, as the link to the post there; the mark as it was where there is no address. */
export function MarkLink({ platform, url, children }: Live & { children: ReactNode }) {
  if (!url) return <>{children}</>;
  const label = `View on ${nameOf(platform)}`;
  return (
    <a href={url} {...LIVE_POST_LINK} title={label} aria-label={label} className="pointer-events-auto -m-1 inline-flex rounded-md p-1 hover:bg-surface-2 focus-visible:outline-2 focus-visible:outline-branch">
      {children}
    </a>
  );
}

/* One network's link in words, where the line is about that one send. */
export function PostLink({ platform, url }: Live) {
  if (!url) return null;
  return <a href={url} {...LIVE_POST_LINK} className={QUIET}>View on {nameOf(platform)} <ExternalIcon size={14} /></a>;
}

/* The opened post's one way out: straight there for one network, a list of them that opens for several. */
export function ViewPost({ of }: { of: readonly Live[] }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  useDismiss(open, () => setOpen(false), root);
  const known = of.filter((slot) => slot.url);
  if (!known.length) return null;
  const words = <>View post <ExternalIcon size={14} /></>;
  if (known.length === 1) return <a href={known[0].url!} {...LIVE_POST_LINK} data-view-post className={QUIET}>{words}</a>;
  return (
    <div ref={root} className="relative">
      <button type="button" data-view-post aria-expanded={open} onClick={() => setOpen(!open)} className={QUIET}>{words}</button>
      {open && (
        <div className="absolute right-0 top-full z-20 mt-1.5 w-44 rounded-xl border border-line bg-[var(--card)] p-1 shadow-[var(--m-shadow)]">
          {known.map((slot) => (
            <a key={slot.url} href={slot.url!} {...LIVE_POST_LINK} className="flex items-center gap-3 rounded-lg px-2.5 py-2 text-[14px] text-ink hover:bg-surface-2">
              <PlatformMark platform={slot.platform as Platform} size={16} />
              {nameOf(slot.platform)}
            </a>
          ))}
        </div>
      )}
    </div>
  );
}
