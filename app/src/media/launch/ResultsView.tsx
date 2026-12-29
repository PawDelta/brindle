import { useState } from "react";
import { PageHeader } from "../../components/PageHeader";
import { PAGE_HEAD, quiet, segment, SEGMENTS } from "../parts";
import { DigestView } from "./DigestView";
import { ReceiptsView, type ReceiptRange } from "./ReceiptsView";
import type { Answer, ChangeDecision, ResultsData, SendOutcome } from "./model";

/* Everything that went out, the page behind Insights: the receipts and, a switch apart, how the week went (the
   digest). What the person has done here (answers about unclear sends, the digest's change, read) is the caller's to
   hold, so it outlasts the page. */

export function BackToInsights({ onBack }: { onBack(): void }) {
  return <button type="button" onClick={onBack} className={`${quiet} -ml-3 mb-1`}><span aria-hidden="true">←</span> Insights</button>;
}

type Tab = "receipts" | "digest";

const TABS: { id: Tab; label: string }[] = [
  { id: "receipts", label: "What went out" },
  { id: "digest", label: "Your week" },
];

const RANGES: { id: ReceiptRange; label: string }[] = [
  { id: "today", label: "Today" },
  { id: "week", label: "This week" },
];

function Segmented<T extends string>({ label, items, value, onChange }: { label: string; items: { id: T; label: string }[]; value: T; onChange: (v: T) => void }) {
  return (
    <div role="group" aria-label={label} className={SEGMENTS}>
      {items.map((i) => (
        <button key={i.id} type="button" aria-pressed={i.id === value} onClick={() => onChange(i.id)} className={segment(i.id === value)}>
          {i.label}
        </button>
      ))}
    </div>
  );
}
export function ResultsView({ data, initial = "receipts", outcomes, decision, read = false, onRecord, onDecide, onMarkRead, focus, failed, onBack }: {
  data: ResultsData;
  initial?: Tab;
  outcomes?: Record<string, SendOutcome>;
  decision?: ChangeDecision | null;
  read?: boolean;
  onRecord?: (id: string, answer: Answer, link: string) => void | Promise<void>;
  onDecide?: (decision: ChangeDecision | null) => void;
  onMarkRead?: () => void | Promise<void>;
  focus?: string;
  failed?: boolean;
  onBack?(): void;
}) {
  const [tab, setTab] = useState<Tab>(initial);
  const [range, setRange] = useState<ReceiptRange>("today");
  const label = tab === "receipts" ? (range === "today" ? data.receipts.dateLabel : undefined) : data.digest?.range;
  return (
    <div className="@container min-w-0 flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        {onBack && <BackToInsights onBack={onBack} />}
        <PageHeader title={<>Everything that went out {label && <span className="ml-1 text-[13px] font-normal text-ink-2">{label}</span>}</>}>
          <Segmented label="Show" items={TABS} value={tab} onChange={setTab} />
          {tab === "receipts" && <Segmented label="Range" items={RANGES} value={range} onChange={setRange} />}
          {tab === "digest" && data.digest && (
            <button type="button" className={quiet} disabled={read} onClick={() => void onMarkRead?.()}>Mark read</button>
          )}
        </PageHeader>
      </div>
      {failed && <p role="alert" className="px-10 py-s2 text-fail">That didn't save. Try again.</p>}
      {tab === "receipts" && <ReceiptsView data={data.receipts} range={range} focus={focus} outcomes={outcomes} onRecord={onRecord} />}
      {tab === "digest" && (data.digest
        ? <DigestView data={data.digest} decision={decision} onDecide={onDecide} />
        : <p className="px-10 py-s3 text-ink-2">Your first weekly summary appears after a week of posting.</p>)}
    </div>
  );
}
