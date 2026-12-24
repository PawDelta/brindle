import { isTauri } from "@tauri-apps/api/core";
import { useEffect, useRef, useState } from "react";
import type { DaemonClient, MediaServerSession } from "../../api/client";
import { syncMediaEnabled } from "../enabled";
import { officialConnectSessionChanged } from "../connect/officialConnect";
import { signInToMedia } from "../serverSignIn";

const button = "rounded border border-line px-s2 py-1 disabled:opacity-50";

export function MediaServerSetting({ client }: { client: DaemonClient }) {
  const [loaded, setLoaded] = useState<{ client: DaemonClient; session: MediaServerSession } | null>(null);
  const [phase, setPhase] = useState<"idle" | "browser" | "saving">("idle");
  const [error, setError] = useState<string>();
  const attempt = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!isTauri()) return;
    let live = true;
    void client.mediaServerSession().then((next) => {
      if (live) {
        setLoaded({ client, session: next });
        setPhase("idle");
        setError(undefined);
      }
    }, () => undefined);
    return () => {
      live = false;
      attempt.current?.abort();
      attempt.current = null;
    };
  }, [client]);

  const session = loaded?.client === client ? loaded.session : null;
  if (!session || (!session.available && !session.connected)) return null;

  async function update(disconnect: boolean) {
    if (attempt.current) return;
    const current = new AbortController();
    attempt.current = current;
    setError(undefined);
    setPhase(disconnect ? "saving" : "browser");
    try {
      const next = disconnect ? await client.disconnectMediaServer() : await signInToMedia((code, verifier) => {
        setPhase("saving");
        return client.exchangeMediaSession(code, verifier);
      }, current.signal);
      officialConnectSessionChanged();
      if (attempt.current === current) {
        setLoaded({ client, session: next });
        await syncMediaEnabled(client);
      }
    } catch (failure) {
      if (attempt.current === current && !current.signal.aborted) {
        setError(failure instanceof Error ? failure.message : "Could not update the Encore connection.");
      }
    } finally {
      if (attempt.current === current) {
        attempt.current = null;
        setPhase("idle");
      }
    }
  }

  return (
    <div className="space-y-s2 border-t border-line px-s2 py-s2">
      <div className="flex flex-wrap items-center justify-between gap-s2">
        <div>
          <div>Encore server</div>
          <p className="text-sm text-ink-3">{session.connected ? "Connected" : "Using the local Encore engine."}</p>
        </div>
        <div className="flex flex-wrap gap-s2">
          {session.available && <button type="button" className={button} disabled={phase !== "idle"}
            onClick={() => void update(false)}>{session.connected ? "Reconnect" : "Connect to Encore"}</button>}
          {session.connected && <button type="button" className={button} disabled={phase !== "idle"}
            onClick={() => void update(true)}>Disconnect</button>}
          {phase === "browser" && <button type="button" className={button} onClick={() => attempt.current?.abort()}>Cancel</button>}
        </div>
      </div>
      {phase === "browser" && <p role="status" className="text-sm text-ink-3">Finish signing in in your browser.</p>}
      {error && <p role="alert" className="text-sm">{error}</p>}
    </div>
  );
}
