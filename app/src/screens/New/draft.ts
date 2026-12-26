import { createContext, useContext, useState, useSyncExternalStore } from "react";
import type { Attached } from "../Session/Chat/Composer";

/* What the person is writing for a new session, and where its start is. Kept by the app's shell, not the
   composer: it is still there after a look at another page, and a composer opened while its start is out
   can't send it a second time. */
export interface NewDraft {
  prompt: string;
  files: Attached[];
  /* Sizes of the files still being read, and all those reads: a start waits for them. */
  reading: number[];
  reads: Promise<unknown>;
  name: string;
  branch: string;
  chatPrivate: boolean;
  /* The project it is for: the one the composer shows, or showed last. A start held for another leaves it alone. */
  repo?: string;
  /* The person picked or added that project: kept like what they write. */
  picked: boolean;
  /* One start or resume at a time. "waiting": something comes first (a Git identity being saved) or a session is
     being resumed, and the draft can still change. "out": this draft is being sent, and changes no more. */
  start: "waiting" | "out" | null;
}

const EMPTY: NewDraft = { prompt: "", files: [], reading: [], reads: Promise.resolve(), name: "", branch: "", chatPrivate: false, picked: false, start: null };

export function createNewDraft() {
  let now = EMPTY;
  const watchers = new Set<() => void>();
  const set = (next: Partial<NewDraft>) => {
    now = { ...now, ...next };
    watchers.forEach((tell) => tell());
  };
  return {
    get: () => now,
    set,
    /* The person's own changes: none while the draft is being sent, as it empties once it went through. */
    edit: (next: Partial<NewDraft>) => {
      if (now.start !== "out") set(next);
    },
    /* It went through, in `repo`: nothing of it is left to send again. Another project picked meanwhile stays picked. */
    sent: (repo: string) => set({ ...EMPTY, picked: now.picked && now.repo !== repo }),
    /* The project to come back to: one picked, or that of a draft with something in it or on its way. */
    leftFor: () => (now.picked || now.prompt || now.files.length || now.reading.length || now.name || now.branch || now.chatPrivate || now.start ? now.repo : undefined),
    watch: (tell: () => void) => {
      watchers.add(tell);
      return () => void watchers.delete(tell);
    },
  };
}
export type NewDraftStore = ReturnType<typeof createNewDraft>;

/* The shell's draft; a screen shown alone keeps its own. */
export const NewDraftContext = createContext<NewDraftStore | null>(null);
export function useNewDraft(): NewDraftStore {
  const shared = useContext(NewDraftContext);
  const [own] = useState(createNewDraft);
  return shared ?? own;
}
export const useDraftNow = (draft: NewDraftStore) => useSyncExternalStore(draft.watch, draft.get);
