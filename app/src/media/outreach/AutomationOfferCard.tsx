import { CheckIcon, ChevronRightIcon } from "../../components/icons";
import { button, CARD, main,PersonFace, PlatformMark } from "../parts";
import { HandIcon, SparkleIcon } from "./icons";
import type { Platform } from "../types";
import type { AutomationOffer } from "./types";

/* An offer to stop asking, as it shows in the Inbox under Media: the replies the person approved as written, what brindle
   would send by itself, and what it would still ask about. Allow, or keep asking. */

export function AutomationOfferCard({ offer, rules, busy, onAccept, onDecline, onOpenRules }: {
  offer: AutomationOffer;
  rules?: number;
  busy?: boolean;
  onAccept(id: string): void;
  onDecline(id: string): void;
  onOpenRules?(): void;
}) {
  return (
    <article aria-label={offer.title} className={CARD}>
      <header className="flex items-center gap-s2 px-s3 pt-s2">
        <span className="grid size-10 shrink-0 place-items-center rounded-full bg-surface-2 text-ink-2"><SparkleIcon size={18} /></span>
        <div className="min-w-0 flex-1">
          <h2 className="text-[15px] font-semibold leading-5">{offer.title}</h2>
          <p className="flex items-center gap-2 text-[13px] text-ink-2">
            Encore <span aria-hidden>·</span>
            <PlatformMark platform={offer.platform as Platform} size={13} />
            {offer.handle}
          </p>
        </div>
        <span className="font-mono text-[13px] text-ink-3">{offer.when}</span>
      </header>
      <div className="px-s3 pb-s3 pl-[72px]">
        <h3 className="mt-s3 flex items-baseline gap-1.5 text-[14px] font-medium">
          Approved as written <span className="font-mono text-xs text-ink-3">{offer.examples.length + offer.more}</span>
        </h3>
        <ul className="mt-s1">
          {offer.examples.map((e) => (
            <li key={e.handle} className="grid grid-cols-[28px_minmax(0,200px)_minmax(0,1fr)_auto] items-center gap-x-s2 py-1.5 text-[14px]">
              <PersonFace name={e.handle} size={28} tone={e.tone ?? undefined} />
              <span className="truncate text-ink-2">{e.handle}</span>
              <span className="truncate">{e.text}</span>
              <span className="font-mono text-[13px] text-ink-3">{e.when}</span>
            </li>
          ))}
        </ul>
        <p className="mt-1 flex items-center gap-1 pl-[44px] text-[13px] text-ink-2">
          And {offer.more} more <ChevronRightIcon size={13} />
        </p>
        <div className="mt-s3 grid gap-s3 border-t border-line pt-s3 min-[760px]:grid-cols-2">
          <section aria-label="Sends">
            <h3 className="text-[14px] font-medium">Sends</h3>
            <ul className="mt-s1 space-y-2">
              {offer.sends.map((s) => <li key={s} className="flex items-center gap-2.5 text-[14px] text-ink-2"><CheckIcon size={15} className="text-ink-3" />{s}</li>)}
            </ul>
          </section>
          <section aria-label="Still asks">
            <h3 className="text-[14px] font-medium">Still asks</h3>
            <ul className="mt-s1 space-y-2">
              {offer.asks.map((s) => <li key={s} className="flex items-center gap-2.5 text-[14px] text-ink-2"><HandIcon size={15} className="text-ink-3" />{s}</li>)}
            </ul>
          </section>
        </div>
        <div className="mt-s3 flex items-center gap-s1">
          <button type="button" className={main} disabled={busy} onClick={() => onAccept(offer.id)}>Allow</button>
          <button type="button" className={button} disabled={busy} onClick={() => onDecline(offer.id)}>Keep asking</button>
          <span className="flex-1" />
          <button type="button" onClick={onOpenRules} className="flex items-center gap-1.5 text-[13px] text-ink-2 hover:text-ink">
            Automation <span className="font-mono text-xs text-ink-3">{rules}</span> <ChevronRightIcon size={13} />
          </button>
        </div>
      </div>
    </article>
  );
}
