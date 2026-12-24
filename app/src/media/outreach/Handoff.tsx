import { openExternal, type OpenUrl } from "../../api/open";
import { Sheet } from "../../components/Sheet";
import { PLATFORM_NAMES } from "../types";
import { ArrowUpRightIcon } from "../icons";
import { button, main } from "../parts";
import { sendUrl } from "./sendRules";
import { Avatar } from "./parts";
import type { Channel, Targeted, Who } from "./types";

/* "You send": the draft, ready to copy, and the platform's own page to send it from. The person sends it from
   their own account; "Sent" tells brindle it went, and it moves on. */

export interface Handoff {
  item: Targeted;
  to: Who;
  channel: Channel;
  text: string;
  revision?: number;
  /* Exactly where it goes: the post to reply under, or the recipient's message box. */
  url?: string;
}

export function HandoffSheet({ handoff, onSent, onClose, openUrl = openExternal, busy, error }: {
  handoff: Handoff;
  onSent(h: Handoff): void;
  onClose(): void;
  openUrl?: OpenUrl;
  busy?: boolean;
  error?: string;
}) {
  const name = PLATFORM_NAMES[handoff.to.platform];
  const open = () => {
    void navigator.clipboard?.writeText(handoff.text).catch(() => undefined);
    void openUrl(handoff.url ?? sendUrl(handoff.to.platform, handoff.to.handle, handoff.channel));
  };
  return (
    <Sheet
      label={`Send on ${name}`}
      title={`Send on ${name}`}
      subtitle={<span className="flex items-center gap-s1"><Avatar who={handoff.to} size={22} />{handoff.to.name} <span className="text-ink-3">{handoff.to.handle}</span></span>}
      onClose={onClose}
      footer={
        <>
          <button type="button" className={`${main} gap-2`} onClick={open}>
            Copy and open {name}
            <ArrowUpRightIcon size={14} />
          </button>
          <button type="button" className={button} disabled={busy} onClick={() => onSent(handoff)}>Sent</button>
        </>
      }
    >
      <p className="whitespace-pre-wrap rounded-card border border-line-strong px-s2 py-s2 text-[15px] leading-6" data-handoff-text>{handoff.text}</p>
      {error && <p role="alert" className="mt-s2 text-sap">{error}</p>}
    </Sheet>
  );
}
