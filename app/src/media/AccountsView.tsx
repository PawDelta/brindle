import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../api/client";
import { PageHeader } from "../components/PageHeader";
import { EmailPane, EmailSection, useEmail, type EmailSelection } from "./email/EmailAccounts";
import { ChevronDownIcon, PlusIcon } from "../components/icons";
import { PauseIcon } from "./setup/controls";
import { ArrowUpRightIcon, DialIcon, FilterIcon, ListeningIcon, MessageIcon, PeopleIcon, PostIcon, ReplyIcon, SearchGlyph, StatsIcon, VoiceIcon } from "./icons";
import type { MediaAccount, Platform } from "./types";
import { PLATFORM_NAMES } from "./types";
import { button, CARD, EMPTY, main,PAGE_HEAD, PersonFace, PlatformMark, SectionHead, WorkspaceLogo } from "./parts";
import type { ComponentType } from "react";

/* Accounts: every account that can be posted from, grouped by platform, with a search, a platform filter,
   and a pane for the selected one. */

const ALL = "all";
/* The search and the filter. */
const FIELD = "min-h-[42px] w-full rounded-xl border border-line-strong bg-[var(--card)] px-3.5 py-2 text-sm leading-5 text-ink placeholder:text-ink-3 focus:border-ink-3 focus:outline-none";
type Filter = Platform | typeof ALL;

/* A brand's account wears the workspace's logo, a person's profile their own face; the platform is the badge
   at its lower right. */
function Avatar({ account, size }: { account: MediaAccount; size: number }) {
  const badge = Math.round(size * 0.5);
  return (
    <span className="relative shrink-0" style={{ width: size, height: size }}>
      {account.person ? <PersonFace name={account.name} size={size} tone={account.tone} /> : <WorkspaceLogo size={size} initial={account.name.replace(/^@/, "")[0]} />}
      <span className="absolute -bottom-1 -right-1.5 grid place-items-center rounded-full bg-canvas ring-1 ring-line" style={{ width: badge, height: badge }}>
        <PlatformMark platform={account.platform} size={Math.round(badge * 0.62)} />
      </span>
    </span>
  );
}

function AccountRow({ account, selected, reveal, onSelect }: { account: MediaAccount; selected: boolean; reveal?: number; onSelect: () => void }) {
  const row = useRef<HTMLButtonElement>(null);
  // a search that opened this account (`reveal` is that visit's number) brings its row into view in the scrolling list
  useEffect(() => {
    if (reveal !== undefined) row.current?.scrollIntoView?.({ block: "nearest" });
  }, [reveal]);
  return (
    <li>
      <button
        ref={row}
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        className={`grid w-full grid-cols-[28px_minmax(0,1fr)_112px] items-center min-[1280px]:grid-cols-[28px_minmax(0,1fr)_92px_112px] gap-x-[14px] rounded-2xl px-3 py-2 text-left ${selected ? "bg-[var(--m-selected-row)]" : "hover:bg-[var(--m-hover)]"}`}
      >
        <Avatar account={account} size={28} />
        <span className="min-w-0">
          <span className="block truncate text-sm font-medium leading-[18px]">{account.name}</span>
          <span className="block truncate text-xs leading-4 text-ink-2">{account.handle}</span>
        </span>
        <Followers n={account.followers} />
        <Trailing account={account} />
      </button>
    </li>
  );
}

/* What sits at a row's end, in a slot of its own: a green dot, or the one thing to do about it. */
function Trailing({ account }: { account: MediaAccount }) {
  const slot = "flex justify-end";
  if (account.state === "reconnect")
    return <span className={slot}><span className={`${button} pointer-events-none gap-2 text-sm`}><span className="size-1.5 rounded-full bg-sap" />Reconnect</span></span>;
  if (account.state === "paused")
    return <span className={slot}><span data-state="paused" className="flex items-center gap-2 whitespace-nowrap text-sm text-ink-2"><PauseIcon size={13} />Paused</span></span>;
  if (account.state === "not-connected") return <span className={slot}><span className={`${button} pointer-events-none text-sm`}>Connect</span></span>;
  if (account.state === "invited") return <span className={`${slot} whitespace-nowrap text-sm text-ink-3`}>Invite sent</span>;
  return (
    <span className={`${slot} pr-1`}>
      <span data-state="connected" aria-label="Connected" className="size-1.5 rounded-full bg-pass" />
    </span>
  );
}

