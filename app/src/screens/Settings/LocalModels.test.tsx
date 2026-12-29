import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonError, type DaemonClient } from "../../api/client";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { LocalModels } from "./LocalModels";

afterEach(cleanup);

it("downloads and starts a model through the runtime panel", async () => {
  let installed = false;
  let running = false;
  const model = () => ({ name: "example", size: 1024, min_memory_gb: 1, fits: true, installed, on_disk: installed ? 1024 : 0, in_use: false, sizes: ["light"], assigned: [], running, agents: 0, memory: 0 });
  const client = {
    localRuntime: async () => ({ offer: { id: "offer", model: "example", custom: false, size: 1024 }, refusal: null, engine: installed, installed, size: 1024, running, memory: 1024, removable: installed, routing: {}, overrides: {}, job: null }),
    localRuntimeModels: async () => ({ models: [model()] }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }),
    savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }),
    localSetupJob: async () => ({ job: null }),
    startLocalDownload: async () => { installed = true; return { id: "download", kind: "download", model: "example", phase: "done", state: "done" }; },
    startLocalSetup: async () => { running = true; return { id: "setup", kind: "setup", model: "example", phase: "done", state: "done" }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo="/project" /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Set up" }));
  const item = () => within(document.querySelector('[data-model="example"]') as HTMLElement);
  fireEvent.click(item().getByRole("button", { name: "Download" }));
  fireEvent.click(item().getByRole("button", { name: "Confirm download" }));
  await waitFor(() => expect(item().getByRole("button", { name: "Start" })).toBeTruthy());
  fireEvent.click(item().getByRole("button", { name: "Start" }));
  await waitFor(() => expect(item().getByRole("button", { name: "Stop" })).toBeTruthy());
});

it("keeps newer job progress when the initial job read returns late", async () => {
  let finishRead!: (value: { job: null }) => void;
  const store = createAppStore();
  const client = {
    localRuntime: async () => ({ refusal: null, engine: false, installed: false, running: false, removable: false, memory: null, routing: {}, overrides: {}, job: null }),
    localRuntimeModels: async () => ({ models: [{ name: "example", size: 1024, min_memory_gb: 1, fits: true, installed: false, on_disk: 0, in_use: false, sizes: ["light"], assigned: [], running: false }] }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }),
    savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }),
    localSetupJob: () => new Promise<{ job: null }>((resolve) => { finishRead = resolve; }),
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={store}><LocalModels client={client} /></StoreContext.Provider>);
  act(() => store.dispatch({ type: "stream", message: { type: "event", id: 1, ts: 0, kind: "local_models.job", repo_root: null, root_id: null, agent_id: null, workspace_id: null, task_id: null, payload: { job: { id: "j", kind: "download", model: "example", state: "running", phase: "receiving" } } } }));
  await act(async () => { finishRead({ job: null }); });
  fireEvent.click(await screen.findByRole("button", { name: "Set up" }));
  const item = within(document.querySelector('[data-model="example"]') as HTMLElement);
  expect(item.getByRole("status").textContent).toContain("receiving");
  expect(item.getByRole("button", { name: "Download" }).hasAttribute("disabled")).toBe(true);
});

it("asks before connecting a remote server and shows its models after it is kept", async () => {
  const url = "https://models.example/v1";
  let kept = false;
  const server = { name: "models.example", base_url: url, models: ["remote-model"] };
  const client = {
    localRuntime: async () => ({ refusal: null, engine: false, installed: false, running: false, removable: false, memory: null, routing: {}, overrides: {}, job: null }),
    localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: kept ? [server] : [] }),
    savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    checkLocalServer: async (_url: string, confirmed: boolean) => { if (!confirmed) throw new DaemonError("confirm_server", "Confirm", 409); return server; },
    saveLocalServer: async () => { kept = true; return server; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo="/project" /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Add" }));
  fireEvent.change(screen.getByLabelText("Server address"), { target: { value: url } });
  fireEvent.click(screen.getByRole("button", { name: "Connect" }));
  fireEvent.click(await screen.findByRole("button", { name: "Use this server" }));
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  expect(await screen.findByText("remote-model")).toBeTruthy();
});

it("does not overwrite another window's model assignment with an older draft", async () => {
  const url = "http://127.0.0.1:11434/v1";
  let sizes = ["light"];
  const profile = () => ({ base_url: url, model: "example", profile: "local-example", sizes: [...sizes], context_tokens: null });
  const client = {
    localRuntime: async () => ({ refusal: null, engine: false, installed: false, running: false, removable: false, memory: null, routing: {}, overrides: {}, job: null }),
    localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [{ name: "Ollama", base_url: url, models: ["example"] }] }),
    savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [profile()] }), localSetupJob: async () => ({ job: null }),
    saveLocalModel: async (body: { sizes: string[] }) => { sizes = body.sizes; return profile(); },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo="/project" /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  fireEvent.click(screen.getByLabelText("medium"));
  sizes = ["heavy"];
  fireEvent.click(screen.getByRole("button", { name: "Use" }));
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(sizes).toEqual(["heavy"]);
});

it("still lets a running model stop when settings cannot be read", async () => {
  let running = true;
  const client = {
    localRuntime: async () => ({ refusal: { code: "settings", reason: "Settings unavailable" }, engine: true, installed: true, running, removable: null, memory: null, routing: {}, overrides: {}, job: null }),
    localRuntimeModels: async () => ({ models: [{ name: "example", size: 1024, min_memory_gb: 1, fits: true, installed: true, on_disk: 1024, in_use: false, sizes: ["light"], assigned: [], running }] }),
    localRuntimeSettings: async () => { throw new Error("Settings unavailable"); },
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }),
    savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    stopLocalModel: async () => { running = false; return { stopped: true }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  const item = within(document.querySelector('[data-model="example"]') as HTMLElement);
  expect(item.queryByRole("button", { name: "Delete" })).toBeNull();
  fireEvent.click(item.getByRole("button", { name: "Stop" }));
  await waitFor(() => expect(running).toBe(false));
  await waitFor(() => expect(item.queryByRole("button", { name: "Stop" })).toBeNull());
});

it("starts an own model file even before the engine is installed", async () => {
  let started = false;
  const client = {
    localRuntime: async () => ({ offer: { id: "offer", model: "custom-gguf", custom: true, size: 1024 }, refusal: null, engine: false, installed: false, running: started, removable: false, memory: null, routing: {}, overrides: {}, job: null }),
    localRuntimeModels: async () => ({ models: [{ name: "custom-gguf", size: 1024, min_memory_gb: 1, fits: true, installed: false, on_disk: 1024, in_use: false, sizes: ["light"], assigned: [], running: started }] }),
    localRuntimeSettings: async () => ({ model_path: "/models/own.gguf" }),
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    startLocalSetup: async () => { started = true; return { id: "setup", kind: "setup", model: "custom-gguf", phase: "done", state: "done" }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  const item = within(document.querySelector('[data-model="custom-gguf"]') as HTMLElement);
  await waitFor(() => expect(item.getByRole("button", { name: "Start" })).toBeTruthy());
  expect(item.queryByRole("button", { name: "Download" })).toBeNull();
  fireEvent.click(item.getByRole("button", { name: "Start" }));
  await waitFor(() => expect(item.getByRole("button", { name: "Stop" })).toBeTruthy());
});
