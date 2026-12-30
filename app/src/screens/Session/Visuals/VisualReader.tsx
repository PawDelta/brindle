/* An open visual takes the whole window (design/visualizer-build-plan-amendments.md item 1): the
   sidebar and the session's bar hide, and the terminal stays mounted behind, hidden: it keeps
   streaming, and its scrollback and draft survive. Back or Esc returns to the session as it was;
   Esc pressed inside the page reaches the host as the page's brindle.esc.

   The page is in a labelled "sandboxed · no network" border, so nothing it draws passes for
   brindle's own (a kept doc's reader, `bleed`, draws no border). A choice it posts only highlights an option in the answer bar; the answer goes
   from the bar's Send, a real click on host chrome, with an option id or the person's own
   text. Messages from any other visual, or an older revision, are dropped. */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ComponentType, type ReactNode, type RefObject } from "react";
import { useTopEffect } from "../../../lib/inFront";
import { DaemonError, type DaemonClient, type Plan, type VisualDTO } from "../../../api/client";
import { isTauri } from "@tauri-apps/api/core";
import { clipboardAttachments, listenForDrops, type Attachment } from "../../../api/attachments";
import { LoadingButton } from "../../../components/LoadingButton";
import { button, field, main, mono } from "../../../components/ui";
import type { PlanDocClient, PlansClient, VisualsClient } from "./client";
import { BackButton, BackOwnsEscape, KeepButton, VisualAuthor,fileAttachment, fileName, message, useEscBack, useMarkVisualRead } from "./chrome";
import { PlanReader } from "./PlanReader";
import { VisualFrame, ZoomControls, frameMessage, sameSource, useZoom, zoomKey, zoomWheel, type VisualFrameProps, type VisualSource } from "./frame";
import { ExportButton } from "./ExportButton";
import type { ExportClient } from "../../Knowledge/ExportMenu";
import { ReaderOwnership } from "../../Library/PlanOwnership";
import { InlineChoices } from "./InlineChoices";

/* Snapshot attempts are numbered across every reader, not per reader: a reader that goes parks its
   page (NativeFrame), and the next reader of that revision gets the same page and the shell's same
   ask slot back, so a late reply to the old reader's ask must not carry the new reader's number.
   Started from the clock so a reload of the app's page doesn't count from the start again either. */
let lastSnapshotAttempt = Date.now();
const nextSnapshotAttempt = () => ++lastSnapshotAttempt;

