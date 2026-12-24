import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";

function useMediaData<T>(client: DaemonClient | undefined, read: (client: DaemonClient) => Promise<T>) {
  const active = useRef<{ client: DaemonClient; started: boolean; busy: boolean } | null>(null);
  const [result, setResult] = useState<{ client: DaemonClient; data?: T; error?: string; busy?: boolean }>();

  useEffect(() => {
    if (!client) return;
    const request = { client, started: false, busy: false };
    active.current = request;
    setResult({ client });
    read(client).then(
      (data) => { if (active.current === request && !request.started) setResult({ client, data }); },
      (err) => { if (active.current === request && !request.started) setResult({ client, error: String(err) }); },
    );
    return () => { active.current = null; };
  }, [client, read]);

  const update = async (write: (client: DaemonClient) => Promise<T>) => {
    const request = active.current;
    if (!request || request.client !== client || request.busy) return false;
    request.started = request.busy = true;
    setResult((current) => ({ ...current, client: request.client, busy: true, error: undefined }));
    try {
      const data = await write(request.client);
      if (active.current !== request) return false;
      setResult({ client: request.client, data });
      return true;
    } catch (err) {
      if (active.current === request) {
        setResult((current) => ({ ...current, client: request.client, busy: false,
          error: err instanceof Error ? err.message : String(err) }));
      }
      return false;
    } finally {
      request.busy = false;
    }
  };

  return { ...(result?.client === client ? result : undefined), update };
}

const readOutreach = (client: DaemonClient) => client.mediaOutreach();
const readAutomation = (client: DaemonClient) => client.mediaAutomation();
const readSettings = (client: DaemonClient) => client.mediaSettings();
const readReleaseLink = (client: DaemonClient) => client.mediaReleaseLink();

export const useMediaOutreach = (client: DaemonClient) => useMediaData(client, readOutreach);
export const useMediaAutomation = (client?: DaemonClient) => useMediaData(client, readAutomation);
export const useMediaSettings = (client?: DaemonClient) => useMediaData(client, readSettings);
export const useMediaReleaseLink = (client: DaemonClient) => useMediaData(client, readReleaseLink);
