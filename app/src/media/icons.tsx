import type { ReactNode } from "react";

/* The line icons Media's screens draw, as the mockups do: 24-unit, a 1.6 stroke in currentColor. They sit here
   rather than in components/icons so the shared set stays the app's own. Decorative: a label always sits beside. */

export type Props = { size?: number; className?: string };

export function Icon({ size = 16, className, children, fill = "none", stroke = "currentColor" }: Props & { children: ReactNode; fill?: string; stroke?: string }) {
  return (
    <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill={fill} stroke={stroke} strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" className={`shrink-0 ${className ?? ""}`}>
      {children}
    </svg>
  );
}

/* Navigation. */
export const TodayNavIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M3 13h5l1.5 3h5L16 13h5" />
    <path d="M5.5 5h13L21 13v6H3v-6z" />
  </Icon>
);
export const CalendarIcon = (p: Props) => (
  <Icon {...p}>
    <rect x="3.5" y="5" width="17" height="15.5" rx="2" />
    <path d="M3.5 10h17M8 3v4M16 3v4M7.5 14h.01M12 14h.01M16.5 14h.01M7.5 17.5h.01M12 17.5h.01" />
  </Icon>
);
export const PenIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4 20l1-4L16.5 4.5a2.1 2.1 0 0 1 3 3L8 19z" />
    <path d="M14.5 6.5l3 3" />
  </Icon>
);
export const RepliesIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4 4.5h11a1.5 1.5 0 0 1 1.5 1.5v6A1.5 1.5 0 0 1 15 13.5H9L5.5 16.5v-3H4A1.5 1.5 0 0 1 2.5 12V6A1.5 1.5 0 0 1 4 4.5z" />
    <path d="M19.5 9.5H21a1.5 1.5 0 0 1 1.5 1.5v6a1.5 1.5 0 0 1-1.5 1.5h-1.5v3L16 18.5h-5" />
  </Icon>
);
export const LayersIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M12 3l9 4.5-9 4.5-9-4.5z" />
    <path d="M3 12l9 4.5 9-4.5M3 16.5l9 4.5 9-4.5" />
  </Icon>
);
export const AtIcon = (p: Props) => (
  <Icon {...p}>
    <circle cx="12" cy="12" r="3.5" />
    <path d="M15.5 8.5v5a2.5 2.5 0 0 0 5 0V12a8.5 8.5 0 1 0-3.4 6.8" />
  </Icon>
);
export const SparkleIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M10 4.5 11.8 9.2 16.5 11 11.8 12.8 10 17.5 8.2 12.8 3.5 11 8.2 9.2zM18 3.5v4M16 5.5h4M18 15v4M16 17h4" />
  </Icon>
);
export const SettingsIcon =(p: Props) => (
  <Icon {...p}>
    <path d="M4 7h9M18 7h2M4 17h2M11 17h9" />
    <circle cx="15.5" cy="7" r="2.3" />
    <circle cx="8.5" cy="17" r="2.3" />
  </Icon>
);
export const SearchGlyph = (p: Props) => (
  <Icon {...p}>
    <circle cx="11" cy="11" r="6.5" />
    <path d="m20 20-4.2-4.2" />
  </Icon>
);
export const ChevronsUpDownIcon = (p: Props) => (
  <Icon {...p}>
    <path d="m8 9 4-4 4 4M8 15l4 4 4-4" />
  </Icon>
);

/* A post's shape. */
export const ImageIcon = (p: Props) => (
  <Icon {...p}>
    <rect x="3.5" y="4.5" width="17" height="15" rx="2" />
    <circle cx="9" cy="10" r="1.6" />
    <path d="m4 18 5-5 3.5 3.5L15 14l5 5" />
  </Icon>
);
export const ThreadIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4 5.5h2M4 12h2M4 18.5h2" />
    <path d="M10 5.5h10M10 12h10M10 18.5h6" />
    <path d="M5 8v2.5M5 14.5V16" />
  </Icon>
);
export const TextIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4 6h16M4 12h16M4 18h9" />
  </Icon>
);
export const LinkGlyph = (p: Props) => (
  <Icon {...p}>
    <path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1" />
    <path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1" />
  </Icon>
);

/* Day and night. */
export const MoonIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a6.8 6.8 0 0 0 10.5 10.5z" />
  </Icon>
);
export const TickCircleIcon = (p: Props) => (
  <Icon {...p}>
    <path d="m8 12.5 2.8 2.8L16.5 9.5" />
  </Icon>
);
export const ReturnIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M19 6v6a2 2 0 0 1-2 2H6" />
    <path d="m9.5 10.5-3.5 3.5 3.5 3.5" />
  </Icon>
);
export const ArrowUpRightIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M7 17 17 7M8.5 7H17v8.5" />
  </Icon>
);

/* The review. */
export const ScissorsIcon = (p: Props) => (
  <Icon {...p}>
    <circle cx="6" cy="6.5" r="2.5" />
    <circle cx="6" cy="17.5" r="2.5" />
    <path d="M8 8 20 18.5M8 16 20 5.5" />
  </Icon>
);
export const UndoIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M9 14 4.5 9.5 9 5" />
    <path d="M4.5 9.5H14a5.5 5.5 0 0 1 0 11h-3" />
  </Icon>
);
export const CopyIcon = (p: Props) => (
  <Icon {...p}>
    <rect x="8.5" y="8.5" width="11.5" height="11.5" rx="2" />
    <path d="M15.5 8.5V6A2 2 0 0 0 13.5 4H6A2 2 0 0 0 4 6v7.5a2 2 0 0 0 2 2h2.5" />
  </Icon>
);
export const TagIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M3.5 12.5V4.5a1 1 0 0 1 1-1h8l8 8a1.5 1.5 0 0 1 0 2.1l-5.9 5.9a1.5 1.5 0 0 1-2.1 0z" />
    <circle cx="8" cy="8" r="1.3" />
  </Icon>
);

