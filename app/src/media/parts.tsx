import type { InputHTMLAttributes, ReactNode } from "react";
import type { Platform, PostSlot } from "./types";
import { PLATFORM_NAMES } from "./types";
import facebook from "./connect/brand/facebook.png";
import instagram from "./connect/brand/instagram.png";
import linkedin from "./connect/brand/linkedin.png";
import tiktok from "./connect/brand/tiktok-button-black.svg?raw";
import youtube from "./connect/brand/youtube.svg";

/* Small pieces the three Media views share. */

export function SourceAddressInput(props: Pick<InputHTMLAttributes<HTMLInputElement>,
  "value" | "onChange" | "autoFocus" | "disabled" | "aria-describedby">) {
  return <input {...props} aria-label="Feed or website address" placeholder="Feed or website address"
    className="min-h-[38px] w-full rounded-xl border border-line-strong bg-transparent px-3 py-2 text-sm leading-5 text-ink placeholder:text-ink-3 focus:border-ink-3 focus:outline-none" />;
}

/* Each network's rules allow its logo only as supplied, so these are never tinted with the ink colours. LinkedIn,
   Facebook, Instagram and YouTube are their own files. X, TikTok and Bluesky are pure black or white (--m-mark):
   Bluesky asks for that beside other networks' icons. The X and Bluesky paths are simple-icons' (CC0,
   https://simpleicons.org); TikTok's is the glyph in its supplied button. */
export const X_PATH = "M14.234 10.162 22.977 0h-2.072l-7.591 8.824L7.251 0H.258l9.168 13.343L.258 24H2.33l8.016-9.318L16.749 24h6.993zm-2.837 3.299-.929-1.329L3.076 1.56h3.182l5.965 8.532.929 1.329 7.754 11.09h-3.182z";
const BLUESKY_PATH = "M5.202 2.857C7.954 4.922 10.913 9.11 12 11.358c1.087-2.247 4.046-6.436 6.798-8.501C20.783 1.366 24 .213 24 3.883c0 .732-.42 6.156-.667 7.037-.856 3.061-3.978 3.842-6.755 3.37 4.854.826 6.089 3.562 3.422 6.299-5.065 5.196-7.28-1.304-7.847-2.97-.104-.305-.152-.448-.153-.327 0-.121-.05.022-.153.327-.568 1.666-2.782 8.166-7.847 2.97-2.667-2.737-1.432-5.473 3.422-6.3-2.777.473-5.899-.308-6.755-3.369C.42 10.04 0 4.615 0 3.883c0-3.67 3.217-2.517 5.202-1.026";

const TIKTOK_PATH = tiktok.match(/<path fill-rule="evenodd" clip-rule="evenodd" d="([^"]+)"/)![1];
// The letters in LinkedIn's file are see-through. White behind them, inside the tile, keeps them white in dark.
const LINKEDIN_LETTERS = "linear-gradient(#fff, #fff) 25% 50% / 68% 68% no-repeat";
const LOGO_FILES: Partial<Record<Platform, string>> = { linkedin, facebook, instagram, youtube };

/* An email goes out through the customer's own email tool, not a network, but it sits in the same slots. */
export type MarkKind = Platform | "email";
export const PREVIEWED = "Previewed";

export function PlatformMark({ platform, size = 16 }: { platform: MarkKind; size?: number }) {
  if (platform === "email") {
    return (
      <svg role="img" aria-label="Email" data-platform="email" width={size} height={size} viewBox="0 0 24 24" className="shrink-0 text-ink-2">
        <g fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
          <rect x="3" y="5.500" width="18" height="13" rx="2.500" />
          <path d="m3.500 7.500 8.500 6.500 8.500-6.500" />
        </g>
      </svg>
    );
  }
  const file = LOGO_FILES[platform];
  if (file) {
    return <img src={file} alt={PLATFORM_NAMES[platform]} data-platform={platform} width={size} height={size} className="shrink-0 object-contain"
      style={{ width: size, height: size, background: platform === "linkedin" ? LINKEDIN_LETTERS : undefined }} />;
  }
  return (
    <svg role="img" aria-label={PLATFORM_NAMES[platform]} data-platform={platform} width={size} height={size}
      viewBox={platform === "tiktok" ? "14.16 10.92 20 20" : "0 0 24 24"} fill="var(--m-mark)" className="shrink-0">
      {platform === "x" && <path d={X_PATH} />}
      {platform === "bluesky" && <path d={BLUESKY_PATH} />}
      {platform === "tiktok" && <path fillRule="evenodd" clipRule="evenodd" d={TIKTOK_PATH} />}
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

/* A card is for a real object (a post preview, a dialog, a popover, a detail panel), never for a list or a
   section. One edge per thing: its edge is its shadow's hairline ring, never a border as well. */
export const CARD = "rounded-[var(--m-r-lg)] bg-[var(--card)] shadow-[var(--m-shadow)]";
/* A list is hairline rows on the canvas: one line above each row and none below the last. A row is square and
   its words start on the same edge as the heading over it. Its hover or selected fill runs 12px past the
   words on each side (--m-bleed-*), so the fill has room without pushing the row in. */
export const LIST = "divide-y divide-line border-t border-line";
export const ROW_PAD = "py-3";
export const rowTone = (selected: boolean) => selected
  ? "bg-[var(--m-selected-row)] shadow-[var(--m-bleed-selected)]"
  : "hover:bg-[var(--m-hover)] hover:shadow-[var(--m-bleed-hover)]";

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
/* A section or screen with nothing in it: one line where its rows would be, under the list's own hairline. */
export const EMPTY = "border-t border-line py-4 text-sm leading-5 text-ink-2";

/* Buttons are the app's own (components/ui.ts, styles.css .btn): 28px high on a 4px corner in 13px medium, and a
   disabled one fades to 45%. `main` is the one main action a screen has, pass text on a 12% pass wash with a 40%
   pass hairline and never a solid fill; `button` is a hairline on no fill; `quiet` is text only; `danger` is
   main's shape in fail, for what can't be undone. `mainTone` is `main` for a screen that sets its own padding. */
export { button, danger, main, mainTone, quiet } from "../components/ui";

/* A switch between a few views, as the editor's network tabs: no track, the chosen one a faint fill. */
export const SEGMENTS = "inline-flex items-center gap-0.5 text-[13px]";
export const segment = (on: boolean) =>
  `inline-flex h-[var(--m-h)] items-center gap-1.5 whitespace-nowrap rounded-[var(--m-r-sm)] px-2.5 font-medium focus-visible:outline-2 focus-visible:outline-branch ${on ? "bg-[var(--m-selected)] text-ink" : "text-ink-2 hover:bg-[var(--m-hover)] hover:text-ink"}`;

/* A section heading is a quiet label over its rows, with its count in plain figures: "Posts 5". An empty
   section shows no count. */
export function SectionHead({ children, count }: { children: ReactNode; count?: number }) {
  return (
    <h2 className="flex items-baseline gap-2 text-[13px] font-semibold leading-5 text-ink-3">
      {children}
      {!!count && <span className="font-normal tabular-nums">{count}</span>}
    </h2>
  );
}

/* A state: a dot in its tone beside plain text, never a pill or a chip. */
export function Status({ tone = "bg-ink-3", children, className = "" }: { tone?: string; children: ReactNode; className?: string }) {
  return (
    <span className={`inline-flex items-center gap-1.5 whitespace-nowrap text-[13px] text-ink-2 ${className}`}>
      <span aria-hidden className={`size-1.5 shrink-0 rounded-full ${tone}`} />
      {children}
    </span>
  );
}
