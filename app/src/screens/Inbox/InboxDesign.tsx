import { useState, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { OrgSwitchPrompt } from "../../components/OrgSwitchPrompt";
import { BackButton, useEscBack } from "../Session/Visuals/chrome";
import { LibraryDesign } from "../Session/Visuals/LibraryDesign";
import { useInboxDesignRepo } from "./useInboxDesignRepo";

/* Before the plan is open, and when it can't be: its reader isn't there yet to take Esc. */
function NotOpen({ onBack, label, children }: { onBack(): void; label: string; children: ReactNode }) {
  useEscBack(onBack);
  return (
    <div className="p-s3">
      <BackButton onBack={onBack} label={label} />
      {children}
    </div>
  );
}

export function InboxDesign({ client, docId, title, repo, sessionRoot, fromWorkRequest, backLabel = "Inbox", onBack, onOpenAccount, refresh }: {
  client: DaemonClient;
  docId: string;
  title?: string;
  repo?: string;
  sessionRoot?: string;
  fromWorkRequest?: boolean;
  backLabel?: string;
  onBack(): void;
  onOpenAccount?(): void;
  refresh?(): Promise<void>;
}) {
  const [orgVersion, setOrgVersion] = useState(0);
  const result = useInboxDesignRepo(client, docId, { repo, sessionRoot, fromWorkRequest, orgVersion });

  if (result?.kind === "ready") {
    return <LibraryDesign client={client} docId={docId} title={title} repo={result.repo} onBack={onBack} onOpenAccount={onOpenAccount} refresh={refresh} backLabel={backLabel} fromWorkRequest={fromWorkRequest} hideSidebar />;
  }
  const error = result?.kind === "failed" ? result.error : null;
  const unavailable = result?.kind === "unavailable" ? result.message : null;
  return (
    <NotOpen onBack={onBack} label={backLabel}>
      {error || unavailable ? (
        <div className="mt-9 max-w-[780px]">
          {unavailable ? <p className="text-sm text-ink-3" role="status" data-state="plan-unavailable">{unavailable}</p>
            : <p className="text-sm text-ink-3" role="alert">{`Couldn't open this plan: ${error}`}</p>}
          <OrgSwitchPrompt key={docId} client={client} surface="plan" className="mt-s1" refresh={refresh}
            onOpenAccount={onOpenAccount} onSwitched={() => setOrgVersion(version => version + 1)} />
        </div>
      ) : <p className="text-sm text-ink-3" role="status">Opening…</p>}
    </NotOpen>
  );
}
