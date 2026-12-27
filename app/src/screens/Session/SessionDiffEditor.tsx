/* Shared session diff editor for the Changes tab and Review & open PR. */
import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { DaemonError, type DaemonClient, type FileContent } from "../../api/client";
import { LoadingButton } from "../../components/LoadingButton";
import { button, field, label, mono, quiet } from "../../components/ui";
import { shortcut } from "../../lib/platform";
import { useAppState } from "../../store/useStore";
import { BUSY } from "../Branch/DiffView";
import { hunksOf, newSide, splice, type FileDiff, type Hunk } from "../Branch/parseDiff";
import { hunkMatches, type SessionDiffState } from "./review";

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));
export const refusal = (e: unknown) => (e instanceof DaemonError && (e.code === "stale" || e.code === "busy") ? `${e.code === "stale" ? "Stale" : "Busy"}: ${e.message}` : message(e));

const STATUS_MARK: Record<FileDiff["status"], string> = { added: "A", deleted: "D", renamed: "R", modified: "M" };

function lineClass(line: string): string {
  if (line.startsWith("@@")) return "bg-surface-2 text-ink-2";
  if (line.startsWith("+")) return "bg-pass-soft text-pass";
  if (line.startsWith("-")) return "bg-fail-soft text-fail";
  return "text-ink-2";
}

/* What the sheet knows of a file in the checkout: its content and the blob
   an edit is pinned to, read when the file was opened here. */
type Pinned = FileContent | null;
const NO_PINS: Record<string, Pinned> = {};

/* An unsaved edit, one per file, owned by the sheet: what is typed, the
   blob the person started editing from (every save is sent against that
   base, so the engine's 409 catches any change meanwhile), whether it is a
   hunk's new side or the whole file, and for a hunk its header, place and
   original lines (the snapshot shown should the hunk move or vanish).
   Nothing the engine sends ever replaces the text of an open draft: a
   file that changed since says so in one line, with Copy my edit,
   Discard and Reload. A draft outlives its file's place in the diff: a
   file that dropped out (reverted, deleted) stays listed for its draft,
   marked so, until the draft is saved or discarded. The one new file
   being written is a draft too (mode "new", under NEW_KEY, its path in
   `header`), kept while another file or the PR step is looked at. */
interface Draft {
  mode: "hunk" | "full" | "new";
  text: string;
  base: string;
  /* The hunk's header; for a new file, its path as typed. */
  header: string;
  newStart: number;
  newCount: number;
  snapshot: string[];
  /* Set when a save was refused for the file having changed. */
  conflict: boolean;
  /* A new file's write under way: the path and text it sent. The box is
     locked meanwhile, and the draft clears only if it still is what was
     sent, so a write that outlives the box never takes newer work. */
  saving?: { path: string; text: string };
  /* What refused a new file's write, kept with the draft. */
  refused?: string;
}

interface Drafts {
  get(path: string): Draft | undefined;
  start(path: string, draft: Draft): void;
  update(path: string, patch: Partial<Draft>): void;
  /* Drops the draft; given `onlyIf`, only one it holds true for. */
  clear(path: string, onlyIf?: (draft: Draft) => boolean): void;
}

export const CONFLICT = "Changed since you started editing";
export const GONE = "not in the diff anymore";

/* The new-file draft's key in the draft map: no path in a diff starts with a slash. */
const NEW_KEY = "/new";
const EMPTY_NEW: Draft = { mode: "new", text: "", base: "", header: "", newStart: 1, newCount: 0, snapshot: [], conflict: false };

/* A file the diff no longer lists, kept in the file list for its draft. */
const orphan = (path: string): FileDiff => ({ path, oldPath: null, status: "modified", added: 0, removed: 0, binary: false, lines: [], blob: null });

