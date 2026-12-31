import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { DaemonError, type DaemonClient } from "../../api/client";
import { openExternal, pickFile } from "../../api/open";
import type { LocalRemovalPlanDTO, LocalRuntimeModelDTO, LocalRuntimeModelsDTO, LocalRuntimeSettingsDTO, LocalRuntimeStatusDTO, LocalSavedModelDTO, LocalServerDTO, LocalSetupJobDTO, LocalToolTestDTO, RoutingPolicyDTO } from "../../api/schema";
import { button, card, chip, field, h2, notice, quiet } from "../../components/ui";
import Logo from "../../components/Logo";
import { BrandMark } from "../../components/BrandMark";
import { StateMark } from "../../components/StateMark";
import { useStore } from "../../store/useStore";
import { useJob } from "../Branch/useJob";

const message = (e: unknown) => e instanceof Error ? e.message : String(e);
const gb = (bytes: number) => `${(bytes / 2 ** 30).toFixed(1)} GB`;
const modelCount = (count: number) => `${count} model${count === 1 ? "" : "s"}`;
const row = "grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-s3 gap-y-1 px-s2 py-s1";
const installPages: Record<string, string> = { Ollama: "https://ollama.com/download", "LM Studio": "https://lmstudio.ai/download", "llama.cpp": "https://github.com/ggml-org/llama.cpp" };
const startCommands: Record<string, string> = { Ollama: "OLLAMA_CONTEXT_LENGTH=40192 ollama serve", "LM Studio": "lms server start", "llama.cpp": "llama-server -m model.gguf --port 8080 --jinja -c 40192" };
const jobText = (job: LocalSetupJobDTO) => job.kind === "setup" ? "Starting" : job.kind === "identify" ? "Identifying the file…" : job.phase === "verify" || job.phase === "install" ? "Checking the download…" : "Downloading";

function sourceBlocked(policy: RoutingPolicyDTO | undefined, kind: string) {
  const allowed = policy?.allowed_providers;
  return !!policy?.applies && !policy.reason && allowed != null && !allowed.includes(kind)
    && !allowed.includes("native") && !(kind === "local-server" && allowed.includes("ollama"));
}

function PolicySummary({ policy }: { policy: RoutingPolicyDTO }) {
  const sources = [["brindle-local", "brindle local"], ["local-server", "Own servers"], ["hosted-api", "Hosted APIs"]];
  return <div className={`${notice} flex flex-wrap items-center gap-x-s2 gap-y-1 text-xs`}>
    <span className="font-medium">Organization policy</span>
    {policy.reason || sources.map(([kind, label]) => {
      const permitted = !sourceBlocked(policy, kind);
      return <span key={kind} data-kind={kind} data-state={permitted ? "allowed" : "blocked"} className={`${chip} ${permitted ? "bg-surface text-ink-2" : "bg-sap-soft text-sap"}`}>
        {label} · {permitted ? "Allowed" : "Blocked"}
      </span>;
    })}
    {!policy.reason && (policy.allowed_models != null || policy.allowed_profiles != null) && <span className="text-ink-2">Model and profile rules still apply.</span>}
  </div>;
}

function Refusal({ reason }: { reason: string }) {
  return <details data-refused className="min-w-0 text-xs text-ink-2">
    <summary className="w-fit cursor-pointer rounded-sm bg-sap-soft px-2 py-0.5 font-medium text-sap">Use restricted</summary>
    <p className="mt-1 break-words">{reason}</p>
  </details>;
}

function DownloadBar({ job }: { job: LocalSetupJobDTO }) {
  const value = Math.min(job.total ?? 0, Math.max(0, job.received ?? 0));
  if (!job.total || job.total <= 0) return null;
  return <div role="progressbar" aria-label={`${job.model} ${job.kind === "identify" ? "identify" : "download"} progress`} aria-valuemin={0} aria-valuemax={job.total} aria-valuenow={value} className="local-download-bar relative mt-1.5 mb-1 h-[3px] w-full max-w-[420px] overflow-hidden rounded-sm bg-line"><div className="absolute inset-0" style={{ clipPath: `inset(0 ${100 - value / job.total * 100}% 0 0)` }} /></div>;
}

const orgBlocked = "Blocked by your org";

function RuntimeRow({ title, detail, state, children, actions, own, mark }: { mark?: ReactNode; title: string; detail: ReactNode; state?: string; children?: ReactNode; actions?: ReactNode; own?: boolean }) {
  const tone = state === orgBlocked ? "blocked" : state === "Running" || state === "Connected" ? "pass" : ["Couldn't check", "Can't use it", "Download stopped"].includes(state ?? "") ? "fail" : "idle";
  return <div className={`${row} ${own ? "bg-[color-mix(in_srgb,var(--fawn)_4%,transparent)]" : ""}`}>
    <div className="flex min-w-0 items-center gap-3"><span aria-hidden className="grid size-6 shrink-0 place-items-center">{own ? <Logo mark className="text-[9px]" /> : mark ?? <BrandMark name={title} />}</span><div className="min-w-0"><div className="flex flex-wrap items-center gap-s1 text-sm font-medium">{title} {state && <span data-state={tone} className={`inline-flex items-center gap-1 text-xs font-normal ${tone === "pass" ? "text-pass" : tone === "fail" ? "text-fail" : "text-ink-2"}`}><StateMark mark={tone === "pass" ? "done" : "none"} />{state}</span>}</div><div className="text-xs text-ink-3">{detail}</div></div></div>
    <div className="flex flex-wrap justify-end gap-s1">{actions}</div>
    {children && <div className="col-span-full flex min-w-0 flex-col gap-s2 pt-s1">{children}</div>}
  </div>;
}

