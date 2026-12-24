import { useState } from "react";
import { ReturnIcon } from "../icons";
import { button, CARD, EMPTY, main,PlatformMark, PREVIEWED, SectionHead } from "../parts";
import { PostLink } from "../PostLinks";
import { normalizePostUrl, shortCount, type Answer, type ReceiptsData, type Send, type SendOutcome, type SendState } from "./model";

/* Receipts: what went out, when and where, with its link and its numbers. A send the platform never
   answered is "unclear" and waits for the person to say what is true; nothing is sent twice on a guess. */

export type ReceiptRange = "today" | "week";

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

const STATE: Record<SendState, { label: string; dot: string }> = {
  sent: { label: "Sent", dot: "bg-pass" },
  failed: { label: "Failed", dot: "bg-fail" },
  unclear: { label: "Check this", dot: "border-2 border-sap" },
  held: { label: "Held", dot: "bg-sap" },
};

const ANSWERS: { id: Answer; label: string; note: string }[] = [
  { id: "page", label: "It's on the page", note: "Paste its link and it's marked as sent." },
  { id: "missing", label: "It isn't there", note: "Looks once more, then posts it." },
  { id: "unsure", label: "Not sure yet", note: "Stays held. Asks you again later." },
];

const ROW = "grid w-full grid-cols-[84px_minmax(0,1fr)_auto_108px] items-center gap-x-4 rounded-2xl px-4 py-3.5 text-left";

/* Views are shown where the platform reports them. Where it does not (Bluesky has no impressions) they are
   missing, never 0. */
function Views({ send }: { send: Send }) {
  const views = send.stats?.views;
  if (views === undefined || views === null) return <span data-views="missing" className="whitespace-nowrap text-[13px] text-ink-3">Not reported</span>;
  return <span data-views="reported" className="whitespace-nowrap text-[13px] text-ink-2">{shortCount(views)} views</span>;
}

function SendRow({ send, state, week, selected, onSelect }: { send: Send; state: SendState; week: boolean; selected: boolean; onSelect: () => void }) {
  const s = STATE[state];
  const previewed = state === "sent" && send.dryRun;
  return (
    <li>
      <div className={`${ROW} ${selected ? "bg-[var(--m-selected-row)]" : "hover:bg-[var(--m-hover)]"}`}>
        <span className="flex flex-col gap-1.5">
          <span className="whitespace-nowrap font-mono text-sm text-ink">{week && <span className="text-ink-3">{send.day} </span>}{send.time}</span>
          <PlatformMark platform={send.platform} size={14} />
        </span>
        <button type="button" onClick={onSelect} aria-current={selected || undefined} data-send={send.id} data-state={previewed ? "previewed" : state} className="min-w-0 text-left">
          <span className="block truncate text-sm font-medium leading-5">{send.title}</span>
          <span className="block truncate text-[13px] leading-[19px] text-ink-2">{send.detail}</span>
        </button>
        <span className="flex items-center justify-end">
          {state === "sent" && send.stats && <Views send={send} />}
          {state === "failed" && <button type="button" className={button} onClick={onSelect}>Fix</button>}
        </span>
        <span className="flex items-center justify-end gap-2 whitespace-nowrap text-[13px] text-ink">
          <span aria-hidden className={`size-1.5 rounded-full ${s.dot}`} />
          {previewed ? PREVIEWED : s.label}
        </span>
      </div>
    </li>
  );
}