export function SessionDiffEditor({ client, root, state }: { client: DaemonClient; root: string; state: SessionDiffState }) {
  const { diff, files, error, notReady, reload } = state;
  const [split, setSplit] = useState(false);
  const supervisor = useAppState((s) => s.workspaces.flatMap((ws) => ws.agents ?? []).find((a) => a.id === root));
  const editable = !!supervisor && !BUSY.has(supervisor.status);
  const why = supervisor ? "supervisor busy" : "supervisor not running";

  // What is being typed in a box, kept here, apart from the pins and the diff: a reload (an edit saved, the
  // engine re-checking the session, a file read again) leaves every unsaved edit as it was; a box clears its
  // draft only when its edit is saved or discarded. The new file being written is the draft under NEW_KEY.
  const [selected, setSelected] = useState<string | null>(null);
  const [draftMap, setDraftMap] = useState<Record<string, Draft>>({});
  const drafts: Drafts = useMemo(
    () => ({
      get: (path) => draftMap[path],
      // Starting a draft on a file pins the selection to it: the file stays the one looked at through every
      // fresh diff, however its place in the list changes.
      start: (path, draft) => (setDraftMap((d) => ({ ...d, [path]: draft })), path !== NEW_KEY && setSelected(path)),
      update: (path, patch) => setDraftMap((d) => (d[path] ? { ...d, [path]: { ...d[path], ...patch } } : d)),
      clear: (path, onlyIf) =>
        setDraftMap((d) => {
          if (!d[path] || (onlyIf && !onlyIf(d[path]))) return d;
          const { [path]: _, ...rest } = d;
          return rest;
        }),
    }),
    [draftMap],
  );
  const newDraft = draftMap[NEW_KEY];

  // The files down the left: the diff's, then any the diff no longer lists but a draft is held for (the file
  // reverted, or was deleted, while the draft was open): those stay, marked, with their draft, until it goes.
  const gone = useMemo(() => Object.keys(draftMap).filter((p) => p !== NEW_KEY && !files.some((f) => f.path === p)), [draftMap, files]);
  const entries = useMemo(() => [...files, ...gone.map(orphan)], [files, gone]);
  const file = entries.find((f) => f.path === selected) ?? entries[0] ?? null;
  const [pinned, setPinned] = useState<{ diff: SessionDiffState["diff"]; pins: Record<string, Pinned> }>({ diff, pins: {} });
  const pins = pinned.diff === diff ? pinned.pins : NO_PINS;
  const [creating, setCreating] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  // The selected file as the checkout has it, read once it is picked: the blob every edit of it is pinned to.
  useEffect(() => {
    if (!file || file.status === "deleted" || file.binary || file.path in pins) return;
    let live = true;
    client.sessionFile(root, file.path).then(
      (got) => live && setPinned({ diff, pins: { ...pins, [file.path]: got } }),
      () => live && setPinned({ diff, pins: { ...pins, [file.path]: null } }),
    );
    return () => {
      live = false;
    };
  }, [client, root, file, pins, diff]);

  // "+ New file…": the one new-file draft, started empty the first time, otherwise opened as it was left.
  const createFile = () => {
    if (!newDraft) drafts.start(NEW_KEY, EMPTY_NEW);
    setCreating(true);
  };

  // A fresh diff: every pin is read again (an edit moved the files on).
  const refresh = reload;
  // A file whose hunks no longer describe it (it moved on between the diff and the file being read) has the
  // diff read again, once per state of the file; should it still not match, the file says so and offers it.
  const autoReloaded = useRef(new Set<string>());
  const onStale = (base: string) => {
    if (autoReloaded.current.has(base)) return;
    autoReloaded.current.add(base);
    refresh();
  };
  const remove = async (f: FileDiff) => {
    const pin = pins[f.path];
    if (!pin) return;
    setNote(null);
    try {
      await client.deleteSessionFile(root, { path: f.path, base: pin.base });
      refresh();
    } catch (e) {
      setNote(refusal(e));
    }
  };

  return (
    <>
      {error ? (
        <div className="flex items-center gap-s2">
          <p className="text-fail">{error}</p>
          <button type="button" className={button} onClick={reload}>
            Retry
          </button>
        </div>
      ) : notReady && !diff ? (
        <div className="flex flex-col gap-s1" data-testid="review-not-ready">
          <p className="text-sm text-ink-2">The engine doesn't judge this session ready for a PR after all:</p>
          <ul className="list-disc pl-s3 text-sm text-ink">
            {notReady.map((r) => (
              <li key={r}>{r}</li>
            ))}
          </ul>
        </div>
      ) : !diff ? (
        <p className="text-ink-3">Loading the session's changes…</p>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col gap-s1">
          <div className="flex flex-wrap items-center gap-s2">
            <span className={`${label} flex-1`} data-testid="changes-summary">
              {files.length} {files.length === 1 ? "file" : "files"} changed against {diff.base} ·{" "}
              <span className={mono}><span className="text-pass">+{files.reduce((n, f) => n + f.added, 0)}</span> <span className="text-fail">−{files.reduce((n, f) => n + f.removed, 0)}</span></span>
            </span>
            <div role="group" aria-label="Diff layout" className="flex gap-1">
              {[false, true].map((value) => <button key={String(value)} type="button" aria-pressed={split === value} className={`rounded-md px-s1 py-1 text-xs ${split === value ? "bg-surface-2 text-ink" : "text-ink-3 hover:bg-surface-2 hover:text-ink"}`} onClick={() => setSplit(value)}>{value ? "Split" : "Unified"}</button>)}
            </div>
          </div>
          {note && (
            <p className="text-sm text-fail" role="alert">
              {note}
            </p>
          )}
          <div className="flex min-h-0 flex-1 flex-col overflow-hidden border-t border-line md:flex-row">
            <nav className="flex max-h-40 w-full shrink-0 flex-col overflow-auto border-b border-line py-1 md:max-h-none md:w-64 md:border-b-0 md:border-r" aria-label="Changed files">
              <button type="button" className="mx-1 mb-1 flex items-center gap-1 border-b border-line px-s1 py-1 text-left text-xs text-ink-2 hover:bg-surface-2 hover:text-ink disabled:opacity-50" disabled={!editable && !newDraft} onClick={createFile} data-testid="new-file">
                + New file…
              </button>
              <ul>
                {newDraft && (
                  <li className="flex items-center">
                    <button
                      type="button"
                      onClick={() => setCreating(true)}
                      aria-current={creating ? "true" : undefined}
                      className={`flex min-w-0 flex-1 items-baseline gap-s1 px-s2 py-1 text-left ${mono} ${creating ? "bg-surface-2 text-ink" : "text-ink-2 hover:bg-surface-2"}`}
                      data-testid="new-file-draft"
                    >
                      <span className="w-3 text-ink-3">A</span>
                      <span className="min-w-0 flex-1 truncate" title={newDraft.header || "new file"}>
                        {newDraft.header || <span className="text-ink-3">new file</span>}
                      </span>
                      <span className="font-sans text-xs text-ink-3">unsaved</span>
                    </button>
                  </li>
                )}
                <FileTree files={entries} renderFile={(f) => (
                  <li key={f.path} className="group flex items-center">
                    <button
                      type="button"
                      onClick={() => (setSelected(f.path), setCreating(false))}
                      aria-current={f.path === file?.path && !creating ? "true" : undefined}
                      className={`flex min-w-0 flex-1 items-baseline gap-s1 px-s2 py-1 text-left ${mono} ${f.path === file?.path && !creating ? "bg-surface-2 text-ink" : "text-ink-2 hover:bg-surface-2"}`}
                      data-testid={gone.includes(f.path) ? "draft-orphan" : undefined}
                    >
                      <span className="w-3 text-ink-3">{gone.includes(f.path) ? "·" : STATUS_MARK[f.status]}</span>
                      <span className="flex min-w-0 flex-1" title={f.path}>
                        {f.path.includes("/") && <span className="sr-only">{f.path.slice(0, f.path.lastIndexOf("/") + 1)}</span>}
                        <span className="min-w-0 truncate">{f.path.slice(f.path.lastIndexOf("/") + 1)}</span>
                      </span>
                      {gone.includes(f.path) ? (
                        <span className="shrink-0 font-sans text-xs text-ink-3">{GONE}</span>
                      ) : (
                        <>
                          <span className={`shrink-0 ${f.added ? "text-pass" : "text-ink-3"}`}>+{f.added}</span>
                          <span className={`shrink-0 ${f.removed ? "text-fail" : "text-ink-3"}`}>−{f.removed}</span>
                        </>
                      )}
                    </button>
                    {f.status !== "deleted" && !gone.includes(f.path) && (
                      <button type="button" className="mr-1 shrink-0 rounded-sm px-1 text-xs text-ink-3 opacity-0 hover:text-fail focus:opacity-100 group-hover:opacity-100 disabled:opacity-0" title={`Delete ${f.path} from the branch`} aria-label={`Delete ${f.path}`} disabled={!editable || !pins[f.path]} onClick={() => void remove(f)}>
                        ✕
                      </button>
                    )}
                  </li>
                )} />
              </ul>
            </nav>
            {creating && newDraft ? (
              <NewFile client={client} root={root} draft={newDraft} drafts={drafts} onSaved={(path) => (setCreating(false), setSelected(path), refresh())} onDone={() => setCreating(false)} />
            ) : file ? (
              <FileView key={file.path} file={file} split={split} gone={gone.includes(file.path)} pin={pins[file.path]} editable={editable} why={why} client={client} root={root} drafts={drafts} onSaved={refresh} onStale={onStale} />
            ) : (
              <p className="p-s2 text-ink-3">No changes against {diff.base}.</p>
            )}
          </div>
        </div>
      )}
    </>
  );
}

