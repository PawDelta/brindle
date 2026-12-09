/* The card that suggests a channel for a project no channel links yet (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8; UC-70). Nothing is created until the person accepts. */

import type { ReactElement } from "react";
import { button, quiet } from "../../components/ui";

export interface SuggestedChannelProps {
  repo: string;
  name: string;
  onCreate(): void;
  onDismiss(): void;
}

export function SuggestedChannel({ repo, name, onCreate, onDismiss }: SuggestedChannelProps): ReactElement {
  return (
    <div className="mx-2 my-1.5 rounded-card border border-line bg-surface-2 p-2.5 text-[12.5px]" data-testid="suggested-channel" title={repo}>
      <p className="text-ink-2">Work in <b className="font-medium text-ink">{repo.split("/").filter(Boolean).at(-1) ?? repo}</b> has no channel yet.</p>
      <div className="mt-2 flex flex-wrap gap-1.5">
        <button type="button" className={`${button} px-2 py-0.5 text-xs`} onClick={onCreate}>Create #{name}</button>
        <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} onClick={onDismiss}>Not now</button>
      </div>
    </div>
  );
}
