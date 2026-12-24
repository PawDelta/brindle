import type { ReactNode } from "react";

/* The few line icons the Launches and Results views add to Media's set (../icons): 24-unit, a 1.6 stroke in
   currentColor, decorative (a label always sits beside). */

type Props = { size?: number; className?: string };

function Icon({ size = 16, className, children }: Props & { children: ReactNode }) {
  return (
    <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" className={`shrink-0 ${className ?? ""}`}>
      {children}
    </svg>
  );
}

export const LockIcon = (p: Props) => (
  <Icon {...p}>
    <rect x="5" y="10.5" width="14" height="9.5" rx="2" />
    <path d="M8 10.5V8a4 4 0 0 1 8 0v2.5" />
  </Icon>
);
export const PinIcon = (p: Props) => (
  <Icon {...p}>
    <path d="m14.5 4 5.5 5.5-2 .8-3 3 .4 3.7-1.3 1.3-3.2-3.2L5 20.5l-.5-.5 5.4-5.4-3.2-3.2 1.3-1.3 3.7.4 3-3z" />
  </Icon>
);
export const RefreshIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M19.5 12a7.5 7.5 0 0 1-13 5.1M4.5 12a7.5 7.5 0 0 1 13-5.1" />
    <path d="M17.5 3.5v4h-4M6.5 20.5v-4h4" />
  </Icon>
);
export const ExternalIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M13 4.5h6.5V11M19.5 4.5 11 13" />
    <path d="M17 14v4a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 5 18V9a1.5 1.5 0 0 1 1.5-1.5H10" />
  </Icon>
);
export const CommentGlyph = (p: Props) => (
  <Icon {...p}>
    <path d="M4.5 5.5h15a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H11l-4.5 3.5v-3.5h-2a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1z" transform="translate(-.5 -.5)" />
  </Icon>
);
export const RepostGlyph = (p: Props) => (
  <Icon {...p}>
    <path d="M4 11V9a2 2 0 0 1 2-2h12M15 4l3 3-3 3" />
    <path d="M20 13v2a2 2 0 0 1-2 2H6m3 3-3-3 3-3" />
  </Icon>
);
export const HeartGlyph = (p: Props) => (
  <Icon {...p}>
    <path d="M12 20s-7.5-4.6-7.5-10.2A4.3 4.3 0 0 1 12 7.2a4.3 4.3 0 0 1 7.5 2.6C19.5 15.4 12 20 12 20z" />
  </Icon>
);
export const BookmarkGlyph = (p: Props) => (
  <Icon {...p}>
    <path d="M6.5 4h11v16.5L12 16.5l-5.5 4z" />
  </Icon>
);
export const ShareGlyph = (p: Props) => (
  <Icon {...p}>
    <path d="M12 15V4M8 7.5 12 4l4 3.5" />
    <path d="M5 12v6.5A1.5 1.5 0 0 0 6.5 20h11a1.5 1.5 0 0 0 1.5-1.5V12" />
  </Icon>
);

/* Navigation: a launch, and the results. */
export const LaunchNavIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M12 3.5c3.3 2 5 5.2 5 8.5l-2 3.5H9L7 12c0-3.3 1.7-6.5 5-8.5z" />
    <circle cx="12" cy="10" r="1.5" />
    <path d="M9 15.5 7 19l3-1M15 15.5l2 3.5-3-1M12 18v2.5" />
  </Icon>
);
export const ResultsNavIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4 19.5h16" />
    <path d="M6 16l4-5 3 3 5-7" />
    <path d="M15 7h3.5v3.5" />
  </Icon>
);
