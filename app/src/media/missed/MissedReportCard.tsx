import { useContext, useEffect, useId, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { Sheet } from "../../components/Sheet";
import { CloseIcon } from "../../components/icons";
import { StoreContext } from "../../store/useStore";
import { machine } from "../../lib/platform";
import { formatTime, useTimeFormat } from "../../lib/timeFormat";
import { AtIcon, RepliesIcon, TagIcon } from "../icons";
import { LaunchNavIcon } from "../launch/icons";
import { button, main } from "../parts";
import type { MissedEvent, MissedReport } from "./types";
import "./report.css";

const icons = { launch: LaunchNavIcon, question: RepliesIcon, release: TagIcon, mention: AtIcon };
const link = "inline-flex min-h-7 items-center rounded-[var(--m-r-sm)] text-[13px] font-medium text-ink-2 underline decoration-line-strong underline-offset-4 hover:text-ink";

function EventLine({ event }: { event: MissedEvent }) {
  const Icon = icons[event.kind];
  // The daemon writes a launch slot's time in its line as 14:30 (media/missed.py `_slots`).
  const line = event.kind === "launch"
    ? event.line.replace(/\d\d:\d\d(?= launch slot went by)/, formatTime(new Date(event.time))) : event.line;
  return (
    <li className="flex items-start gap-3 py-2">
      <Icon className="mt-1 shrink-0 text-ink-3" />
      <span className="min-w-0 wrap-anywhere">{line}</span>
    </li>
  );
}

type ReportClient = Pick<DaemonClient, "mediaMissed" | "dismissMediaMissed" | "draftMediaMissed" | "notifyMediaHosting">;
type Action = "draft" | "dismiss" | "interest";

function Card({ report, client, onChanged }: { report: MissedReport; client: ReportClient; onChanged(action: Action): void }) {
  useTimeFormat();
  const title = useId();
  const [sheet, setSheet] = useState<"hosting" | "research" | null>(null);
  const [busy, setBusy] = useState<Action | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [drafted, setDrafted] = useState(0);
  const [interested, setInterested] = useState(false);

  const act = async (action: Action) => {
    setBusy(action);
    setError(null);
    try {
      if (action === "draft") {
        const result = await client.draftMediaMissed(report.id);
        setDrafted(result.drafted);
        if (!result.drafted && result.report?.canDraft) setError("Encore couldn’t prepare a draft yet.");
      } else if (action === "dismiss") {
        await client.dismissMediaMissed(report.id);
      } else {
        await client.notifyMediaHosting();
        setInterested(true);
      }
      onChanged(action);
    } catch {
      setError(action === "interest" ? "Encore couldn’t save your interest." : "Encore couldn’t update this report.");
    } finally {
      setBusy(null);
    }
  };

  const saved = report.interested || interested;
  return (
    <article aria-labelledby={title} className="media-missed-card mb-s4 rounded-[var(--m-r-lg)] p-4 text-sm leading-6 text-ink sm:px-6 sm:py-5">
      <header className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <h2 id={title} className="text-[15px] leading-6 font-semibold">While your {machine()} was aslee&#112;</h2>
          <p className="text-[13px] leading-5 text-ink-2 tabular-nums">
            <time dateTime={report.start}>{formatTime(new Date(report.start))}</time> to <time dateTime={report.end}>{formatTime(new Date(report.end))}</time>
          </p>
        </div>
        <button type="button" aria-label="Dismiss report" className="btn btn-quiet -mr-1.5 size-7 shrink-0 p-0" disabled={busy !== null} onClick={() => void act("dismiss")}>
          <CloseIcon size={14} />
        </button>
      </header>
      <ul className="my-3 divide-y divide-line border-t border-line">{report.events.map((event, index) => <EventLine key={`${event.kind}:${event.time}:${index}`} event={event} />)}</ul>
      <footer className="space-y-3 border-t border-line pt-s2">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          {/* a plain button: Today's one main action is Review */}
          {report.canDraft && <button type="button" className={button} disabled={busy !== null} onClick={() => void act("draft")}>
            {busy === "draft" ? `Drafting on your ${machine()}…` : "Draft them now"}
          </button>}
          {drafted > 0 && <span role="status" className="text-[13px] text-ink-2">{drafted === 1 ? "1 draft made" : `${drafted} drafts made`}</span>}
          <button type="button" className={link} onClick={() => { setError(null); setSheet("research"); }}>Why this matters</button>
        </div>
        <p className="flex flex-wrap items-baseline gap-x-2 text-[13px] text-ink-2"><span>brindle can draft while your laptop is closed.</span> <button type="button" className={link} onClick={() => { setError(null); setSheet("hosting"); }}>Learn more</button></p>
        {error && !sheet && <p role="alert" className="text-ink-2">{error}</p>}
      </footer>
      {sheet === "hosting" && (
        <Sheet fixed label="Hosted drafting" title="Hosted drafting" onClose={() => setSheet(null)} footer={
          <button type="button" className={main} disabled={saved || busy !== null} onClick={() => void act("interest")}>
            {saved ? "Interest saved" : "Notify me"}
          </button>
        }>
          <div className="media-missed-card space-y-s2 rounded-[var(--m-r-lg)] p-5 sm:p-s3">
            <p className="max-w-prose text-sm leading-6 text-ink-2">When it’s ready, brindle’s servers can draft posts and replies while your {machine()} is closed. Review them when you’re back.</p>
            <ul className="divide-y divide-line border-y border-line text-sm text-ink-2">
              <li className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 py-3"><strong className="font-semibold text-ink">$20 a month</strong><span>20 drafts and 100 replies</span></li>
              <li className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 py-3"><strong className="font-semibold text-ink">$200 a month</strong><span>250 drafts and 1,500 replies</span></li>
            </ul>
            {error && <p role="alert" className="text-ink-2">{error}</p>}
          </div>
        </Sheet>
      )}
      {sheet === "research" && (
        <Sheet fixed label="Why this matters" title="Why this matters" onClose={() => setSheet(null)}>
          <ul className="media-missed-card space-y-3 rounded-[var(--m-r-lg)] p-5 text-sm leading-6 text-ink-2 sm:p-s3">
            <li>X posts in one study got half their first-day views in about 80 minutes.</li>
            <li>In a survey of Twitter users, most people expected a reply to a complaint within an hour.</li>
            <li>Hacker News gives newer stories more weight, so launch visibility can fade quickly.</li>
          </ul>
        </Sheet>
      )}
    </article>
  );
}

export function MissedReportCard({ client, onDrafted }: { client: ReportClient; onDrafted(): void }) {
  const [loaded, setLoaded] = useState<{ client: ReportClient; report: MissedReport | null }>();
  const [revision, setRevision] = useState(0);
  const store = useContext(StoreContext);
  useEffect(() => {
    if (!store) return;
    const version = () => {
      const state = store.getState();
      const change = state.recent.reduce((id, event) => event.kind === "media.missed_changed" ? event.id : id, 0);
      return `${state.connectionOpens}:${change}`;
    };
    let previous = version();
    return store.subscribe(() => {
      const next = version();
      if (next !== previous) {
        previous = next;
        setRevision((r) => r + 1);
      }
    });
  }, [store]);
  useEffect(() => {
    let current = true;
    client.mediaMissed().then(({ report }) => {
      if (current) setLoaded({ client, report });
    }, () => {});
    return () => { current = false; };
  }, [client, revision]);
  const report = loaded?.client === client ? loaded.report : null;
  return report && <Card key={report.id} report={report} client={client} onChanged={(action) => {
    setRevision((r) => r + 1);
    if (action === "draft") onDrafted();
  }} />;
}
