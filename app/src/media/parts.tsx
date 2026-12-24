import type { HTMLAttributes, ReactNode } from "react";
import type { Platform, PostSlot } from "./types";
import { PLATFORM_NAMES } from "./types";

/* Small pieces the three Media views share. */

/* The X and Bluesky marks are the paths from simple-icons (CC0, https://simpleicons.org), drawn in the ink
   colour, never a brand colour. LinkedIn keeps a placeholder "in" tile until its own mark is settled. */
export const X_PATH = "M14.234 10.162 22.977 0h-2.072l-7.591 8.824L7.251 0H.258l9.168 13.343L.258 24H2.33l8.016-9.318L16.749 24h6.993zm-2.837 3.299-.929-1.329L3.076 1.56h3.182l5.965 8.532.929 1.329 7.754 11.09h-3.182z";
const BLUESKY_PATH = "M5.202 2.857C7.954 4.922 10.913 9.11 12 11.358c1.087-2.247 4.046-6.436 6.798-8.501C20.783 1.366 24 .213 24 3.883c0 .732-.42 6.156-.667 7.037-.856 3.061-3.978 3.842-6.755 3.37 4.854.826 6.089 3.562 3.422 6.299-5.065 5.196-7.28-1.304-7.847-2.97-.104-.305-.152-.448-.153-.327 0-.121-.05.022-.153.327-.568 1.666-2.782 8.166-7.847 2.97-2.667-2.737-1.432-5.473 3.422-6.3-2.777.473-5.899-.308-6.755-3.369C.42 10.04 0 4.615 0 3.883c0-3.67 3.217-2.517 5.202-1.026";

/* An email goes out through the customer's own email tool, not a network, but it sits in the same slots. */
export type MarkKind = Platform | "email";
export const PREVIEWED = "Previewed";

export function PlatformMark({ platform, size = 16 }: { platform: MarkKind; size?: number }) {
  return (
    <svg role="img" aria-label={platform === "email" ? "Email" : PLATFORM_NAMES[platform]} data-platform={platform} width={size} height={size} viewBox="0 0 24 24" className="shrink-0 text-ink-2">
      {platform === "email" && (
        <g fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
          <rect x="3" y="5.500" width="18" height="13" rx="2.500" />
          <path d="m3.500 7.500 8.500 6.500 8.500-6.500" />
        </g>
      )}
      {platform === "x" && <path fill="currentColor" d={X_PATH} />}
      {platform === "bluesky" && <path fill="currentColor" d={BLUESKY_PATH} />}
      {platform === "linkedin" && (
        <>
          {/* Inset to 20px so its solid tile weighs the same as the X and Bluesky marks; the letters are drawn, not set in a font. */}
          <rect x="2" y="2" width="20" height="20" rx="4" fill="currentColor" />
          <g fill="var(--canvas)">
            <rect x="6.4" y="9.8" width="2.6" height="7.6" rx=".4" />
            <circle cx="7.7" cy="7.2" r="1.5" />
            <path d="M10.9 9.8h2.5v1.1c.5-.8 1.400-1.300 2.600-1.300 1.900 0 2.800 1.200 2.800 3.300v4.500h-2.600v-4.100c0-1-.4-1.600-1.300-1.600-.9 0-1.400.6-1.400 1.600v4.100h-2.600z" />
          </g>
        </>
      )}
      {platform === "instagram" && (
        <g fill="none" stroke="currentColor" strokeWidth="1.6">
          <rect x="3" y="3" width="18" height="18" rx="5.5" />
          <circle cx="12" cy="12" r="4.2" />
          <circle cx="17.2" cy="6.8" r=".6" fill="currentColor" />
        </g>
      )}
      {platform === "facebook" && (
        <>
          <rect width="24" height="24" rx="5" fill="currentColor" />
          <path d="M13.4 21v-7.2h2.4l.4-2.8h-2.8V9.3c0-.8.3-1.4 1.4-1.4h1.5V5.4c-.3 0-1.2-.1-2.2-.1-2.1 0-3.600 1.300-3.600 3.700V11H8v2.800h2.500V21z" fill="var(--canvas)" />
        </>
      )}
      {platform === "youtube" && (
        <>
          <rect x="1.5" y="4.5" width="21" height="15" rx="4.5" fill="currentColor" />
          <path d="M10 8.800v6.400l5.400-3.200z" fill="var(--canvas)" />
        </>
      )}
      {platform === "tiktok" && (
        <path fill="currentColor" d="M16.600 3c.3 2.300 1.600 3.700 3.900 3.800v3c-1.400.1-2.600-.3-3.900-1.100v6.200c0 5.500-6 7.200-8.500 3.300-1.600-2.500-.6-6.900 4.100-7.100v3.200c-.4.100-.8.200-1.200.400-1.100.4-1.700 1.200-1.500 2.400.3 2.400 4.700 3.100 4.300-1.600V3z" />
      )}
    </svg>
  );
}

