import type { ReactNode } from "react";
import type { Platform, PostSlot } from "./types";
import { PLATFORM_NAMES } from "./types";

/* Small pieces the three Media views share. */

/* A platform's mark: a plain drawn glyph in the ink colour, never a brand colour. */
export function PlatformMark({ platform, size = 16 }: { platform: Platform; size?: number }) {
  return (
    <svg role="img" aria-label={PLATFORM_NAMES[platform]} width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" className="shrink-0 text-ink-2">
      {platform === "x" && <path d="M4 4l16 16M20 4L4 20" />}
      {platform === "bluesky" && <path d="M12 11c-1.5-3-4.5-6-8-6 0 4 1 6.5 4 7-2 .5-3 1.5-3 3 2.5 0 5-.5 7-4 2 3.500 4.500 4 7 4 0-1.500-1-2.500-3-3 3-.5 4-3 4-7-3.500 0-6.500 3-8 6z" />}
      {platform === "linkedin" && (
        <>
          <rect x="4" y="4" width="16" height="16" rx="3" />
          <path d="M8.500 11v5M8.500 8v.01M12 16v-5M12 13c0-2 4-2.500 4 0v3" />
        </>
      )}
    </svg>
  );
}

/* A platform's mark with a red dot when something on it needs a look. */
export function FlaggedMark({ slot }: { slot: Pick<PostSlot, "platform" | "flagged"> }) {
  return (
    <span className="relative inline-flex">
      <PlatformMark platform={slot.platform} />
      {slot.flagged && <span data-flag className="absolute -right-1 -top-0.5 size-1.5 rounded-full bg-sap" />}
    </span>
  );
}

/* A section heading with its count: "Posts 5". */
export function SectionHead({ children, count }: { children: ReactNode; count?: number }) {
  return (
    <h2 className="flex items-baseline gap-1.5 text-sm font-medium text-ink-2">
      {children}
      {count !== undefined && <span className="font-mono text-xs text-ink-3">{count}</span>}
    </h2>
  );
}

/* A row of the agenda and list views: a hairline above, a soft fill when it is the selected one. */
export const row = "border-t border-line first:border-t-0";
export const rowOn = "bg-surface-2 rounded-md";