/* The task sizes a managed model takes. One is given to it only while it runs, and taken back any time. */
function ModelTasks({ model, routing, running, offered, busy, assign }: { model: LocalRuntimeModelDTO; routing?: LocalRuntimeStatusDTO["routing"]; running: boolean; offered: boolean; busy: boolean; assign: (size: string, on: boolean) => void }) {
  const assigned = model.assigned;
  if (!assigned || !model.sizes.length || (!running && !assigned.length)) return null;
  const elsewhere = model.sizes.filter((size) => routing?.[size]?.configured && !assigned.includes(size));
  const overridden = model.sizes.filter((size) => routing?.[size]?.overridden);
  return <div className="text-xs text-ink-2">
    <div className="flex flex-wrap items-center gap-s1"><span>Tasks:</span>{model.sizes.map((size) => <label key={size} className="flex items-center gap-1"><input type="checkbox" checked={assigned.includes(size)} disabled={busy || (!assigned.includes(size) && (!running || !offered || elsewhere.includes(size)))} onChange={(e) => assign(size, e.target.checked)} />{size}</label>)}</div>
    {elsewhere.length > 0 && <p className="text-ink-3">You already chose what runs {elsewhere.join(", ")} tasks. Change that in Agents first.</p>}
    {overridden.length > 0 && <p className="text-ink-3">This project chooses its own models for {overridden.join(", ")} tasks.</p>}
  </div>;
}

