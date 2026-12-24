import { useId, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { mediaInsightsShared } from "../../content/mediaInsightsPrivacy";
import { useMediaSettings } from "../outreach/useMediaData";
import { quiet } from "../parts";
import { Switch } from "../setup/controls";

export function AnonymousResultsSetting({ client }: { client?: DaemonClient }) {
  const { data, busy, error, update } = useMediaSettings(client);
  const [expanded, setExpanded] = useState(false);
  const id = useId();
  const checked = data?.share_anonymous_results === true;

  return (
    <div className="px-s2 py-s2">
      <div className="flex items-center justify-between gap-s3">
        <div>
          <div id={`${id}-label`}>Help improve suggestions</div>
          <p className="text-sm text-ink-3" id={`${id}-description`}>Share anonymous results (no post text, titles, links or names)</p>
        </div>
        <Switch
          on={checked}
          label="Help improve suggestions"
          describedBy={`${id}-description`}
          disabled={!data || busy}
          onChange={(on) => void update((daemon) => daemon.setMediaSharing(on))}
        />
      </div>
      <button
        type="button"
        id={`${id}-link`}
        className={`${quiet} -ml-3 mt-s1`}
        aria-expanded={expanded}
        aria-controls={`${id}-shared`}
        onClick={() => setExpanded(!expanded)}
      >
        What's shared
      </button>
      <ul id={`${id}-shared`} aria-labelledby={`${id}-link`} hidden={!expanded} className="mt-s1 list-disc pl-s3 text-sm text-ink-3">
        {mediaInsightsShared.map((item) => <li key={item}>{item}</li>)}
      </ul>
      {error && <p role="alert" className="text-sm text-sap">{error}</p>}
    </div>
  );
}
