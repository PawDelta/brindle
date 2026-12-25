import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { LoadFailure } from "../ScreenState";
import { mediaSessionRevision, useMediaSessionRevision } from "../serverSignIn";

function useMediaData<T>(client: DaemonClient | undefined, read: (client: DaemonClient) => Promise<T>) {
  const revision = useMediaSessionRevision(client);
  const active = useRef<{ client: DaemonClient; revision: number; started: boolean; busy: boolean } | null>(null);
  const [result, setResult] = useState<{ client: DaemonClient; revision: number; data?: T; failure?: LoadFailure; error?: string; busy?: boolean }>();

  useEffect(() => {
    if (!client) return;
    const request = { client, revision, started: false, busy: false };
    const latest = () => active.current === request && !request.started && revision === mediaSessionRevision(client);
    active.current = request;
    setResult({ client, revision });
    read(client).then(
      (data) => { if (latest()) setResult({ client, revision, data }); },
      (error) => {
        if (latest()) setResult({ client, revision, failure: { error }, error: String(error) });
      },
    );
    return () => { active.current = null; };
  }, [client, read, revision]);

  const update = async (write: (client: DaemonClient) => Promise<T>) => {
    const request = active.current;
    if (!request || request.client !== client || request.revision !== revision || request.busy) return false;
    const latest = () => active.current === request && revision === mediaSessionRevision(client);
    if (!latest()) return false;
    request.started = request.busy = true;
    setResult((current) => ({ ...current, client: request.client, revision, busy: true, error: undefined }));
    try {
      const data = await write(request.client);
      if (!latest()) return false;
      setResult({ client: request.client, revision, data });
      return true;
    } catch (err) {
      if (latest()) {
        setResult((current) => ({ ...current, client: request.client, revision, busy: false,
          error: err instanceof Error ? err.message : String(err) }));
      }
      return false;
    } finally {
      request.busy = false;
    }
  };

  return { ...(result?.client === client && result?.revision === revision ? result : undefined), update };
}

const readOutreach = (client: DaemonClient) => client.mediaOutreach();
const readAutomation = (client: DaemonClient) => client.mediaAutomation();
const readSettings = (client: DaemonClient) => client.mediaSettings();
const readReleaseLink = (client: DaemonClient) => client.mediaReleaseLink();

export const useMediaOutreach = (client: DaemonClient) => useMediaData(client, readOutreach);
export const useMediaAutomation = (client?: DaemonClient) => useMediaData(client, readAutomation);
export const useMediaSettings = (client?: DaemonClient) => useMediaData(client, readSettings);
export const useMediaReleaseLink = (client: DaemonClient) => useMediaData(client, readReleaseLink);
