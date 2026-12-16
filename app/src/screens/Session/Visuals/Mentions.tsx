/* @mentions in a plan's comment and reply boxes (design: at-mention). Typing "@" at the start of a
   word opens a short list under the caret: brindle first and already picked, then the people on
   the plan. Typing narrows it, Enter or a click picks, Esc closes it and leaves a plain "@".
   A note that names brindle ("@brindle", any case) is a question for the
   supervisor and goes at once; a note that doesn't stays between people. Sent, a mention reads as
   a quiet grey chip. */

import { createContext, useContext, useEffect, useLayoutEffect,useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import type { PlanReplyDTO, PlanThreadDTO } from "../../../api/schema";
import { BrindleAvatar } from "../../../components/BrindleAvatar";
import { Avatar } from "./PlanCards";

export interface MentionPerson {
  /* Who they are to the plan (an account id), for the list's key and avatar colour. */
  key: string;
  /* What the list offers and a pick writes: a name, never an email address (mentionName). */
  name: string;
  /* Other words a sent note may name them by: the email address an earlier picker wrote. */
  aliases?: string[];
  /* Team chat (c2): the picker's group. `member`: in the conversation; `outside`: in the organization but
     not in it, so a mention notifies nobody and the sender is offered to add them. */
  group?: "member" | "outside" | "supervisor";
  /* Team chat (s3, UC-20, UC-21): a supervisor session's row. `name` is "<owner>.<tag>", `key` the
     session id, `sub` its owner's account; `goal` narrows the picker ("@maya lay" finds the layout work). */
  session?: { sub: string; owner: string; tag: string; goal?: string };
}

/* A person's name as a mention says it. Someone known only by an email address is named from its
   first part ("sam.lee@gmail.com" → "Sam Lee"): an address isn't a name, and its second "@" would
   read as another mention. */
export function mentionName(name: string): string {
  const at = name.indexOf("@");
  if (at < 0) return name;
  const words = name.slice(0, at).split(/[\s._+-]+/).filter(Boolean);
  return words.map((w) => w[0].toUpperCase() + w.slice(1)).join(" ") || "A teammate";