/* Files grouped by folder, each folder collapsible: the diff's here, open; the
   whole checkout's in the Repo tab, its folders closed (`folded`) until clicked. */
export function FileTree<F extends { path: string }>({ files, renderFile, prefix = "", folded = false }: { files: F[]; renderFile(file: F): ReactNode; prefix?: string; folded?: boolean }) {
  // The folders toggled from how they start.
  const [toggled, setToggled] = useState<Set<string>>(new Set());
  const closed = { has: (name: string) => folded !== toggled.has(name) };
  const groups = new Map<string, F[]>();
  for (const file of files) {
    const rest = file.path.slice(prefix.length);
    const directory = rest.includes("/") ? rest.slice(0, rest.indexOf("/") + 1) : "";
    const key = directory || rest;
    groups.set(key, [...(groups.get(key) ?? []), file]);
  }
  // A folder whose only content is one folder joins it on the same row (src/brindle/daemon/), as an editor
  // compacts them: every level of nesting costs the file names below it their room.
  for (const [name, children] of [...groups]) {
    if (!name.endsWith("/")) continue;
    let joined = name;
    for (;;) {
      const rests = children.map((f) => f.path.slice(prefix.length + joined.length));
      const first = rests[0].slice(0, rests[0].indexOf("/") + 1);
      if (!first || !rests.every((r) => r.startsWith(first))) break;
      joined += first;
    }
    if (joined !== name) {
      groups.delete(name);
      groups.set(joined, children);
    }
  }
  // As an editor lists them: folders first, then files, each by name.
  const sorted = [...groups].sort(([a], [b]) => Number(!a.endsWith("/")) - Number(!b.endsWith("/")) || a.localeCompare(b));
  return sorted.map(([name, children]) => !name.endsWith("/") ? renderFile(children[0]) : (
    <li key={name}>
      <button type="button" aria-expanded={!closed.has(name)} className={`${mono} flex w-full items-center gap-1 px-s1 py-1 text-left text-xs text-ink-3 hover:bg-surface-2`}
        onClick={() => setToggled((before) => {
          const next = new Set(before);
          if (next.has(name)) next.delete(name); else next.add(name);
          return next;
        })}>
        <span aria-hidden className="shrink-0">{closed.has(name) ? "▸" : "▾"}</span><span className="min-w-0 truncate" title={prefix + name}>{name}</span>
      </button>
      {!closed.has(name) && <ul className="ml-2 border-l border-line"><FileTree files={children} renderFile={renderFile} prefix={prefix + name} folded={folded} /></ul>}
    </li>
  ));
}

