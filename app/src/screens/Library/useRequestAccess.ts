import { useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { ChatAccount } from "../../store/chatAccount";

export function useRequestAccess(client: Partial<Pick<DaemonClient, "writeSharedDesign">>,
  doc: string | undefined, account: ChatAccount | null | undefined, fresh: () => boolean) {
  const key = JSON.stringify([doc, account?.org, account?.sub, account?.gen]);
  const request = useRef<{ key: string } | undefined>(undefined);
  const [result, setResult] = useState<{ key: string; state: "sending" | "sent" | "failed" }>();
  const available = !!(doc && account && client.writeSharedDesign);
  const ask = async () => {
    if (!doc || !account || !client.writeSharedDesign || !fresh() || request.current?.key === key) return;
    const current = { key };
    request.current = current;
    setResult({ key, state: "sending" });
    try {
      await client.writeSharedDesign(doc, "access-requests", { role: "comment" }, account);
      if (request.current === current && fresh()) setResult({ key, state: "sent" });
    } catch {
      if (request.current === current) {
        request.current = undefined;
        if (fresh()) setResult({ key, state: "failed" });
      }
    }
  };
  return { ask, available, state: result?.key === key ? result.state : undefined };
}