export function LocalModels({ client, repo }: { client: DaemonClient; repo?: string }) {
  const store = useStore();
  const [status, setStatus] = useState<LocalRuntimeStatusDTO | null>(null);
  const [statusFailed, setStatusFailed] = useState(false);
  const [policy, setPolicy] = useState<RoutingPolicyDTO>();
  const [models, setModels] = useState<LocalRuntimeModelsDTO | null>(null);
  const [modelsFailed, setModelsFailed] = useState(false);
  const [offers, setOffers] = useState<Record<string, LocalRuntimeStatusDTO>>({});
  const [settings, setSettings] = useState<LocalRuntimeSettingsDTO | null>(null);
  const [servers, setServers] = useState<LocalServerDTO[] | null>(null);
  const [savedServers, setSavedServers] = useState<LocalServerDTO[]>([]);
  const [saved, setSaved] = useState<LocalSavedModelDTO[] | null>(null);
  const [job, setJob] = useState<LocalSetupJobDTO | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [pending, setPending] = useState(false);
  const [plan, setPlan] = useState<LocalRemovalPlanDTO | null>(null);
  const [planModel, setPlanModel] = useState<string | undefined>();
  const [download, setDownload] = useState<string | null>(null);
  const reads = useRef(0);
  const jobVersion = useRef(0);
  const acting = useRef(false);
  const planning = useRef(false);
  const removal = useJob();
  useEffect(() => { if (removal.job?.status === "done" || removal.job?.status === "failed") planning.current = false; }, [removal.job?.status]);

  const reload = useCallback(async () => {
    const read = ++reads.current;
    setOffers({});
    const version = jobVersion.current;
    const take = async <T,>(request: Promise<T>, apply?: (value: T) => void, failed?: () => void) => {
      try { const value = await request; if (read === reads.current) { apply?.(value); return value; } }
      catch (e) { if (read === reads.current) { failed?.(); setError(message(e)); } }
    };
    const inventory = async () => {
      const readSettings = () => take(client.localRuntimeSettings(repo));
      let before = await readSettings();
      for (let attempt = 0; attempt < 2 && read === reads.current; attempt++) {
        const value = await take(client.localRuntimeModels(repo));
        if (read !== reads.current) return;
        const after = value ? await readSettings() : before;
        if (read !== reads.current) return;
        const matched = before?.model_path != null && before.model_path === after?.model_path;
        if (attempt === 0 && value && before && after && before.model_path !== after.model_path) {
          before = after;
          continue;
        }
        setSettings(after ?? before ?? null);
        setModels(value && !matched ? { ...value, models: value.models.map((model) => (
          model.name === "custom-gguf" ? { ...model, file_id: null } : model
        )) } : value ?? null);
        setModelsFailed(!value);
        return;
      }
    };
    if (repo) {
      void take(client.routing(repo, { scope: "user", learned: false }).then((result) => result.policy).catch(() => undefined), setPolicy);
    }
    await Promise.all([
      take(client.localRuntime(repo), (value) => { setStatus(value); setStatusFailed(false); }, () => { setStatus(null); setStatusFailed(true); }),
      inventory(),
      take(client.localServers(repo), (value) => setServers(value.servers)),
      take(client.savedLocalServers(repo), (value) => setSavedServers(value.servers)),
      take(client.savedLocalModels(repo), (value) => setSaved(value.models), () => setSaved(null)),
      take(client.localSetupJob(), (value) => { if (version === jobVersion.current) setJob(value.job); }),
    ]);
  }, [client, repo]);

  useEffect(() => {
    void reload();
    let seen = store.getState().lastEventId;
    const unsubscribe = store.subscribe(() => {
      const events = store.getState().recent.filter((event) => event.id > seen);
      if (events.length) seen = events[events.length - 1].id;
      for (const event of events) {
        if (event.kind !== "local_models.job" || !event.payload.job || typeof event.payload.job !== "object") continue;
        const next = event.payload.job as LocalSetupJobDTO;
        ++jobVersion.current;
        setJob(next);
        if (next.state !== "running") void reload();
      }
    });
    return () => { ++reads.current; unsubscribe(); };
  }, [reload, store]);

  useEffect(() => {
    let active = true;
    const read = reads.current;
    setOffers({});
    if (models) for (const model of models.models) {
      void client.localRuntime(repo, model.name).then((value) => {
        if (active && read === reads.current) setOffers((previous) => ({ ...previous, [model.name]: value }));
      }).catch((e) => { if (active && read === reads.current) setError(message(e)); });
    }
    return () => { active = false; };
  }, [client, repo, models]);

  const run = async (action: () => Promise<unknown>) => {
    if (acting.current || planning.current) return;
    acting.current = true; setPending(true); setError(null);
    try { await action(); } catch (e) { setError(message(e)); }
    finally { await reload(); acting.current = false; setPending(false); }
  };
  const busy = pending || removal.busy || job?.state === "running";
  const blocked = !status || (!!status.refusal && status.refusal.code !== "no_agent");
  const configurable = !blocked || status?.refusal?.code === "no_model" || (status?.refusal?.code === "settings" && !!settings?.problem);
  const setup = (model: string) => run(async () => {
    const current = offers[model];
    if (!current?.offer || current.refusal) throw new Error(current?.refusal?.reason ?? "No model is available.");
    const version = jobVersion.current;
    const started = await client.startLocalSetup({ offer_id: current.offer.id, model, repo });
    if (version === jobVersion.current) setJob(started);
  });
  const remove = (model?: string) => {
    if (planning.current || acting.current || job?.state === "running") return;
    planning.current = true;
    setPlan(null);
    setPlanModel(model);
    void removal.start("Checking the files", () => client.planLocalRemoval(model), (result) => setPlan(result as LocalRemovalPlanDTO));
  };
  const turnOn = () => run(() => client.patchConfig({ scope: "user", values: { local_models: true, local_runtime: null } }));
  const assign = (model: string, size: string, on: boolean) => run(async () => {
    if (!on) return client.turnOffLocalRouting(size, model);
    const offer = offers[model]?.offer;
    if (!offer) throw new Error(offers[model]?.refusal?.reason ?? "No model is available.");
    return client.turnOnLocalRouting({ offer_id: offer.id, model, size, repo, expected: models?.models.find((m) => m.assigned?.includes(size))?.name ?? null });
  });
  const setFile = (key: "model_path" | "lora_path", value: string | null, expected = settings?.[key]) =>
    run(() => client.saveLocalRuntimeSettings({ [key]: value }, { [key]: expected ?? null }));
  const chooseFile = async (key: "model_path" | "lora_path") => {
    if (!pickFile) return;
    const expected = settings?.[key];
    try { const path = await pickFile("Choose a GGUF file", ["gguf"]); if (path) await setFile(key, path, expected); } catch (e) { setError(message(e)); }
  };

  const there = !!status?.engine || !!models?.models.some((m) => m.installed || m.on_disk || m.running);
  const runningModels = models?.models.filter((m) => m.running && !m.starting) ?? [];
  const startingModel = models?.models.find((m) => m.starting);
  const usedMemory = runningModels.every((m) => m.memory != null) ? runningModels.reduce((sum, m) => sum + (m.memory ?? 0), 0) : null;
  const unreadable = statusFailed || modelsFailed || (!!status && status.engine === null && status.installed === null && !!models && models.models.every((m) => m.on_disk === null));
  const countOnDisk = models?.models.filter((m) => m.installed).length ?? 0;
  const runningJob = job?.state === "running" ? job : null;
  const fileId = models?.models.find((m) => m.name === "custom-gguf")?.file_id ?? null;
  const state = unreadable ? "Couldn't check" : !status || !models ? "Checking…" : status.refusal ? ({ disabled: "Turned off", policy: "Not allowed", unsupported: "Not available on this computer", settings: "Couldn't check" }[status.refusal.code] ?? "Unavailable") : runningModels.length ? "Running" : runningJob ? jobText(runningJob) : startingModel ? "Starting" : status.running ? "Running" : job?.state === "failed" && job.kind === "download" ? "Download stopped" : there ? "Not running" : "No models yet";
  const summary = runningJob ? `${runningJob.model} · ${jobText(runningJob)}${runningJob.total ? ` · ${gb(runningJob.received ?? 0)} of ${gb(runningJob.total)}` : ""}` : job?.state === "failed" ? job.reason ?? job.code : startingModel ? `${startingModel.name} · loading into memory` : runningModels.length ? `${modelCount(runningModels.length)} running${usedMemory != null ? ` · ${gb(usedMemory)} memory` : ""}` : countOnDisk ? `${modelCount(countOnDisk)} on disk` : "brindle's own runtime downloads and runs models on this computer.";
  return <section id="local-models" className="flex flex-col gap-s1" data-testid="local-models">
    <header className="flex flex-wrap items-baseline gap-x-s2"><h2 className={h2}>Local models</h2><span className="text-xs text-ink-3">Runtimes on this computer, and the tasks that use them.</span></header>
    {policy?.applies && <PolicySummary policy={policy} />}
    {error && <p className="text-xs text-fail" role="alert">{error} <button className={quiet} onClick={() => { setError(null); void reload(); }}>Look again</button></p>}
    <div className={`${card} flex flex-col divide-y divide-line`}>
      <RuntimeRow own title="brindle local" state={sourceBlocked(policy, "brindle-local") ? orgBlocked : state} detail={<>{status?.refusal?.reason ?? summary}{!open && runningJob?.kind === "download" && <DownloadBar job={runningJob} />}</>} actions={<>
        {status?.refusal?.code === "disabled" && <button className={button} disabled={busy} onClick={turnOn}>Turn on</button>}
        {unreadable && <button className={quiet} onClick={() => void reload()}>Look again</button>}
        {(there || (status && models && !unreadable && status.refusal?.code !== "unsupported")) && <button className={quiet} aria-expanded={open} onClick={() => setOpen(!open)}>{there ? "Manage" : "Set up"}</button>}
      </>}>
        {open && <>
          {blocked && <p className="text-xs text-ink-2">{status?.refusal?.code === "no_model" ? "No built-in model fits. You can choose your own model file." : "Nothing new can be downloaded or started. Existing models can still be stopped and eligible downloads removed."}</p>}
          {settings?.problem && <p role="alert" className="text-xs text-fail">{settings.problem}</p>}
          <div><div className="flex items-center gap-s1"><span className="text-xs font-medium text-ink-2">Models</span><span className="flex-1" />{usedMemory != null && runningModels.length > 0 && <span className="text-xs tabular-nums text-ink-3">Running models hold {gb(usedMemory)}{status?.machine_memory ? ` of ${gb(status.machine_memory)}` : ""} memory</span>}{usedMemory != null && runningModels.length > 0 && !!status?.machine_memory && <span aria-hidden className="h-[3px] w-24 overflow-hidden rounded-sm bg-line"><span className="block h-full bg-ink-3" style={{ width: `${Math.min(100, (usedMemory / status.machine_memory) * 100)}%` }} /></span>}</div>
            {models?.models.filter((m) => !blocked || m.installed || m.on_disk || m.running || !!m.assigned?.length || !!offers[m.name]?.offer || !!m.refused || (configurable && m.name === "custom-gguf" && settings?.model_path)).map((m) => <div key={m.name} className="flex flex-wrap items-center gap-s1 py-1.5" data-model={m.name}>
              <div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-s1"><span className="text-sm">{m.name === "custom-gguf" ? "Your model file" : m.name}</span>{m.refused && <Refusal reason={m.refused} />}</div><div className="text-xs text-ink-3">{m.starting ? "Starting: loading the model into memory." : m.running ? `Running${m.memory != null ? ` · ${gb(m.memory)} memory` : ""}${m.agents ? ` · ${m.agents} ${m.agents === 1 ? "agent" : "agents"}` : ""}` : m.name === "custom-gguf" ? "Your own file, not verified by brindle" : m.installed ? `${gb(m.on_disk ?? m.size)} on disk` : m.on_disk ? `Partly downloaded · ${gb(m.on_disk)} of ${gb(m.size)}` : m.installed === null ? "Couldn't check files" : m.fits === false ? `Needs ${m.min_memory_gb} GB memory` : `${gb(m.size)} download · needs ${m.min_memory_gb} GB memory`}{m.name === "custom-gguf" && settings?.model_path && <span className="block break-all">{String(settings.model_path)}</span>}</div>
                {m.name === "custom-gguf" && fileId && <div className="flex flex-wrap items-center gap-s1 text-xs text-ink-2" data-file-id={fileId}>File ID for admin approval <code className="font-mono">{fileId.length > 20 ? `${fileId.slice(0, 13)}…${fileId.slice(-6)}` : fileId}</code><button className={quiet} onClick={() => void (async () => { try { await navigator.clipboard.writeText(fileId); } catch (e) { setError(message(e)); } })()}>Copy</button></div>}
                <ModelTasks model={m} routing={status?.routing} running={!!m.running && !m.starting} offered={!!offers[m.name]?.offer && !m.refused} busy={!!busy} assign={(size, on) => void assign(m.name, size, on)} />
                {offers[m.name]?.refusal && !(m.refused && offers[m.name].refusal?.code === "policy") && !["no_agent", "disabled", "unsupported"].includes(offers[m.name].refusal!.code) && !(offers[m.name].refusal!.code === "no_model" && m.fits === false) && !(offers[m.name].refusal!.code === status?.refusal?.code && offers[m.name].refusal!.reason === status?.refusal?.reason) && <p role="alert" className="text-xs text-fail">{offers[m.name].refusal?.reason}</p>}
                {job?.model === m.name && job.state !== "done" && <div className={job.state === "failed" ? "text-xs text-fail" : "text-xs text-ink-2"} role={job.state === "failed" ? "alert" : "status"}>{job.state === "failed" ? job.reason : jobText(job)}{job.total ? ` · ${gb(job.received ?? 0)} of ${gb(job.total)}` : ""}{job.state === "running" && (job.kind === "download" || job.kind === "identify") && <DownloadBar job={job} />}{job.state === "running" && job.kind === "setup" && <div className="local-start-bar mt-1.5 mb-1 h-[3px] w-full max-w-[420px] overflow-hidden rounded-sm bg-line"><div /></div>}</div>}
                {m.starting && !(job?.model === m.name && job.state === "running" && job.kind === "setup") && <div className="local-start-bar mt-1.5 mb-1 h-[3px] w-full max-w-[420px] overflow-hidden rounded-sm bg-line"><div /></div>}
              </div>
              {m.running ? <button className={quiet} disabled={pending || removal.busy} onClick={() => void run(() => client.stopLocalModel(m.name))}>Stop</button> : m.running === false && (m.installed || (m.name === "custom-gguf" && !!settings?.model_path)) && m.sizes.length > 0 && offers[m.name]?.offer && !offers[m.name]?.refusal && !m.refused ? <button className={quiet} disabled={busy} onClick={() => void setup(m.name)}>Start</button> : null}
              {m.fits !== false && m.name !== "custom-gguf" && m.installed === false && !m.refused && offers[m.name] && (!offers[m.name].refusal || offers[m.name].refusal?.code === "no_agent") && (download === m.name ? <><span className="text-xs text-ink-2">Download about {gb(m.size)}?</span><button className={button} disabled={busy} onClick={() => { setDownload(null); void run(async () => { const version = jobVersion.current; const started = await client.startLocalDownload(m.name, repo); if (version === jobVersion.current) setJob(started); }); }}>Confirm download</button><button className={quiet} onClick={() => setDownload(null)}>Cancel</button></> : <button className={button} disabled={busy} onClick={() => setDownload(m.name)}>{m.on_disk ? "Resume" : "Download"}</button>)}
              {m.name === "custom-gguf" && status?.refusal?.code !== "unsupported" && !fileId && settings?.model_path != null && !(job?.kind === "identify" && job.state === "running") && <button className={quiet} disabled={busy} onClick={() => void run(async () => { const version = jobVersion.current; const started = await client.startLocalIdentify(); if (version === jobVersion.current) setJob(started); })}>Identify file</button>}
              {m.name === "custom-gguf" ? (configurable || !!m.refused) && settings?.model_path != null && <>{pickFile && configurable && !m.refused && <button className={quiet} disabled={busy} onClick={() => void chooseFile("model_path")}>Choose file…</button>}<button className={quiet} disabled={busy} onClick={() => void setFile("model_path", null)}>Remove</button></> : !m.running && !!m.on_disk && status?.removable && <button className={quiet} disabled={busy} onClick={() => remove(m.name)}>Delete</button>}
            </div>)}
            {(configurable || status?.refusal?.code === "policy") && settings && !settings.model_path && <div className="flex items-center gap-s1 py-1.5"><div className="flex-1"><div className="text-sm">Your model file</div><p className="text-xs text-ink-3">Use your own GGUF file in place of the built-in choice.</p></div>{pickFile && <button className={quiet} disabled={busy} onClick={() => void chooseFile("model_path")}>Choose file…</button>}</div>}
            {configurable && settings && <div className="flex items-center gap-s1 py-1.5"><div className="min-w-0 flex-1"><div className="text-sm">LoRA adapter</div><p className="break-all text-xs text-ink-3">{settings.lora_path ? String(settings.lora_path) : "A GGUF adapter for the model."}</p></div>{pickFile && <button className={quiet} disabled={busy} onClick={() => void chooseFile("lora_path")}>Choose file…</button>}{settings.lora_path != null && <button className={quiet} disabled={busy} onClick={() => void setFile("lora_path", null)}>Remove</button>}</div>}
          </div>
          {removal.busy && <p className="text-xs text-ink-2" role="status">Checking the files…</p>}
          {removal.job?.status === "failed" && <p className="text-xs text-fail" role="alert">{removal.job.error}</p>}
          {plan && <div className="flex flex-wrap items-center gap-s1 text-xs text-ink-2">Remove {planModel ?? "all downloads"}: {plan.files} files ({gb(plan.size)})? Your own files stay. <button className={button} disabled={busy} onClick={() => { const id = plan.id; setPlan(null); void run(() => client.removeLocalDownloads(id)); }}>Remove</button><button className={quiet} onClick={() => setPlan(null)}>Cancel</button></div>}
          <div className="flex flex-wrap items-center gap-s1">
            {configurable && <button className={quiet} aria-expanded={settingsOpen} onClick={() => setSettingsOpen(!settingsOpen)}>Server settings</button>}
            <span className="flex-1" />
            {job?.state === "running" && <button className={quiet} disabled={pending || removal.busy} onClick={() => void run(() => client.cancelLocalSetupJob(job.id))}>Cancel {job.kind}</button>}
            {status?.removable && <button className={quiet} disabled={busy} onClick={() => remove()}>Remove all downloads</button>}
          </div>
          {settingsOpen && configurable && settings && <>{status?.overrides && Object.keys(status.overrides).length > 0 && <p className="text-xs text-ink-3">This project overrides: {Object.entries(status.overrides).map(([key, value]) => `${key}: ${String(value)}`).join(", ")}.</p>}<RuntimeSettings settings={settings} busy={!!busy} client={client} run={run} engine={status?.engine} /></>}
        </>}
      </RuntimeRow>
      {servers?.map((server) => <ServerRow key={`discovered:${server.base_url}`} client={client} server={server} saved={saved} repo={repo} reload={reload} blockedByOrg={server.blocked_by_org} />)}
      {savedServers.map((server) => <ServerRow key={`saved:${server.base_url}`} client={client} server={server} saved={saved} repo={repo} reload={reload} blockedByOrg={server.blocked_by_org} remote />)}
      <AnotherServer client={client} repo={repo} reload={reload} />
    </div>
  </section>;
}

