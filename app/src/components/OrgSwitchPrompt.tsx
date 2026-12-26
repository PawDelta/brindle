import { useContext, useLayoutEffect, useRef, useState } from "react";
import type { AccountInfo, DaemonClient } from "../api/client";
import { accountTicket } from "../store/store";
import { StoreContext } from "../store/useStore";
import { button } from "./ui";

export type OrgSwitchClient = Pick<DaemonClient, "account" | "switchOrg">;

export function OrgSwitchPrompt({ client, surface, org, refresh, onSwitched, onOpenAccount, target, className = "" }: {
  client: Partial<OrgSwitchClient>;
  /* "share": the author's own plan, shared under `org`. */
  surface: "inbox" | "plan" | "share";
  /* The org to switch to, when it is known: else the person's one team org, or Account. */
  org?: string | null;
  refresh?(): Promise<void>;
  onSwitched?(): void;
  onOpenAccount?(): void;
  target?: { org: string; account: AccountInfo };
  className?: string;
}) {
  const store = useContext(StoreContext);
  const [loaded, setLoaded] = useState<{ client: Partial<OrgSwitchClient>; account: AccountInfo } | null>(null);
  const scope = useRef<{ busy: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const targetOrg = target?.org;

  useLayoutEffect(() => {
    if (!client.account || !client.switchOrg) return;
    const current = { busy: false };
    scope.current = current;
    setLoaded(null);
    setBusy(false);
    setFailed(false);
    if (!targetOrg) {
      void client.account().then(account => {
        if (scope.current === current) setLoaded({ client, account });
      }, () => {});
    }
    return () => { scope.current = null; };
  }, [client, targetOrg]);

  const account = target?.account ?? (loaded?.client === client ? loaded.account : null);
  if (!account?.signed_in) return null;
  const orgs = account.orgs ?? [];
  const active = orgs.find(org => org.id === account.org_id || org.current);
  // `org`: the one org this is about (a plan's share). Already in it: nothing to switch; one the
  // account no longer lists, or a share that never recorded its org: Account, where the person picks.
  const share = surface === "share";
  const named = org ? orgs.find(o => o.id === org) : undefined;
  if (org && (org === account.org_id || named?.current)) return null;
  const teams = orgs.filter(org => !org.personal && (org.plan === "team" || org.plan === "enterprise"));
  if (!targetOrg && !org && !share && !teams.some(org => !org.current && org.id !== account.org_id)) return null;
  const team = org ? named : share ? undefined : teams.length === 1 ? teams[0] : undefined;
  if (!targetOrg && !team && !onOpenAccount) return null;
  const namedOrg = orgs.find(org => org.id === targetOrg);
  if (targetOrg && !namedOrg && orgs.length > 0) {
    return <p className="text-sm text-ink-2" role="status">This account isn't in {targetOrg}.</p>;
  }

  const switchTo = async (org: string) => {
    const current = scope.current;
    if (!current || current.busy || !client.switchOrg) return;
    current.busy = true;
    setBusy(true);
    setFailed(false);
    try {
      await client.switchOrg(org);
      // Refresh the shared account even if the person left this screen during the switch.
      if (store && client.account) {
        const began = accountTicket();
        const reading = client.account().then(account => {
          store.dispatch({ type: "account", account, began });
          return account;
        });
        if (targetOrg) {
          const account = await reading;
          if (scope.current === current && account.org_id !== org) setFailed(true);
        } else {
          void reading.catch(() => {});
        }
      }
      if (scope.current === current && !targetOrg) {
        setLoaded(null);
        onSwitched?.();
      }
      void refresh?.().catch(() => {});
    } catch {
      if (scope.current === current) setFailed(true);
    } finally {
      if (scope.current === current) {
        current.busy = false;
        setBusy(false);
      }
    }
  };

  const name = team?.name || team?.id;
  const switchOrg = targetOrg ?? team?.id;
  const targetName = namedOrg?.name || targetOrg;
  return (
    <div className={`flex flex-wrap items-center justify-between gap-x-s2 gap-y-1 border-y border-line py-s1 text-sm text-ink-2 ${className}`} data-testid="org-switch-prompt">
      <p className="min-w-0 flex-1 basis-64">
        {!targetOrg && active?.personal && <>You're working under your <strong className="font-medium text-ink">personal</strong> org. </>}
        {targetOrg ? <>Open this document under {targetName}.</> : surface === "share"
          ? name ? <>This plan was shared under {name}.</> : <>This plan was shared under another org: choose it in Account.</>
          : name
          ? surface === "inbox"
            ? <>What {name} shares with you doesn't show here.</>
            : <>Plans shared with you by {name} open under {name}.</>
          : <>You can choose a team org in Account.</>}
      </p>
      {switchOrg ? (
        <div className="flex flex-wrap items-center gap-s1">
          <button type="button" className={button} disabled={busy} onClick={() => void switchTo(switchOrg)}>{targetOrg ? `Switch to ${targetName}` : "Switch org"}</button>
          {busy && <span className="text-xs" role="status">Switching…</span>}
          {failed && <span className="text-xs text-fail" role="alert">Couldn't switch org.</span>}
        </div>
      ) : (
        <a href="#account" className="text-pass underline underline-offset-2" onClick={event => {
          event.preventDefault();
          onOpenAccount?.();
        }}>Open Account</a>
      )}
    </div>
  );
}