/* The reader's frame and chrome, the session's and Knowledge's (read-only) alike. */
export function ReaderChrome({ title, source, missing, meta, actions, onBack, backLabel = "Back", asking, onChoice, footer, Frame = VisualFrame, exportClient, repo, bleed, inline, panel, frameKey, onEscape, onStep }: {
  inline?: (zoom: number, snapshotRequest: number, onSnapshot: (html: string) => void) => ReactNode;
  /* A kept doc's own reader: the page takes the whole area under the toolbar (no padding, border
     or label), with `meta` beside the title and the zoom in the toolbar, before the actions. */
  bleed?: boolean;
  /* Beside the page, under it where the reader is narrow (HistoryPanel). */
  panel?: ReactNode;
  /* A change loads the page again where the source alone wouldn't say it changed. */
  frameKey?: string;
  /* What Esc does instead of going back. */
  onEscape?(): void;
  /* Up or down pressed inside a page that had nothing to scroll. */
  onStep?(dir: "up" | "down"): void;
  exportClient?: ExportClient;
  repo?: string;
  title: string;
  source: VisualSource | null;
  /* What shows with no source: still loading, or gone (the default). */
  missing?: ReactNode;
  /* The line in the border's corner: id, revision, who published it. */
  meta: ReactNode;
  actions?: ReactNode;
  onBack(): void;
  /* Back's own words, where "Back" alone wouldn't say where to. */
  backLabel?: string;
  /* The agent asked something new while this was open: a sap badge on Back. */
  asking?: boolean;
  onChoice?(option: string): void;
  footer?: ReactNode;
  Frame?: ComponentType<VisualFrameProps>;
}) {
  // A snapshot answers one ask (its attempt, the snapshotRequest it was made for): a late answer to
  // an earlier ask never stands in for, or fails, the one Export is waiting on now.
  type Snapshot = { source: VisualSource; attempt: number } & ({ html: string } | { failed: true });
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [snapshotRequest, setSnapshotRequest] = useState(0);
  const asked = useRef(0);
  const back = useEscBack(onEscape ?? onBack);
  const [exporting, setExporting] = useState(false);
  const answered = (next: Snapshot) => { if (next.attempt === asked.current) setSnapshot(next); };
  const posted = (data: unknown, from: VisualSource) => {
    if (!source || !sameSource(from, source)) return;
    const m = frameMessage(data);
    if (m?.type === "brindle.esc") back.current();
    else if (m?.type === "brindle.step") onStep?.(m.dir);
    else if (m?.type === "choice") onChoice?.(m.option);
    else if (m?.type === "brindle.zoom") step({ dir: m.dir, factor: m.factor, x: m.x, y: m.y });
    else if (m?.type === "brindle.snapshot") answered({ source: from, attempt: m.attempt, html: m.html });
    else if (m?.type === "brindle.snapshot.failed") answered({ source: from, attempt: m.attempt, failed: true });
  };
  const current = snapshot && source && sameSource(snapshot.source, source) && snapshot.attempt === snapshotRequest ? snapshot : null;
  const { zoom, anchor, step } = useZoom();
  // Pinch and ⌘-scroll over the reader's own DOM (React's onWheel is passive, so a native listener).
  const sandbox = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const element = sandbox.current;
    if (!element) return;
    const wheel = (event: WheelEvent) => {
      const dir = zoomWheel(event);
      if (!dir) return;
      event.preventDefault();
      step(dir);
    };
    element.addEventListener("wheel", wheel, { passive: false });
    return () => element.removeEventListener("wheel", wheel);
  }, [step]);
  // ⌘+ ⌘− ⌘0 only while focus is in this reader (the page's own keys come as brindle.zoom). The reader
  // takes focus when it opens with nothing focused, so the keys work at once; a hidden one never has it.
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!document.activeElement || document.activeElement === document.body) root.current?.focus({ preventScroll: true });
  }, []);
  const zoomControls = source && <ZoomControls zoom={zoom} onZoom={step} />;
  return (
    <div ref={root} tabIndex={-1} className="@container/history flex min-h-0 min-w-0 flex-1 flex-col outline-none" data-testid="visual-reader"
      onKeyDown={(event) => {
        const dir = zoomKey(event.nativeEvent);
        if (!dir) return;
        event.preventDefault();
        step(dir);
      }}>
      {/* One toolbar: Back (Esc) and the title on the left, the visual's own actions on the right. */}
      <header className={`flex flex-wrap items-center gap-x-2 gap-y-1 px-s2 ${bleed ? "py-1.5" : "pt-2.5"}`}>
        <BackOwnsEscape.Provider value={!onEscape}><BackButton onBack={onBack} label={backLabel} asking={asking} /></BackOwnsEscape.Provider>
        <span className="mx-1 h-5 w-px bg-line" aria-hidden />
        <div className="flex min-w-0 flex-1 items-baseline gap-3">
          <h2 className="min-w-0 truncate text-[15px] font-semibold tracking-[-0.01em]">{title}</h2>
          {bleed && <span className="min-w-0 truncate text-[13px] text-ink-2">{meta}</span>}
        </div>
        {bleed && <span className={`${mono} mr-2 text-[11px] text-ink-3`}>{zoomControls}</span>}
        {actions}
        {exportClient && source?.kind === "session" && <ExportButton key={`${source.id}:${source.rev}`} client={exportClient} repo={repo}
          open={exporting} onOpenChange={setExporting}
          source={current && "html" in current ? { kind: "visual", id: source.id, rev: source.rev, html: current.html } : null}
          snapshotFailed={!!current && "failed" in current}
          onRequestSnapshot={() => { asked.current = nextSnapshotAttempt(); setSnapshot(null); setSnapshotRequest(asked.current); }} />}
      </header>
      {/* `contents` with no panel, so opening one never remounts the page. */}
      <div className={panel ? "flex min-h-0 flex-1 flex-col border-t border-line @min-[900px]/history:flex-row" : "contents"}>
        <div className={`flex min-h-0 min-w-0 flex-1 flex-col ${bleed ? "" : "p-s2"}`}>
          <div className={`flex min-h-0 flex-1 flex-col overflow-hidden ${bleed ? (panel ? "" : "border-t border-line") : "rounded-lg border border-line-strong"}`} data-testid="visual-sandbox" ref={sandbox}>
            {!bleed && <div className={`${mono} flex items-center justify-between gap-s2 border-b border-line px-s2 py-0.5 text-[11px] text-ink-3`}>
              <span>sandboxed · no network</span>
              <span className="flex min-w-0 items-center gap-s2">
                <span className="truncate">{meta}</span>
                {zoomControls}
              </span>
            </div>}
            {inline ? inline(zoom, snapshotRequest, html => { if (source) answered({ source, attempt: snapshotRequest, html }); }) : source ? <Frame key={`${JSON.stringify(source)}${frameKey ?? ""}`} source={source} title={title} zoom={zoom} zoomAnchor={anchor} onMessage={posted} snapshotRequest={snapshotRequest} covered={exporting} /> : <p className="p-s3 text-sm text-ink-3">{missing ?? "This doc isn't here any more."}</p>}
          </div>
        </div>
        {panel}
      </div>
      {footer}
    </div>
  );
}

