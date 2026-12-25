import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../api/client";
import { ConnectStatus } from "./connect/ConnectStatus";
import { NetworkButton } from "./connect/NetworkButton";
import { connectedLoginAccount, type ConnectSnapshot } from "./connect/officialConnect";
import { PageHeader } from "../components/PageHeader";
import { EmailPane, EmailSection, useEmail, type EmailSelection } from "./email/EmailAccounts";
import { ChevronDownIcon, PlusIcon } from "../components/icons";
import { PauseIcon } from "./setup/controls";
import { ArrowUpRightIcon, DialIcon, FilterIcon, ListeningIcon, MessageIcon, PeopleIcon, PostIcon, ReplyIcon, SearchGlyph, StatsIcon, VoiceIcon } from "./icons";
import type { MediaAccount, Platform } from "./types";
import { PLATFORM_NAMES } from "./types";
import { button, CARD, EMPTY, PAGE_HEAD, PersonFace, PlatformMark, quiet, SectionHead, WorkspaceLogo } from "./parts";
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
    return <span className={`${slot} whitespace-nowrap text-sm text-sap`}>Needs sign-in</span>;
  if (account.state === "paused")
    return <span className={slot}><span data-state="paused" className="flex items-center gap-2 whitespace-nowrap text-sm text-ink-2"><PauseIcon size={13} />Paused</span></span>;
  if (account.state === "not-connected") return <span className={`${slot} whitespace-nowrap text-sm text-ink-2`}>Not connected</span>;
  if (account.state === "unknown") return <span className={`${slot} whitespace-nowrap text-sm text-ink-2`}>Connection unknown</span>;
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

