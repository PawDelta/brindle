import { createContext, useContext, useState, useSyncExternalStore } from "react";
import type { Note, PreflightDTO, StartSession } from "../../api/client";
import type { Attached } from "../Session/Chat/Composer";
import type { SendHow } from "./SendButton";

export type NewDraftOutcome = {
  repo: string;
  attempt: number;
  error?: string;
  notes?: Note[];
  preflight?: { on: Pick<StartSession, "provider" | "model" | "profile">; how: SendHow; items: PreflightDTO };
  identity?: { on: Pick<StartSession, "provider" | "model" | "profile">; how: SendHow };
};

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
  /* The project the composer shows, or showed last. A start held for another leaves the draft alone. */
  repo?: string;
  /* The project the person chose, to come back to: the last one picked, added or written for. Not one only shown. */
  picked?: string;
  /* The latest pick or add itself, a new object each time: tells a held start that one was made since it was
     held, which `picked` can't (typing writes it too, and it may name the same project from before). */
  chose?: { repo: string };
  /* What is said of files that weren't attached: the draft's, like its files, whichever project is shown. */
  filesError: string | null;
  attempt: number;
  /* Latest outcome, shown only for its project. Switching away and back preserves it; a later outcome
     replaces it. Project actions never reuse it for the newly selected project. */
  outcome: NewDraftOutcome | null;
  /* One start or resume at a time. "waiting": something comes first (a Git identity being saved) or a session is
     being resumed, and the draft can still change. "out": this draft is being sent, and changes no more. */
  start: "waiting" | "out" | null;
}

const EMPTY: NewDraft = { prompt: "", files: [], reading: [], reads: Promise.resolve(), name: "", branch: "", chatPrivate: false, start: null, filesError: null, attempt: 0, outcome: null };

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
    sent: (repo: string) => set({ ...EMPTY, attempt: now.attempt, picked: now.picked === repo ? undefined : now.picked }),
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