/* A session's plan, or a draft opened from the Library. A never-shared one may have a saved copy in the Library, shared or marked shipped there:
   the Library is asked first, and offers its own Mark or Undo shipped where the mark is its to keep. */
export function SessionPlan(props: Omit<Parameters<typeof PlanReader>[0], "shipElsewhere" | "onPlanState" | "onArchived">) {
  const { client, visual, repo } = props;
  const [local, setLocal] = useState<{ plan: string; phase?: Plan["phase"]; doc?: string | null; rev?: number | null } | null>(null);
  const onPlanState = useCallback((plan: string, _state: Plan["state"], phase?: Plan["phase"], doc?: string | null, rev?: number | null) => setLocal({ plan, phase, doc, rev }), []);
  const [archived, setArchived] = useState(false);
  const mine = local?.plan === visual.id ? local : null;
  const doc = mine?.doc ?? null;
  const [asked, setAsked] = useState<{ doc: string; ships: boolean } | null>(null);
  const onShips = useCallback((ships: boolean) => { if (doc) setAsked({ doc, ships }); }, [doc]);
  const shipElsewhere = !mine || (!!doc && (asked?.doc === doc ? asked.ships : mine.phase !== "shipped"));
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      {doc && <ReaderOwnership client={client as unknown as DaemonClient} docId={doc} repo={repo} readOnly={archived} shippedOnly onShips={onShips} localPhase={mine?.phase} localRev={mine?.rev} />}
      <PlanReader {...props} shipElsewhere={shipElsewhere} onPlanState={onPlanState} onArchived={setArchived} />
    </div>
  );
}

