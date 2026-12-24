import { useState } from "react";
import { PageHeader } from "../../components/PageHeader";
import { ChevronDownIcon, ChevronRightIcon } from "../../components/icons";
import { button, CARD, mainTone, PAGE_HEAD, PersonFace, PlatformMark, quiet, SectionHead } from "../parts";
import { PLATFORM_NAMES, type AccountState, type MediaAccount } from "../types";
import { PauseIcon, Segmented, Switch } from "./controls";
import type { PauseInfo, ResumeMode } from "./types";

/* Pause: one account that has stopped sending, why, what is held for it, and how to get it back. Getting it back is one
   action; the choices about how things resume sit above the held list, nothing is numbered. */

const STATUS: Record<AccountState, string> = { connected: "Sending", paused: "Paused", reconnect: "Reconnect", "not-connected": "Not connected", unknown: "Connection unknown", invited: "Invited" };

function Row({ when, title, note }: { when: string; title: string; note: string }) {
  return (
    <li className="grid grid-cols-[88px_minmax(0,1fr)] gap-x-s1 border-t border-line py-[14px] first:border-t-0">
      <span className="font-mono text-[15px] leading-6">{when}</span>
      <span className="min-w-0">
        <span className="block truncate text-[15px] font-medium leading-6">{title}</span>
        <span className="block truncate text-sm text-ink-2">{note}</span>
      </span>
    </li>
  );
}

/* Each action is saved by the engine before the page moves on. `failed` (kept by the caller, which outlives this page
   when what was saved changes it) says an action did not finish. */
