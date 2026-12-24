import type { Platform } from "../types";
import { DraftCard } from "./DraftCard";
import type { Handoff } from "./Handoff";
import { youSend } from "./sendRules";
import type { Draft, Targeted, Who } from "./types";

/* What a tab can do with a draft, handed down by the Replies view, which keeps the state in one place: what was edited,
   and what is already dealt with, in every tab at once. */
export interface Act {
  busy?: boolean;
  /* The draft's text as the person has it now: their edit, or brindle's. */
  text(item: Targeted, draft: Draft): string;
  setText(item: Targeted, draft: Draft, text: string): void;
  brand(platform: Platform, draft: Draft): { name: string; handle: string };
  approve(item: Targeted, draft: Draft): void;
  skip(item: Targeted, draft: Draft): void;
  send(handoff: Handoff): void;
}

/* The draft card for one item, with the right primary action: Approve, or "You send" where the person sends it. */
export function ItemDraft({ act, item, to, draft, cold }: { act: Act; item: Targeted; to: Who; draft: Draft; cold: boolean }) {
  const text = act.text(item, draft);
  return (
    <DraftCard
      key={item.id}
      to={to}
      brand={act.brand(to.platform, draft)}
      text={text}
      youSend={draft.youSend ?? youSend(to.platform, draft.channel, cold)}
      busy={act.busy}
      onText={(t) => act.setText(item, draft, t)}
      onApprove={() => act.approve(item, draft)}
      onSend={() => act.send({ item, to, channel: draft.channel, text, url: draft.url, revision: draft.revision })}
      onSkip={() => act.skip(item, draft)}
    />
  );
}
