import { createContext, useContext, useId, useRef, useState, type ReactNode } from "react";
import { PageHeader } from "../../components/PageHeader";
import { ChevronRightIcon } from "../../components/icons";
import { formatTime, useTimeFormat } from "../../lib/timeFormat";
import { DateTimeFields } from "../composer/TimePicker";
import { button, CARD, danger, EMPTY, LIST, main, PAGE_HEAD, PREVIEWED, quiet, ROW_PAD, rowTone, SectionHead, Status } from "../parts";
import { EndLaunch, FIELD, LaunchForm, Marks } from "./LaunchForms";
import {
  ALL_NETWORKS, fieldsOf, fromInput, holdLine, localInput, shortDay, whenLabel,
  type EndChoice, type LaunchFields, type MadeLaunch, type MadePost, type MovePreview, type Phase, type TellReply,
} from "./made";

/* Launches: each one a thing the person makes (a name, a day, a few lines, how its posts wait), or tells Media about
   in a sentence that Media reads back before anything is made or moved. */

export interface LaunchActions {
  create(fields: LaunchFields, origin?: "made" | "sentence"): Promise<MadeLaunch>;
  update(launch: MadeLaunch, fields: Partial<LaunchFields>, keepLines?: boolean): Promise<MadeLaunch>;
  preview(launch: MadeLaunch, launchAt: string): Promise<MovePreview>;
  end(launch: MadeLaunch, choice: EndChoice): Promise<MadeLaunch>;
  live(launch: MadeLaunch): Promise<MadeLaunch>;
  post(launch: MadeLaunch, post: MadePost, action: "approve" | "send-now"): Promise<MadeLaunch>;
  move(launch: MadeLaunch, post: MadePost, at: string): Promise<MadeLaunch>;
  tell(sentence: string): Promise<TellReply>;
}

/* The actions, for rows deep in the plan. */
const ActionsContext = createContext<LaunchActions | null>(null);
const useActions = () => useContext(ActionsContext);

type Dialogs ={ kind: "new"; initial: LaunchFields; origin?: "made" | "sentence" } | { kind: "edit" } | { kind: "end" };

/* Where the page starts: for the shots and for a launch a search or Today opened. */
export interface LaunchStart { open?: string; dialog?: Dialogs; tell?: TellReply; post?: string }

export const blankLaunch = (): LaunchFields => {
  const day = new Date();
  day.setDate(day.getDate() + 7);
  day.setHours(9, 0, 0, 0);
  return { name: "", launchAt: fromInput(localInput(day.toISOString())), about: "", pageUrl: "", hold: "none", holdUntil: null, networks: ALL_NETWORKS };
};

/* ---- One launch ---- */

const PHASES: { id: Phase; title: string }[] = [{ id: "before", title: "Before" }, { id: "day", title: "Launch day" }, { id: "after", title: "After" }];

function waitsFor(launch: MadeLaunch) {
  return launch.hold === "page" ? "Waits for page" : launch.hold === "time" ? `Waits until ${shortDay(launch.holdUntil ?? launch.launchAt)}` : "Waits";
}

function State({ post, launch }: { post: MadePost; launch: MadeLaunch }) {
  if (post.status === "sent") return <Status tone="bg-pass">Sent</Status>;
  if (post.status === "previewed") return <Status tone="bg-pass">{PREVIEWED}</Status>;
  if (post.status === "scheduled") return <Status tone="bg-pass">Scheduled</Status>;
  if (post.status === "approved") return <Status tone="bg-pass">Approved</Status>;
  if (post.status === "waiting") return <Status tone="bg-sap">{waitsFor(launch)}</Status>;
  return <Status>To check</Status>;
}