export function VisualReader({ client, visual, loading, missing, onBack, asking, onAnswered, onRead, Frame, repo }: {
  repo?: string;
  /* The engine marked this revision read. */
  onRead?(id: string, rev: number): void;
  client: VisualsClient & Pick<DaemonClient, "visualPage"> & Partial<ExportClient> & Partial<PlansClient> & Partial<PlanDocClient> & Partial<Pick<DaemonClient, "attach">>;
  /* The visual opened; null when the session has no such visual (gone, or a link to another session's). */
  visual: VisualDTO | null;
  /* The session's visuals aren't read yet. */
  loading?: boolean;
  missing?: ReactNode;
  onBack(): void;
  asking?: boolean;
  /* The engine's row after an answer or a Keep, ahead of the bus. */
  onAnswered(visual: VisualDTO): void;
  Frame?: ComponentType<VisualFrameProps>;
}) {
  const [picked, setPicked] = useState<{ key: string; option: string } | null>(null);
  const key = visual ? `${visual.id}:${visual.rev}` : "";
  const [groupPicks, setGroupPicks] = useState<{ key: string; picks: Record<string, string> }>({ key: "", picks: {} });
  const picks = groupPicks.key === key ? groupPicks.picks : {};
  const options = visual?.options ?? [];
  const sendAnswer = useRef<(() => void) | null>(null);
  const choose = (option: string) => {
    if (visual && !visual.answer && !visual.answered_in_chat && (option === "" || options.some((o) => o.id === option))) {
      setPicked((current) => current?.key === key && current.option === option ? null : { key, option });
    }
  };
  const source: VisualSource | null = visual ? { kind: "session", id: visual.id, rev: visual.rev } : null;
  const choiceVisual = visual?.choices?.length ? visual : null;
  const choiceId = choiceVisual?.id;
  const choiceRev = choiceVisual?.rev;
  const [attempt, setAttempt] = useState(0);
  // A list or action reply can replace the row without changing the page on screen.
  const pageRequest = useMemo(() => choiceId !== undefined && choiceRev !== undefined
    ? { client, id: choiceId, rev: choiceRev, attempt } : null, [client, choiceId, choiceRev, attempt]);
  const [page, setPage] = useState<{ request: typeof pageRequest; html: string | null }>();
  const html = page?.request === pageRequest ? page.html : undefined;
  useEffect(() => {
    if (!pageRequest) return;
    let live = true;
    const { client, id, rev } = pageRequest;
    void client.visualPage(id, rev).then(
      html => { if (live) setPage({ request: pageRequest, html }); },
      () => { if (live) setPage({ request: pageRequest, html: null }); },
    );
    return () => { live = false; };
  }, [pageRequest]);
  // A choice page isn't read until its frame has loaded it.
  const [loaded, setLoaded] = useState<typeof pageRequest>(null);
  useMarkVisualRead(client, choiceVisual && loaded !== pageRequest ? null : visual, onRead);
  if (visual?.kind === "plan" && client.plan && client.decidePlan) {
    // A plan is brindle's own page, rendered here from its markdown: no frame.
    return <SessionPlan client={client as VisualsClient & PlansClient & PlanDocClient & Partial<ExportClient> & Partial<Pick<DaemonClient, "attach">>} visual={visual} repo={repo} onBack={onBack} asking={asking} onChanged={onAnswered} />;
  }
  return (
    <ReaderChrome
      title={visual?.title ?? "Doc"}
      source={source}
      missing={loading ? "Loading…" : missing}
      meta={visual && <>{visual.id} · r{visual.rev} · <VisualAuthor visual={visual} /></>}
      onBack={onBack}
      asking={asking}
      onChoice={(option) => { if (options.some((o) => o.id === option)) choose(option); }}
      Frame={Frame}
      inline={choiceVisual ? (zoom, snapshotRequest, onSnapshot) => {
        if (html === undefined) return <p role="status" className="p-s3 text-sm text-ink-3">Loading page…</p>;
        if (html === null) return <div className="flex items-center gap-2 p-s3 text-sm text-ink-3">
          <p role="alert">Couldn't load this page.</p>
          <button type="button" className={button} onClick={() => setAttempt(current => current + 1)}>Try again</button>
        </div>;
        return <InlineChoices key={key} visual={choiceVisual} html={html} zoom={zoom} snapshotRequest={snapshotRequest}
          onSnapshot={onSnapshot} onLoaded={() => setLoaded(pageRequest)} onBack={onBack} onSend={() => sendAnswer.current?.()} picks={choiceVisual.answer?.picks ?? picks}
          onPick={(group, option) => setGroupPicks(current => ({ key, picks: { ...(current.key === key ? current.picks : {}), [group]: option } }))} />;
      } : undefined}
      repo={repo}
      exportClient={(!choiceVisual || typeof html === "string") && client.exportVisual && client.exportDoc && client.docPolicy && client.docExportConfig ? client as ExportClient : undefined}
      actions={
        visual && <KeepButton client={client} visual={visual} onKept={onAnswered} />
      }
      footer={visual && (options.length > 0 || !!visual.choices?.length) && <AnswerBar key={key} sendRef={sendAnswer} client={client} visual={visual} picks={picks} picked={picked?.key === key ? picked.option : null} onPick={choose} onAnswered={(answered) => {
        onAnswered(answered);
        onBack();
      }} />}
    />
  );
}