/* Pair adjacent removed/added runs so context stays aligned in split view.
   Unified, `gutter` numbers each line from the hunk's header (removed lines by
   the old file, the rest by the new), and tone "outcome" draws a change as a
   result reads it (the drawn session view): removed lines on the fail tint and
   the sign in its own column, rather than the review's sap. `font` sets the
   text's face and size. */
export function HunkLines({ file, hunk, split, gutter = false, tone = "review", font = mono }: {
  file: FileDiff;
  hunk: Hunk;
  split: boolean;
  gutter?: boolean;
  tone?: "review" | "outcome";
  font?: string;
}) {
  const lines = file.lines.slice(hunk.start + 1, hunk.end);
  // w-max min-w-full: a line wider than the pane carries its colour to its end when scrolled across.
  if (!split && !gutter && tone === "review") return <pre className={`${font} w-max min-w-full leading-5`}>{lines.map((line, i) => <div key={i} className={`px-s2 whitespace-pre ${lineClass(line)}`}>{line || " "}</div>)}</pre>;
  if (!split) {
    let old = Number(hunk.header.match(/@@ -(\d+)/)?.[1] ?? 1);
    let neu = hunk.newStart;
    return <pre className={`${font} w-max min-w-full leading-5`}>{lines.map((line, i) => {
      const sign = line[0] === "+" || line[0] === "-" ? line[0] : " ";
      const n = sign === "-" ? old++ : sign === "+" ? neu++ : (old++, neu++);
      const ground = tone === "review" ? lineClass(line) : sign === "+" ? "bg-pass-soft" : sign === "-" ? "bg-fail-soft" : "";
      return <div key={i} className={`flex whitespace-pre ${ground} ${!gutter && tone === "outcome" ? "pl-3" : ""}`} data-line={sign === "+" ? "add" : sign === "-" ? "del" : "context"}>
        {gutter && <span aria-hidden className="w-[42px] shrink-0 select-none pr-2 text-right text-ink-3">{n}</span>}
        {tone === "review" ? <span className="px-s2">{line || " "}</span> : <>
          <span aria-hidden className={`w-4 shrink-0 select-none ${sign === "+" ? "text-pass" : "text-fail"}`}>{sign === " " ? "" : sign}</span>
          <span className="pr-3 text-ink">{line.slice(1) || " "}</span>
        </>}
      </div>;
    })}</pre>;
  }
  const rows: [string | null, string | null][] = [];
  let removed: string[] = [];
  let added: string[] = [];
  const flush = () => {
    for (let i = 0; i < Math.max(removed.length, added.length); i++) rows.push([removed[i] ?? null, added[i] ?? null]);
    removed = [];
    added = [];
  };
  for (const line of lines) {
    if (line.startsWith("-")) removed.push(line);
    else if (line.startsWith("+")) added.push(line);
    else {
      flush();
      rows.push([line, line]);
    }
  }
  flush();
  return <div data-testid="split-diff" className="grid grid-cols-2 divide-x divide-line">
    {([0, 1] as const).map((side) => {
      let number = side === 0 ? Number(hunk.header.match(/@@ -(\d+)/)?.[1] ?? 1) : hunk.newStart;
      return <pre key={side} aria-label={side === 0 ? "Old version" : "New version"} className={`${mono} min-w-0 overflow-x-auto leading-5`}>
        {rows.map((row, i) => <div key={i} className={`flex whitespace-pre ${row[side] === null ? "bg-canvas-2" : lineClass(row[side])}`}>
          <span aria-hidden className="w-10 shrink-0 select-none px-1 text-right text-ink-3">{row[side] !== null && !row[side].startsWith("\\") ? number++ : ""}</span>
          <span className="px-2">{row[side] || " "}</span>
        </div>)}
      </pre>;
    })}
  </div>;
}

