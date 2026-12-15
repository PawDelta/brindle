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
export function FlaggedMark({ slot, size }: { slot: Pick<PostSlot, "platform" | "flagged">; size?: number }) {
  return (
    <span className="relative inline-flex">
      <PlatformMark platform={slot.platform} size={size} />
      {slot.flagged && <span data-flag className="absolute -right-1 -top-0.5 size-1.5 rounded-full bg-[var(--fail)]" />}
    </span>
  );
}

/* The platforms a post goes to sit in fixed slots, one per platform in this order, so a mark is always in
   the same place down the list: a LinkedIn-only row has its mark in the third slot, not the first. */
export const PLATFORM_ORDER: Platform[] = ["x", "bluesky", "linkedin"];

export function MarkSlots({ slots }: { slots: Pick<PostSlot, "platform" | "flagged">[] }) {
  return (
    <span className="flex items-center">
      {PLATFORM_ORDER.map((p) => {
        const slot = slots.find((s) => s.platform === p);
        return (
          <span key={p} className="grid w-6 place-items-center">
            {slot && <FlaggedMark slot={slot} />}
          </span>
        );
      })}
    </span>
  );
}

/* The workspace's logo: the brand's mark on a dark disc. Brand accounts wear it, people their own face. */
export function WorkspaceLogo({ size = 36 }: { size?: number }) {
  return (
    <svg aria-hidden="true" data-avatar="workspace" width={size} height={size} viewBox="0 0 36 36" className="shrink-0">
      <circle cx="18" cy="18" r="18" fill="#172036" />
      <path d="M9.5 20.8 20.6 12.5a1.4 1.4 0 0 1 2 .3l1.7 2.6c.3.5.1 1.1-.4 1.4L10.6 22.7c-.7.4-1.4-.3-1.1-1.9z" fill="#e9eef0" />
      <path d="M11.5 23.8h13.2c.5 0 .9.4.9.9v.4c0 .5-.4.9-.9.9H12.6c-.7 0-1.3-.6-1.1-1.4z" fill="#e9eef0" opacity=".78" />
    </svg>
  );
}

/* A person's face: a soft gradient sphere, the same for the same name. */
const SPHERES: [string, string][] = [
  ["#5fd3a0", "#1a5b46"], ["#8fd9bd", "#1f5a54"], ["#e9bf8f", "#5a4b3a"], ["#f0c9a2", "#6a4e3b"], ["#3f6a58", "#0f2a22"], ["#9db7f0", "#2a3a6a"],
];
export function PersonFace({ name, size = 36, tone }: { name: string; size?: number; tone?: number }) {
  let h = 0;
  for (const c of name) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  const [a, b] = SPHERES[(tone ?? h) % SPHERES.length];
  return (
    <span
      aria-hidden
      data-avatar="person"
      className="inline-block shrink-0 rounded-full"
      style={{ width: size, height: size, background: `radial-gradient(circle at 32% 28%, ${a}, ${b} 78%)` }}
    />
  );
}

/* The strip each Media page opens with: its title and action, a rule under. */
export const PAGE_HEAD = "border-b border-line px-10 py-[19px]";

/* A section heading with its count: "Posts 5". */
export function SectionHead({ children, count }: { children: ReactNode; count?: number }) {
  return (
    <h2 className="flex items-baseline gap-1.5 text-[13px] font-medium text-ink-2">
      {children}
      {count !== undefined && <span className="font-mono text-xs text-ink-3">{count}</span>}
    </h2>
  );
}