function Detail({ account, engineAccount, onPause, onConnect, connecting, login, connectionWarning }: { account: MediaAccount; engineAccount?: MediaAccount; onPause?: (id: string) => void; onConnect?: () => void; connecting?: boolean; login?: ConnectSnapshot; connectionWarning?: React.ReactNode }) {
  const connected = account.state === "connected";
  const paused = account.state === "paused";
  const connect = onConnect && (account.state === "not-connected" || account.state === "reconnect");
  const waiting = login?.phase === "waiting";
  return (
    <section aria-label={`${account.name} details`} className={`${CARD} px-6 py-5`}>
      <header className="flex flex-wrap items-center gap-x-s2 gap-y-s1">
        <div className="flex min-w-0 flex-[1_1_144px] items-center gap-s2">
          <Avatar account={account} size={44} />
          <div className="min-w-0 flex-1">
            <h2 className="truncate text-lg font-semibold leading-6">{account.name}</h2>
            <p className="flex min-w-0 items-center gap-1.5 text-[13px] text-ink-2">
              <span className="shrink-0"><PlatformMark platform={account.platform} size={14} /></span>
              <span className="truncate">
                {account.handle}
                {account.followers !== undefined && ` · ${account.followers.toLocaleString("en-US")} followers`}
              </span>
            </p>
          </div>
        </div>
        <div className="ml-auto flex max-w-full shrink-0 flex-wrap items-center justify-end gap-s1">
          <span className={`flex items-center gap-2 whitespace-nowrap text-[13px] ${connected ? "text-pass" : "text-sap"}`} data-state={account.state}>
            <span aria-hidden className={`size-1.5 rounded-full ${connected ? "bg-pass" : "bg-sap"}`} />
            {connected ? "Connected" : paused ? "Paused" : account.state === "reconnect" ? "Needs reconnecting" : account.state === "invited" ? "Invite sent" : account.state === "unknown" ? "Connection unknown" : "Not connected"}
          </span>
          {onPause && engineAccount && (
            <button type="button" className={quiet} onClick={() => onPause(engineAccount.id)}>
              {engineAccount.state === "paused" ? "Resume" : "Pause"}
            </button>
          )}
        </div>
      </header>
      {(connect || login) && (
        <div className={`mt-s2 flex flex-wrap items-center gap-y-s1 ${waiting ? "gap-x-6" : "gap-x-s1"}`}>
          {connect && <NetworkButton platform={account.platform} disabled={connecting || waiting} onClick={onConnect} />}
          {login && <ConnectStatus login={login} inline={waiting} />}
        </div>
      )}
      {connectionWarning}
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
export function AccountsView({ accounts, engineAccounts, onAdd, onPause, focus, visit, client, onConnect, connecting, login, connectionWarning }: { accounts: MediaAccount[]; engineAccounts?: MediaAccount[]; onAdd?: () => void; onPause?: (id: string) => void; focus?: string; visit?: number; client?: DaemonClient | null; onConnect?: (account: MediaAccount) => void; connecting?: boolean; login?: ConnectSnapshot; connectionWarning?: React.ReactNode }) {
  const ordered = [...accounts].sort((a, b) => Number(b.platform === "x") - Number(a.platform === "x"));
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>(ALL);
  const focusedId = accounts.find((a) => a.id === focus)?.id;
  const loginTarget = login?.target?.view === "accounts" ? login.target : undefined;
  const connectedId = loginTarget ? connectedLoginAccount(accounts, login?.account)?.id : undefined;
  const loginAccountId = login?.account ? connectedId : loginTarget?.accountId;
  // Sign-in reloads the account store during the same visit. Restore the row the person clicked, ahead of old route focus.
  const sameVisitLoginId = loginTarget?.visit !== undefined && loginTarget.visit === visit ? loginAccountId : undefined;
  const [selectedId, setSelectedId] = useState(sameVisitLoginId ?? focusedId ?? ordered[0]?.id);
  const restoredLogin = useRef(sameVisitLoginId ? { focus, visit } : undefined);
  /* Email: the person's own email tools, listed beneath the networks and opened in the same pane. */
  const email = useEmail(client);
  const [emailSel, setEmailSel] = useState<EmailSelection>(null);
  const loginAccount = login?.account;    // one object per finished login
  // Opening a chosen account must not jump back to one from a login that already finished.
  const selectedLogin = useRef<{ account: typeof loginAccount; id: string } | undefined>(
    focusedId && connectedId ? { account: loginAccount, id: connectedId } : undefined);
  // a search that opens an account selects it on each visit, and drops a search or filter that would hide it
  useEffect(() => {
    if (!focusedId) return;
    if (restoredLogin.current && restoredLogin.current.focus === focus && restoredLogin.current.visit === visit) return;
    restoredLogin.current = undefined;
    setSelectedId(focusedId);
    setQuery("");
    setFilter(ALL);
  }, [focus, focusedId, visit]);
  useEffect(() => {
    if (!connectedId || connectedId === loginTarget?.accountId) return;
    const previous = selectedLogin.current;
    if (previous && previous.account === loginAccount && (previous.id === connectedId || selectedId !== previous.id)) return;
    selectedLogin.current = { account: loginAccount, id: connectedId };
    setSelectedId(connectedId);
    setEmailSel(null);
    setQuery("");
    setFilter(ALL);
  }, [connectedId, loginAccount, loginTarget?.accountId, selectedId]);
  const q = query.trim().toLowerCase();
  const shown = ordered.filter(
    (a) => (filter === ALL || a.platform === filter) && (!q || a.name.toLowerCase().includes(q) || a.handle.toLowerCase().includes(q)),
  );
  const groups = [...new Set(shown.map((a) => a.group))].map((g) => ({ name: g, items: shown.filter((a) => a.group === g) }));
  const selected = accounts.find((a) => a.id === selectedId) ?? ordered[0];
  const selectedLoginRow = selected?.id === loginAccountId && selected?.platform === loginTarget?.platform;
  const detachedLogin = loginTarget && !login?.account && (
    !accounts.some((a) => a.id === loginAccountId && a.platform === loginTarget.platform)
    || ((login?.phase === "signing-in" || login?.phase === "saving-session") && (!selectedLoginRow || emailSel !== null))
  );
  const engineAccount = engineAccounts?.find((a) => a.id === selected?.id)
    ?? (!engineAccounts && (selected?.state === "connected" || selected?.state === "paused") ? selected : undefined);
  const platforms = [...new Set(ordered.map((a) => a.platform))];
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title="Accounts">
          <button type="button" className={button} onClick={onAdd}>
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
          {detachedLogin && login && <ConnectStatus login={login} />}
          {client && email.data && emailSel ? (
            <EmailPane client={client} data={email.data} selected={emailSel} reload={email.reload} onSelect={setEmailSel} />
          ) : selected ? (
            <Detail account={selected} engineAccount={engineAccount} onPause={onPause}
              onConnect={onConnect && (() => onConnect(selected))}
              connecting={connecting || (detachedLogin && login?.phase === "waiting" && selected.platform === loginTarget?.platform)}
              login={selectedLoginRow ? login : undefined} connectionWarning={connectionWarning} />
          ) : connectionWarning}
        </div>
      </div>
    </div>
  );
}
