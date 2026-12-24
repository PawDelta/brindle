import { useState } from "react";
import { CARD, PlatformMark, SectionHead } from "../parts";
import { ArrowUpRightIcon } from "../icons";
import { ItemDraft, type Act } from "./act";
import { BookIcon, FollowsIcon } from "./icons";
import { youSend } from "./sendRules";
import { CountsLine, DetailHead, Folded, NameLine, Row, Split } from "./parts";
import type { Lead, Past, Search } from "./types";

/* Listening: the posts the searches found that are worth a reply. A mention of the brand's own account comes with a
   reply to approve; a post found by a search is a cold reply, and where the platform won't take that from software
   the person sends it ("You send"). Press and security questions are held for the person alone. */

function SearchChips({ searches }: { searches: Search[] }) {
  return (
    <ul aria-label="Searches" className="mb-s4 flex flex-wrap gap-2">
      {searches.map((s) => (
        <li key={s.id} className="flex items-center gap-2 rounded-[var(--m-r-sm)] bg-surface-2 px-3.5 py-1.5 text-[13px] text-ink-2">
          <span className="flex items-center gap-1">{s.platforms.map((p) => <PlatformMark key={p} platform={p} size={14} />)}</span>
          {s.text}
        </li>
      ))}
    </ul>
  );
}

function LeadRow({ lead, selected, onSelect }: { lead: Lead; selected: boolean; onSelect(): void }) {
  const sends = lead.draft && (lead.draft.youSend ?? youSend(lead.who.platform, lead.draft.channel, lead.cold));
  return (
    <Row
      who={lead.who}
      name={<NameLine who={lead.who} />}
      line={lead.post}
      selected={selected}
      onSelect={onSelect}
      tail={
        <>
          {lead.held ? (
            <span className="text-ink-2">{lead.found}</span>
          ) : lead.cold ? (
            <span className="rounded-full bg-surface-2 px-2.5 py-0.5 text-xs text-ink-2">{lead.found}</span>
          ) : (
            <span>{lead.found}</span>
          )}
          {lead.held ? (
            <span className="flex w-16 items-center justify-end gap-2 text-ink" data-held><span aria-hidden className="size-1.5 rounded-full bg-sap" />Held</span>
          ) : sends ? (
            <span className="flex w-16 items-center justify-end gap-1.5 text-ink">You send<ArrowUpRightIcon size={14} /></span>
          ) : (
            <span className="w-16 text-right font-mono text-xs text-ink-3">{lead.when}</span>
          )}
        </>
      }
    />
  );
}

function LeadDetail({ lead, act }: { lead: Lead; act: Act }) {
  return (
    <section aria-label={`${lead.who.name}'s post`}>
      <DetailHead who={lead.who} when={lead.when} />
      <p className="mt-s2 text-[17px] leading-7">{lead.post}</p>
      <CountsLine counts={lead.counts} />
      <ul className="mt-s2 border-t border-line pt-s2">
        {lead.signals.map((s) => (
          <li key={s.label} className="flex items-center gap-2.5 py-1.5 text-[14px] text-ink-2">
            {s.label === "Answered in" ? <BookIcon size={16} className="text-ink-3" /> : <FollowsIcon size={16} className="text-ink-3" />}
            <span>{s.label}{s.detail && <> <span className="text-ink">{s.detail}</span></>}</span>
          </li>
        ))}
      </ul>
      {lead.draft ? (
        <ItemDraft act={act} item={lead} to={lead.who} draft={lead.draft} cold={lead.cold} />
      ) : (
        <p data-held className="mt-s3 flex items-center gap-2 text-[13px] text-ink-2">
          <span aria-hidden className="size-1.5 rounded-full bg-sap" />
          {lead.held}
        </p>
      )}
    </section>
  );
}

export function ListeningTab({ leads, searches, setAside, act }: { leads: Lead[]; searches: Search[]; setAside: Past[]; act: Act }) {
  const [picked, setPicked] = useState<string>();
  const worth = leads.filter((l) => !l.held);
  const held = leads.filter((l) => l.held);
  const selected = leads.find((l) => l.id === picked) ?? worth[0] ?? held[0];
  const section = (name: string, items: Lead[]) =>
    items.length > 0 && (
      <section aria-label={name} className="mb-s4">
        <div className="pb-3"><SectionHead count={items.length}>{name}</SectionHead></div>
        <ul className={`${CARD} space-y-0.5 p-2`}>{items.map((l) => <LeadRow key={l.id} lead={l} selected={l.id === selected?.id} onSelect={() => setPicked(l.id)} />)}</ul>
      </section>
    );
  return (
    <Split
      list={
        <>
          <SearchChips searches={searches} />
          {section("Worth a reply", worth)}
          {section("Only you answer", held)}
          <Folded label="Set aside" rows={setAside} />
        </>
      }
      detail={selected ? <LeadDetail key={selected.id} lead={selected} act={act} /> : <p className="text-sm text-ink-3">Posts worth answering show up here.</p>}
    />
  );
}
