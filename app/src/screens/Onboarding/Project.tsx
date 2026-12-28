import { useEffect, useRef, useState } from "react";
import type { DaemonClient, Repo } from "../../api/client";
import type { OpenUrl, PickFolder } from "../../api/open";
import { GithubConnectCard, GithubRepositories, githubReady, useGithub } from "../../components/GithubConnect";
import { ProjectPicker } from "../../components/ProjectPicker";
import { PlayIcon } from "../../components/icons";
import { button, card, main } from "../../components/ui";
import { Frame } from "./Frame";
import { useDemo } from "./Demo";

export function Project({ client, pickFolder, openUrl, ready, onPicked, onStarted }: {
  client: DaemonClient;
  pickFolder?: PickFolder;
  openUrl: OpenUrl;
  ready: boolean;
  onPicked(repo: Repo): Promise<void>;
  onStarted(root: string, repo: string): void;
}) {
  const gh = useGithub(client);
  const [connecting, setConnecting] = useState(false);
  const [project, setProject] = useState<Repo | null>(null);
  const [launching, setLaunching] = useState(false);
  const pending = useRef(false);
  const demo = useDemo(client, onStarted, undefined, { pending, blocked: launching });
  const githubForm = useRef<HTMLDivElement>(null);
  useEffect(() => { if (connecting) githubForm.current?.focus(); }, [connecting]);
  const continuation = useRef<(() => void) | null>(null);
  const connect = (after?: () => void) => {
    if (after) continuation.current = after;
    if (connecting) githubForm.current?.focus();
    setConnecting(true);
  };
  const startProject = async () => {
    if (!project || pending.current) return;
    pending.current = true;
    setLaunching(true);
    try { await onPicked(project); } finally { pending.current = false; setLaunching(false); }
  };
  return (
    <Frame step="project" title="Pick a project" lede="A folder of code. Each agent works on its own branch of it."
      footerNote={project ? "Nothing runs until you send your first message." : "Clone or open one to start."}
      footer={<button type="button" className={project ? main : button} disabled={!project || demo.busy || launching} onClick={() => void startProject()}>{project ? `Start in ${project.name}` : "Start session"}</button>}>
      {connecting ? <div ref={githubForm} tabIndex={-1}><GithubConnectCard gh={gh} openUrl={openUrl} onSkip={() => { continuation.current = null; setConnecting(false); }} onConnected={() => { const after = continuation.current; continuation.current = null; setConnecting(false); after?.(); }} /></div> : (
        <section aria-label="GitHub" className={`${card} flex items-center gap-s2 p-s2`}>
          <div className="min-w-0 flex-1">
            <h2 className="font-semibold">GitHub</h2>
            <p className="text-sm text-ink-2">{githubReady(gh.conn) ? "Connected. Your private repositories clone over HTTPS." : "Optional. Clone your private repositories over HTTPS."}</p>
            {gh.conn && githubReady(gh.conn) && <GithubRepositories conn={gh.conn} openUrl={openUrl} />}
          </div>
          {!githubReady(gh.conn) && <button type="button" className={main} onClick={() => connect()}>Connect GitHub</button>}
        </section>
      )}
      {project ? <section className={`${card} flex items-center gap-s2 p-s2`}><div className="min-w-0 flex-1"><h2 className="font-semibold">{project.name}</h2><p className="text-sm text-ink-2">{project.repo_root}</p></div><button type="button" className={button} onClick={() => setProject(null)}>Change</button></section>
        : <ProjectPicker client={client} pickFolder={pickFolder} openUrl={openUrl} github={gh} onConnectGithub={connect} layout="onboarding" onPicked={setProject} />}
      <section aria-label="Practice run" className="flex items-center gap-s2 border-t border-line py-s2">
        <PlayIcon className="shrink-0 text-pass" />
        <div className="min-w-0 flex-1"><h2 className="font-semibold">Practice run</h2><p className="text-sm text-ink-2">{ready ? "brindle’s own sample project: two developers fix it. A few minutes." : "Sign in to a tool to run it."}</p></div>
        <button type="button" className={button} disabled={!ready || demo.busy || launching} onClick={() => void demo.start()}>Watch demo</button>
      </section>
      {demo.problems}
    </Frame>
  );
}
