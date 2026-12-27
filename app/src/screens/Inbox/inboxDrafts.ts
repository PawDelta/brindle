import { useCallback, useLayoutEffect, useRef, useState, type ComponentPropsWithRef } from "react";
import type { DaemonClient } from "../../api/client";
import { notKeyed } from "../../lib/typedText";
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
  teamExpanded: boolean;
  threadsExpanded: boolean;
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
    place = { id: ++placeId, tab: "all", after: [], scroll: 0, teamExpanded: false, threadsExpanded: false };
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
  /* Nothing in the text was pasted or dropped: only then may it grant what the person has to ask for. */
  typed: boolean;
  choose(choice: string): void;
  textarea: Pick<ComponentPropsWithRef<"textarea">, "value" | "onChange" | "onSelect" | "onBlur" | "onPaste" | "onDrop" | "ref">;
  clear(): void;
}

interface Draft {
  text: string;
  choice: string | null;
  start: number;
  end: number;
  direction: "forward" | "backward" | "none";
  pasted?: boolean;
}

const empty: Draft = { text: "", choice: null, start: 0, end: 0, direction: "none" };
const memory = new Map<string, unknown>();

const draftPrefix = "brindle.inbox.draft:";
export function storageKey(identity: InboxDraftKey) {
  return draftPrefix + JSON.stringify([identity.owner ?? null, identity.item, identity.revision ?? null]);
}

export function savedItemIds(owner: string, prefix: string): string[] {
  const ids: string[] = [];
  try {
    for (const key of Object.keys(localStorage)) {
      if (!key.startsWith(draftPrefix)) continue;
      try {
        const [, item] = JSON.parse(key.slice(draftPrefix.length));
        if (typeof item === "string" && item.startsWith(prefix) && key === storageKey({ owner, item })) {
          ids.push(item.slice(prefix.length));
        }
      } catch {
        // Ignore malformed keys.
      }
    }
  } catch {
    // Durable storage is unavailable.
  }
  return ids;
}

export function readSaved<T>(key: string): T | undefined {
  if (memory.has(key)) return memory.get(key) as T | undefined;
  try {
    const saved = localStorage.getItem(key);
    if (saved) return JSON.parse(saved) as T;
  } catch {
    // The in-memory draft still works when storage is unavailable.
  }
}

export function save(key: string, value: unknown) {
  try {
    if (value !== undefined) localStorage.setItem(key, JSON.stringify(value));
    else localStorage.removeItem(key);
    memory.delete(key);
  } catch {
    memory.set(key, value);
  }
}

/* A write that must survive a restart: it throws where storage refuses, since the in-memory fallback of `save`
   would not. */
export function saveDurably(key: string, value: unknown) {
  localStorage.setItem(key, JSON.stringify(value));
  memory.delete(key);
}

function read(key: string | null): Draft {
  const value = key ? readSaved<Partial<Draft>>(key) : undefined;
  return typeof value?.text === "string" ? { ...empty, ...value } : empty;
}

/** Structured draft contents, such as the section notes already added to a plan review. */
export function useInboxDraftValue<T>(identity: InboxDraftKey, emptyValue: T): [T, (edit: (value: T) => T) => void] {
  const key = storageKey(identity);
  const [current, setCurrent] = useState(() => ({ key, value: readSaved<T>(key) ?? emptyValue }));
  const value = current.key === key ? current.value : readSaved<T>(key) ?? emptyValue;
  if (current.key !== key) setCurrent({ key, value });
  return [value, (edit) => {
    const next = edit(readSaved<T>(key) ?? emptyValue);
    save(key, next === emptyValue ? undefined : next);
    setCurrent({ key, value: next });
  }];
}

/** A keyed editor keeps its text, choice and caret even when its row unmounts. */
export function useInboxDraft(identity?: InboxDraftKey): InboxDraft {
  const key = identity ? storageKey(identity) : null;
  const [current, setCurrent] = useState(() => ({ key, draft: read(key) }));
  const draft = current.key === key ? current.draft : read(key);
  if (current.key !== key) setCurrent({ key, draft });
  const editing = useRef(draft);
  useLayoutEffect(() => {
    editing.current = draft;
  }, [draft]);
  const restoreSelection = useCallback((node: HTMLTextAreaElement | null) => {
    if (!key || !node) return;
    const saved = read(key);
    node.setSelectionRange(saved.start, saved.end, saved.direction);
  }, [key]);

  const update = (next: Draft) => {
    editing.current = next;
    if (key) save(key, next.text || next.choice !== null ? next : undefined);
    setCurrent({ key, draft: next });
  };
  const capture = (node: HTMLTextAreaElement) => {
    const next = { ...editing.current, text: node.value, start: node.selectionStart, end: node.selectionEnd,
      direction: node.selectionDirection };
    if (!next.text) next.pasted = false;
    update(next);
  };
  const paste = () => update({ ...editing.current, pasted: true });
  return {
    text: draft.text,
    choice: draft.choice,
    typed: !draft.pasted,
    choose: (choice) => update({ ...editing.current, choice }),
    textarea: { value: draft.text, ref: restoreSelection, onChange: (event) => {
        capture(event.currentTarget);
        if (event.currentTarget.value && notKeyed(event.nativeEvent)) paste();
      },
      onSelect: (event) => capture(event.currentTarget), onBlur: (event) => capture(event.currentTarget),
      onPaste: paste, onDrop: paste },
    clear() {
      if (!key) {
        update(empty);
      } else {
        // An acknowledgement may arrive after a different editor has opened.
        const saved = read(key);
        if (saved.text === draft.text && saved.choice === draft.choice) {
          save(key, undefined);
          if (editing.current.text === draft.text && editing.current.choice === draft.choice) {
            setCurrent((value) => value.key === key ? { key, draft: empty } : value);
          }
        }
      }
    },
  };
}
