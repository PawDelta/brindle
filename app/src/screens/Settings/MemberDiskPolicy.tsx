import { useEffect, useState } from "react";
import type { DaemonClient, DiskPolicy } from "../../api/client";
import { SavedMessagesPolicy } from "./SavedMessagesPolicy";

export function MemberDiskPolicy({ client, org, subject }: {
  client: DaemonClient;
  org: string;
  subject?: string;
}) {
  const [policy, setPolicy] = useState<DiskPolicy | null>(null);
  useEffect(() => {
    let live = true;
    setPolicy(null);
    if (!subject) return;
    client.diskPolicy().then(({ org_id, actor_sub, agent_disk_policy: value }) => {
      if (!live || org_id !== org || actor_sub !== subject) return;
      if (value?.authority === "control" && Array.isArray(value.principals)
        && value.principals.every(p => (p?.kind === "person" || p?.kind === "team")
          && typeof p.id === "string" && p.id.trim() && typeof p.label === "string" && p.label.trim())) {
        setPolicy(value);
      }
    }).catch(() => { if (live) setPolicy(null); });
    return () => { live = false; };
  }, [client, org, subject]);

  return <SavedMessagesPolicy mode={policy?.mode === "selected" ? "except" : policy?.mode === "everyone" ? "everyone" : "blocked"}
    names={policy?.principals.map(p => p.label) ?? []} />;
}