/* A platform's mark with a red dot when something on it needs a look. */
export function FlaggedMark({ slot, size }: { slot: Omit<Pick<PostSlot, "platform" | "flagged">, "platform"> & { platform: MarkKind }; size?: number }) {
  return (
    <span className="relative inline-flex">
      <PlatformMark platform={slot.platform} size={size} />
      {slot.flagged && <span data-flag className="absolute -right-1 -top-0.5 size-1.5 rounded-full bg-fail" />}
    </span>
  );
}

/* The platforms a post goes to sit in fixed slots, one per platform in this order, so a mark is always in
   the same place down the list: a LinkedIn-only row has its mark in the third slot, not the first. */
export const PLATFORM_ORDER: Platform[] = ["x", "bluesky", "linkedin"];

export function MarkSlots<S extends Pick<PostSlot, "platform" | "flagged">>({ slots, wrap = (_, mark) => mark, className = "" }: {
  slots: S[]; wrap?(slot: S, mark: ReactNode): ReactNode; className?: string;
}) {
  // Three columns. Any other network takes a column this row leaves empty, then starts a second line.
  const cells = PLATFORM_ORDER.map((p) => slots.find((s) => s.platform === p));
  const others = slots.filter((s, i) => !PLATFORM_ORDER.includes(s.platform) && slots.findIndex((o) => o.platform === s.platform) === i);
  for (const other of others) {
    const free = cells.findIndex((c) => !c);
    cells[free < 0 ? cells.length : free] = other;
  }
  return (
    <span className={`grid grid-cols-[repeat(3,24px)] items-center gap-y-1 ${className}`}>
      {cells.map((slot, i) => (
        <span key={slot?.platform ?? i} className="grid w-6 place-items-center">
          {slot && wrap(slot, <FlaggedMark slot={slot} />)}
        </span>
      ))}
    </span>
  );
}

/* The workspace's logo: the brand's initial on its own green. Brand accounts wear it, people their own face. */
export function WorkspaceLogo({ size = 36, initial = "F" }: { size?: number; initial?: string }) {
  return (
    <svg aria-hidden="true" data-avatar="workspace" width={size} height={size} viewBox="0 0 36 36" className="shrink-0">
      <rect width="36" height="36" rx="9" fill="var(--m-brand)" />
      <text x="17.5" y="25" textAnchor="middle" fontFamily="Georgia, 'Times New Roman', serif" fontStyle="italic" fontSize="21" fill="var(--m-brand-ink)">{initial.toUpperCase()}</text>
    </svg>
  );
}

/* A person's face: a neutral disc, the same for the same name. */
const FACES = ["var(--m-face-1)", "var(--m-face-2)", "var(--m-face-3)"];
export function PersonFace({ name, size = 36, tone }: { name: string; size?: number; tone?: number }) {
  let h = 0;
  for (const c of name) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return (
    <span
      aria-hidden
      data-avatar="person"
      data-initial={name.replace(/^@/, "").charAt(0).toUpperCase()}
      className="inline-grid shrink-0 place-items-center rounded-full font-medium not-italic leading-none text-ink before:content-[attr(data-initial)]"
      style={{ width: size, height: size, fontSize: Math.round(size * 0.44), background: FACES[(tone ?? h) % FACES.length] }}
    />
  );
}