/* The followers, with the people icon, in a column of their own so the counts line up. */
function Followers({ n }: { n?: number }) {
  return (
    <span className="hidden items-center justify-end gap-1.5 whitespace-nowrap text-xs min-[1280px]:flex text-ink-2 tabular-nums">
      {n !== undefined && (
        <>
          <PeopleIcon size={15} className="text-ink-3" />
          {n.toLocaleString("en-US")}
        </>
      )}
    </span>
  );
}

const SETTING_ICON: Record<string, ComponentType<{ size?: number; className?: string }>> = {
  Posts: PostIcon, Replies: ReplyIcon, Messages: MessageIcon, Listening: ListeningIcon, Stats: StatsIcon, "Each day": DialIcon, Voice: VoiceIcon,
};

function Detail({ account, onPause }: { account: MediaAccount; onPause?: (id: string) => void }) {
  const connected = account.state === "connected";
  const paused = account.state === "paused";
  return (
    <section aria-label={`${account.name} details`} className={`${CARD} px-6 py-5`}>
      <header className="flex flex-wrap items-center gap-s2">
        <Avatar account={account} size={44} />
        <div className="min-w-0 flex-1">
          <h2 className="truncate text-lg font-semibold leading-6">{account.name}</h2>
          <p className="flex items-center gap-1.5 whitespace-nowrap text-[13px] text-ink-2">
            <PlatformMark platform={account.platform} size={14} />
            {account.handle}
            {account.followers !== undefined && ` · ${account.followers.toLocaleString("en-US")} followers`}
          </p>
        </div>
        <span className={`flex items-center gap-2 whitespace-nowrap text-[13px] ${connected ? "text-pass" : "text-sap"}`} data-state={account.state}>
          <span aria-hidden className={`size-1.5 rounded-full ${connected ? "bg-pass" : "bg-sap"}`} />
          {connected ? "Connected" : paused ? "Paused" : account.state === "reconnect" ? "Needs reconnecting" : account.state === "invited" ? "Invite sent" : "Not connected"}
        </span>
        {onPause && (connected || paused) && (
          <button type="button" className={button} onClick={() => onPause(account.id)}>
            {paused ? "Resume" : "Pause"}
          </button>
        )}
      </header>
      <dl className="mt-s3">
        {account.settings.map((s) => {
          const Icon = SETTING_ICON[s.label];
          return (
            <div key={s.label} className="grid grid-cols-[168px_minmax(0,1fr)] gap-x-s2 border-t border-line py-4">
              <dt className="flex items-center gap-2.5 self-start pt-0.5 text-[13px] text-ink-2">
                {Icon && <Icon size={16} className="text-ink-3" />}
                {s.label}
              </dt>
              <dd>
                <span className="flex items-center gap-1.5 text-[13px] leading-5">
                  {s.value}
                  {s.value === "You send" && <ArrowUpRightIcon size={13} className="text-ink-3" />}
                </span>
                {s.note && <span className="block text-xs leading-[18px] text-ink-3">{s.note}</span>}
              </dd>
            </div>
          );
        })}
      </dl>
    </section>
  );
}

