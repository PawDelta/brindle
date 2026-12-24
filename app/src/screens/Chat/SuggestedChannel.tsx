/* The card that suggests a channel for a root Git address no channel links yet (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8; UC-70): one card per address, however many checkouts of
   it this machine has. Nothing is created until the person accepts. */

import type { ReactElement } from "react";
import { button, quiet } from "../../components/ui";

export interface SuggestedChannelProps {
  address: string;
  name: string;
  onCreate(): void;
  onDismiss(): void;
}

export function SuggestedChannel({ address, name, onCreate, onDismiss }: SuggestedChannelProps): ReactElement {
  return (
    <div className="mx-2 my-1 shrink-0 rounded-[10px] bg-surface-2 px-2 py-1.5 text-xs" data-testid="suggested-channel" data-address={address} title={address}>
      <p className="break-words text-ink-2">Work in <b className="font-medium text-ink">{address}</b> has no channel yet.</p>
      <div className="mt-1 flex flex-wrap gap-1">
        <button type="button" className={`${button} max-w-full px-2 text-xs`} onClick={onCreate}><span className="truncate">Create #{name}</span></button>
        <button type="button" className={`${quiet} px-2 text-xs`} onClick={onDismiss}>Not now</button>
      </div>
    </div>
  );
}
