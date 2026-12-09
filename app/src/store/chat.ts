/* The chat slice of the app's store (docs/design/team-chat/spec.md, section 5.7): card c1,
   with c2's read markers and counts. `AppState` gains `chat: ChatState` and `reduce` passes every
   action to `reduceChat` (c1's change to store.ts).

   The DTO interfaces below are the daemon's chat DTOs of section 5.6. Card c1 adds them to
   src/brindle/service/dto.py and regenerates app/src/api/schema.ts; these hand-written copies
   then give way to the generated types. */

import { NotBuilt } from "../chatStub";

// -- the daemon's chat DTOs (section 5.6) ----------------------------------------------------------

/** A member to add or a principal picked: a person, a team (r1) or a supervisor session (s1). */
export interface Who {
  kind: "person" | "team" | "session";
  id: string;
  session?: string;
}

/** Who wrote a message: server.md's `By`. */
export interface ChatBy {
  kind: "person" | "supervisor" | "agent" | "slack" | "brindle";
  sub: string;
  device?: string;
  session?: string;
  handle?: string;
  name?: string;
}

export interface ChatMeDTO {
  sub?: string;
  handle?: string;
  name?: string;
  notify?: "all" | "mentions" | "nothing";
  pause_until?: number | null;
  told_notify?: "always" | "asked";
}

export interface ChatConvLinkDTO {
  address: string;
  repo_root?: string;
}

export interface ChatConvDTO {
  conv: string;
  type?: string;
  visibility?: "open" | "private";
  name?: string;
  state?: "active" | "archived";
  head?: number;
  floor?: number;
  read_seq?: number;
  mentions?: number;
  muted?: boolean;
  joined_at?: number;
  ended_at?: number | null;
  links?: ChatConvLinkDTO[];
  slack?: boolean;
  unread?: boolean;
  behind?: boolean;
}

export interface ChatStateDTO {
  on: boolean;
  why_off?: string | null;
  link?: "live" | "connecting" | "offline";
  org?: string;
  me?: ChatMeDTO;
  settings?: Record<string, unknown>;
  conversations?: ChatConvDTO[];
}

export interface ChatFileDTO {
  file: string;
  name?: string;
  type?: string;
  size?: number;
  state?: "queued" | "sent" | "refused";
  masked?: boolean;
}

export interface ChatLibraryLinkDTO {
  doc: string;
  title?: string;
  kind?: string;
  stage?: string;
  access?: boolean;
}

export interface ChatMention {
  handle: string;
  sub: string;
  session?: string;
  tag?: string;
}

export interface ChatNotice {
  type: "not_member" | "owner_not_member";
  sub?: string;
  handle?: string;
  session?: string;
  owner?: { sub: string; handle: string };
  offer?: "add" | "add_owner";
  sees_history?: boolean;
}

export interface ChatPostDTO {
  id?: string;
  seq: number;
  root?: number | null;
  at?: number;
  by?: ChatBy;
  to?: { sub?: string; session?: string; here?: boolean }[];
  text?: string;
  kind?: string;
  mentions?: ChatMention[];
  session?: { tag?: string; goal?: string } | null;
  files?: ChatFileDTO[];
  library?: ChatLibraryLinkDTO[];
  replies?: number;
  last_reply_at?: number | null;
  edited_at?: number | null;
  deleted?: boolean;
  via?: string | null;
  request?: string | null;
  mine?: boolean;
  notices?: ChatNotice[];
}

export interface ChatPendingDTO {
  client_id: string;
  conv?: string;
  root?: number | null;
  text?: string;
  state?: "waiting" | "refused";
  code?: string | null;
  at?: number;
}

export interface ChatPageDTO {
  messages?: ChatPostDTO[];
  pending?: ChatPendingDTO[];
  more?: boolean;
  have?: number;
  head?: number;
  floor?: number;
}

export interface ChatSendDTO {
  text: string;
  client_id: string;
  root?: number | null;
  mentions?: ChatMention[];
  here?: boolean;
  files?: string[];
  library?: string | null;
  as_session?: string | null;
  kind?: "update" | "question" | "answer";
  expects_answer?: boolean;
}

