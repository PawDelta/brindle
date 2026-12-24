import { Icon, type Props } from "../icons";

/* The few line icons these views add to Media's set (../icons.tsx), drawn the same way. */

export const SpeechIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M5 5h14a1.5 1.5 0 0 1 1.5 1.5v8A1.5 1.5 0 0 1 19 16h-7l-4.5 3.5V16H5a1.5 1.5 0 0 1-1.5-1.5v-8A1.5 1.5 0 0 1 5 5z" />
  </Icon>
);
export const RepostIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M4 11V9.5A2.5 2.5 0 0 1 6.5 7H18M15 4l3 3-3 3M20 13v1.5a2.5 2.5 0 0 1-2.5 2.5H6M9 14l-3 3 3 3" />
  </Icon>
);
export const HeartIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M12 20s-7.5-4.5-7.5-10A4.2 4.2 0 0 1 12 7.6 4.2 4.2 0 0 1 19.5 10c0 5.5-7.5 10-7.5 10z" />
  </Icon>
);
export const FollowsIcon = (p: Props) => (
  <Icon {...p}>
    <circle cx="9" cy="8.5" r="3.3" />
    <path d="M2.8 19.5c.4-3.3 2.8-5.3 6.2-5.3 1.2 0 2.200.2 3 .6M15 17l2 2 4-4.500" />
  </Icon>
);
export const BookIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M12 6.5C10.5 5.3 8 4.8 4 5v13c4-.2 6.500.3 8 1.500 1.500-1.200 4-1.700 8-1.500V5c-4-.2-6.500.3-8 1.500zM12 6.500v13" />
  </Icon>
);
export const SparkleIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M10 5l1.800 4.200L16 11l-4.200 1.800L10 17l-1.800-4.200L4 11l4.200-1.800zM17.500 3.500l.8 1.700 1.700.8-1.700.8-.8 1.700-.8-1.700-1.700-.8 1.700-.8z" />
  </Icon>
);
export const HandIcon = (p: Props) => (
  <Icon {...p}>
    <path d="M8 12V6.500a1.500 1.500 0 0 1 3 0V11M11 10.500v-5a1.500 1.500 0 0 1 3 0V11M14 10.500V7a1.500 1.500 0 0 1 3 0v6.500c0 4-2.200 6.500-5.500 6.500S6 17.500 6 14.500L5 12.500a1.400 1.400 0 0 1 2.300-1.500z" />
  </Icon>
);