function RuntimeSettings({ settings, busy, client, run, engine }: { settings: LocalRuntimeSettingsDTO; busy: boolean; client: DaemonClient; run: (action: () => Promise<unknown>) => Promise<void>; engine?: boolean | null }) {
  const text = (value: unknown) => String(value ?? "");
  const texts = (values: LocalRuntimeSettingsDTO["extra"]): Record<string, string> => Object.fromEntries(Object.entries(values ?? {}).map(([key, value]) => [key, text(value)]));
  const [context, setContext] = useState(() => text(settings.context_tokens));
  const [parallel, setParallel] = useState(() => text(settings.parallel));
  const [extra, setExtra] = useState(() => texts(settings.extra));
  const base = useRef(settings);
  const save = () => run(async () => {
    const draft = { context_tokens: context ? Number(context) : null, parallel: parallel ? Number(parallel) : null, extra: Object.fromEntries(Object.entries(extra).filter(([, value]) => value !== "").map(([key, value]) => [key, Number(value)])) };
    const original = base.current as unknown as Record<string, unknown>;
    const changes = Object.fromEntries(Object.entries(draft).filter(([key, value]) => JSON.stringify(value ?? null) !== JSON.stringify(original[key] ?? (key === "extra" ? {} : null))));
    if (!Object.keys(changes).length) return;
    const saved = await client.saveLocalRuntimeSettings(changes, Object.fromEntries(Object.keys(changes).map((key) => [key, original[key] ?? null])));
    base.current = saved;
    // The inputs follow the new baseline, or the next save would undo another window's change. One typed in meanwhile stays.
    const follow = (now: string, sent: string, next: string) => now === sent ? next : now;
    setContext((now) => follow(now, context, text(saved.context_tokens)));
    setParallel((now) => follow(now, parallel, text(saved.parallel)));
    setExtra((now) => {
      const next = texts(saved.extra);
      return Object.fromEntries(Object.keys({ ...now, ...next }).map((key) => [key, follow(now[key] ?? "", extra[key] ?? "", next[key] ?? "")]));
    });
  });
  return <div className="flex flex-col gap-s1 text-sm">
    <div className="grid max-w-[640px] grid-cols-1 gap-x-s4 gap-y-s1 sm:grid-cols-2">
    <label className="flex items-baseline justify-between gap-s2">Context size <input className={`${field} w-24 text-right font-mono`} type="number" min="1" value={context} onChange={(e) => setContext(e.target.value)} /></label>
    <label className="flex items-baseline justify-between gap-s2">Agents at once <input className={`${field} w-24 text-right font-mono`} type="number" min="1" value={parallel} onChange={(e) => setParallel(e.target.value)} /></label>
    {[["threads", "Threads"], ["threads-batch", "Batch threads"], ["batch-size", "Batch size"], ["ubatch-size", "Microbatch size"], ["n-gpu-layers", "GPU layers"]].map(([key, label]) => <label className="flex items-baseline justify-between gap-s2" key={key}>{label} <input className={`${field} w-24 text-right font-mono`} type="number" min={key === "n-gpu-layers" ? "0" : "1"} value={extra[key] ?? ""} placeholder="Auto" onChange={(e) => setExtra({ ...extra, [key]: e.target.value })} /></label>)}
    </div>
    <div className="flex flex-wrap items-center gap-s1"><p className="flex-1 text-xs text-ink-3">{engine === true ? "Engine: brindle's copy of llama.cpp, verified. " : engine === false ? "Engine: llama.cpp, downloaded the first time a model starts. " : ""}Changes apply the next time a model starts.</p><button className={button} disabled={busy} onClick={() => void save()}>Save settings</button></div>
  </div>;
}