/* The selected file: its hunks, one opening for editing on a click of its
   header or `e` (j / k move), or, with Full file, the whole file in a box.
   The file's one draft (if any) is the box: at its hunk while the hunk is
   where it was, else above the hunks with its original lines, so a hunk
   that moved, merged or vanished never loses what was typed. */
function FileView({ file, split, gone, pin, editable, why, client, root, drafts, onSaved, onStale }: {
  file: FileDiff;
  split: boolean;
  /* The diff no longer lists the file; it is here for its draft alone. */
  gone: boolean;
  pin: Pinned | undefined;
  editable: boolean;
  why: string;
  client: DaemonClient;
  root: string;
  drafts: Drafts;
  onSaved(): void;
  /* The file as read no longer matches the hunks shown: read the diff again. */
  onStale(base: string): void;
}) {
  const hunks = useMemo(() => hunksOf(file), [file]);
  const [cursor, setCursor] = useState(0);
  useEffect(() => setCursor(0), [file.path]);
  const draft = drafts.get(file.path);
  // Every hunk shown must still describe the file as the checkout has it; else no new edit, and the diff is read again.
  const mismatched = useMemo(() => (pin && !file.binary && file.status !== "deleted" ? hunks.some((h) => !hunkMatches(pin.content, file, h)) : false), [pin, file, hunks]);
  useEffect(() => {
    if (mismatched && pin) onStale(pin.base);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mismatched, pin?.base]);
  const canStart = editable && !file.binary && file.status !== "deleted" && !!pin && !mismatched && !draft;
  const startHunk = (hunk: Hunk) => {
    if (!pin) return;
    const snapshot = newSide(file, hunk);
    drafts.start(file.path, { mode: "hunk", text: snapshot.join("\n"), base: pin.base, header: hunk.header, newStart: hunk.newStart, newCount: hunk.newCount, snapshot, conflict: false });
  };
  const startFull = () => {
    if (!pin) return;
    drafts.start(file.path, { mode: "full", text: pin.content, base: pin.base, header: "", newStart: 1, newCount: 0, snapshot: [], conflict: false });
  };
  const keys = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.target !== e.currentTarget || hunks.length === 0) return;
    if (e.key === "j") setCursor((c) => Math.min(c + 1, hunks.length - 1));
    else if (e.key === "k") setCursor((c) => Math.max(c - 1, 0));
    else if (e.key === "e" && canStart) startHunk(hunks[cursor]);
    else if (e.key === "o" && canStart) startFull();
    else return;
    e.preventDefault();
  };
  // The draft's hunk, where the diff still has it (same header, same place); else the draft shows above.
  const at = draft?.mode === "hunk" ? hunks.findIndex((h) => h.header === draft.header) : -1;
  const editor = draft ? <DraftEditor client={client} root={root} path={file.path} draft={draft} pin={pin} drafts={drafts} onSaved={onSaved} /> : null;
  const off = `Editing is off: ${file.status === "deleted" ? "the file is deleted" : file.binary ? "a binary file" : mismatched ? "the file changed since the diff was read" : draft ? "finish or discard the edit under way first" : why}`;
  return (
    <div className="flex min-w-0 flex-1 flex-col overflow-auto outline-none" data-testid="file-diff" tabIndex={0} onKeyDown={keys}>
      <div className={`sticky top-0 z-10 flex items-center gap-s1 border-b border-line bg-canvas-2 px-s2 py-1 ${mono}`}>
        {/* The folder gives way first: the file's own name always stays whole. */}
        <span className="flex min-w-0 flex-1" data-testid="file-title">
          {file.oldPath ? <span className="min-w-0 truncate" title={`${file.oldPath} → ${file.path}`}>{`${file.oldPath} → ${file.path}`}</span> : <>
            {file.path.includes("/") && <span className="min-w-0 shrink-[100] truncate text-ink-3">{file.path.slice(0, file.path.lastIndexOf("/") + 1)}</span>}
            <span className="min-w-0 truncate">{file.path.slice(file.path.lastIndexOf("/") + 1)}</span>
          </>}
        </span>
        {gone && (
          <span className="shrink-0 font-sans text-xs text-ink-3" data-testid="file-gone">
            {GONE} · your edit is kept until you save or discard it
          </span>
        )}
        {hunks.length > 0 && draft?.mode !== "full" && (
          <span className="shrink-0 font-sans text-xs text-ink-3">
            {hunks.length} {hunks.length === 1 ? "hunk" : "hunks"}
          </span>
        )}
        <button
          type="button"
          role="switch"
          aria-checked={draft?.mode === "full"}
          aria-label="Full file"
          className={`shrink-0 rounded-md px-s1 py-px font-sans text-xs ${draft?.mode === "full" ? "bg-surface-2 text-ink" : "text-ink-2 hover:bg-surface-2 hover:text-ink"} disabled:opacity-50`}
          disabled={!canStart && draft?.mode !== "full"}
          title={canStart ? "Edit the whole file in a box" : draft?.mode === "full" ? "The whole file is being edited: save or discard it" : off}
          onClick={() => canStart && startFull()}
        >
          Full file
        </button>
      </div>
      {mismatched && !draft && (
        <div className="flex flex-wrap items-center gap-s1 border-b border-line bg-here-block px-s2 py-1 font-sans text-xs text-fail" role="alert" data-testid="file-stale">
          <span>{file.path} changed since the diff was read; the hunks shown no longer describe it, so nothing can be edited from them.</span>
          <button type="button" className={`${button} px-s1 py-0.5 text-xs`} onClick={onSaved}>
            Reload the diff
          </button>
        </div>
      )}
      {draft?.mode === "full" ? (
        editor
      ) : (
        <>
          {draft?.mode === "hunk" && at < 0 && (
            <section className="border-b border-line" data-testid="draft-moved" aria-label={`Your edit of ${draft.header}`}>
              <div className={`${mono} flex items-center gap-s1 bg-surface-2 px-s2 leading-5 text-ink-2`}>
                <span className="min-w-0 flex-1 truncate">{draft.header}</span>
                <span className="shrink-0 font-sans text-xs opacity-[var(--dim)]">your edit · the hunk has moved or is gone; these were its lines</span>
              </div>
              <pre className={`${mono} max-h-40 overflow-auto bg-canvas-2 leading-5 text-ink-3`} data-testid="draft-snapshot">
                {draft.snapshot.map((line, i) => (
                  <div key={i} className="px-s2 whitespace-pre">
                    {line || " "}
                  </div>
                ))}
              </pre>
              {editor}
            </section>
          )}
          {file.binary ? (
            <p className="p-s2 text-ink-3">Binary file.</p>
          ) : hunks.length === 0 ? (
            <pre className={`${mono} leading-5`}>
              {file.lines.map((line, i) => (
                <div key={i} className={`px-s2 whitespace-pre ${lineClass(line)}`}>
                  {line || " "}
                </div>
              ))}
            </pre>
          ) : (
            hunks.map((hunk, h) => (
              <section key={hunk.start} className={h === cursor ? "bg-here in-focus-visible:ring-1 in-focus-visible:ring-inset in-focus-visible:ring-ink-2" : ""} data-testid="hunk" data-editing={at === h} aria-label={hunk.header}>
                <button
                  type="button"
                  className={`${mono} flex w-full items-center gap-s1 border-t border-line px-s2 text-left leading-5 ${at === h ? "bg-surface-2 text-ink" : "bg-canvas-2 text-ink-2"} ${canStart ? "cursor-pointer" : "cursor-default"}`}
                  disabled={!canStart && at !== h}
                  title={canStart ? "Edit this hunk's new side" : at === h ? `Being edited: ${shortcut("⌘S")} saves, Discard drops it` : off}
                  onClick={() => {
                    setCursor(h);
                    if (canStart) startHunk(hunk);
                  }}
                >
                  <span className="min-w-0 flex-1 truncate">{hunk.header}</span>
                  {(canStart || at === h) && <span className="shrink-0 font-sans text-xs opacity-[var(--dim)]">{at === h ? `editing the new side · ${shortcut("⌘S")} save · esc discard` : "click or e to edit"}</span>}
                </button>
                {at === h ? (
                  editor
                ) : (
                  <HunkLines file={file} hunk={hunk} split={split} />
                )}
              </section>
            ))
          )}
        </>
      )}
    </div>
  );
}