/* Sources. */
export const GlobeIcon = (p: Props) => (
  <Icon {...p}>
    <circle cx="12" cy="12" r="9" />
    <path d="M3 12h18M12 3c2.6 2.6 3.8 5.6 3.8 9s-1.2 6.4-3.8 9c-2.6-2.6-3.8-5.6-3.8-9S9.4 5.6 12 3z" />
  </Icon>
);
export const RssIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M5 11a8 8 0 0 1 8 8M5 5a14 14 0 0 1 14 14" />
    <circle cx="6" cy="18" r="1.2" />
  </Icon>
);
export const MailIcon = (p: Props) => (
  <Icon {...p}>
    <rect x="3" y="5.5" width="18" height="13" rx="2" />
    <path d="m3.5 7.5 8.5 6.5 8.5-6.5" />
  </Icon>
);
export const UploadIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M12 16V4M7.5 8.5 12 4l4.5 4.5" />
    <path d="M4 14v4.5A1.5 1.5 0 0 0 5.5 20h13a1.5 1.5 0 0 0 1.5-1.5V14" />
  </Icon>
);
/* GitHub's and Notion's marks: solid, drawn in the ink colour like the platform marks. */
export function GithubMark({ size = 16, className }: Props) {
  return (
    <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="currentColor" className={`shrink-0 ${className ?? ""}`}>
      <path d="M12 .5a11.5 11.5 0 0 0-3.64 22.41c.58.1.79-.25.79-.56v-2c-3.2.7-3.88-1.37-3.88-1.37-.52-1.33-1.28-1.69-1.28-1.69-1.04-.71.08-.7.08-.7 1.15.08 1.76 1.18 1.76 1.18 1.03 1.76 2.69 1.25 3.35.96.1-.74.4-1.25.73-1.54-2.55-.29-5.24-1.28-5.24-5.69 0-1.26.45-2.28 1.18-3.09-.12-.29-.51-1.46.11-3.05 0 0 .97-.31 3.17 1.18a11 11 0 0 1 5.78 0c2.2-1.49 3.17-1.18 3.17-1.18.62 1.59.23 2.76.11 3.05.74.81 1.18 1.83 1.18 3.09 0 4.42-2.69 5.39-5.26 5.68.41.36.78 1.06.78 2.14v3.17c0 .31.21.67.8.56A11.5 11.5 0 0 0 12 .5z" />
    </svg>
  );
}
export function NotionMark({ size = 16, className }: Props) {
  return (
    <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round" className={`shrink-0 ${className ?? ""}`}>
      <path d="M5.5 3.5h10.8l3.2 2.8v13.2a1 1 0 0 1-1 1H5.5a1 1 0 0 1-1-1v-15a1 1 0 0 1 1-1z" />
      <path d="M8.5 16.5v-9l7 9v-9" />
    </svg>
  );
}

/* Accounts. */
export const PeopleIcon = (p: Props) => (
  <Icon {...p}>
    <circle cx="9" cy="8.5" r="3.3" />
    <path d="M2.8 19.5c.4-3.3 2.8-5.3 6.2-5.3s5.8 2 6.2 5.3" />
    <path d="M16 5.5a3.1 3.1 0 0 1 0 6M17.5 14.4c2.2.5 3.5 2.3 3.8 5" />
  </Icon>
);
export const FilterIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4 7h16M7 12h10M10 17h4" />
  </Icon>
);
export const MoreIcon = (p: Props) => (
  <Icon {...p} fill="currentColor">
    <circle cx="5.5" cy="12" r="1.3" />
    <circle cx="12" cy="12" r="1.3" />
    <circle cx="18.5" cy="12" r="1.3" />
  </Icon>
);
export const PostIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M11 4.5H6A2.5 2.5 0 0 0 3.5 7v11A2.5 2.5 0 0 0 6 20.5h11a2.5 2.5 0 0 0 2.5-2.5v-5" />
    <path d="M17.5 3.5a2 2 0 0 1 3 3L12 15l-4 1 1-4z" />
  </Icon>
);
export const ReplyIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M9.5 6 4 11.5 9.5 17M4.5 11.5h9a6 6 0 0 1 6 6V19" />
  </Icon>
);
export const MessageIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4.5 4.5h15A1.5 1.5 0 0 1 21 6v10a1.5 1.5 0 0 1-1.5 1.5H10L5.5 21v-3.5h-1A1.5 1.5 0 0 1 3 16V6a1.5 1.5 0 0 1 1.5-1.5z" />
  </Icon>
);
export const ListeningIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M8 9.5a4 4 0 1 1 7.4 2.1c-.9 1.4-2.4 2.1-2.4 4a2.8 2.8 0 0 1-5.4.7" />
    <path d="M11.5 9.5a1 1 0 1 1 2 0" />
  </Icon>
);
export const StatsIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M5 20V10M12 20V4M19 20v-7" />
  </Icon>
);
export const DialIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4.5 18a7.5 7.5 0 1 1 15 0" />
    <path d="M12 18l3.5-5" />
  </Icon>
);
export const VoiceIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4 10v4M8 7v10M12 4v16M16 8v8M20 11v2" />
  </Icon>
);
