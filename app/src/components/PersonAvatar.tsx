/* One avatar for a person, a supervisor, an outside agent, a Slack user or brindle itself, and the one
   place the app turns a name into initials and a colour (Team chat card c1; docs/design/team-chat/spec.md,
   sections 2 and 5.8). The plan cards, the share panel, the Library's faces, review policies and the
   account button take their initials from here. */

import { useState, type CSSProperties, type ReactElement } from "react";
import { BrindleAvatar } from "./BrindleAvatar";
import { useTeamPhoto } from "./ProfilePhoto/team";

export interface PersonAvatarProps {
  name: string;
  sub?: string;
  size?: "sm" | "md";
  kind?: "person" | "supervisor" | "agent" | "slack" | "brindle";
  /* Team chat's look: a neutral circle with the initials in ink, 28px in a message and 20px in a list.
     The signed-in person (`you`) is green, a supervisor has a tinted square, and an outside agent is hollow and dashed. */
  quiet?: boolean;
  you?: boolean;
  appearance?: { className: string; style?: CSSProperties; letters?: string };
  "data-av"?: string;
}

/* A name's initials: the first and last word's ("Maya Chen" → MC), one word's first letter.
   An email or @handle gives one character, and an id (digits, no @) gives "?". */
export function initials(who: string): string {
  const name = who.trim();
  if (name.startsWith("@")) return name.match(/[\p{L}\p{N}]/u)?.[0].toUpperCase() ?? "?";
  if (!name || (/\d/.test(name) && !name.includes("@"))) return "?";
  if (name.includes("@")) return /^\p{L}/u.test(name) ? name[0].toUpperCase() : "?";
  const words = name.split(/\s+/).filter(Boolean);
  return (words.length > 1 ? `${words[0][0]}${words.at(-1)![0]}` : words[0][0]).toUpperCase();
}

/* Two letters for an account id or address, where there is no name: the first of each of its first two
   parts ("u_maya.chen" → MC), else its first two letters. */
export function subInitials(sub: string): string {
  const name = sub.split("@")[0].replace(/^u_/, "");
  const parts = name.split(/[._\-\s]+/).filter(Boolean);
  return (parts.length > 1 ? parts[0][0] + parts[1][0] : name.slice(0, 2)).toUpperCase();
}

const TONES = ["--group-1", "--group-2", "--avatar-cream", "--avatar-taupe", "--group-8", "--group-6", "--group-5", "--group-9"];

/* Everyone keeps one colour, from their id (or name): the CSS variable to paint them in. */
export function personTone(key: string): string {
  return TONES[[...key].reduce((n, c) => (n * 31 + c.charCodeAt(0)) >>> 0, 7) % TONES.length];
}

/* People are round; a supervisor, an outside agent and brindle are square, as the Inbox draws them. */
export function PersonAvatar({ name, sub, size = "md", kind = "person", quiet = false, you = false, appearance, "data-av": variant }: PersonAvatarProps): ReactElement {
  const photo = useTeamPhoto(kind === "person" ? sub : undefined, kind === "person" && you);
  const [failed, setFailed] = useState<string>();
  const face = photo && photo !== failed
    ? <img src={photo} alt="" className="block size-full rounded-[inherit] object-cover" draggable={false} onError={() => setFailed(photo)} />
    : appearance?.letters ?? (name.trim() ? initials(name) : sub ? subInitials(sub) : "?");
  const box = size === "sm" ? "size-4 text-[7.5px]" : "size-6 text-[10px]";
  if (kind === "brindle") {
    return <span role="img" aria-label="brindle" title="brindle" data-avatar="brindle" className="inline-flex flex-none"><BrindleAvatar small={size === "sm"} quiet={quiet} /></span>;
  }
  if (appearance) return <span title={name || sub} data-avatar={kind} data-av={variant} className={appearance.className} style={appearance.style}>{face}</span>;
  const shape = kind === "person" || kind === "slack" ? "rounded-full" : "rounded-[5px]";
  if (quiet) {
    const tone = kind === "agent" ? "border border-dashed border-ink-3 font-mono font-medium text-ink-3"
      : kind === "supervisor" ? "bg-[color-mix(in_srgb,var(--avatar-taupe)_12%,transparent)] font-mono font-medium text-[color:var(--avatar-taupe)]"
      : you ? "bg-pass-soft font-semibold text-pass"
      : "bg-surface-2 font-semibold text-ink-2 shadow-[inset_0_0_0_1px_var(--line)]";
    return (
      <span aria-hidden="true" title={name || sub} data-avatar={kind} data-you={you || undefined}
        className={`inline-grid flex-none place-items-center overflow-hidden leading-none ${shape} ${tone} ${size === "sm" ? "size-5 text-[10px] tracking-tighter" : "size-7 text-[11px]"}`}>
        {face}
      </span>
    );
  }
  const fill = kind === "agent" ? "var(--ink-3)" : `var(${personTone(sub || name)})`;
  return (
    <span aria-hidden="true" title={name || sub} data-avatar={kind} style={{ backgroundColor: fill }}
      className={`inline-grid flex-none place-items-center overflow-hidden font-mono font-semibold leading-none text-canvas ${shape} ${box}`}>
      {face}
    </span>
  );
}
