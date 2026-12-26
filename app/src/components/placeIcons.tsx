/* The sidebar's own icons, one set: the rail's four places, and at the smaller sizes the foot's
   tools, New session's plus, the paused bell and a private session's lock. The line keeps its
   weight at any size (2px, or 1.5px small), so they sit together. Decorative unless `label`. */

import type { ReactNode } from "react";

interface Props { size?: number; className?: string; label?: string }

function Glyph({ size = 24, line = 2, className = "", label, children }: Props & { line?: number; children: ReactNode }) {
  return (
    <svg {...(label ? { role: "img", "aria-label": label } : { "aria-hidden": true })} width={size} height={size} viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth={line} strokeLinecap="round" strokeLinejoin="round" className={`shrink-0 *:[vector-effect:non-scaling-stroke] ${className}`}>
      {children}
    </svg>
  );
}

export const InboxPlaceIcon = (p: Props) => (
  <Glyph {...p}>
    <rect x="3" y="4" width="18" height="16" rx="3.5" />
    <path d="M3 13h5a1 1 0 0 1 1 1 2 2 0 0 0 2 2h2a2 2 0 0 0 2-2 1 1 0 0 1 1-1h5" />
  </Glyph>
);

export const ChatPlaceIcon = (p: Props) => (
  <Glyph {...p}>
    <path d="M7 4h10a4 4 0 0 1 4 4v5a4 4 0 0 1-4 4h-5l-4 3.5V17H7a4 4 0 0 1-4-4V8a4 4 0 0 1 4-4z" />
  </Glyph>
);

/* A session and the agents under it. */
export const SessionsPlaceIcon = (p: Props) => (
  <Glyph {...p}>
    <rect x="3" y="3" width="8" height="6" rx="2" />
    <path d="M7 9v7a2.5 2.5 0 0 0 2.5 2.5h2M7 12.5h4.5M15.5 12.5H21M15.5 18.5H21" />
  </Glyph>
);

export const LibraryPlaceIcon = (p: Props) => (
  <Glyph {...p}>
    <rect x="3" y="4" width="9" height="16" rx="1.5" />
    <path d="M7.5 4v16" />
    <rect x="16.75" y="6" width="4.25" height="14" rx="1.25" transform="rotate(-9 16.75 20)" />
  </Glyph>
);

export const TerminalToolIcon = (p: Props) => (
  <Glyph size={18} line={1.5} {...p}>
    <rect x="3" y="4.5" width="18" height="15" rx="3.5" />
    <path d="m7.5 9.5 3 2.5-3 2.5M13.5 14.5h3" />
  </Glyph>
);

/* Eight teeth, 9.3 at their tips and 6.9 between them. */
const GEAR = Array.from({ length: 8 }, (_, i) => (i * Math.PI) / 4)
  .flatMap((a) => [[6.9, a - 0.3], [9.3, a - 0.17], [9.3, a + 0.17], [6.9, a + 0.3]])
  .map(([r, a]) => `${(12 + r * Math.sin(a)).toFixed(2)} ${(12 - r * Math.cos(a)).toFixed(2)}`)
  .join("L");

export const SettingsToolIcon = (p: Props) => (
  <Glyph size={18} line={1.5} {...p}>
    <path d={`M${GEAR}z`} />
    <circle cx="12" cy="12" r="2.6" />
  </Glyph>
);

export const NewSessionIcon = (p: Props) => (
  <Glyph size={14} line={1.5} {...p}>
    <path d="M12 5v14M5 12h14" />
  </Glyph>
);

export const PausedBellIcon = (p: Props) => (
  <Glyph size={16} line={1.5} {...p}>
    <path d="M6.5 17v-6a5.5 5.5 0 0 1 11 0v6l1.5 1.5h-14zM10 21.2h4" />
    <path d="m4.4 3.6 16 16" className="stroke-canvas-2 stroke-[4px]" />
    <path d="m4 4 16 16" />
  </Glyph>
);

export const PrivateLockIcon = (p: Props) => (
  <Glyph size={14} line={1.5} {...p}>
    <rect x="5" y="10.5" width="14" height="10.5" rx="2.5" />
    <path d="M8 10.5V8a4 4 0 0 1 8 0v2.5" />
  </Glyph>
);
