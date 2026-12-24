/* The app's own Inbox card, not the engine's (store/appUpdates.ts): an update
   installed and not yet restarted into (Update now restarts at once, so this
   is one whose restart didn't happen) waits for a restart ("brindle X is
   installed · Restart to update · What's new"); then, once, "Updated to
   brindle X" until dismissed. An update found and not installed is the
   strip's (components/AppUpdateBanner.tsx). The app never restarts unasked. */

import { useState } from "react";
import type { OpenUrl } from "../../api/open";
import { releaseNotesUrl, type AppUpdates } from "../../api/tauri";
import { plain } from "../../api/wording";
import { card, quiet } from "../../components/ui";
import type { AppUpdateItem } from "../../store/appUpdates";

const ACT = "inline-flex h-6 items-center whitespace-nowrap rounded-md border px-2 text-[13px] font-medium disabled:opacity-50";
const PLAIN = "border-line-strong bg-transparent text-ink hover:bg-surface-2";
const LINK = "text-[11.5px] text-ink underline underline-offset-2";

export function AppUpdateCard({ item, updates, openUrl }: { item: AppUpdateItem; updates: AppUpdates; openUrl: OpenUrl }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async (what: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await what();
    } catch (e) {
      setError(plain(e instanceof Error ? e.message : String(e)));
    } finally {
      setBusy(false);
    }
  };
  const pending = item.kind === "pending";
  return (
    <article className={`${card} relative grid max-w-[960px] gap-y-1 py-[11px] pl-[18px] pr-[14px] before:absolute before:bottom-[10px] before:left-0 before:top-[10px] before:w-[2px] before:rounded-sm before:opacity-80 before:bg-pass`} aria-label="App update" data-testid="app-update-card" data-kind={item.kind}>
      <div className="font-mono text-[10.5px] uppercase tracking-[0.06em] text-pass">update</div>
      <div className="text-[13.5px] font-semibold leading-[1.35]">{pending ? `brindle ${item.version} is installed` : `Updated to brindle ${item.version}`}</div>
      {pending && <div className="text-[12.5px] leading-[1.45] text-ink-2">It starts the next time brindle opens; restart whenever suits you.</div>}
      {error && (
        <p className="text-xs text-fail" role="alert">
          {error}
        </p>
      )}
      <div className="mt-1 flex flex-wrap items-center gap-1.5">
        {pending ? (
          <button type="button" className={`${ACT} ${PLAIN}`} disabled={busy} onClick={() => void run(updates.restart)}>
            Restart to update
          </button>
        ) : null}
        <button type="button" className={`${quiet} px-s1 py-0.5 text-xs`} disabled={busy} onClick={() => void run(updates.dismiss)}>
          Dismiss
        </button>
        <button type="button" className={LINK} onClick={() => void openUrl(releaseNotesUrl(item.version))}>
          What's new
        </button>
      </div>
    </article>
  );
}
