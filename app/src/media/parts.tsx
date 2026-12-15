import type { ReactNode } from "react";
import type { Platform, PostSlot } from "./types";
import { PLATFORM_NAMES } from "./types";

/* Small pieces the three Media views share. */

/* The X and Bluesky marks are the paths from simple-icons (CC0, https://simpleicons.org), drawn in the ink
   colour, never a brand colour. LinkedIn keeps a placeholder "in" tile until its own mark is settled. */
const X_PATH = "M14.234 10.162 22.977 0h-2.072l-7.591 8.824L7.251 0H.258l9.168 13.343L.258 24H2.33l8.016-9.318L16.749 24h6.993zm-2.837 3.299-.929-1.329L3.076 1.56h3.182l5.965 8.532.929 1.329 7.754 11.09h-3.182z";
const BLUESKY_PATH = "M5.202 2.857C7.954 4.922 10.913 9.11 12 11.358c1.087-2.247 4.046-6.436 6.798-8.501C20.783 1.366 24 .213 24 3.883c0 .732-.42 6.156-.667 7.037-.856 3.061-3.978 3.842-6.755 3.37 4.854.826 6.089 3.562 3.422 6.299-5.065 5.196-7.28-1.304-7.847-2.97-.104-.305-.152-.448-.153-.327 0-.121-.05.022-.153.327-.568 1.666-2.782 8.166-7.847 2.97-2.667-2.737-1.432-5.473 3.422-6.3-2.777.473-5.899-.308-6.755-3.369C.42 10.04 0 4.615 0 3.883c0-3.67 3.217-2.517 5.202-1.026";

export function PlatformMark({ platform, size = 16 }: { platform: Platform; size?: number }) {
  return (
    <svg role="img" aria-label={PLATFORM_NAMES[platform]} data-platform={platform} width={size} height={size} viewBox="0 0 24 24" className="shrink-0 text-ink-2">
      {platform === "x" && <path fill="currentColor" d={X_PATH} />}
      {platform === "bluesky" && <path fill="currentColor" d={BLUESKY_PATH} />}
      {platform === "linkedin" && (
        <>
          <rect width="24" height="24" rx="5" fill="currentColor" />
          <text x="12" y="17" textAnchor="middle" fontSize="13" fontWeight="700" fontFamily="var(--sans)" fill="var(--canvas)">in</text>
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