export function PauseView({ account, accounts, pause, prefs, failed, onResume, onPause, onPauseAll, onOpen }: {
  account: MediaAccount;
  accounts: MediaAccount[];
  pause?: PauseInfo;
  /* How the person last chose to resume. */
  prefs: { mode: ResumeMode; askAgain: boolean };
  failed: boolean;
  onResume(mode: ResumeMode, askAgain: boolean): void;
  onPause(): void;
  onPauseAll(): void;
  onOpen(id: string): void;
}) {
  const [mode, setMode] = useState<ResumeMode>(prefs.mode);
  const [askAgain, setAskAgain] = useState(prefs.askAgain);
  const [more, setMore] = useState(false);
  const platform = PLATFORM_NAMES[account.platform];
  const paused = !!pause;
  const reconnect = pause?.kind === "sign-in";
  const held = pause ? [...pause.held, ...(more ? pause.more : [])] : [];
  const heldCount = pause ? pause.held.length + pause.more.length : 0;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader
          title={
            <>
              {platform} is {paused ? "paused" : "sending"}
              {pause && <span className="ml-3 text-[15px] font-normal text-ink-2">{pause.date}</span>}
            </>
          }
        >
          <button type="button" className={quiet} onClick={onPauseAll}>Pause all</button>
          {paused ? (
            <button type="button" className={`${mainTone} px-4 py-2`} onClick={() => onResume(mode, askAgain)}>{reconnect ? `Reconnect ${platform}` : "Resume"}</button>
          ) : (
            <button type="button" className={button} onClick={onPause}>Pause {platform}</button>
          )}
        </PageHeader>
      </div>
      {failed && <p role="alert" data-state="error" className="px-10 pt-s2 text-sm text-[var(--fail)]">Couldn't finish that. Check what was saved before trying again.</p>}
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto min-[1280px]:grid min-[1280px]:grid-cols-[minmax(0,1fr)_minmax(0,0.5fr)] min-[1280px]:grid-rows-[minmax(0,1fr)] min-[1280px]:overflow-hidden">
        <div className="space-y-s4 px-10 pb-s4 pt-7 min-[1280px]:overflow-y-auto">
          <section aria-label={`${account.name} status`} data-state={paused ? "paused" : "sending"} className={`${CARD} flex items-center gap-s2 px-s3 py-s2`}>
            <span className="grid size-[52px] shrink-0 place-items-center rounded-2xl bg-surface-2"><PlatformMark platform={account.platform} size={28} /></span>
            <div className="min-w-0 flex-1">
              <p className="flex items-center gap-2 text-[17px] font-medium leading-6">
                {account.name}
                <span className={`flex items-center gap-1.5 text-sm font-normal ${paused ? "text-sap" : "text-pass"}`}>
                  <span aria-hidden className={`size-1.5 rounded-full ${paused ? "bg-sap" : "bg-pass"}`} />{paused ? "Paused" : "Sending"}
                </span>
              </p>
              <p className="truncate text-sm text-ink-2">
                {pause ? <>{pause.reason}{pause.at !== "now" && <> at <span className="font-mono">{pause.at}</span></>}</> : account.handle}
              </p>
            </div>
            {pause && (
              <span className="flex items-center gap-2 whitespace-nowrap text-sm text-ink-2">
                <PersonFace name={pause.canReconnect} size={32} tone={0} />{reconnect ? `${pause.canReconnect.split(" ")[0]} can reconnect` : "Only you"}
              </span>
            )}
          </section>

          {pause && (
            <>
              <section aria-label="When it's back">
                <SectionHead>When it's back</SectionHead>
                <div className={`${CARD} mt-s2 overflow-hidden`}>
                  {pause.maybeSent && (
                    <div className="grid grid-cols-[88px_minmax(0,1fr)_auto] items-center gap-x-s1 px-s2 py-[14px]">
                      <span className="font-mono text-[15px]">{pause.maybeSent.time}</span>
                      <span className="min-w-0">
                        <span className="block truncate text-[15px] font-medium leading-6">{pause.maybeSent.title}</span>
                        <span className="block truncate text-sm text-ink-2">{pause.maybeSent.note}</span>
                      </span>
                      <span className="flex items-center gap-2 text-sm text-ink-2"><span aria-hidden className="size-2 rounded-full border border-ink-3" />Maybe sent</span>
                    </div>
                  )}
                  <div className="flex items-center justify-between gap-s2 border-t border-line px-s2 py-s1">
                    <span className="text-[15px]">Resume</span>
                    <Segmented<ResumeMode> label="Resume" value={mode} onChange={setMode} options={[{ id: "all", label: "All at once" }, { id: "one", label: "One at a time" }]} />
                  </div>
                  <div className="flex items-center justify-between gap-s2 border-t border-line px-s2 py-[18px]">
                    <span className="text-[15px]">Ask again for approvals older than a day</span>
                    <Switch on={askAgain} label="Ask again for approvals older than a day" onChange={setAskAgain} />
                  </div>
                </div>
              </section>

              {heldCount > 0 && (
                <section aria-label="Held">
                  <SectionHead count={heldCount}>Held</SectionHead>
                  <ul className={`${CARD} mt-s2 px-s2`}>{held.map((h) => <Row key={h.id} when={h.when} title={h.title} note={h.note} />)}</ul>
                  {pause.more.length > 0 && (
                    <button type="button" aria-expanded={more} onClick={() => setMore((m) => !m)} className="mt-s1 flex items-center gap-2 text-sm text-ink-2 hover:text-ink">
                      {more ? <ChevronDownIcon size={14} /> : <ChevronRightIcon size={14} />}
                      {more ? "Fewer" : `${pause.more.length} more this week`}
                    </button>
                  )}
                </section>
              )}
            </>
          )}
          {!pause && <p className="flex items-center gap-2 text-sm text-ink-2"><PauseIcon size={16} />Nothing is held.</p>}
        </div>

        <aside aria-label="Accounts" className="space-y-s3 px-s4 pb-s4 pt-7 min-[1280px]:overflow-y-auto">
          <section aria-label="Account status" className={`${CARD} px-6 py-5`}>
            <SectionHead>Accounts</SectionHead>
            <ul className="mt-s1">
              {/* the brand's own accounts: a person's profile pauses on its own page */}
              {accounts.filter((a) => !a.person).map((a) => (
                <li key={a.id}>
                  <button type="button" aria-current={a.id === account.id || undefined} onClick={() => onOpen(a.id)} className="flex w-full items-center gap-s2 rounded-md px-1 py-[11px] text-left hover:bg-[var(--m-hover)]">
                    <PlatformMark platform={a.platform} size={18} />
                    <span className="min-w-0 flex-1 truncate text-[15px]">{a.platform === "linkedin" ? a.name : a.handle}</span>
                    <span data-state={a.state} className={`flex items-center gap-2 text-sm ${a.state === "connected" ? "text-ink" : "text-ink-2"}`}>
                      {a.state === "paused" ? <PauseIcon size={14} /> : <span aria-hidden className={`size-1.5 rounded-full ${a.state === "connected" ? "bg-pass" : "bg-sap"}`} />}
                      {STATUS[a.state]}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </section>
          {pause && pause.told.length > 0 && (
            <section aria-label="Told" className={`${CARD} px-6 py-5`}>
              <SectionHead>Told</SectionHead>
              <ul className="mt-s1">
                {pause.told.map((t) => (
                  <li key={t.id} className="grid grid-cols-[56px_48px_minmax(0,1fr)] items-center gap-x-s1 py-[10px]">
                    <span className="font-mono text-sm text-ink-2">{t.at}</span>
                    {t.both ? <span aria-hidden className="flex"><PersonFace name="Sam Ortiz" size={28} tone={0} /><span className="-ml-2"><PersonFace name="Noor Haddad" size={28} tone={4} /></span></span> : <PersonFace name={t.name} size={32} tone={t.tone} />}
                    <span className="min-w-0">
                      <span className={`block truncate text-[15px] leading-5 ${t.both ? "text-ink-2" : ""}`}>{t.name}</span>
                      <span className="block truncate text-sm text-ink-3">{t.note}</span>
                    </span>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </aside>
      </div>
    </div>
  );
}
