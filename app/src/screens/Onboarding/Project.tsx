import { useEffect, useRef, useState } from "react";
import type { DaemonClient, Repo } from "../../api/client";
import type { OpenUrl, PickFolder } from "../../api/open";
import { BrandMark } from "../../components/BrandMark";
import { GithubConnectCard, GithubRepositories, githubReady, useGithub } from "../../components/GithubConnect";
import { ProjectPicker } from "../../components/ProjectPicker";
import { FolderIcon, PlayIcon } from "../../components/icons";
import { button, main } from "../../components/ui";
import { Frame, type Results } from "./Frame";
import { useDemo } from "./Demo";

/* Every action on this step: one width, so their edges line up. */
const action = "h-8 w-[136px] shrink-0 justify-center px-2 sm:w-[176px]";
const block = "mt-5 min-h-[140px] rounded-[10px] bg-surface-2 px-4 py-3.5";

export function Project({ client, pickFolder, openUrl, ready, results, onBack, onPicked, onStarted }: {
  client: DaemonClient;
  pickFolder?: PickFolder;
  openUrl: OpenUrl;
  ready: boolean;
  results?: Results;
  onBack?(): void;
  onPicked(repo: Repo): Promise<void>;
  onStarted(root: string, repo: string): void;
}) {
  const gh = useGithub(client);
  const [connecting, setConnecting] = useState(false);
  const [project, setProject] = useState<Repo | null>(null);
  const [launching, setLaunching] = useState(false);
  const [picking, setPicking] = useState(false);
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
  const connected = githubReady(gh.conn);
  return (
    <Frame step="project" title="Pick a project" lede="A folder of code. Each agent works on its own branch of it." results={results}
      onBack={demo.busy || launching || picking ? undefined : onBack}
      footerNote={project ? "Nothing runs until you send your first message." : "Clone or open one to start."}
      footer={<button type="button" className={`${project ? main : button} ${action}`} disabled={!project || demo.busy || launching} onClick={() => void startProject()}><span className="truncate">{project ? `Start in ${project.name}` : "Start session"}</span></button>}>
      {connecting ? <div ref={githubForm} tabIndex={-1}><GithubConnectCard className={block} gh={gh} openUrl={openUrl} onSkip={() => { continuation.current = null; setConnecting(false); }} onConnected={() => { const after = continuation.current; continuation.current = null; setConnecting(false); after?.(); }} /></div> : (
        <section aria-label="GitHub" className={block}>
          <div className="flex h-10 items-center gap-3">
            <BrandMark name="github" height={28} />
            <div className="min-w-0 flex-1">
              <h2 className="text-base font-semibold leading-5">GitHub</h2>
              <p className="text-xs leading-[18px] text-ink-3">{connected ? "Private repositories" : "Optional"}</p>
            </div>
            {connected
              ? <span className={`${action} inline-flex items-center gap-1.5 text-[13px] font-medium text-pass`}><span aria-hidden>✓</span>Connected</span>
              : <button type="button" className={`${project ? button : main} ${action}`} onClick={() => connect()}>Connect GitHub</button>}
          </div>
          <p className="flex min-h-12 items-center text-[13px] text-ink-2 sm:pl-11">{connected ? "Your private repositories clone over HTTPS." : "Clone your private repositories over HTTPS."}</p>
          <div className="min-h-7 text-xs leading-7 text-ink-3 sm:pl-11">
            {!connected ? "Public repositories clone without it." : gh.conn && <GithubRepositories conn={gh.conn} openUrl={openUrl} />}
          </div>
        </section>
      )}
      <div className="mt-3">
        {project ? (
          // As tall as the two rows it stands in for: the practice run below stays put.
          <div className="min-h-[172px]">
            <section className="flex items-start gap-3 border-b border-line py-3">
              <span aria-hidden className="mt-1 flex size-6 shrink-0 items-center justify-center text-ink-2"><FolderIcon size={18} /></span>
              <div className="min-w-0 flex-1">
                <h2 className="truncate text-sm font-medium leading-5">{project.name}</h2>
                <p className="break-all font-mono text-[11.5px] text-ink-3">{project.repo_root}</p>
              </div>
              <button type="button" className={`${button} ${action}`} onClick={() => setProject(null)}>Change</button>
            </section>
          </div>
        ) : <ProjectPicker client={client} pickFolder={pickFolder} openUrl={openUrl} github={gh} onConnectGithub={connect} layout="onboarding" onPicked={setProject} onBusy={setPicking} />}
      </div>
      <section aria-label="Practice run" className="mt-5 flex min-h-13 items-center gap-3">
        <span aria-hidden className="flex size-6 shrink-0 items-center justify-center text-pass"><PlayIcon size={18} /></span>
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-medium leading-5">Practice run</h2>
          <p className="text-xs leading-[17px] text-ink-3">{ready ? "brindle’s own sample project: two developers fix it. A few minutes." : "Sign in to a tool to run it."}</p>
        </div>
        <button type="button" className={`${button} ${action}`} disabled={!ready || demo.busy || launching || picking} onClick={() => void demo.start()}>Watch demo</button>
      </section>
      {demo.problems}
    </Frame>
  );
}