/* `onPause` opens an account's Pause page: to pause it, or, when it is paused already, to see why and resume it. */
export function AccountsView({ accounts, onAdd, onPause, focus, visit, client }: { accounts: MediaAccount[]; onAdd?: () => void; onPause?: (id: string) => void; focus?: string; visit?: number; client?: DaemonClient | null }) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>(ALL);
  const [selectedId, setSelectedId] = useState(accounts.find((a) => a.id === focus)?.id ?? accounts[0]?.id);
  /* Email: the person's own email tools, listed beneath the networks and opened in the same pane. */
  const email = useEmail(client);
  const [emailSel, setEmailSel] = useState<EmailSelection>(null);
  // a search that opens an account selects it on each visit, and drops a search or filter that would hide it
  useEffect(() => {
    const hit = accounts.find((a) => a.id === focus);
    if (!hit) return;
    setSelectedId(hit.id);
    setQuery("");
    setFilter(ALL);
  }, [accounts, focus, visit]);
  const q = query.trim().toLowerCase();
  const shown = accounts.filter(
    (a) => (filter === ALL || a.platform === filter) && (!q || a.name.toLowerCase().includes(q) || a.handle.toLowerCase().includes(q)),
  );
  const groups = [...new Set(shown.map((a) => a.group))].map((g) => ({ name: g, items: shown.filter((a) => a.group === g) }));
  const selected = accounts.find((a) => a.id === selectedId);
  const platforms = [...new Set(accounts.map((a) => a.platform))];
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title="Accounts">
          <button type="button" className={main} onClick={onAdd}>
            <PlusIcon size={14} /> Add account
          </button>
        </PageHeader>
      </div>
      {/* One row that may shrink to the pane (the lists scroll inside it), not one that grows to its content. */}
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto min-[1280px]:grid min-[1280px]:grid-cols-[minmax(0,1fr)_minmax(0,1fr)] min-[1280px]:grid-rows-[minmax(0,1fr)] min-[1280px]:gap-x-6 min-[1280px]:overflow-hidden">
        <div className="max-h-[360px] shrink-0 overflow-y-auto px-10 pb-s4 pt-2 min-[1280px]:max-h-none min-[1280px]:pr-0">
          <div className="flex gap-s1">
            <label className="relative min-w-0 flex-1">
              <span className="sr-only">Search accounts</span>
              <SearchGlyph size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-3" />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search accounts"
                className={`${FIELD} pl-9`}
              />
            </label>
            <label className="relative">
              <span className="sr-only">Platform</span>
              <FilterIcon size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-2" />
              <ChevronDownIcon size={14} className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-ink-2" />
              <select value={filter} onChange={(e) => setFilter(e.target.value as Filter)} className={`${FIELD} w-auto appearance-none pl-9 pr-8 text-ink`}>
                <option value={ALL}>All platforms</option>
                {platforms.map((p) => (
                  <option key={p} value={p}>{PLATFORM_NAMES[p]}</option>
                ))}
              </select>
            </label>
          </div>
          {groups.length === 0 && <p data-empty className={`${EMPTY} mt-s3`}>{accounts.length ? "No account matches your search." : "No accounts yet. Add one to start posting."}</p>}
          {groups.map((g) => (
            <section key={g.name} aria-label={g.name} className="mt-s3">
              <div className="pb-3"><SectionHead count={g.items.length}>{g.name}</SectionHead></div>
              <ul className={`${CARD} space-y-0.5 p-2`}>
                {g.items.map((a) => (
                  <AccountRow key={a.id} account={a} selected={a.id === selectedId && emailSel === null} reveal={a.id === focus ? visit ?? 0 : undefined} onSelect={() => { setSelectedId(a.id); setEmailSel(null); }} />
                ))}
              </ul>
            </section>
          ))}
          {client && email.data && filter === ALL && <EmailSection data={email.data} selected={emailSel} onSelect={setEmailSel} />}
        </div>
        <div className="px-10 pb-s4 pt-2 min-[1280px]:overflow-y-auto min-[1280px]:pl-0">
          {client && email.data && emailSel ? (
            <EmailPane client={client} data={email.data} selected={emailSel} reload={email.reload} onSelect={setEmailSel} />
          ) : selected && <Detail account={selected} onPause={onPause} />}
        </div>
      </div>
    </div>
  );
}
