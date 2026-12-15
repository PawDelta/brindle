import { useState } from "react";
import { PageHeader } from "../components/PageHeader";
import { PlusIcon, SearchIcon } from "../components/icons";
import { button, softField } from "../components/ui";
import type { MediaAccount, Platform } from "./types";
import { PLATFORM_NAMES } from "./types";
import { PlatformMark, SectionHead } from "./parts";

/* Accounts: every account brindle may post from, grouped by platform, with a search, a platform filter,
   and a pane for the selected one. */

const ALL = "all";
type Filter = Platform | typeof ALL;

function Initials({ name }: { name: string }) {
  return (
    <span aria-hidden className="grid size-9 shrink-0 place-items-center rounded-full bg-surface-2 text-xs font-semibold text-ink-2 shadow-[inset_0_0_0_1px_var(--line)]">
      {name.split(" ").map((w) => w[0]).slice(0, 2).join("")}
    </span>
  );
}

function AccountRow({ account, selected, onSelect }: { account: MediaAccount; selected: boolean; onSelect: () => void }) {
  return (
    <li>
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        className={`flex w-full items-center gap-s2 px-s2 py-2 text-left ${selected ? "rounded-md bg-surface-2" : "hover:bg-surface-2/60"}`}
      >
        <span className="relative">
          <Initials name={account.name} />
          <span className="absolute -bottom-1 -right-1 grid place-items-center rounded-full bg-canvas p-0.5 ring-1 ring-line">
            <PlatformMark platform={account.platform} size={11} />
          </span>
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[15px] font-medium">{account.name}</span>
          <span className="block truncate text-sm text-ink-2">{account.handle}</span>
        </span>
        <Trailing account={account} />
      </button>
    </li>
  );
}

/* What sits at a row's end: its followers and a green dot, or the one thing to do about it. */
function Trailing({ account }: { account: MediaAccount }) {
  if (account.state === "reconnect")
    return (
      <>
        <Followers n={account.followers} />
        <span className={`${button} pointer-events-none text-sm`}><span className="size-1.5 rounded-full bg-sap" />Reconnect</span>
      </>
    );
  if (account.state === "not-connected") return <span className={`${button} pointer-events-none text-sm`}>Connect</span>;
  if (account.state === "invited") return <span className="text-sm text-ink-3">Invite sent</span>;
  return (
    <>
      <Followers n={account.followers} />
      <span data-state="connected" aria-label="Connected" className="size-1.5 rounded-full bg-pass" />
    </>
  );
}

function Followers({ n }: { n?: number }) {
  return <span className="w-[72px] text-sm text-ink-2 tabular-nums">{n === undefined ? "" : n.toLocaleString("en-US")}</span>;
}

function Detail({ account }: { account: MediaAccount }) {
  const connected = account.state === "connected";
  return (
    <section aria-label={`${account.name} details`} className="px-s4 py-s3">
      <header className="flex items-center gap-s2">
        <Initials name={account.name} />
        <div className="min-w-0 flex-1">
          <h2 className="text-lg font-semibold leading-6">{account.name}</h2>
          <p className="flex items-center gap-1.5 text-sm text-ink-2">
            <PlatformMark platform={account.platform} size={14} />
            {account.handle}
            {account.followers !== undefined && ` · ${account.followers.toLocaleString("en-US")} followers`}
          </p>
        </div>
        <span className={`pill text-sm ${connected ? "text-pass" : "text-sap"}`} data-state={account.state}>
          {connected ? "Connected" : account.state === "reconnect" ? "Needs reconnecting" : account.state === "invited" ? "Invite sent" : "Not connected"}
        </span>
      </header>
      <dl className="mt-s3">
        {account.settings.map((s) => (
          <div key={s.label} className="grid grid-cols-[140px_1fr] gap-x-s2 border-t border-line py-3">
            <dt className="text-sm text-ink-2">{s.label}</dt>
            <dd>
              <span className="block text-[15px]">{s.value}</span>
              {s.note && <span className="block text-sm text-ink-3">{s.note}</span>}
            </dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

export function AccountsView({ accounts, onAdd }: { accounts: MediaAccount[]; onAdd?: () => void }) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>(ALL);
  const [selectedId, setSelectedId] = useState(accounts[0]?.id);
  const q = query.trim().toLowerCase();
  const shown = accounts.filter(
    (a) => (filter === ALL || a.platform === filter) && (!q || a.name.toLowerCase().includes(q) || a.handle.toLowerCase().includes(q)),
  );
  const groups = [...new Set(shown.map((a) => a.group))].map((g) => ({ name: g, items: shown.filter((a) => a.group === g) }));
  const selected = accounts.find((a) => a.id === selectedId);
  const platforms = [...new Set(accounts.map((a) => a.platform))];
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="border-b border-line px-s4 py-s2">
        <PageHeader title="Accounts">
          <button type="button" className={button} onClick={onAdd}>
            <PlusIcon size={14} /> Add account
          </button>
        </PageHeader>
      </div>
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)] overflow-hidden">
        <div className="overflow-y-auto border-r border-line px-s4 py-s3">
          <div className="flex gap-s1">
            <label className="relative min-w-0 flex-1">
              <span className="sr-only">Search accounts</span>
              <SearchIcon size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-3" />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search accounts"
                className={`${softField} pl-9`}
              />
            </label>
            <label>
              <span className="sr-only">Platform</span>
              <select value={filter} onChange={(e) => setFilter(e.target.value as Filter)} className={`${softField} w-auto`}>
                <option value={ALL}>All platforms</option>
                {platforms.map((p) => (
                  <option key={p} value={p}>{PLATFORM_NAMES[p]}</option>
                ))}
              </select>
            </label>
          </div>
          {groups.length === 0 && <p className="mt-s3 px-s2 text-sm text-ink-3">No account matches.</p>}
          {groups.map((g) => (
            <section key={g.name} aria-label={g.name} className="mt-s3">
              <div className="px-s2 pb-1"><SectionHead count={g.items.length}>{g.name}</SectionHead></div>
              <ul>
                {g.items.map((a) => (
                  <AccountRow key={a.id} account={a} selected={a.id === selectedId} onSelect={() => setSelectedId(a.id)} />
                ))}
              </ul>
            </section>
          ))}
        </div>
        <div className="overflow-y-auto">{selected && <Detail account={selected} />}</div>
      </div>
    </div>
  );
}