function Caps({ data }: { data: ReceiptsData }) {
  return (
    <section aria-label="Daily limits" className="mt-s5">
      <div className="flex items-baseline justify-between pb-3">
        <SectionHead>Daily limits</SectionHead>
        <span className="text-[13px] text-ink-3">Start again at <span className="font-mono">{data.resetAt}</span></span>
      </div>
      <ul className={`${CARD} px-5 py-1`}>
        {data.caps.map((c) => (
          <li key={`${c.platform}-${c.what}`} className="grid grid-cols-[minmax(0,140px)_80px_minmax(0,1fr)] items-center gap-x-3 border-t border-line py-4 text-sm first:border-t-0">
            <span className="flex items-center gap-2.5"><PlatformMark platform={c.platform} size={17} />{c.what}</span>
            <span className="text-ink-2">{c.limit}</span>
            <span className="flex items-center justify-end gap-3 text-[13px] text-ink-2">
              {c.note && <span>{c.note}</span>}
              {c.left}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

const StatLine = ({ label, value }: { label: string; value: number | null | undefined }) => (
  <div className="flex items-baseline justify-between border-t border-line py-[11px] first:border-t-0">
    <dt className="text-[13px] text-ink-2">{label}</dt>
    {value === undefined || value === null ? <dd data-stat="missing" className="text-[13px] text-ink-3">Not reported</dd> : <dd className="font-mono text-sm">{value.toLocaleString("en-US")}</dd>}
  </div>
);

function Unclear({ send, onRecord }: { send: Send; onRecord: (answer: Answer, link: string) => void }) {
  const [answer, setAnswer] = useState<Answer>("page");
  const [link, setLink] = useState("");
  const url = normalizePostUrl(link);
  const ready = answer !== "page" || url !== null;
  return (
    <>
      <ol aria-label="What happened" className="mt-s3 space-y-3">
        {send.steps?.map((st) => (
          <li key={st.time} className="grid grid-cols-[72px_14px_minmax(0,1fr)] items-center gap-x-3 text-sm">
            <span className="text-right font-mono text-[13px] text-ink-3">{st.time}</span>
            <span aria-hidden className="size-2.5 rounded-full border border-ink-3" />
            <span>{st.text}</span>
          </li>
        ))}
      </ol>
      <fieldset className="mt-s4">
        <legend className="pb-s1 text-sm font-medium">What's true?</legend>
        <div className="space-y-2">
          {ANSWERS.map((a) => (
            <label key={a.id} className={`block cursor-pointer rounded-card border px-s2 py-[14px] ${answer === a.id ? "border-pass/50 bg-pass-soft" : "border-line-strong hover:bg-surface-2/60"}`}>
              <span className="flex items-start gap-3">
                <input type="radio" name="media-answer" value={a.id} checked={answer === a.id} onChange={() => setAnswer(a.id)} className="mt-[3px] accent-pass" />
                <span className="min-w-0 flex-1">
                  <span className="block text-sm font-medium">{a.label}</span>
                  <span className="block text-[13px] text-ink-2">{a.note}</span>
                  {a.id === "page" && answer === "page" && (
                    <input aria-label="Link to the post" value={link} onChange={(e) => setLink(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && url) { e.preventDefault(); onRecord("page", url); } }} placeholder="linkedin.com/feed/update/…" className="mt-s1 w-full rounded-[var(--m-r-sm)] border border-line-strong bg-transparent px-3 py-2 font-mono text-[13px] text-ink placeholder:text-ink-3 focus:border-ink-3 focus:outline-none" />
                  )}
                </span>
              </span>
            </label>
          ))}
        </div>
      </fieldset>
      <div className="mt-s3 flex justify-end">
        <button type="button" className={`${main} gap-2`} disabled={!ready} title={ready ? undefined : "Paste the link to the post first"} onClick={() => onRecord(answer, answer === "page" ? url! : "")}>
          Save
          <ReturnIcon size={14} />
        </button>
      </div>
    </>
  );
}

function Detail({ send, state, url, onRecord }: { send: Send; state: SendState; url?: string; onRecord: (answer: Answer, link: string) => void }) {
  const stats = send.stats;
  return (
    <aside aria-label="Send" data-state={state} className="px-10 pb-s4 pt-2 min-[1100px]:overflow-y-auto min-[1100px]:pl-0">
      <div className={`${CARD} px-6 py-5`}>
      <header className="flex items-center gap-2.5">
        <PlatformMark platform={send.platform} size={20} />
        <h2 className="text-[15px] font-medium">{send.account}</h2>
        <span className="font-mono text-[13px] text-ink-3">{send.dateLabel && `${send.dateLabel} · `}{send.time}</span>
        <span className="flex-1" />
        {url && <PostLink platform={send.platform} url={`https://${url}`} />}
      </header>
      {/* a post's own words can end in a long address, which has to break inside the card */}
      <p className="mt-s3 text-[22px] font-medium leading-[1.3] tracking-[-0.01em] [overflow-wrap:anywhere]">{state === "sent" ? send.title : (send.headline ?? send.title)}</p>
      {state !== "unclear" && <p className="mt-s1 text-sm text-ink-2">{send.detail}</p>}
      {state === "sent" && stats && (
        <dl aria-label="Numbers" className="mt-s3">
          <StatLine label="Views" value={stats.views} />
          <StatLine label="Likes" value={stats.likes} />
          <StatLine label="Reposts" value={stats.reposts} />
          <StatLine label="Replies" value={stats.replies} />
          <StatLine label="Link clicks" value={stats.clicks} />
        </dl>
      )}
      {state === "unclear" && <Unclear key={send.id} send={send} onRecord={onRecord} />}
      </div>
    </aside>
  );
}

export function ReceiptsView({ data, range, focus, outcomes = {}, onRecord }: {
  data: ReceiptsData;
  range: ReceiptRange;
  focus?: string;
  /* What the person's answers changed (held by the caller, so it outlasts this view): a link makes a send sent, "isn't there" sends it again. */
  outcomes?: Record<string, SendOutcome>;
  /* The person said what is true of an unclear send; the link is already normalized. */
  onRecord?: (id: string, answer: Answer, link: string) => void | Promise<void>;
}) {
  const week = range === "week";
  const stateOf = (s: Send) => outcomes[s.id]?.state ?? s.state;
  /* A send's link: the one the person gave when they recorded it, else the one the platform confirmed. */
  const urlOf = (s: Send) => outcomes[s.id]?.url ?? s.url;
  const [selectedId, setSelectedId] = useState(data.sends.find((s) => s.id === focus)?.id ?? data.sends.find((s) => s.state === "unclear")?.id);
  const sends = data.sends
    .filter((s) => week || s.day === data.today || s.id === focus)
    .sort((a, b) => DAYS.indexOf(a.day) - DAYS.indexOf(b.day) || a.time.localeCompare(b.time));
  const selected = sends.find((s) => s.id === selectedId) ?? sends[0];
  return (
    <div className="min-h-0 flex-1 overflow-y-auto min-[1100px]:grid min-[1100px]:grid-cols-[minmax(0,1fr)_420px] min-[1100px]:gap-x-6 min-[1100px]:overflow-hidden">
      <div className="px-10 pb-s4 pt-2 min-[1100px]:overflow-y-auto min-[1100px]:pr-0">
        <section aria-label="Sends">
          <div className="pb-3"><SectionHead count={sends.length}>Posts</SectionHead></div>
          {sends.length === 0 && <p data-empty className={EMPTY}>Nothing has gone out yet today.</p>}
          <ul className={sends.length ? `${CARD} space-y-0.5 p-2` : ""}>
            {sends.map((s) => (
              <SendRow key={s.id} send={s} state={stateOf(s)} week={week} selected={s.id === selected?.id} onSelect={() => setSelectedId(s.id)} />
            ))}
          </ul>
        </section>
        {!week && data.caps.length > 0 && <Caps data={data} />}
      </div>
      {selected && <Detail key={selected.id} send={selected} state={stateOf(selected)} url={urlOf(selected)} onRecord={(answer, link) => void onRecord?.(selected.id, answer, link)} />}
    </div>
  );
}
