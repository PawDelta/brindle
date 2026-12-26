/* The app's shared looks, one class string each, so every screen's buttons,
   fields, cards and headings match (styles.css carries the tokens). A screen
   adds its own layout classes beside these; it doesn't restate them. */

/* Buttons, the Tinted scheme (styles.css .btn): every role shares one base
   in Geist Sans 13px with its hover, pressed, focus and disabled states. A
   slow action wraps it in LoadingButton.tsx. */
/* A secondary action: a hairline on no fill. */
export const button = "btn btn-secondary";
/* The one main action on a screen (Allow, Update brindle, Continue): pass
   text on a 12% pass wash and a 40% pass hairline. Green is kept for it,
   status dots and ticks; one per screen, every other action is a plain
   button. mainTone is the same, for a screen that sets its own padding. */
export const mainTone = "btn btn-primary";
export const main = mainTone;
/* Something that can't be undone (Remove, Rewind): primary's shape in fail. */
export const danger = "btn btn-destructive";
/* A small, quiet action in a row (Open, Dismiss, Cancel): text only. */
export const quiet = "btn btn-quiet";
/* An underlined field with a stronger line on focus. */
export const field =
  "rounded-none border-0 border-b border-line-strong bg-transparent px-s1 py-1 text-sm text-ink placeholder:text-ink-3 focus:border-ink-2 focus:outline-none";
/* A boxed field, "soft filled" (the Agents page's form): no line at rest, a
   fill a step off the page that darkens a touch on hover; while typing, a
   stronger hairline and a soft ring. Only on the plain page ground. */
export const softField =
  "min-h-[38px] w-full rounded-[8px] border border-transparent bg-surface-2 px-3 py-2 text-sm leading-5 text-ink placeholder:text-ink-3 hover:bg-[color-mix(in_srgb,var(--surface-2)_95%,var(--ink))] focus:border-ink-2 focus:bg-surface-2 focus:shadow-[0_0_0_3px_var(--here)] focus:outline-none";
/* Its checkbox: the box drawn beside a visually hidden `peer` checkbox
   (`<input type="checkbox" className="peer sr-only" /><span className={softCheck}>✓</span>`):
   a soft square with a tick on the selection tint. */
export const softCheck =
  "inline-flex size-3.5 shrink-0 items-center justify-center rounded-[3px] bg-[color-mix(in_srgb,var(--surface-2)_86%,var(--ink))] text-[10px] leading-none text-transparent peer-checked:bg-here peer-checked:text-ink peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-ink-2";
/* A section starts with a divider and whitespace. */
export const card = "border-t border-line";
/* Something that floats over the page (a menu, a popover, a sticky bar)
   still needs its edge. */
export const panel = "rounded-lg border border-line-strong bg-surface";
/* A notice strip inside a screen: an error, or a warning. */
export const alert = "rounded-md bg-sap-soft px-s2 py-s1 text-sm text-sap";
export const notice = "rounded-md bg-here-block px-s2 py-s1 text-sm text-ink";
/* A screen's title, its one-line lede, and a section heading. */
export const title = "text-[22px] font-semibold tracking-[-0.015em]";
export const lede = "text-sm text-ink-2";
export const h2 = "text-[15px] font-semibold";
export const label = "text-xs font-medium uppercase tracking-wider text-ink-3";
/* A tool in the sidebar's foot (Terminal, Settings): a 28px icon with no edge, named in its tooltip, on a soft ground under the pointer. */
export const FOOT_TOOL = "inline-flex size-7 flex-none items-center justify-center rounded-md text-ink-2 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink disabled:opacity-50";
/* Shared tooltip styling. Each trigger controls placement and visibility. */
export const TIP = "absolute z-20 w-max max-w-[260px] whitespace-normal rounded-md border border-line-strong bg-surface px-2.5 font-sans text-[12px] leading-[1.6] text-ink shadow-lg";
/* Code and identifiers in running text. */
export const mono = "font-mono text-[13px]";
/* A small status pill: its tone in the text beside a dot in that tone,
   no box (styles.css draws the dot unless the pill carries its own). A chip
   is the same type for a pill that draws its own border (a choice that can
   be picked). */
export const chip = "inline-flex items-center rounded-sm px-2 py-px text-xs font-medium";
export const pill = "pill inline-flex items-center gap-1.5 text-xs font-medium";
