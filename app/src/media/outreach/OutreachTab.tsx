import { useState } from "react";
import { CARD, EMPTY, SectionHead } from "../parts";
import { ArrowUpRightIcon } from "../icons";
import { ItemDraft, type Act } from "./act";
import { youSend } from "./sendRules";
import { BrandAvatar, CountsLine, DetailHead, Folded, Row, Split } from "./parts";
import type { Pace, Past, Prospect, ProspectState } from "./types";

/* Outreach: the people brindle is getting to know, one at a time. What needs the person is on top: a reply or message
   written for someone who has not written to the brand, which the person sends themselves ("You send"). Below, the
   ones waiting on them. Pacing says how many each account may still send today. */

const STATE_LABEL: Record<ProspectState, string> = { found: "Found", talking: "Talking", invited: "Invited", followed: "Followed up", messaged: "Messaged", replied: "Replied" };

/* Someone who has not written to the brand is cold: a reply or message to them is the person's to send. */
const isCold = (p: Prospect) => p.cold !== false;

function StateDot({ state }: { state: ProspectState }) {
  return <span aria-hidden className={`size-1.5 rounded-full ${state === "found" ? "border border-ink-3" : state === "talking" ? "bg-pass" : "bg-ink-3"}`} />;
}

function ProspectRow({ p, selected, onSelect }: { p: Prospect; selected: boolean; onSelect(): void }) {
  const sends = p.draft && (p.draft.youSend ?? youSend(p.who.platform, p.draft.channel, isCold(p)));
  return (
    <Row
      who={p.who}
      name={<span className="font-medium">{p.who.name}</span>}
      line={p.who.handle}
      selected={selected}
      onSelect={onSelect}
      tail={
        <>
          <span className="hidden w-[330px] truncate text-left text-ink-2 min-[1280px]:block">{p.note}</span>
          <span className="flex w-24 items-center gap-2 text-left"><StateDot state={p.state} />{STATE_LABEL[p.state]}</span>
          {sends ? (
            <span className="flex w-20 items-center justify-end gap-1.5 text-ink">You send<ArrowUpRightIcon size={14} /></span>
          ) : (
            <span className="w-20 text-right font-mono text-xs text-ink-3">{p.when}</span>
          )}
        </>
      }
    />
  );
}

function Pacing({ pacing }: { pacing: Pace[] }) {
  if (!pacing.length) return null;
  return (
    <section aria-label="Pacing" className="mt-s4 border-t border-line pt-s3">
      <h3 className="text-[13px] font-medium text-ink-2">Left for today</h3>
      <ul className="mt-s1 rounded-2xl bg-surface-2/60">
        {pacing.map((p) => (
          <li key={`${p.platform}:${p.handle}`} className="flex items-center gap-s2 border-t border-line px-s2 py-s1 first:border-t-0">
            <BrandAvatar platform={p.platform} size={28} />
            <span className="min-w-0 flex-1">
              <span className="block text-[13px]">{p.left}</span>
              <span className="block truncate text-xs text-ink-2">{p.handle}</span>
            </span>
            {p.next && <span className="whitespace-nowrap text-xs text-ink-3">Next <span className="font-mono text-[13px] text-ink">{p.next}</span></span>}
          </li>
        ))}
      </ul>
    </section>
  );
}

function ProspectDetail({ p, pacing, act }: { p: Prospect; pacing: Pace[]; act: Act }) {
  return (
    <>
      <section aria-label={`${p.who.name}`}>
        <DetailHead who={p.who} when={p.when} />
        {p.post ? (
          <>
            <p className="mt-s2 text-[17px] leading-7">{p.post}</p>
            <CountsLine counts={p.counts} />
          </>
        ) : (
          <p className="mt-s2 text-[15px] leading-6">{p.note}</p>
        )}
        {p.draft && <ItemDraft act={act} item={p} to={p.who} draft={p.draft} cold={isCold(p)} />}
      </section>
      <Pacing pacing={pacing} />
    </>
  );
}

export function OutreachTab({ prospects, pacing, closed, act }: { prospects: Prospect[]; pacing: Pace[]; closed: Past[]; act: Act }) {
  const [picked, setPicked] = useState<string>();
  const needs = prospects.filter((p) => !p.waiting);
  const waiting = prospects.filter((p) => p.waiting);
  const selected = prospects.find((p) => p.id === picked) ?? needs[0] ?? waiting[0];
  const section = (name: string, items: Prospect[]) =>
    items.length > 0 && (
      <section aria-label={name} className="mb-s4">
        <div className="pb-3"><SectionHead count={items.length}>{name}</SectionHead></div>
        <ul className={`${CARD} space-y-0.5 p-2`}>{items.map((p) => <ProspectRow key={p.id} p={p} selected={p.id === selected?.id} onSelect={() => setPicked(p.id)} />)}</ul>
      </section>
    );
  return (
    <Split
      list={
        <>
          {prospects.length === 0 && <p data-empty className={`${EMPTY} mb-s4`}>Nobody to reach out to yet. People worth getting to know show up here.</p>}
          {section("Needs you", needs)}
          {section("Waiting on them", waiting)}
          <Folded label="Closed this week" rows={closed} />
        </>
      }
      detail={selected ? <ProspectDetail key={selected.id} p={selected} pacing={pacing} act={act} /> : <Pacing pacing={pacing} />}
    />
  );
}
