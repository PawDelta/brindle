import type { DaemonClient } from "../../api/client";
import { MediaStoreBoundary } from "../../media/ScreenState";
import { AutomationOfferCard } from "../../media/outreach/AutomationOfferCard";
import type { AutomationOffer } from "../../media/outreach/types";
import "../../media/palette.css";
import { useMediaAutomation } from "../../media/outreach/useMediaData";

export function MediaOffer({ client, refresh, offer, onOpenRules }: {
  client: DaemonClient;
  refresh(): Promise<void>;
  offer: AutomationOffer;
  onOpenRules?(): void;
}) {
  const { data, busy, error, update } = useMediaAutomation(client);
  const answered = data && !data.offers.some((pending) => pending.id === offer.id);
  const decide = async (decision: "accepted" | "declined") => {
    if (await update((api) => api.decideMediaAutomationOffer(offer.id, decision))) await refresh();
  };
  // Media's own item: its tokens apply to the card, the Inbox around it keeps the app's
  return <div data-media-root className="contents">
    <MediaStoreBoundary client={client}>
      <AutomationOfferCard offer={offer} rules={data?.rules.length} busy={busy || answered}
        onAccept={() => void decide("accepted")} onDecline={() => void decide("declined")} onOpenRules={onOpenRules} />
      {error && <p role="alert" className="text-fail">{error}</p>}
    </MediaStoreBoundary>
  </div>;
}
