import { createContext, useContext, useRef, useState, useSyncExternalStore } from "react";
import type { AppStore } from "../../../store/store";
import { StoreContext } from "../../../store/useStore";
import type { PickedMention } from "./Mentions";

// Reader navigation unmounts the form. Keep unsent text in this app window, scoped to the doc
// and reader identity, without writing it to disk or sending it to the Library.
export const PlanDraftScope = createContext<string | null>(null);
const standaloneDrafts = new Map<string, unknown>();
const appDrafts = new WeakMap<AppStore, Map<string, unknown>>();
const listeners = new Set<() => void>();
const scopedKey = (scope: string, field: string) => JSON.stringify([scope, field]);
export const subscribePlanDrafts = (listener: () => void) => {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
};

type Scope = { app: AppStore | null; doc: string } | null;

export function usePlanDraftScope(): Scope {
  const app = useContext(StoreContext);
  const doc = useContext(PlanDraftScope);
  return doc === null ? null : { app, doc };
}

export function readPlanDraft<T>(scope: Scope, field: string): T | null {
  if (!scope) return null;
  const drafts = scope.app ? appDrafts.get(scope.app) : standaloneDrafts;
  return (drafts?.get(scopedKey(scope.doc, field)) as T | undefined) ?? null;
}

export function savePlanDraft(scope: Scope, field: string, value: unknown): void {
  if (!scope) return;
  let drafts = scope.app ? appDrafts.get(scope.app) : standaloneDrafts;
  if (!drafts && scope.app && value !== null) {
    drafts = new Map();
    appDrafts.set(scope.app, drafts);
  }
  if (!drafts) return;
  const key = scopedKey(scope.doc, field);
  if ((drafts.get(key) ?? null) === value) return;
  if (value === null) drafts.delete(key);
  else drafts.set(key, value);
  listeners.forEach((listener) => listener());
}

export function usePlanDraft<T>(field: string) {
  const scope = usePlanDraftScope();
  const [local, setLocal] = useState<T | null>(null);
  // The local draft as last set, for a clear that runs before the next render.
  const latest = useRef<T | null>(local);
  const saved = useSyncExternalStore(subscribePlanDrafts, () => readPlanDraft<T>(scope, field));
  const value = scope === null ? local : saved;
  const update = (next: T | null) => {
    if (scope === null) { latest.current = next; setLocal(next); }
    else savePlanDraft(scope, field, next);
  };
  // A reply can arrive after Back and reopen. Clear only the version that was sent: true when it
  // was still the draft (not edited or cancelled since), and so was cleared.
  const clear = () => {
    if ((scope === null ? latest.current : readPlanDraft<T>(scope, field)) !== value) return false;
    update(null);
    return true;
  };
  return [value, update, clear] as const;
}

export type ReplyDraft = { text: string; picked: PickedMention[]; identity: object };

/* What is typed in these threads' reply boxes and not yet sent. */
export function typedReplies(scope: Scope, threadIds: number[]): { thread: number; draft: ReplyDraft }[] {
  return threadIds.flatMap((thread) => {
    const draft = readPlanDraft<ReplyDraft>(scope, `reply:${thread}`);
    return draft?.text.trim() ? [{ thread, draft }] : [];
  });
}

/* Empty a reply box once `sent` has gone: false when it was edited meanwhile, and is kept. */
export function clearSentReply(scope: Scope, thread: number, sent: ReplyDraft): boolean {
  if (readPlanDraft(scope, `reply:${thread}`) !== sent) return false;
  savePlanDraft(scope, `reply:${thread}`, null);
  return true;
}

export function useReplyDraft(thread: number) {
  const [draft, setDraft, clearDraft] = usePlanDraft<ReplyDraft>(`reply:${thread}`);
  const setText = (text: string, picked: PickedMention[] = []) => {
    setDraft(text ? { text, picked, identity: draft?.identity ?? {} } : null);
  };
  return { draft, text: draft?.text ?? "", picked: draft?.picked, setText, clearDraft };
}
