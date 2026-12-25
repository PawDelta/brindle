import { isTauri } from "@tauri-apps/api/core";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { DaemonClient, MediaServerSession } from "../../api/client";
import { useMediaStoreChanging, useMediaStoreUnconfirmed } from "../enabled";
import { StoreUnconfirmed } from "../ScreenState";
import { disconnectMediaServer, mediaSessionRevision, signInToMediaServer, useMediaSessionRevision } from "../serverSignIn";

const button = "rounded border border-line px-s2 py-1 disabled:opacity-50";

export function MediaServerSetting({ client }: { client: DaemonClient }) {
  const revision = useMediaSessionRevision(client);
  const changing = useMediaStoreChanging(client);
  const unconfirmed = useMediaStoreUnconfirmed(client);
  const [loaded, setLoaded] = useState<{ client: DaemonClient; revision: number; session: MediaServerSession } | null>(null);
  const [phase, setPhase] = useState<"idle" | "browser" | "saving">("idle");
  const [error, setError] = useState<string>();
  const attempt = useRef<AbortController | null>(null);

  useLayoutEffect(() => {
    setPhase("idle");
    setError(undefined);
    return () => {
      attempt.current?.abort();
      attempt.current = null;
    };
  }, [client]);

  useEffect(() => {
    if (!isTauri()) return;
    let live = true;
    void client.mediaServerSession().then((next) => {
      if (live && revision === mediaSessionRevision(client)) {
        setLoaded({ client, revision, session: next });
        setError(undefined);
      }
    }, () => undefined);
    return () => { live = false; };
  }, [client, revision]);

  const session = loaded?.client === client && loaded.revision === revision ? loaded.session : null;
  if (!session || (!session.available && !session.connected)) {
    return unconfirmed ? <div className="border-t border-line px-s2 py-s2 text-sm"><StoreUnconfirmed client={client} /></div> : null;
  }

  async function update(disconnect: boolean) {
    if (attempt.current) return;
    const current = new AbortController();
    attempt.current = current;
    setError(undefined);
    setPhase(disconnect ? "saving" : "browser");
    try {
      const session = disconnect ? await disconnectMediaServer(client)
        : (await signInToMediaServer(client, current.signal, { onExchange: () => setPhase("saving") })).session;
      if (attempt.current === current) setLoaded({ client, revision: mediaSessionRevision(client), session });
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
          {session.available && <button type="button" className={button} disabled={changing || phase !== "idle"}
            onClick={() => void update(false)}>{session.connected ? "Reconnect" : "Connect to Encore"}</button>}
          {session.connected && <button type="button" className={button} disabled={changing || phase !== "idle"}
            onClick={() => void update(true)}>Disconnect</button>}
          {phase === "browser" && <button type="button" className={button} onClick={() => attempt.current?.abort()}>Cancel</button>}
        </div>
      </div>
      {phase === "browser" && <p role="status" className="text-sm text-ink-3">Finish signing in in your browser.</p>}
      {unconfirmed ? <div className="text-sm"><StoreUnconfirmed client={client} /></div>
        : error && <p role="alert" className="text-sm">{error}</p>}
    </div>
  );
}
