/* Design options for how brindle's notes to a lead (worker started, worker reported) are drawn
   in the conversation, condensed (design native-view-r3/tidy-notes/v2). Dev only for now: the
   shots page picks one with ?notes=; the app draws "cards", the first attempt.

     cards  a row for "started", a card for the report (as shipped on feat/tidy-brindle-notes)
     line   one quiet line per worker, where its latest news arrived: working, then finished
     turn   no rows of their own: a note is the label of the fold of the lead's turn it started
     chip   the worker's state sits on the fold row of the turn that assigned it */

import { didOf } from "./steps";
import { acknowledgementOf, foldOf, type Message, type Turn } from "./turns";

export type NoteStyle = "cards" | "line" | "turn" | "chip";

let style: NoteStyle = "cards";
export const setNoteStyle = (next: NoteStyle) => {
  style = next;
};
export const noteStyle = () => style;

/* A worker as the lead's conversation knows it: who, on which branch, and how far it got. */
export interface Worker {
  who: string;
  branch: string | null;
  started: number | null;
  finished: number | null;
  /* Its report, as brindle delivered it. */
  report: Message | null;
}

/* What a turn draws differently under a condensed style. */
export interface TurnNote {
  /* Nothing of the turn is drawn: its news is on another row. */
  hide?: boolean;
  /* line: the worker's one line, in place of the note. */
  line?: Worker;
  /* turn: the note is the fold's label (strong, then the rest), and the fold opens on the note. */
  label?: { strong: string; rest: string };
  /* chip: the workers this turn assigned, drawn on its fold. */
  workers?: Worker[];
  /* The note itself isn't drawn. */
  bare?: boolean;
  /* The turn's steps only read the note (read_messages): not drawn. */
  quietSteps?: boolean;
}

const NONE: TurnNote = {};
const READS_NOTES = /^(?:mcp__brindle__)?read_messages$/;
const STARTED = /^(.+?) started(?: on (\S+))?$/;

/* A turn that only took a note in: nothing done, or a bare "Noted." */
const quiet = (turn: Turn) => turn.reason === "done" && !turn.summarised && (turn.items.length === 0 || !!acknowledgementOf(turn));

export function planNotes(turns: Turn[], how: NoteStyle = style): Map<number, TurnNote> {
  const plan = new Map<number, TurnNote>();
  if (how === "cards") return plan;
  const workers = new Map<string, Worker>();
  const assignedIn = new Map<Worker, number>();
  const worker = (who: string, branch: string | null): Worker => {
    const key = branch ?? who;
    let w = workers.get(key);
    if (!w) workers.set(key, (w = { who, branch, started: null, finished: null, report: null }));
    return w;
  };
  const of = new Map<number, Worker>();    // the worker a note turn is about
  for (const turn of turns) {
    for (const d of didOf(foldOf(turn).steps)) {
      if (d.kind !== "assign") continue;
      const w = worker(d.who, d.branch);
      w.started ??= turn.end ?? turn.start;
      assignedIn.set(w, turn.seq);
    }
    const prompt = turn.prompt;
    const activity = prompt?.activity;
    // A teammate's note (Team chat) is its own card, never a worker's news.
    if (!prompt || !activity || activity.kind === "told") continue;
    if (activity.kind === "report") {
      const w = worker(prompt.from ?? "worker", activity.branch);
      w.finished = prompt.at;
      w.report = prompt;
      of.set(turn.seq, w);
    } else {
      const started = STARTED.exec(activity.text);
      if (!started) continue;
      const w = worker(started[1], started[2] ?? null);
      w.started = prompt.at;
      of.set(turn.seq, w);
    }
  }
  for (const turn of turns) {
    const told = turn.prompt?.activity?.kind === "told";
    const activity = told ? undefined : turn.prompt?.activity;
    const w = of.get(turn.seq);
    const steps = foldOf(turn).steps;
    // Only a turn that ended well folds anything away: a running one keeps its steps, its
    // streamed reply and a resend in view, and a stopped or failed one keeps what it shows.
    const settled = turn.reason === "done";
    const quietSteps = settled && !!activity && steps.length > 0 && steps.every((s) => READS_NOTES.test(s.name));
    const assigned = [...assignedIn].filter(([, seq]) => seq === turn.seq).map(([worker]) => worker);
    const note: TurnNote = {};
    if (how === "chip" && assigned.length) note.workers = assigned;
    if (activity && how === "line" && w) {
      // The line sits where the worker's latest news arrived: the start gives way to the report.
      if (activity.kind === "notice" && w.report) note.hide = quiet(turn);
      else Object.assign(note, { line: w, bare: true, quietSteps });
    }
    if (activity && how === "turn") {
      if (activity.kind === "notice" && w && assignedIn.has(w) && quiet(turn)) note.hide = true;    // its assign fold already says so
      else {
        note.bare = true;
        note.label = activity.kind === "report"
          ? { strong: `${turn.prompt!.from} finished`, rest: activity.branch ? `on ${activity.branch}` : "" }
          : { strong: activity.text, rest: "" };
      }
    }
    if (activity && how === "chip" && w && assignedIn.has(w)) {
      // Its state is on the row that assigned it; only what the lead made of it is left here.
      Object.assign(note, { bare: true, quietSteps });
      const left = turn.items.filter((i) => !(quietSteps && i.kind === "steps"));
      if (quiet(turn) || (settled && left.length === 0)) {
        // A report the lead had nothing to say about still shows where it arrived, as the one line.
        if (activity.kind === "report") note.line = w;
        else note.hide = true;
      }
    }
    if (Object.keys(note).length) plan.set(turn.seq, note);
  }
  return plan;
}

export const noteOf = (plan: Map<number, TurnNote>, turn: Turn): TurnNote => plan.get(turn.seq) ?? NONE;
