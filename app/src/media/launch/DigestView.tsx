import { CheckIcon } from "../../components/icons";
import { ArrowUpRightIcon } from "../icons";
import { CARD, LIST, main, PlatformMark, quiet, ROW_PAD, SectionHead } from "../parts";
import type { ChangeDecision, DigestData } from "./model";

/* The week's summary: the week in four numbers, each account's figures, what worked, and the one change
   suggested for next week, which the person takes or leaves. */

const n = (v: number) => v.toLocaleString("en-US");

/* Where a platform does not report a figure it says so: never a 0 (Bluesky shows no impressions). */
const Figure = ({ value }: { value: number | null }) =>
  value === null ? <span data-figure="missing" className="text-ink-3">Not reported</span> : <span className="font-mono">{n(value)}</span>;

function Week({ change, decision }: { change: DigestData["change"]; decision: ChangeDecision | null }) {
  const { proposed } = change;
  if (!proposed) return null;
  return (
    <div role="img" aria-label={`The week with ${proposed.time} ${decision === "taken" ? "added" : decision === "left" ? "left out" : "proposed"} on ${change.week.find((d) => d.focus)?.day}`} className="mt-s4 grid grid-cols-5 gap-2">
      {change.week.map((d) => (
        <div key={d.day} className="flex flex-col gap-2">
          <span className={`pb-1 text-center text-[13px] ${d.focus ? "font-medium text-ink" : "text-ink-3"}`}>{d.day}</span>
          {Array.from({ length: d.slots + (d.focus ? 1 : 0) }, (_, i) => {
            if (d.focus && i === d.slots) {
              return (
                <span key={i} data-proposed={decision ?? "open"} className={`flex h-[74px] flex-col justify-between rounded-md border px-2 py-1.5 ${decision === "taken" ? "border-pass/40 bg-[color-mix(in_srgb,var(--pass)_12%,transparent)]" : decision === "left" ? "border-dashed border-line-strong opacity-50" : "border-dashed border-ink-3"}`}>
                  <span className={`font-mono text-[11px] ${decision === "taken" ? "text-pass" : "text-ink"}`}>{proposed.time}</span>
                  <span className="flex items-center gap-1.5">{proposed.platforms.map((p) => <PlatformMark key={p} platform={p} size={13} />)}</span>
                </span>
              );
            }
            return <span key={i} className="h-7 rounded-md bg-[var(--m-track)]" />;
          })}
        </div>
      ))}
    </div>
  );
}

