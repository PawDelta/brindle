import { useState } from "react";
import type { DaemonClient } from "../../api/client";
import { useMediaReleaseLink } from "../outreach/useMediaData";

const input = "w-full rounded border border-line bg-surface px-s2 py-1";
const button = "rounded border border-line px-s2 py-1 disabled:opacity-50";

export function ReleaseLinkSetting({ client }: { client: DaemonClient }) {
  const { data, busy, error, update } = useMediaReleaseLink(client);
  const [key, setKey] = useState("");
  const [baseUrl, setBaseUrl] = useState<string>();
  const [repo, setRepo] = useState("");
  const failure = data?.failure;
  const addRepo = () => {
    if (!data || !repo.trim()) return;
    void update((api) => api.setMediaReleaseRepos([...data.repos, repo.trim()]))
      .then((saved) => { if (saved) setRepo(""); });
  };

  return (
    <div className="space-y-s2 border-t border-line px-s2 py-s2">
      <div>
        <div>Send releases to Encore</div>
        <p className="text-sm text-ink-3">{data?.available === false
          ? "Release linking is unavailable on this computer. It requires a supported OS keychain."
          : "Paste your team key from the Encore web app to send new public GitHub releases."}</p>
      </div>
      {data?.available && (
        <form className="space-y-s2" onSubmit={(event) => {
          event.preventDefault();
          const submittedKey = key.trim();
          setKey("");
          void update((api) => api.setMediaReleaseLink(submittedKey, baseUrl ?? data.baseUrl))
            .then((saved) => { if (saved) setBaseUrl(undefined); });
        }}>
          <fieldset disabled={busy} className="space-y-s2">
            <label className="block text-sm">
              Encore server URL
              <input className={input} type="url" value={baseUrl ?? data.baseUrl}
                onChange={(event) => setBaseUrl(event.target.value)} />
            </label>
            <label className="block text-sm">
              Encore team key
              <input className={input} type="password" autoComplete="off" value={key}
                onChange={(event) => setKey(event.target.value)} />
            </label>
            <label className="block text-sm">
              Repos to send
              <input className={input} value={repo} placeholder="owner/name"
                onChange={(event) => setRepo(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") { event.preventDefault(); addRepo(); }
                }} />
            </label>
            <button type="button" className={button} disabled={!repo.trim()} onClick={addRepo}>Add repo</button>
            {data.repos.length > 0 && (
              <ul aria-label="Repos to send" className="space-y-1">
                {data.repos.map((name) => (
                  <li key={name} className="flex items-center justify-between gap-s2 text-sm">
                    {name}
                    <button type="button" className={button} aria-label={`Remove ${name}`}
                      onClick={() => void update((api) => api.setMediaReleaseRepos(data.repos.filter((r) => r !== name)))}>
                      Remove
                    </button>
                  </li>
                ))}
              </ul>
            )}
            <div className="flex flex-wrap items-center gap-s2">
              <button type="submit" className={button} disabled={!key.trim()}>
                {data.connected ? "Replace key" : "Connect"}
              </button>
              {data.connected && (
                <button type="button" className={button} onClick={() => {
                  setKey("");
                  setBaseUrl(undefined);
                  void update((api) => api.disconnectMediaReleaseLink());
                }}>Disconnect</button>
              )}
              {data.repos.length === 0 && <span className="text-sm text-ink-3">Add a repo to start sending</span>}
              {data.repos.length > 0 && data.connected && !data.keychainFailed && <span className="text-sm text-ink-3">Connected</span>}
            </div>
          </fieldset>
        </form>
      )}
      {failure && (
        <div className="flex flex-wrap items-center gap-s2">
          <p role="alert" className="text-sm">{data?.failureKind === "keychain"
            ? "Could not read the Encore team key from your OS keychain."
            : "A release could not be sent to Encore."}</p>
          <button type="button" className={button} disabled={busy}
            onClick={() => void update((api) => api.dismissMediaReleaseLinkFailure(failure))}>Dismiss</button>
        </div>
      )}
      {error && <p role="alert" className="text-sm">Could not update the Encore release link. Check the repos, server URL and OS keychain.</p>}
    </div>
  );
}