function PostRow({ launch, post, selected, onSelect, act, busy }: {
  launch: MadeLaunch; post: MadePost; selected: boolean; onSelect(): void; busy: boolean;
  act(run: () => Promise<MadeLaunch>): void;
}) {
  const [at, setAt] = useState(() => localInput(post.at));
  const actions = useActions();
  const canSend = !post.locked && (post.status === "waiting" || post.status === "approved" || post.status === "scheduled");
  return (
    <li data-post={post.id} data-status={post.status} className={selected ? rowTone(true) : ""}>
      <button type="button" onClick={onSelect} aria-expanded={selected}
        className={`grid w-full grid-cols-[96px_minmax(0,1fr)_auto_160px] items-center gap-x-4 ${ROW_PAD} text-left ${selected ? "" : rowTone(false)}`}>
        <span className="text-sm tabular-nums">{whenLabel(post, launch.launchAt)}</span>
        <span className="min-w-0">
          <span className="block truncate text-sm font-medium leading-5">{post.title}</span>
          {post.flags.length > 0
            ? <span data-flagged className="block truncate text-[13px] leading-[19px] text-sap">Names a date. Check “{post.flags[0]}”</span>
            : <span className="block truncate text-[13px] leading-[19px] text-ink-2">{post.text.split("\n").slice(1).join(" ") || (post.phase === "day" ? "Launch post" : post.phase === "before" ? "Before the launch" : "Follow-up")}</span>}
        </span>
        <Marks of={post.platforms} />
        <span className="flex justify-end"><State post={post} launch={launch} /></span>
      </button>
      {selected && actions && (
        <div className="pb-4 pl-[112px]">
          <p className="whitespace-pre-line text-[15px] leading-[22px]">{post.text}</p>
          {!post.locked && (
            <div className="mt-s2 flex flex-wrap items-center gap-2">
              {post.status === "draft" && <button type="button" className={main} disabled={busy} onClick={() => act(() => actions.post(launch, post, "approve"))}>Approve</button>}
              {canSend && <button type="button" className={button} disabled={busy} onClick={() => act(() => actions.post(launch, post, "send-now"))}>Send now</button>}
              <span className="flex-1" />
              <DateTimeFields dateLabel="Move to date" timeLabel="Move to time" fieldClass={FIELD} value={at} onChange={setAt} />
              <button type="button" className={quiet} disabled={busy || !at || at === localInput(post.at)} onClick={() => act(() => actions.move(launch, post, fromInput(at)))}>Move</button>
            </div>
          )}
        </div>
      )}
    </li>
  );
}