export interface ChatPrincipalDTO {
  kind?: "person" | "team" | "session";
  sub?: string;
  handle?: string;
  name?: string;
  tag?: string;
  goal?: string;
  member?: boolean;
  owner?: string;
}

export type ChatMemberDTO = ChatPrincipalDTO;

export interface ChatHitDTO {
  conv?: string;
  seq?: number;
  root?: number | null;
  snippet?: string;
  at?: number;
  by?: ChatBy;
}

export interface ChatSessionDTO {
  root_id?: string;
  tag?: string;
  private?: boolean;
  conv?: string;
  state?: string;
  request?: string | null;
  preset?: string | null;
}

export interface ChatWorkRow {
  session?: string;
  tag?: string;
  goal?: string;
  state?: string;
  branch?: string;
  repo?: string;
  milestone?: string | null;
  blocked_on?: string | null;
  plan?: string | null;
  mine?: boolean;
  root_id?: string;
}

export interface ChatWorkDTO {
  people?: { sub: string; handle?: string; name?: string; sessions: ChatWorkRow[] }[];
  finished?: ChatWorkRow[];
}

export interface ChatLogDTO {
  events?: Record<string, unknown>[];
  head?: number;
  more?: boolean;
  read_only?: boolean;
}

export interface ChatOrderDTO {
  columns?: { drafting?: string[]; in_review?: string[]; approved?: string[] };
  version?: number;
  changed_by?: string;
  changed_at?: number;
}

export interface ChatRequestDTO {
  request: string;
  kind?: "work" | "proposal";
  state?: string;
  from?: ChatBy;
  to?: { sub: string };
  conv?: string;
  seq?: number;
  title?: string;
  text?: string;
  about?: { plan?: string; branch?: string; session?: string; repo?: string };
  allow?: { write_files?: boolean };
  preset?: string | null;
  created_at?: number;
  waited?: number;
  open_question?: boolean;
  exchange?: { at: number; by: ChatBy; type: string; text?: string }[];
  version?: number;
  mine?: "assignee" | "sender" | null;
  actions?: string[];
  session?: string | null;
}

export interface ChatAgentDTO {
  agent: string;
  name?: string;
  grants?: Record<string, unknown>;
  callback_url?: string | null;
  version?: number;
  token?: string;
}

// -- the slice (section 5.7) -----------------------------------------------------------------------

export interface ChatWindow {
  messages: ChatPostDTO[];                // ascending by seq, no duplicates
  pending: ChatPendingDTO[];
  oldest: number;
  newest: number;
  more: boolean;
  stale: boolean;                            // a chat.changed named this window since its last read
  asked: number;                             // the newest seq a read in flight will cover
}

export interface ChatState {
  on: boolean;
  whyOff: string | null;
  link: "live" | "connecting" | "offline";
  me: ChatMeDTO | null;
  settings: Record<string, unknown> | null;
  convs: Record<string, ChatConvDTO>;        // by conv id
  order: string[];                           // sidebar order: channels by name, then DMs by newest
  open: Record<string, ChatWindow>;          // conversations with a loaded window, by conv id
  threads: Record<string, ChatWindow>;       // by `${conv}:${root}`
  gen: number;                               // bumped on sign-out, org switch and chat off
}

export type ChatAction =
  | { type: "chat_state"; state: ChatStateDTO }
  | { type: "chat_conv"; conv: string; row: ChatConvDTO | null }
  | { type: "chat_page"; conv: string; root?: number; page: ChatPageDTO; gen: number; asked: number }
  | { type: "chat_close"; conv: string; root?: number }
  | { type: "chat_pending"; pending: ChatPendingDTO }
  | { type: "chat_read"; conv: string; read_seq: number; mentions: number }
  | { type: "chat_me"; me: ChatMeDTO };

export const initialChat: ChatState = {
  on: false, whyOff: null, link: "offline", me: null, settings: null,
  convs: {}, order: [], open: {}, threads: {}, gen: 0,
};

export function reduceChat(_state: ChatState, _action: ChatAction | { type: string }): ChatState {
  throw new NotBuilt("c1", "reduceChat");
}