/* A box and its save bar: ⌘S saves, Escape discards; the engine's refusal shows in the bar. */
export function EditBox({ ariaLabel, text, setText, busy, saveable = true, error, conflict = null, onSave, onDone, onCopy, onReload, what, testId = "hunk-editor" }: {
  ariaLabel: string;
  text: string;
  setText(v: string): void;
  busy: boolean;
  /* False while a save can't go: the text stays, Save waits. */
  saveable?: boolean;
  error: string | null;
  /* The file changed since the edit started: said in one line, with Copy my edit / Discard / Reload. */
  conflict?: string | null;
  onSave(): void;
  onDone(): void;
  onCopy?(): void;
  onReload?(): void;
  what: string;
  testId?: string;
}) {
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    box.current?.focus();
  }, []);
  const keys = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      e.stopPropagation();
      onSave();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      onDone();
    }
  };
  return (
    <div className="flex min-h-0 flex-col" data-testid={testId}>
      <textarea ref={box} className={`${mono} w-full resize-y border border-line focus:border-ink-2 bg-canvas px-s2 py-1 leading-5 text-ink outline-none`} aria-label={ariaLabel} rows={Math.min(40, Math.max(3, text.split("\n").length))} spellCheck={false} value={text} disabled={busy} onChange={(e) => setText(e.target.value)} onKeyDown={keys} />
      <div className="flex flex-wrap items-center gap-s1 border-y border-line bg-surface-2 px-s2 py-1 font-sans text-xs text-ink-2" data-testid="save-bar">
        {conflict ? (
          <span className="font-medium text-fail" role="alert" data-testid="draft-conflict">
            {conflict}
          </span>
        ) : (
          <span>{what}</span>
        )}
        {error && (
          <span className="text-fail" role="alert">
            {error}
          </span>
        )}
        <span className="flex-1" />
        {conflict ? (
          <>
            <button type="button" className={`${button} px-s1 py-0.5 text-xs`} onClick={onCopy}>
              Copy my edit
            </button>
            <button type="button" className={`${quiet} text-xs`} onClick={onDone}>
              Discard
            </button>
            <button type="button" className={`${quiet} text-xs`} onClick={onReload}>
              Reload
            </button>
          </>
        ) : (
          <>
            <LoadingButton className={`${button} px-s1 py-0.5 text-xs`} busy={busy} disabled={busy || !saveable} onClick={onSave}>
              Save <kbd className="ml-1 font-mono text-[10px] opacity-[var(--dim)]">{shortcut("⌘S")}</kbd>
            </LoadingButton>
            <button type="button" className={`${quiet} text-xs`} disabled={busy} onClick={onDone}>
              Discard <kbd className="ml-1 font-mono text-[10px] opacity-[var(--dim)]">esc</kbd>
            </button>
          </>
        )}
      </div>
    </div>
  );
}

