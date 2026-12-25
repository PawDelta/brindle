import { useLayoutEffect, useRef, useState, type ComponentPropsWithRef } from "react";
import type { DaemonClient } from "../../api/client";
import type { AppState } from "../../store/store";

export function inboxDraftOwner(state: AppState): string | null {
  if (state.account?.signed_in === false) return null;
  if (state.account?.subject) return `subject:${state.account.subject}`;
  if (state.account?.email) return `email:${state.account.email}`;
  const subject = state.chatAccount.sub ?? state.chat.me?.sub;
  return subject ? `subject:${subject}` : null;
}

export interface InboxPlace {
  id: number;
  row?: string;
  tab: string;
  after: string[];
  scroll: number;
}

const places = new WeakMap<DaemonClient, Map<string, InboxPlace>>();
let placeId = 0;

/** Return to the same Inbox view when navigation unmounts the screen. */
export function inboxPlace(client: DaemonClient, account: string | null, session: string | null): InboxPlace {
  let scopes = places.get(client);
  if (!scopes) {
    scopes = new Map();
    places.set(client, scopes);
  }
  const key = JSON.stringify([account, session]);
  let place = scopes.get(key);
  if (!place) {
    place = { id: ++placeId, tab: "all", after: [], scroll: 0 };
    scopes.set(key, place);
  }
  return place;
}

export interface InboxDraftKey {
  item: string;
  revision?: string | number | null;
  owner?: string | null;
}

interface InboxDraft {
  text: string;
  choice: string | null;
  choose(choice: string): void;
  textarea: Pick<ComponentPropsWithRef<"textarea">, "value" | "onChange" | "onSelect" | "onBlur" | "ref">;
  clear(): void;
}

interface Draft {
  text: string;
  choice: string | null;
  start: number;
  end: number;
  direction: "forward" | "backward" | "none";
}

const empty: Draft = { text: "", choice: null, start: 0, end: 0, direction: "none" };
const memory = new Map<string, Draft>();

function read(key: string | null): Draft {
  if (!key) return empty;
  const unsaved = memory.get(key);
  if (unsaved) return unsaved;
  try {
    const saved = localStorage.getItem(key);
    const value = saved ? JSON.parse(saved) as Partial<Draft> | null : null;
    if (typeof value?.text === "string") return { ...empty, ...value };
  } catch {
    // The in-memory draft still works when storage is unavailable.
  }
  return empty;
}

function save(key: string, draft: Draft) {
  try {
    if (draft.text || draft.choice !== null) localStorage.setItem(key, JSON.stringify(draft));
    else localStorage.removeItem(key);
    memory.delete(key);
  } catch {
    memory.set(key, draft);
  }
}

/** A keyed editor keeps its text, choice and caret even when its row unmounts. */
export function useInboxDraft(identity?: InboxDraftKey): InboxDraft {
  const key = identity ? `brindle.inbox.draft:${JSON.stringify([identity.owner ?? null, identity.item, identity.revision ?? null])}` : null;
  const [current, setCurrent] = useState(() => ({ key, draft: read(key) }));
  const draft = current.key === key ? current.draft : read(key);
  if (current.key !== key) setCurrent({ key, draft });
  const box = useRef<HTMLTextAreaElement>(null);
  const editing = useRef(draft);
  useLayoutEffect(() => {
    editing.current = draft;
  }, [draft]);
  useLayoutEffect(() => {
    const node = box.current;
    const saved = editing.current;
    if (key && node) node.setSelectionRange(saved.start, saved.end, saved.direction);
  }, [key, draft.choice]);

  const update = (next: Draft) => {
    editing.current = next;
    if (key) save(key, next);
    setCurrent({ key, draft: next });
  };
  const capture = (node: HTMLTextAreaElement) => {
    const next = { ...editing.current, text: node.value, start: node.selectionStart, end: node.selectionEnd,
      direction: node.selectionDirection };
    update(next);
  };
  return {
    text: draft.text,
    choice: draft.choice,
    choose: (choice) => update({ ...editing.current, choice }),
    textarea: { value: draft.text, ref: box, onChange: (event) => capture(event.currentTarget),
      onSelect: (event) => capture(event.currentTarget), onBlur: (event) => capture(event.currentTarget) },
    clear() {
      if (!key) {
        update(empty);
      } else {
        // An acknowledgement may arrive after a different editor has opened.
        const saved = read(key);
        if (saved.text === draft.text && saved.choice === draft.choice) {
          save(key, empty);
          if (editing.current.text === draft.text && editing.current.choice === draft.choice) {
            setCurrent((value) => value.key === key ? { key, draft: empty } : value);
          }
        }
      }
    },
  };
}