function HoldCard({ launch, busy, act }: { launch: MadeLaunch; busy: boolean; act(run: () => Promise<MadeLaunch>): void }) {
  const actions = useActions();
  const page = (launch.pageUrl ?? "").replace(/^https?:\/\//, "");
  const emails = launch.emails.length;
  return (
    <aside aria-label="Holding" data-hold={launch.hold} className={`${CARD} p-5 text-sm`}>
      <SectionHead>{launch.state === "ended" ? "Ended" : launch.hold === "none" ? "No hold" : launch.holding ? "Holding" : "Released"}</SectionHead>
      {launch.state === "ended" && <p className="mt-2 text-ink-2">This launch has ended. Posts that went out stay in Results.</p>}
      {launch.state === "running" && launch.hold === "page" && (launch.pageLive
        ? <p className="mt-2 text-ink-2">{page} is live. Launch-day posts go at their times once you approve them.</p>
        : <>
            <p className="mt-2 text-ink-2">Launch-day posts wait until {page} is live. Encore checks every 10 minutes.</p>
            {actions && <p className="mt-s2"><button type="button" className={button} disabled={busy} onClick={() => act(() => actions.live(launch))}>It's live, send them</button></p>}
          </>)}
      {launch.state === "running" && launch.hold === "time" && (
        <p className="mt-2 text-ink-2">Launch-day posts wait until {holdLine(launch)}. Before then, Send now lets one go early.</p>
      )}
      {launch.state === "running" && launch.hold === "none" && <p className="mt-2 text-ink-2">Each post goes at its time once you approve it.</p>}
      <p className="mt-s3 border-t border-line pt-s2 text-ink-2">
        {launch.about || "Add a few lines about it and Encore writes from them."}
      </p>
      {emails > 0 && <p className="mt-2 text-[13px] text-ink-3">{emails === 1 ? "1 email goes" : `${emails} emails go`} out with it.</p>}
    </aside>
  );
}

function Plan({ launch, onBack, onEdit, onEnd, focus, busy, act }: {
  launch: MadeLaunch; onBack(): void; onEdit(): void; onEnd(): void; focus?: string; busy: boolean;
  act(run: () => Promise<MadeLaunch>): void;
}) {
  const [selected, setSelected] = useState(focus);
  const toCheck = launch.posts.filter((p) => p.status === "draft").length;
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <button type="button" onClick={onBack} className="mb-2 flex items-center gap-1 text-[13px] text-ink-2 hover:text-ink">
          <ChevronRightIcon size={13} className="rotate-180" />Launches
        </button>
        <PageHeader title={<>{launch.name} <span className="ml-1 text-[13px] font-normal text-ink-2">{launch.dateLabel}</span></>}>
          {launch.state === "running" && <button type="button" className={danger} onClick={onEnd}>End launch</button>}
          <button type="button" className={button} onClick={onEdit}>Edit</button>
        </PageHeader>
      </div>
      <div className="flex min-h-0 flex-1 flex-col gap-6 overflow-y-auto px-10 pb-s4 pt-2 min-[1100px]:grid min-[1100px]:grid-cols-[minmax(0,1fr)_320px] min-[1100px]:items-start">
        <div className="min-w-0">
          {toCheck > 0 && <p className="mb-s2 text-sm text-ink-2">{toCheck} post{toCheck === 1 ? "" : "s"} to check. Nothing goes out until you approve it.</p>}
          {launch.posts.length === 0 && <p className={EMPTY}>No posts in this launch.</p>}
          {PHASES.map(({ id, title }) => {
            const posts = launch.posts.filter((p) => p.phase === id);
            if (!posts.length) return null;
            return (
              <section key={id} aria-label={title} className="mt-s3 first:mt-0">
                <div className="pb-2"><SectionHead>{title}</SectionHead></div>
                <ul className={LIST}>
                  {posts.map((post) => (
                    <PostRow key={`${post.id}:${post.revision}`} launch={launch} post={post} busy={busy} act={act}
                      selected={selected === post.id} onSelect={() => setSelected(selected === post.id ? undefined : post.id)} />
                  ))}
                </ul>
              </section>
            );
          })}
        </div>
        <HoldCard launch={launch} busy={busy} act={act} />
      </div>
    </div>
  );
}

/* ---- Telling Media ---- */

function AskBox({ placeholder, onSend, busy }: { placeholder: string; onSend(sentence: string): Promise<boolean>; busy: boolean }) {
  const id = useId();
  const [text, setText] = useState("");
  const send = async () => {
    if (!text.trim() || busy) return;
    if (await onSend(text.trim())) setText("");
  };
  return (
    <form onSubmit={(e) => { e.preventDefault(); void send(); }}>
      <label htmlFor={id} className="mb-1 block text-[13px] text-ink-2">Tell Encore</label>
      <div className="flex items-center gap-2">
        <input id={id} className={`${FIELD} min-w-0 flex-1`} value={text}
          placeholder={placeholder} onChange={(e) => setText(e.target.value)} />
        <button type="submit" className={`${button} shrink-0`} disabled={busy || !text.trim()}>Tell Encore</button>
      </div>
    </form>
  );
}

function Reading({ sentence }: { sentence: string }) {
  return (
    <>
      <blockquote className="border-l-2 border-line-strong pl-3 text-sm text-ink-2">{sentence}</blockquote>
      <p className="mt-s2 text-sm font-medium">Encore read this as</p>
    </>
  );
}

/* A value Encore read out of the sentence: plain medium text, not a chip. */
const chip = "font-medium";

function ReadBackCard({ reply, busy, onForget, onChange, onStart }: {
  reply: Extract<TellReply, { kind: "new" }>; busy: boolean; onForget(): void; onChange(): void; onStart(): void;
}) {
  const { launch } = reply;
  const time = formatTime(new Date(launch.launchAt));
  return (
    <section aria-label="What Encore understood">
      <Reading sentence={reply.sentence} />
      <div className="mt-2">
        <dl className="grid grid-cols-[130px_1fr] gap-y-2 text-sm">
          <dt className="text-ink-2">Launch</dt><dd className="font-medium">{launch.name}</dd>
          <dt className="text-ink-2">When</dt><dd><span className={chip}>{launch.dateLabel}, {time}</span></dd>
          <dt className="text-ink-2">Stays quiet until</dt>
          <dd>{launch.hold === "none" ? <span className="text-ink-2">No hold. Posts go once you approve them.</span> : <span className={chip}>{holdLine(launch)}</span>}</dd>
          {launch.about && <><dt className="text-ink-2">About</dt><dd className="text-ink-2">{launch.about}</dd></>}
          <dt className="text-ink-2">Encore will write</dt><dd className="flex flex-wrap items-center gap-3">Posts before, on and after the day <Marks of={launch.networks} /></dd>
        </dl>
        <div className="mt-s3 flex items-center justify-end gap-2 border-t border-line pt-s2">
          <button type="button" className={quiet} onClick={onForget}>Forget it</button>
          <button type="button" className={button} onClick={onChange}>Change</button>
          <button type="button" className={main} disabled={busy} onClick={onStart}>Start the launch</button>
        </div>
      </div>
    </section>
  );
}

function ChangeCard({ reply, busy, onForget, onApply }: {
  reply: Extract<TellReply, { kind: "change" }>; busy: boolean; onForget(): void; onApply(keepLines: boolean): void;
}) {
  const { preview } = reply;
  const lines = preview ? [...new Set(preview.flagged.map((f) => f.line))] : [];
  const moving = !!preview;
  const changed = Object.keys(reply.changes).filter((key) => key !== "launchAt");
  return (
    <section aria-label="What Encore would change">
      <Reading sentence={reply.sentence} />
      <div className="mt-2 text-sm">
        <p className="text-[15px] font-medium">{moving ? `Move ${reply.name} to ${shortDay(reply.launch.launchAt)}?` : `Change ${reply.name}?`}</p>
        {moving && <p className="mt-2"><span className="text-ink-3 line-through">{shortDay(preview.from)}</span> <span className="ml-2 font-medium">{reply.launch.dateLabel}</span></p>}
        {changed.length > 0 && <p className="mt-2 text-ink-2">Changes its {changed.map((key) => ({ name: "name", about: "lines", pageUrl: "page", hold: "hold", holdUntil: "hold time", networks: "networks" } as Record<string, string>)[key] ?? key).join(", ")}.</p>}
        {moving && (
          <div className="mt-s2 border-t border-line pt-s2">
            <p>{preview.posts} post{preview.posts === 1 ? "" : "s"}{preview.emails ? ` and ${preview.emails} email${preview.emails === 1 ? "" : "s"}` : ""} move {Math.abs(preview.days) === 1 ? "one day" : `${Math.abs(preview.days)} days`}.</p>
            {lines.map((line) => (
              <p key={line} data-flagged className="mt-3 border-l-2 border-line-strong pl-3">“{line}”<span className="block text-[13px] text-ink-2">Does this move too? If so, Encore sends the post back to you to check.</span></p>
            ))}
          </div>
        )}
        <div className="mt-s3 flex justify-end gap-2">
          <button type="button" className={quiet} onClick={onForget}>Forget it</button>
          {lines.length > 0 && <button type="button" className={button} disabled={busy} onClick={() => onApply(true)}>Move, keep these lines</button>}
          <button type="button" className={main} disabled={busy} onClick={() => onApply(false)}>{moving ? "Move it all" : "Change it"}</button>
        </div>
      </div>
    </section>
  );
}

/* ---- The list ---- */

function summary(launch: MadeLaunch) {
  if (launch.state === "ended") {
    const sent = launch.posts.filter((p) => p.status === "sent").length;
    return `${sent} post${sent === 1 ? "" : "s"} sent.`;
  }
  const check = launch.posts.filter((p) => p.status === "draft").length;
  const emails = launch.emails.length;
  return `${launch.posts.length} post${launch.posts.length === 1 ? "" : "s"}${emails ? ` and ${emails} email${emails === 1 ? "" : "s"}` : ""}.${check ? ` ${check} to check.` : ""}`;
}

function state(launch: MadeLaunch): [string, string] {
  if (launch.state === "ended") return ["Ended", "bg-ink-3"];
  if (launch.holding) return [launch.hold === "page" ? "Holding until the page is live" : `Holding until ${holdLine(launch)}`, "bg-sap"];
  if (launch.posts.some((p) => p.status === "draft")) return ["To check", "bg-ink-3"];
  return ["Ready", "bg-pass"];
}

function LaunchRow({ launch, onOpen }: { launch: MadeLaunch; onOpen(): void }) {
  const [label, dot] = state(launch);
  const date = launch.state === "ended" ? launch.endedAt ?? launch.launchAt : launch.launchAt;
  return (
    <li>
      <button type="button" onClick={onOpen} data-launch={launch.id}
        className={`grid w-full grid-cols-[5.5rem_minmax(0,1fr)] items-center gap-x-4 gap-y-1 @min-[520px]:grid-cols-[5.5rem_minmax(0,1fr)_auto] ${ROW_PAD} text-left ${rowTone(false)}`}>
        <time dateTime={date} className="font-mono text-[13px] text-ink-2">{shortDay(date)}</time>
        <span className="min-w-0">
          <span className="block truncate text-sm font-medium leading-5">{launch.name}</span>
          <span className="block text-[13px] leading-[19px] text-ink-2">{summary(launch)}</span>
        </span>
        <Status tone={dot} className="col-start-2 !whitespace-normal @min-[520px]:col-start-auto @min-[520px]:justify-self-end">{label}</Status>
      </button>
    </li>
  );
}

export function LaunchesView(props: {
  launches: MadeLaunch[]; actions: LaunchActions; onSaved(launch: MadeLaunch): void;
  start?: LaunchStart; held?: ReactNode;
}) {
  return <ActionsContext.Provider value={props.actions}><Launches {...props} /></ActionsContext.Provider>;
}

function Launches({ launches, actions, onSaved, start, held }: {
  launches: MadeLaunch[]; actions: LaunchActions; onSaved(launch: MadeLaunch): void;
  start?: LaunchStart; held?: ReactNode;
}) {
  useTimeFormat();
  const [open, setOpen] = useState(start?.open);
  const [dialog, setDialog] = useState<Dialogs | undefined>(start?.dialog);
  const [told, setTold] = useState<TellReply | undefined>(start?.tell);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const pending = useRef(false);
  const shown = launches.find((l) => l.id === open);

  /* One change at a time: a second press while one is on its way does nothing. */
  const act = async (run: () => Promise<MadeLaunch | void>, message = "Couldn't save that. Try again.") => {
    if (pending.current) return false;
    pending.current = true;
    setBusy(true);
    setFailed(null);
    try {
      const saved = await run();
      if (saved) onSaved(saved);
      return true;
    } catch {
      setFailed(message);
      return false;
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };

  const tell = (sentence: string) => act(async () => { setTold(await actions.tell(sentence)); }, "Encore couldn't read that just now. Try saying it another way.");

  const dialogs = <>
    {dialog?.kind === "new" && (
      <LaunchForm initial={dialog.initial} onCancel={() => setDialog(undefined)} onSubmit={async (fields) => {
        const made = await actions.create(fields, dialog.origin);
        onSaved(made);
        setDialog(undefined);
        setTold(undefined);
        setOpen(made.id);
      }} />
    )}
    {dialog?.kind === "edit" && shown && (
      <LaunchForm key={shown.revision} initial={fieldsOf(shown)} launch={shown} onCancel={() => setDialog(undefined)}
        onPreview={(at) => actions.preview(shown, at)}
        onSubmit={async (fields) => { onSaved(await actions.update(shown, fields)); setDialog(undefined); }} />
    )}
    {dialog?.kind === "end" && shown && (
      <EndLaunch launch={shown} onCancel={() => setDialog(undefined)} onEnd={async (choice) => { onSaved(await actions.end(shown, choice)); setDialog(undefined); }} />
    )}
  </>;
  const alert = failed && <p role="alert" className="px-10 pb-2 text-[13px] text-fail">{failed}</p>;

  if (shown) return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Plan key={shown.id} launch={shown} focus={start?.post} busy={busy} act={(run) => void act(run)}
        onBack={() => setOpen(undefined)} onEdit={() => setDialog({ kind: "edit" })} onEnd={() => setDialog({ kind: "end" })} />
      {alert}
      {dialogs}
    </div>
  );

  const running = launches.filter((l) => l.state === "running");
  const ended = launches.filter((l) => l.state === "ended");
  const empty = launches.length === 0 && !held && !told;
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title="Launches">
          {/* one main action: New launch, until Encore reads a sentence back and its card carries it */}
          <button type="button" className={told ? button : main} onClick={() => setDialog({ kind: "new", initial: blankLaunch() })}>New launch</button>
        </PageHeader>
      </div>
      {alert}
      <div className="min-h-0 flex-1 overflow-y-auto px-10 pb-s4 pt-2">
        <div className="max-w-[760px]">
          {empty && <>
            <p className="mb-s3 text-sm text-ink-2">No launches yet</p>
          </>}
          {told?.kind === "new" && (
            <ReadBackCard reply={told} busy={busy} onForget={() => setTold(undefined)}
              onChange={() => setDialog({ kind: "new", initial: fieldsOf(told.launch), origin: "sentence" })}
              onStart={() => void act(async () => {
                const made = await actions.create(fieldsOf(told.launch), "sentence");
                setTold(undefined);
                setOpen(made.id);
                return made;
              })} />
          )}
          {told?.kind === "change" && (() => {
            const target = launches.find((l) => l.id === told.launchId);
            return target && <ChangeCard reply={told} busy={busy} onForget={() => setTold(undefined)} onApply={(keepLines) => void act(async () => {
              const saved = await actions.update(target, told.changes, keepLines);
              setTold(undefined);
              setOpen(saved.id);
              return saved;
            })} />;
          })()}
          <div className={told ? "mt-s4" : ""}>
            <AskBox busy={busy} onSend={tell}
              placeholder={told ? "Add or change something" : empty ? "Winter Blend launches Thursday at 9" : "Describe a launch or a change"} />
          </div>
        </div>
        {running.length > 0 && (
          <section aria-label="Coming up" className="mt-s4">
            <div className="pb-2"><SectionHead count={running.length}>Coming up</SectionHead></div>
            <ul className={`@container ${LIST}`}>
              {running.map((l) => <LaunchRow key={l.id} launch={l} onOpen={() => setOpen(l.id)} />)}
            </ul>
          </section>
        )}
        {held}
        {ended.length > 0 && (
          <section aria-label="Ended" className="mt-s4">
            <div className="pb-2"><SectionHead count={ended.length}>Ended</SectionHead></div>
            <ul className={`@container ${LIST}`}>
              {ended.map((l) => <LaunchRow key={l.id} launch={l} onOpen={() => setOpen(l.id)} />)}
            </ul>
          </section>
        )}
      </div>
      {dialogs}
    </div>
  );
}
