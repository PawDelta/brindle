import type { ReactNode } from "react";
import type { DaemonClient } from "../../../api/client";
import { OrgSwitchPrompt } from "../../../components/OrgSwitchPrompt";
import type { DocLink } from "../../../lib/deeplink";
import { useAppState } from "../../../store/useStore";
import { BackButton, useEscBack } from "./chrome";
import { ReaderBar } from "./DocBar";
import { LibraryDesign } from "./LibraryDesign";

export function DocLinkReader({ client, link, onBack, onOpenAccount, refresh }: {
  client: DaemonClient;
  link: DocLink;
  onBack(): void;
  onOpenAccount(): void;
  refresh(): Promise<void>;
}) {
  const account = useAppState(s => s.account);
  if (link.org && account?.org_id !== link.org) {
    return (
      <BeforeOpening onBack={onBack}>
        {account && <OrgSwitchPrompt client={client} surface="plan" target={{ org: link.org, account }} refresh={refresh} />}
      </BeforeOpening>
    );
  }
  return <LibraryDesign client={client} docId={link.doc} onBack={onBack} onOpenAccount={onOpenAccount} refresh={refresh} backLabel="Back" />;
}

function BeforeOpening({ onBack, children }: { onBack(): void; children: ReactNode }) {
  useEscBack(onBack);
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <ReaderBar lead={<BackButton onBack={onBack} />} title="Library document" />
      <div className="p-s3">{children}</div>
    </div>
  );
}
