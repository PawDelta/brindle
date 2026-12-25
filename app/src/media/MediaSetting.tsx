import type { DaemonClient } from "../api/client";
import { ChevronRightIcon } from "../components/icons";
import { setMediaEnabled, useMediaEnabled, useMediaOffered } from "./enabled";
import { useMediaAutomation } from "./outreach/useMediaData";
import { CARD } from "./parts";
import { MediaStoreBoundary } from "./ScreenState";
import "./palette.css";
import { Switch } from "./setup/controls";
import { AnonymousResultsSetting } from "./settings/AnonymousResultsSetting";
import { MediaServerSetting } from "./settings/MediaServerSetting";
import { ReleaseLinkSetting } from "./settings/ReleaseLinkSetting";

/* Settings › General: the Media switch, the engine's own, for people the engine offers Media to. Off by default; on, Media shows in the sidebar, and
   Automation, the list of what brindle may do without asking, opens from here. */
export function MediaSetting({ client, active, onAutomation }: { client?: DaemonClient; active?: boolean; onAutomation?(): void }) {
  const on = useMediaEnabled();
  const offered = useMediaOffered();
  const { data } = useMediaAutomation(on && active ? client : undefined);
  if (client && !offered) return null;
  return (
    <div data-media-root className={`${CARD} m-s2 p-1`}>
      <MediaStoreBoundary client={client}>
        <div className="flex items-center justify-between gap-s3 px-s2 py-s2">
          <div>
            <div>Encore</div>
            <p className="text-sm text-ink-3">Show brindle Encore in the sidebar: Today, Replies, Sources and Accounts.</p>
          </div>
          <Switch on={on} label="Encore" onChange={(next) => void setMediaEnabled(next, client)} />
        </div>
        {on && active && <AnonymousResultsSetting client={client} />}
      </MediaStoreBoundary>
      {active && client && <MediaServerSetting key={`server-${client.baseUrl}`} client={client} />}
      {active && client && <ReleaseLinkSetting key={client.baseUrl} client={client} />}
      {on && onAutomation && (
        <button type="button" onClick={onAutomation} className="flex w-full items-center justify-between gap-s3 rounded-[var(--m-r-md)] px-s2 py-s2 text-left hover:bg-[var(--m-hover)]">
          <div>
            <div>Automation</div>
            <p className="text-sm text-ink-3">What Encore may do without asking, each with its own switch.</p>
          </div>
          <span className="flex items-center gap-1.5 text-sm text-ink-2">
            {data && <span className="font-mono text-xs text-ink-3">{data.rules.length}</span>}
            <ChevronRightIcon size={14} />
          </span>
        </button>
      )}
    </div>
  );
}