function ServerRow({ client, server, saved, repo, reload, blockedByOrg, remote = false }: { client: DaemonClient; server: LocalServerDTO; saved: LocalSavedModelDTO[] | null; repo?: string; reload: () => Promise<void>; blockedByOrg?: boolean; remote?: boolean }) {
  const [open, setOpen] = useState(false);
  const [steps, setSteps] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const acting = useRef(false);
  const testingJob = useRef(false);
  const test = useJob();
  const [testing, setTesting] = useState<string | null>(null);
  useEffect(() => { if (test.job?.status === "done" || test.job?.status === "failed") testingJob.current = false; }, [test.job?.status]);
  const act = async (fn: () => Promise<unknown>) => { if (acting.current) return; acting.current = true; setBusy(true); setError(null); try { await fn(); } catch (e) { setError(message(e)); } finally { await reload(); acting.current = false; setBusy(false); } };
  const names = [...new Set([...(server.models ?? []), ...(saved ?? []).filter((m) => m.base_url === server.base_url).map((m) => m.model)])];
  let host = "";
  try { host = new URL(server.base_url).hostname; } catch { /* The server address is shown as returned. */ }
  const away = remote && host && !["localhost", "127.0.0.1", "[::1]"].includes(host);
  const command = (text: string) => <span className="inline-flex flex-wrap items-center gap-s1"><code className="font-mono text-ink">{text}</code><button className={quiet} onClick={() => void (async () => { try { await navigator.clipboard.writeText(text); } catch (e) { setError(message(e)); } })()}>Copy</button></span>;
  const state = server.problem ? server.code !== "unreachable" ? "Can't use it" : server.installed ? "Not running" : "Not found" : remote ? "Connected" : "Running";
  return <RuntimeRow title={remote ? "Another server" : server.name} state={blockedByOrg ? orgBlocked : state} detail={server.problem ?? `${server.base_url} · ${modelCount(names.length)}${away ? ` · Tasks routed to it send your code to ${host}.` : ""}`} actions={<><button className={quiet} onClick={() => void reload()}>Look again</button>{!remote && server.code === "unreachable" && !server.installed && <button className={quiet} aria-expanded={steps} onClick={() => setSteps(!steps)}>How to install</button>}<button className={quiet} aria-expanded={open} onClick={() => setOpen(!open)}>Manage</button>{remote && <button className={quiet} disabled={busy} onClick={() => void act(() => client.forgetLocalServer(server.base_url))}>Remove server</button>}</>}>
    {!remote && server.code === "unreachable" && server.installed && startCommands[server.name] && <p className="text-sm text-ink-2">Start its server: {command(startCommands[server.name])}</p>}
    {steps && <ol className="list-decimal space-y-1 pl-5 text-sm text-ink-2">{server.name === "llama.cpp" ? <><li>Install with Homebrew: {command("brew install llama.cpp")}</li><li>Start a server with a model file: {command(startCommands[server.name])}</li></> : <><li>Get {server.name} {installPages[server.name] && <button className="underline underline-offset-2" onClick={() => void openExternal(installPages[server.name])}>from its website</button>}.</li><li>Open it and download a model.{server.name === "Ollama" && <> For example: {command("ollama pull qwen3-coder:30b")}</>}</li><li>Set the model's context length to 40,000 or more.</li><li>Start its server: {command(startCommands[server.name])}</li></>}<li>Look again here; brindle checks <span className="font-mono">{server.base_url}</span>.</li></ol>}
    {error && <p role="alert" className="text-xs text-fail">{error}</p>}
    {open && <>
      {server.problem && <p className="text-xs text-ink-2">Start and download models in {remote ? "the server's own app" : server.name}, then look again.</p>}
      {saved === null ? <p className="text-xs text-ink-2">Saved models couldn't be read. Look again before changing them.</p> : names.map((name) => <ExternalModel key={name} client={client} server={server} name={name} all={saved} repo={repo} busy={busy || test.busy} act={act} onTest={() => { if (testingJob.current) return; testingJob.current = true; setTesting(name); void test.start("Testing tool calling", () => client.testLocalToolCall(server.base_url, name, remote, repo)); }} />)}
      {test.busy && <p className="text-xs text-ink-2" role="status">Testing {testing}…</p>}
      {test.job?.status === "failed" && <p role="alert" className="text-xs text-fail">{test.job.error}</p>}
      {test.job?.status === "done" && <p role="status" className="text-xs text-ink-2">{testing}: {(test.job.result as LocalToolTestDTO)?.ok ? "Tool calling works." : (test.job.result as LocalToolTestDTO)?.reason}</p>}
    </>}
  </RuntimeRow>;
}

const TASKS = ["light", "medium", "heavy", "advanced"];

function ExternalModel({ client, server, name, all, repo, busy, act, onTest }: { client: DaemonClient; server: LocalServerDTO; name: string; all: LocalSavedModelDTO[]; repo?: string; busy: boolean; act: (fn: () => Promise<unknown>) => Promise<void>; onTest: () => void }) {
  const saved = all.find((m) => m.base_url === server.base_url && m.model === name);
  const [context, setContext] = useState(saved?.context_tokens ? String(saved.context_tokens) : "");
  const [sizes, setSizes] = useState<string[]>(saved?.sizes ?? []);
  const base = useRef(saved);
  // For each task, the models as they were when the draft began or that task was last ticked here:
  // a later reload isn't the person's choice.
  const seen = useRef(TASKS.map(() => all));
  const pick = (size: string, on: boolean) => {
    seen.current = seen.current.map((list, i) => TASKS[i] === size ? all : list);
    setSizes(on ? [...sizes, size] : sizes.filter((s) => s !== size));
  };
  useEffect(() => {
    if (busy) return;
    const original = base.current;
    if (context === (original?.context_tokens ? String(original.context_tokens) : "") && JSON.stringify([...sizes].sort()) === JSON.stringify([...(original?.sizes ?? [])].sort())) {
      seen.current = TASKS.map(() => all);
      if (JSON.stringify(saved ?? null) === JSON.stringify(original ?? null)) return;
      setContext(saved?.context_tokens ? String(saved.context_tokens) : "");
      setSizes(saved?.sizes ?? []);
      base.current = saved;
    }
  }, [all, saved, context, sizes, busy]);
  // A refused model can only give tasks back: no new task and the context size as saved.
  const kept = saved?.sizes.filter((size) => sizes.includes(size)) ?? [];
  const givesBack = !!saved && kept.length < saved.sizes.length;
  const save = () => act(async () => {
    const others = new Map<string, LocalSavedModelDTO>();
    TASKS.forEach((size, i) => seen.current[i].filter((m) => m.sizes.includes(size) && (m.base_url !== server.base_url || m.model !== name))
      .forEach((m) => others.set(m.profile, { ...m, sizes: [...(others.get(m.profile)?.sizes ?? []), size] })));
    const expected = [...others.values(), ...(base.current ? [base.current] : [])];
    const contextTokens = saved?.refused ? saved.context_tokens : context ? Number(context) : undefined;
    base.current = await client.saveLocalModel({
      url: server.base_url, model: name, sizes: saved?.refused ? kept : sizes, repo, confirmed: true, expected,
      ...(contextTokens == null ? {} : { context_tokens: contextTokens }),
    });
  });
  return <div className="flex flex-col gap-1 border-t border-line py-s1"><div className="flex flex-wrap items-center gap-s1"><span className="text-sm">{name}</span>{saved?.refused && <Refusal reason={saved.refused} />}<span className="flex-1" />{!saved?.refused && <button className={quiet} disabled={busy} onClick={onTest}>Test tool calling</button>}{saved && <button className={quiet} disabled={busy} onClick={() => void act(() => client.forgetLocalModel(saved, repo))}>Remove</button>}</div>
    {saved?.refused ? saved.sizes.length > 0 && <div className="flex flex-wrap items-center gap-s1 text-xs text-ink-2">
      <span>Uncheck tasks to give them back</span>
      {saved.sizes.map((size) => <label key={size} className="flex items-center gap-1"><input type="checkbox" checked={sizes.includes(size)} disabled={busy} onChange={(e) => pick(size, e.target.checked)} />{size}</label>)}
      {givesBack && <button className={button} disabled={busy} onClick={() => void save()}>Apply task changes</button>}
    </div> : <div className="flex flex-wrap items-center gap-s1 text-xs text-ink-2"><label>Context size <input className={`${field} w-24`} type="number" min="1" value={context} onChange={(e) => setContext(e.target.value)} /></label><span>Tasks:</span>{TASKS.map((size) => <label key={size} className="flex items-center gap-1"><input type="checkbox" checked={sizes.includes(size)} onChange={(e) => pick(size, e.target.checked)} />{size}</label>)}<button className={button} disabled={busy || (saved?.context_tokens != null && !context)} onClick={() => void save()}>Use</button>{saved?.context_tokens != null && !context && <span>Enter a context size to save this model.</span>}</div>}
  </div>;
}

function AnotherServer({ client, repo, reload }: { client: DaemonClient; repo?: string; reload: () => Promise<void> }) {
  const [open, setOpen] = useState(false);
  const [url, setUrl] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const connecting = useRef(false);
  const connect = async (confirmed: boolean) => {
    if (connecting.current) return;
    connecting.current = true; setBusy(true); setError(null);
    try { const server = await client.checkLocalServer(url, confirmed, repo); if (server.problem) throw new Error(server.problem); const kept = await client.saveLocalServer(url, confirmed, repo); if (kept.problem) throw new Error(kept.problem); setOpen(false); setConfirm(false); setUrl(""); await reload(); }
    catch (e) { if (e instanceof DaemonError && e.code === "confirm_server") setConfirm(true); else setError(message(e)); }
    finally { connecting.current = false; setBusy(false); }
  };
  return <RuntimeRow mark={<span className="text-lg text-ink-3">+</span>} title="Another server" detail="Any server with an OpenAI-compatible API. A server on another machine needs HTTPS." actions={<button className={quiet} aria-label="Add another server" aria-expanded={open} onClick={() => setOpen(!open)}><svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" style={{ transform: open ? "rotate(180deg)" : undefined }}><path d="m6 9 6 6 6-6" /></svg></button>}>
    {open && <div className="flex flex-wrap items-center gap-s1"><label className="text-sm">Server address <input className={field} value={url} disabled={busy} onChange={(e) => { setUrl(e.target.value); setConfirm(false); }} placeholder="http://localhost:8000/v1" /></label><button className={button} disabled={busy || !url} onClick={() => void connect(false)}>Connect</button>{confirm && <><span className="text-xs text-ink-2">Tasks routed to this server send your code there.</span><button className={button} disabled={busy} onClick={() => void connect(true)}>Use this server</button></>}{error && <p role="alert" className="text-xs text-fail">{error}</p>}</div>}
  </RuntimeRow>;
}
