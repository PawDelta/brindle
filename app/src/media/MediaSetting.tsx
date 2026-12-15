import type { DaemonClient } from "../api/client";
import { setMediaEnabled, useMediaEnabled } from "./enabled";

/* Settings › General: the Media switch, the engine's own. Off by default; on, Media shows in the sidebar. */
export function MediaSetting({ client }: { client?: DaemonClient }) {
  const on = useMediaEnabled();
  return (
    <div className="flex items-center justify-between gap-s3 px-s2 py-s2">
      <div>
        <div>Media</div>
        <p className="text-sm text-ink-3">Show brindle Media in the sidebar: Today, Sources and Accounts.</p>
      </div>
      <button
        type="button"
        role="switch"
        aria-label="Media"
        aria-checked={on}
        className="rounded-md border border-line px-s2 py-s1"
        onClick={() => void setMediaEnabled(!on, client)}
      >
        {on ? "On" : "Off"}
      </button>
    </div>
  );
}