/* The question, the options as host buttons, a note, and Send. Answered: what was picked. */
function AnswerBar({ sendRef, client, visual, picked, picks, onPick, onAnswered }: { sendRef: RefObject<(() => void) | null>; client: VisualsClient & Partial<Pick<DaemonClient, "attach">>; visual: VisualDTO; picked: string | null; picks: Record<string, string>; onPick(option: string): void; onAnswered(v: VisualDTO): void }) {
  const [note, setNote] = useState("");
  // Insert text immediately so later edits and pastes keep their normal order.
  // Tag only the inserted characters: a native file result removes its filename,
  // while text-only results and clipboard errors leave the person's edits intact.
  type NoteChar = { char: string; paste?: symbol; offset?: number };
  const noteChars = useRef<NoteChar[]>([]);
  const replacedNotes = useRef(new Map<symbol, NoteChar[]>());
  const pendingPastes = useRef(0);
  const showNote = () => setNote(noteChars.current.map(part => part.char).join(""));
  const editNote = (value: string) => {
    const before = noteChars.current.map(part => part.char).join("");
    let start = 0;
    while (start < before.length && start < value.length && before[start] === value[start]) start++;
    let end = before.length;
    let nextEnd = value.length;
    while (end > start && nextEnd > start && before[end - 1] === value[nextEnd - 1]) { end--; nextEnd--; }
    noteChars.current.splice(start, end - start, ...value.slice(start, nextEnd).split("").map(char => ({ char })));
    showNote();
  };
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const noteInput = useRef<HTMLInputElement>(null);
  const active = useRef(false);
  useLayoutEffect(() => {
    active.current = true;
    return () => {
      // The bar is keyed by visual and revision; leaving or replacing it invalidates its request.
      active.current = false;
    };
  }, []);
  const [attached, setAttached] = useState<string[]>([]);
  const [uploading, setUploading] = useState(0);
  const bar = useRef<HTMLElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const options = visual.options ?? [];
  // Files go to the agent that receives the answer, and only where its provider takes them.
  const target = visual.answer_agent_id;
  const canAttach = !!client.attach && !!target && visual.accepts_files === true && !visual.answer && !visual.answered_in_chat;
  // `read` yields the files: picked and dropped files are sent as bytes, the app's clipboard files as paths.
  const upload = async (read: () => Promise<Attachment[]>) => {
    if (!canAttach) return;
    setUploading((n) => n + 1);
    setError(null);
    try {
      const files = await read();
      if (!active.current) return;
      for (const file of files) {
        const got = await client.attach!(target!, file);
        // The bar belongs to one visual revision; a result for another is dropped.
        if (!active.current) return;
        setAttached((list) => [...list, ...got.paths]);
      }
    } catch (e) {
      if (active.current) setError(`Couldn't attach the file: ${message(e)}`);
    } finally {
      if (active.current) setUploading((n) => n - 1);
    }
  };
  const uploadLatest = useRef(upload);
  uploadLatest.current = upload;
  useEffect(() => {
    if (!canAttach) return;
    let gone = false;
    let stop: (() => void) | undefined;
    // Drops reach the window, not the visual's child webview; only those released over this bar count.
    void listenForDrops((event) => {
      if (gone || event.type !== "drop") return;
      // Whose drop it is gets settled as it lands; the bytes are read under this revision's upload, which drops
      // them if the bar has moved on to another by then.
      const under = document.elementFromPoint(event.x, event.y);
      if (under && bar.current?.contains(under)) void uploadLatest.current(event.read);
    }).then((unlisten) => { if (gone) unlisten(); else stop = unlisten; }, () => undefined);
    return () => { gone = true; stop?.(); };
  }, [canAttach]);
  // Empty ids cannot be published; this host-only choice carries no option to the engine.
  const ownWords = picked === "";
  const grouped = !!visual.choices?.length;
  // Groups still without a pick: Send waits on them, so say which.
  const unpicked = grouped ? visual.choices!.filter(g => !g.options.some(o => o.id === picks[g.id])) : [];
  const canSend = (grouped ? unpicked.length === 0 : picked !== null && (!ownWords || !!note.trim())) && uploading === 0;
  const answered = visual.answer ? options.find((o) => o.id === visual.answer!.option) : null;
  const dismiss = async () => {
    if (sending) return;
    setSending(true);
    setError(null);
    try {
      const result = await client.dismissVisual(visual.id, visual.rev);
      if (!active.current) return;
      onAnswered(result);
    } catch (e) {
      if (!active.current) return;
      setError(e instanceof DaemonError && e.status === 409 ? "The agent changed this visual since you opened it. Read the new version first." : `Couldn't dismiss it: ${message(e)}`);
    } finally {
      if (active.current) setSending(false);
    }
  };
  const send = async () => {
    if (!canSend || sending) return;
    setSending(true);
    setError(null);
    try {
      // The revision on screen: the bar is keyed by it, so a newer one is a new bar.
      const result = grouped
        ? await client.answerVisual(visual.id, visual.rev, undefined, note.trim(), attached.length ? attached : undefined, picks)
        : await client.answerVisual(visual.id, visual.rev, picked || undefined, note.trim(), ...(attached.length ? [attached] : []));
      // A late response must not update or navigate away from the person's current screen.
      if (!active.current) return;
      onAnswered(result);
    } catch (e) {
      if (!active.current) return;
      setError(e instanceof DaemonError && e.status === 409 ? "The agent changed this visual since you opened it. Read the new version and answer again." : `Couldn't send the answer: ${message(e)}`);
    } finally {
      if (active.current) setSending(false);
    }
  };
  // For Enter pressed inside the page, whose keys never reach this window.
  useLayoutEffect(() => {
    sendRef.current = visual.answer || visual.answered_in_chat ? null : () => void send();
    return () => { sendRef.current = null; };
  });
  useTopEffect(() => {
    if (visual.answer || visual.answered_in_chat) return;
    const keydown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.isComposing || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      const target = event.target;
      // The note keeps normal typing and its existing Enter handler. Other editable controls do too.
      if (target instanceof HTMLElement && target.closest("input, textarea, select, [contenteditable]:not([contenteditable='false'])")) return;
      if (event.key === "Enter") {
        // Focused controls retain their own activation; the answer bar handles its chosen option.
        if (target instanceof HTMLElement && target.closest("button, a")) return;
        if (!canSend || sending) return;
        event.preventDefault();
        void send();
        return;
      }
      const index = /^[1-9]$/.test(event.key) ? Number(event.key) - 1 : -1;
      const option = grouped ? undefined : options[index];
      if (!option || sending) return;
      event.preventDefault();
      if (picked !== option.id) onPick(option.id);
    };
    window.addEventListener("keydown", keydown);
    return () => window.removeEventListener("keydown", keydown);
  });
  return (
    <footer ref={bar} className="flex flex-col gap-s1 border-t border-line px-s2 py-s1" data-testid="visual-answer">
      {visual.question && <p className="text-sm text-ink-2">{visual.question}</p>}
      {visual.answered_in_chat ? (
        <p className="text-sm" role="status" data-state="answered-in-chat">Answered in chat</p>
      ) : visual.answer ? (
        <p className="text-sm" role="status" data-testid="visual-answered">
          {visual.answer.option == null ? "You answered" : <>You picked <span className="font-semibold">{answered?.label ?? visual.answer.option}</span></>}
          {visual.answer.note && <span className="text-ink-2"> · {visual.answer.note}</span>}
          {!!visual.answer.attachments?.length && <span className="text-ink-2"> · attached {visual.answer.attachments.map(fileName).join(", ")}</span>}
        </p>
      ) : (
        <div className="flex flex-wrap items-center gap-s1" onKeyDown={(e) => {
          // Enter submits from the note, the free-text box and a chosen option; Shift+Enter and IME composition are left alone.
          if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
          // An unchecked option's Enter picks it natively (even when another option is chosen); only the chosen one sends.
          if (e.target instanceof HTMLButtonElement && e.target.getAttribute("role") === "radio" && e.target.getAttribute("aria-checked") !== "true") return;
          // Attach keeps its native activation (opening the picker).
          if (e.target instanceof HTMLButtonElement && e.target.hasAttribute("data-attach")) return;
          e.preventDefault();
          void send();
        }}>
          {!grouped && <div role="radiogroup" aria-label="Options" className="flex flex-wrap gap-1">
            {options.map((o, index) => (
              <button key={o.id} type="button" role="radio" aria-checked={picked === o.id} title={o.detail} className={`${button} ${picked === o.id ? "border-line-strong bg-here" : ""}`} onClick={() => onPick(o.id)}>
                {index < 9 && <kbd aria-hidden="true" className="mr-1 rounded-[3px] border border-line bg-surface-2 px-1 font-mono text-[10px] font-medium leading-4 text-ink-3">{index + 1}</kbd>}
                {o.label}
              </button>
            ))}
            <button type="button" role="radio" aria-checked={ownWords} className={`${button} ${ownWords ? "border-line-strong bg-here" : ""}`} onClick={() => { onPick(""); noteInput.current?.focus(); }}>
              Something else…
            </button>
          </div>}
          <input ref={noteInput} type="text" className={`${field} min-w-40 flex-1`} aria-label={ownWords ? "Your answer" : "Add a note"} placeholder={ownWords ? "Your answer" : "Add a note (optional)"} value={note} onChange={(e) => editNote(e.target.value)}
            onPaste={(e) => {
              if (!canAttach) return;
              const files = Array.from(e.clipboardData.files);
              // A text input strips CR/LF; stored characters and DOM offsets must agree.
              const rawText = e.clipboardData.getData?.("text") ?? "";
              const text = rawText.replace(/[\r\n]/g, "");
              if (isTauri()) {
                // Finder also supplies filename text; remove that insertion if native files are found.
                e.preventDefault();
                const input = e.currentTarget;
                const start = input.selectionStart ?? note.length;
                const end = input.selectionEnd ?? start;
                const paste = Symbol();
                replacedNotes.current.set(paste, text ? noteChars.current.splice(start, end - start, ...text.split("").map((char, offset) => ({ char, paste, offset }))) : []);
                showNote();
                input.value = noteChars.current.map(part => part.char).join("");
                input.setSelectionRange(start + text.length, start + text.length);
                pendingPastes.current++;
                void upload(async () => {
                  try {
                    const copied = await clipboardAttachments();
                    if (!active.current) return [];
                    if (copied.length) {
                      const selected = replacedNotes.current.get(paste) ?? [];
                      // An insertion can be split between the live note and later
                      // selections. Its earliest surviving character owns restoration.
                      let owner: NoteChar[] | undefined;
                      let offset = Infinity;
                      for (const chars of [noteChars.current, ...replacedNotes.current.values()]) {
                        for (const part of chars) {
                          if (part.paste === paste && part.offset! < offset) {
                            owner = chars;
                            offset = part.offset!;
                          }
                        }
                      }
                      const restore = (chars: NoteChar[]) => {
                        const first = chars.findIndex(part => part.paste === paste);
                        const kept = chars.filter(part => part.paste !== paste);
                        if (chars === owner) kept.splice(first, 0, ...selected);
                        return kept;
                      };
                      noteChars.current = restore(noteChars.current);
                      // Later pastes may retain this insertion in their replaced selection.
                      // Reconcile those snapshots too, so they cannot resurrect a filename.
                      for (const [other, chars] of replacedNotes.current) {
                        if (other !== paste) replacedNotes.current.set(other, restore(chars));
                      }
                      replacedNotes.current.delete(paste);
                      showNote();
                      return copied;
                    }
                    if (!rawText) return Promise.all(files.map(fileAttachment));
                    return [];
                  } finally {
                    // A committed text paste still owns its replaced selection while
                    // an earlier file lookup can restore characters inside it.
                    pendingPastes.current--;
                    if (!pendingPastes.current) replacedNotes.current.clear();
                  }
                });
              } else if (files.length) {
                e.preventDefault();
                void upload(() => Promise.all(files.map(fileAttachment)));
              }
            }} />
          {canAttach && (
            <>
              <input ref={picker} type="file" multiple hidden data-testid="visual-attach-input" onChange={(e) => { const files = Array.from(e.target.files ?? []); e.target.value = ""; if (files.length) void upload(() => Promise.all(files.map(fileAttachment))); }} />
              <button type="button" data-attach className={button} onClick={() => picker.current?.click()}>Attach</button>
            </>
          )}
          {unpicked.length > 0 && (
            <span className="text-xs text-ink-3" role="status" data-testid="visual-unpicked" data-state="needs-picks"
              data-missing={unpicked.map(g => g.id).join(" ")}
              data-remaining={unpicked.length}
              title={unpicked.map(g => g.question).join("\n")}>
              {unpicked.length === visual.choices!.length
                ? `Pick an answer in each of ${unpicked.length} ${unpicked.length === 1 ? "question" : "questions"}`
                : `${unpicked.length} ${unpicked.length === 1 ? "answer" : "answers"} remaining`}
            </span>
          )}
          <LoadingButton className={main} busy={sending} disabled={!canSend || sending} data-testid="visual-send" onClick={() => void send()}>
            Send ↵
          </LoadingButton>
          <button type="button" className={button} disabled={sending} data-testid="visual-dismiss" onClick={() => void dismiss()}>Dismiss</button>
        </div>
      )}
      {!visual.answer && !visual.answered_in_chat && (attached.length > 0 || uploading > 0) && (
        <ul className="flex flex-wrap gap-1" aria-label="Attached files">
          {attached.map((path, i) => (
            <li key={`${path}:${i}`} className="flex items-center gap-1 rounded border border-line px-1.5 text-xs">
              {fileName(path)}
              <button type="button" aria-label={`Remove ${fileName(path)}`} className="text-ink-3" onClick={() => setAttached((list) => list.filter((_, j) => j !== i))}>×</button>
            </li>
          ))}
          {uploading > 0 && <li className="text-xs text-ink-3" role="status">Uploading…</li>}
        </ul>
      )}
      {error && (
        <p role="alert" className="text-xs text-fail">
          {error}
        </p>
      )}
    </footer>
  );
}
