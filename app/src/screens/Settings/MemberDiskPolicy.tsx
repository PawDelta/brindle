import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { useAppState } from "../../store/useStore";
import { MemberDiskPolicyEditor } from "./DiskPolicyRow";
import { SavedMessagesPolicy } from "./SavedMessagesPolicy";

export function MemberDiskPolicy({ client, org, subject }: {
  client: DaemonClient;
  org: string;
  subject?: string;
}) {
  const [response, setResponse] = useState<Awaited<ReturnType<DaemonClient["diskPolicy"]>> | null>(null);
  const chatAvailable = useAppState(({ chat }) =>
    chat.on && chat.link === "live" && chat.org === org && chat.me?.sub === subject);
  useEffect(() => {
    let live = true;
    setResponse(null);
    if (!subject) return;
    client.diskPolicy().then(result => {
      if (!live || result.org_id !== org || result.actor_sub !== subject) return;
      if (Number.isInteger(result.version) && result.version >= 0) setResponse(result);
    }).catch(() => { if (live) setResponse(null); });
    return () => { live = false; };
  }, [client, org, subject]);

  // The shared row validates the policy and only exposes controls for explicit can_edit.
  return response
    ? <MemberDiskPolicyEditor client={client} response={response} chatAvailable={chatAvailable} />
    : <SavedMessagesPolicy mode="blocked" names={[]} />;
}