export function DigestView({ data, decision = null, onDecide }: {
  data: DigestData;
  /* What the person did with the change (held by the caller, so it outlasts this view). */
  decision?: ChangeDecision | null;
  /* Take the change into next week's plan, leave it for now, or (null) take that back. */
  onDecide?: (decision: ChangeDecision | null) => void;
}) {
  const { change } = data;
  return (
    <div className="min-h-0 flex-1 overflow-y-auto min-[1100px]:grid min-[1100px]:grid-cols-[minmax(0,1fr)_420px] min-[1100px]:gap-x-3 min-[1100px]:overflow-hidden">
      <div className="px-10 pb-s4 pt-2 min-[1100px]:overflow-y-auto min-[1100px]:pr-3">
        <ul aria-label="The week" className="grid grid-cols-2 border-y border-line min-[1280px]:grid-cols-4">
          {data.figures.map((f) => (
            <li key={f.label} className="border-l border-line px-5 py-s2 first:border-l-0 first:pl-0 max-[1279px]:odd:border-l-0 max-[1279px]:odd:pl-0 max-[1279px]:[&:nth-child(n+3)]:border-t">
              <p className="whitespace-nowrap text-[13px] text-ink-3">{f.label}</p>
              <p className="mt-1 text-[32px] font-medium leading-[1.15] tracking-[-0.03em] tabular-nums">{f.value}</p>
              <p className="mt-0.5 flex items-center gap-1 text-[13px] text-ink-2">
                {f.up && <ArrowUpRightIcon size={13} />}
                {f.note}
              </p>
            </li>
          ))}
        </ul>

        <section aria-label="By platform" className="mt-s5">
          <div className="flex items-baseline justify-between pb-2">
            <SectionHead>By network</SectionHead>
            <span className="text-[13px] text-ink-3">As of {data.asOf}</span>
          </div>
          <div className="overflow-x-auto border-t border-line">
            <table className="w-full min-w-[640px] text-sm">
              <thead>
                <tr className="text-[13px] text-ink-3">
                  <th scope="col" className="py-2.5 pr-2 text-left font-normal">Account</th>
                  {["Posts", "Views", "Likes", "Reposts", "Replies", "Link clicks"].map((h) => <th key={h} scope="col" className="py-2.5 pl-4 text-right font-normal">{h}</th>)}
                </tr>
              </thead>
              <tbody>
                {data.platforms.map((r) => (
                  <tr key={r.account} data-platform-row={r.platform} className="border-t border-line">
                    <th scope="row" className="py-3 pr-2 text-left font-medium">
                      <span className="flex items-center gap-2.5"><PlatformMark platform={r.platform} size={17} />{r.account}</span>
                    </th>
                    <td className="pl-4 text-right"><Figure value={r.posts} /></td>
                    <td className="pl-4 text-right"><Figure value={r.views} /></td>
                    <td className="pl-4 text-right"><Figure value={r.likes} /></td>
                    <td className="pl-4 text-right"><Figure value={r.reposts} /></td>
                    <td className="pl-4 text-right"><Figure value={r.replies} /></td>
                    <td className="pl-4 text-right"><Figure value={r.clicks} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        <section aria-label="What worked" className="mt-s5">
          <div className="pb-2"><SectionHead>What worked</SectionHead></div>
          {data.summary && <p className="pb-3 text-sm text-ink-2">{data.summary}</p>}
          <ul className={data.worked.length ? LIST : ""}>
            {data.worked.map((w) => (
              <li key={w.title} className={`grid grid-cols-[84px_minmax(0,1fr)_auto] items-center gap-x-4 ${ROW_PAD}`}>
                <span className="flex flex-col gap-1.5 text-sm text-ink-2">{w.day}<PlatformMark platform={w.platform} size={14} /></span>
                <span className="min-w-0">
                  <span className="block truncate text-sm font-medium leading-5">{w.title}</span>
                  <span className="block truncate text-[13px] leading-[19px] text-ink-2">{w.detail}</span>
                </span>
                <span className="whitespace-nowrap text-right"><span className="font-mono text-[22px] font-medium">{w.figure}</span> <span className="text-sm text-ink-2">{w.unit}</span></span>
              </li>
            ))}
          </ul>
        </section>
      </div>

      <aside aria-label="One change" className="px-10 pb-s4 pt-2 min-[1100px]:overflow-y-auto min-[1100px]:pl-0">
        <div className={`${CARD} px-6 py-5`}>
        <SectionHead>One idea for next week</SectionHead>
        <h2 className="mt-s2 text-[22px] font-medium leading-[1.3] tracking-[-0.01em]">{change.title}</h2>
        <p className="mt-s1 text-[15px] text-ink-2">{change.why}</p>
        <ul className="mt-s3 space-y-2.5">
          {change.shares.map((s) => (
            <li key={s.label} className="grid grid-cols-[88px_minmax(0,1fr)_40px] items-center gap-x-3 text-sm text-ink-2">
              {s.label}
              <span aria-hidden className="h-1.5 overflow-hidden rounded-full bg-[var(--m-track)]"><span className="block h-full rounded-full bg-[var(--m-chart)]" style={{ width: `${s.percent}%` }} /></span>
              <span className="text-right font-mono">{s.percent}%</span>
            </li>
          ))}
        </ul>
        <Week change={change} decision={decision} />
        <p className="mt-s3 text-sm text-ink-2">{change.note}</p>
        {decision === null ? (
          <div className="mt-s4 flex justify-end gap-s1">
            <button type="button" className={quiet} onClick={() => onDecide?.("left")}>Not now</button>
            <button type="button" className={main} onClick={() => onDecide?.("taken")}>Try it next week</button>
          </div>
        ) : (
          <div data-decision={decision} className="mt-s4 flex items-center justify-between gap-s1 text-sm">
            <span className={`flex items-center gap-2 ${decision === "taken" ? "text-pass" : "text-ink-2"}`}>
              {decision === "taken" && <CheckIcon size={14} />}
              {decision === "taken" ? (change.proposed
                ? `In next week's plan, ${change.week.find((d) => d.focus)?.day} ${change.proposed.time}`
                : "Accepted for next week") : "Left for now"}
            </span>
            <button type="button" className={quiet} onClick={() => onDecide?.(null)}>Undo</button>
          </div>
        )}
        </div>
      </aside>
    </div>
  );
}
