import { useState } from "react";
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
  onPicked(repo: Repo): void;
  onStarted(root: string, repo: string): void;
}) {
  const gh = useGithub(client);
  const demo = useDemo(client, onStarted);
  const [connecting, setConnecting] = useState(false);
  const [project, setProject] = useState<Repo | null>(null);
  return (
    <Frame step="project" title="Pick a project" lede="A folder of code. Each agent works on its own branch of it."
      footerNote={project ? "Nothing runs until you send your first message." : "Clone or open one to start."}
      footer={<button type="button" className={project ? main : button} disabled={!project || demo.busy} onClick={() => project && onPicked(project)}>{project ? `Start in ${project.name}` : "Start session"}</button>}>
      {connecting ? <GithubConnectCard gh={gh} openUrl={openUrl} onSkip={() => setConnecting(false)} onConnected={() => setConnecting(false)} /> : (
        <section aria-label="GitHub" className={`${card} flex items-center gap-s2 p-s2`}>
          <div className="min-w-0 flex-1">
            <h2 className="font-semibold">GitHub</h2>
            <p className="text-sm text-ink-2">{githubReady(gh.conn) ? "Connected. Your private repositories clone over HTTPS." : "Optional. Clone your private repositories over HTTPS."}</p>
            {gh.conn && githubReady(gh.conn) && <GithubRepositories conn={gh.conn} openUrl={openUrl} />}
          </div>
          {!githubReady(gh.conn) && <button type="button" className={main} onClick={() => setConnecting(true)}>Connect GitHub</button>}
        </section>
      )}
      {project ? <section className={`${card} flex items-center gap-s2 p-s2`}><div className="min-w-0 flex-1"><h2 className="font-semibold">{project.name}</h2><p className="text-sm text-ink-2">{project.repo_root}</p></div><button type="button" className={button} onClick={() => setProject(null)}>Change</button></section>
        : <ProjectPicker client={client} pickFolder={pickFolder} openUrl={openUrl} github={gh} layout="onboarding" onPicked={setProject} />}
      <section aria-label="Practice run" className="flex items-center gap-s2 border-t border-line py-s2">
        <PlayIcon className="shrink-0 text-pass" />
        <div className="min-w-0 flex-1"><h2 className="font-semibold">Practice run</h2><p className="text-sm text-ink-2">{ready ? "brindle’s own sample project: two developers fix it. A few minutes." : "Sign in to a tool to run it."}</p></div>
        <button type="button" className={button} disabled={!ready || demo.busy} onClick={() => void demo.start()}>Watch demo</button>
      </section>
      {demo.problems}
    </Frame>
  );
}