export const COMMIT = "Your edit becomes a commit on the session branch.";

/* Whether `lines` are what `content` has from line `start` (1-based). */
const linesAt = (content: string, start: number, lines: string[]): boolean => {
  const all = (content.endsWith("\n") ? content.slice(0, -1) : content).split("\n");
  return lines.every((line, i) => all[start - 1 + i] === line);
};

/* The file's draft in its box. A save goes against the blob the draft
   started from: the file as it then stands is read first, and one that
   moved on (another blob, or the hunk's lines no longer where they were)
   is a conflict, not a write; the engine refuses the rest with its 409.
   In conflict the box keeps its text and offers Copy my edit, Discard and
   Reload. A file read again meanwhile (the pin missing, or another blob)
   never changes the text. */
function DraftEditor({ client, root, path, draft, pin, drafts, onSaved }: { client: DaemonClient; root: string; path: string; draft: Draft; pin: Pinned | undefined; drafts: Drafts; onSaved(): void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The file read again at another blob, or not readable at all any more (gone from the checkout): a conflict.
  const conflict = draft.conflict || (pin !== undefined && (pin === null || pin.base !== draft.base));
  useEffect(() => {
    if (conflict && !draft.conflict) drafts.update(path, { conflict: true });
  }, [conflict, draft.conflict, drafts, path]);
  const hunk: Hunk = { header: draft.header, start: 0, end: 0, newStart: draft.newStart, newCount: draft.newCount };
  const save = async () => {
    if (busy || conflict) return;
    setBusy(true);
    setError(null);
    try {
      if (draft.mode === "hunk") {
        const got = await client.sessionFile(root, path);
        if (got.base !== draft.base || !linesAt(got.content, draft.newStart, draft.snapshot)) throw new DaemonError("stale", CONFLICT, 409);
        await client.putSessionFile(root, { path, content: splice(got.content, hunk, draft.text.split("\n")), base: draft.base });
      } else {
        await client.putSessionFile(root, { path, content: draft.text, base: draft.base });
      }
      drafts.clear(path);
      onSaved();
    } catch (e) {
      if (e instanceof DaemonError && e.code === "stale") drafts.update(path, { conflict: true });
      else setError(refusal(e));
    } finally {
      setBusy(false);
    }
  };
  const copy = () => {
    void navigator.clipboard?.writeText(draft.text).catch(() => undefined);
  };
  const what = draft.mode === "hunk" ? COMMIT : `The whole of ${path}; ${COMMIT.toLowerCase()}`;
  return (
    <EditBox
      ariaLabel={draft.mode === "hunk" ? `Edit ${path} ${draft.header}` : `Edit ${path}`}
      text={draft.text}
      setText={(t) => drafts.update(path, { text: t })}
      busy={busy}
      saveable={!conflict}
      error={error}
      conflict={conflict ? CONFLICT : null}
      onSave={() => void save()}
      onDone={() => drafts.clear(path)}
      onCopy={copy}
      onReload={onSaved}
      what={what}
      testId={draft.mode === "hunk" ? "hunk-editor" : "file-editor"}
    />
  );
}

/* A file to add to the branch: its path, then its content, the sheet's
   new-file draft. It clears only when the file is written or the person
   discards it: looking at another file, or the PR step, keeps it. */
function NewFile({ client, root, draft, drafts, onSaved, onDone }: { client: DaemonClient; root: string; draft: Draft; drafts: Drafts; onSaved(path: string): void; onDone(): void }) {
  const path = draft.header;
  // The write under way is the draft's, not this box's: the box locks for it wherever the person goes meanwhile.
  const busy = !!draft.saving;
  const save = async () => {
    if (busy) return;
    if (!path.trim()) {
      drafts.update(NEW_KEY, { refused: "Name the file first." });
      return;
    }
    const sent = { path: path.trim(), text: draft.text };
    drafts.update(NEW_KEY, { saving: sent, refused: undefined });
    try {
      await client.putSessionFile(root, { path: sent.path, content: sent.text });
      // Written: the draft goes only if it still is what was sent; newer work (none can be typed while locked,
      // but a draft started over after a discard could be) stays.
      drafts.clear(NEW_KEY, (d) => d.header.trim() === sent.path && d.text === sent.text);
      drafts.update(NEW_KEY, { saving: undefined });
      onSaved(sent.path);
    } catch (e) {
      drafts.update(NEW_KEY, { saving: undefined, refused: refusal(e) });
    }
  };
  const discard = () => {
    if (busy) return;
    drafts.clear(NEW_KEY);
    onDone();
  };
  return (
    <div className="flex min-w-0 flex-1 flex-col" data-testid="new-file-editor">
      <label className={`flex items-center gap-s1 border-b border-line bg-canvas-2 px-s2 py-1 text-xs text-ink-2`}>
        New file
        <input className={`${field} ${mono} flex-1 py-0.5`} aria-label="New file path" placeholder="path/in/the/repo.ext" value={path} disabled={busy} onChange={(e) => drafts.update(NEW_KEY, { header: e.target.value })} autoFocus />
      </label>
      <EditBox ariaLabel="New file content" text={draft.text} setText={(t) => drafts.update(NEW_KEY, { text: t })} busy={busy} error={draft.refused ?? null} onSave={() => void save()} onDone={discard} what={busy ? "Writing the file…" : "A new file on the session branch."} testId="file-editor" />
    </div>
  );
}