/* The strip each Media page opens with: its title and action, with room around them. */
export const PAGE_HEAD = "px-10 pb-3 pt-8";

/* The post editor's look, shared by every Media screen: a soft raised card, generous round buttons and one green
   main action. */
/* One edge per thing: a card's edge is its shadow's hairline ring, never a border as well. */
export const CARD = "rounded-[var(--m-r-lg)] bg-[var(--card)] shadow-[var(--m-shadow)]";

/* A brand card's background: the brand's photo under a soft scrim, so the
   card's own words stay readable on top. Without a photo, the brand colour.
   The backdrop clips itself, so the card around it can grow with its words. */
export function brandCardStyle(photo?: { url: string }) {
  return photo ? { color: "#fff" } : { background: "var(--m-brand)", color: "var(--m-brand-ink)" };
}
export function PhotoBackdrop({ photo }: { photo?: { url: string; alt: string } }) {
  if (!photo) return null;
  return (
    <span className="absolute inset-0 overflow-hidden rounded-[inherit]">
      <img src={photo.url} alt={photo.alt} className="absolute inset-0 size-full object-cover" />
      <span aria-hidden className="absolute inset-0 bg-[linear-gradient(to_top,rgb(0_0_0/72%),rgb(0_0_0/18%)_60%,rgb(0_0_0/38%))]" />
    </span>
  );
}
/* A section or screen with nothing in it. */
export const EMPTY = `${CARD} px-6 py-5 text-sm text-ink-2`;

/* Every button is 36px high on a 12px corner; a disabled one fades to 45%. */
const BUTTON = "inline-flex h-[var(--m-h)] items-center justify-center gap-2 whitespace-nowrap rounded-[var(--m-r-sm)] text-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-branch disabled:cursor-not-allowed disabled:opacity-45";
/* `mainTone` is the main action's look for a screen that sets its own padding. */
export const mainTone = `${BUTTON} bg-pass font-semibold text-[var(--on-fawn)] enabled:hover:brightness-[1.06] disabled:bg-surface-2 disabled:text-ink-3 disabled:opacity-100`;
export const main = `${mainTone} px-4`;
/* A secondary button is a soft fill, not an outline: the card it sits on already has an edge. */
export const button = `${BUTTON} bg-surface-2 px-3.5 font-medium text-ink enabled:hover:bg-[var(--m-press)]`;
export const quiet = `${BUTTON} px-3 text-ink-2 enabled:hover:bg-[var(--m-hover)] enabled:hover:text-ink`;

/* A switch between a few views, as the editor's network tabs: a 16px track, 4px in, holding 12px segments. */
export const SEGMENTS = "inline-flex items-center gap-0.5 rounded-[var(--m-r-md)] bg-surface-2 p-1 text-[13px]";
export const segment = (on: boolean) =>
  `inline-flex h-[var(--m-h-sm)] items-center gap-1.5 whitespace-nowrap rounded-[var(--m-r-sm)] px-3 focus-visible:outline-2 focus-visible:outline-branch ${on ? "bg-[var(--m-selected)] text-ink shadow-[var(--m-shadow-thumb)]" : "text-ink-2 hover:text-ink"}`;

export function MediaCard({ as: Tag = "div", className = "", ...props }: HTMLAttributes<HTMLElement> & {
  as?: "div" | "section" | "aside" | "article";
}) {
  return <Tag className={`${CARD} ${className}`} {...props} />;
}

/* A section heading with its count: "Posts 5". */
export function SectionHead({ children, count }: { children: ReactNode; count?: number }) {
  return (
    <h2 className="flex items-baseline gap-2 text-[15px] font-semibold text-ink">
      {children}
      {count !== undefined && <span className="rounded-full bg-surface-2 px-2 py-px text-xs font-medium text-ink-2">{count}</span>}
    </h2>
  );
}
