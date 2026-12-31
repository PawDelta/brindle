import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonClient, DaemonError } from "../../api/client";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { LocalModels } from "./LocalModels";

vi.mock("../../api/open", () => ({ pickFile: async () => "/models/own.gguf", openExternal: vi.fn() }));

afterEach(cleanup);

it("shows a failed setup as a setup failure, with its error", async () => {
  const client = {
    localRuntime: async () => ({ refusal: null, engine: true, installed: true, running: false }),
    localRuntimeModels: async () => ({ models: [{ name: "example", installed: true, on_disk: 1, running: false, sizes: ["light"] }] }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }),
    localSetupJob: async () => ({ job: { id: "setup", kind: "setup", model: "example", state: "failed", phase: "launch", reason: "Could not start" } }),
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  const item = within(document.querySelector('[data-model="example"]') as HTMLElement);
  expect(item.getByRole("alert").textContent).toContain("Could not start");
  expect(document.querySelector("[data-state]")?.getAttribute("data-state")).toBe("idle");     // a stopped download reads "fail"
});

it("does not show a refusal alert for a model that does not fit", async () => {
  let respond!: (value: unknown) => void;
  const client = {
    localRuntime: async (_repo?: string, model?: string) => model ? new Promise((resolve) => { respond = resolve; }) : { refusal: null },
    localRuntimeModels: async () => ({ models: [{ name: "large", installed: false, on_disk: 0, running: false, fits: false, min_memory_gb: 64, sizes: [] }] }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Set up" }));
  const item = within(document.querySelector('[data-model="large"]') as HTMLElement);
  await act(async () => { respond({ refusal: { code: "no_model", reason: "Too large" } }); });
  expect(item.queryByRole("alert")).toBeNull();
});

it("keeps running models manageable when runtime status cannot be read", async () => {
  let running = true;
  const client = {
    localRuntime: async () => { throw new Error("unavailable"); },
    localRuntimeModels: async () => ({ models: [{ name: "example", installed: true, on_disk: 1, running, sizes: ["light"] }] }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    stopLocalModel: async () => { running = false; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  fireEvent.click(screen.getByRole("button", { name: "Stop" }));
  await waitFor(() => expect(running).toBe(false));
});

it("does not treat a pending or failed models read as an empty inventory", async () => {
  let fail!: (error: Error) => void;
  const client = {
    localRuntime: async () => ({ refusal: null, engine: false, installed: false, running: false }),
    localRuntimeModels: () => new Promise((_resolve, reject) => { fail = reject; }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  await screen.findByText("Checking…");
  expect(screen.queryByRole("button", { name: "Set up" })).toBeNull();
  await act(async () => { fail(new Error("Inventory unavailable")); });
  expect(screen.getByText("Couldn't check")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Set up" })).toBeNull();
});

it("shows a refused removal while a server is collapsed", async () => {
  const client = {
    localRuntime: async () => ({ refusal: null }), localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [{ name: "remote", base_url: "https://example.com/v1", models: [] }] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    forgetLocalServer: async () => { throw new Error("Remove models first"); },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Remove server" }));
  expect(await screen.findByRole("alert")).toBeTruthy();
});

it("only offers downloads for models allowed by their own policy", async () => {
  const client = {
    localRuntime: async (_repo?: string, model?: string) => model === "refused" ? { refusal: { code: "policy", reason: "Not allowed" } } : { refusal: null, offer: { id: "allowed", model: "allowed" } },
    localRuntimeModels: async () => ({ models: ["allowed", "refused"].map((name) => ({ name, installed: false, on_disk: 0, running: false, fits: true, size: 1, sizes: ["light"] })) }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Set up" }));
  const allowed = within(document.querySelector('[data-model="allowed"]') as HTMLElement);
  const refused = within(document.querySelector('[data-model="refused"]') as HTMLElement);
  expect(await allowed.findByRole("button", { name: "Download" })).toBeTruthy();
  expect(await refused.findByRole("alert")).toBeTruthy();
  expect(refused.queryByRole("button", { name: "Download" })).toBeNull();
});

it("allows an own file when no built-in model fits", async () => {
  let path: string | null = null;
  let started = false;
  const client = {
    localRuntime: async () => ({ refusal: path ? null : { code: "no_model", reason: "No model fits" }, offer: path ? { id: "own", model: "custom-gguf" } : null }),
    localRuntimeModels: async () => ({ models: path ? [{ name: "custom-gguf", path: path, installed: false, on_disk: 1, running: started, sizes: ["light"] }] : [] }), localRuntimeSettings: async () => ({ model_path: path }),
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    saveLocalRuntimeSettings: async (value: { model_path: string }) => { path = value.model_path; return value; },
    startLocalSetup: async () => { started = true; return { state: "done" }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Set up" }));
  fireEvent.click((await screen.findAllByRole("button", { name: "Choose file…" }))[0]);
  await waitFor(() => expect(path).toBe("/models/own.gguf"));
  fireEvent.click(await screen.findByRole("button", { name: "Start" }));
  await waitFor(() => expect(started).toBe(true));
});

it("keeps an assigned custom model visible so its task can be unassigned while runtime is disabled", async () => {
  let assigned = ["light"];
  const client = {
    localRuntime: async () => ({ refusal: { code: "disabled", reason: "Turned off" }, engine: false }),
    localRuntimeModels: async () => ({ models: [{ name: "custom-gguf", installed: false, on_disk: 0, running: false, sizes: ["light"], assigned }] }),
    localRuntimeSettings: async () => ({ model_path: null }),
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    turnOffLocalRouting: async (size: string) => { assigned = assigned.filter((item) => item !== size); return { saved: true }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Set up" }));
  const item = document.querySelector('[data-model="custom-gguf"]');
  expect(item).toBeTruthy();
  fireEvent.click(within(item as HTMLElement).getByLabelText("light"));
  await waitFor(() => expect(assigned).toEqual([]));
});

it("starts with the offer loaded for the model", async () => {
  let offer = "offer-1";
  let submitted = "";
  const client = {
    localRuntime: async () => ({ refusal: null, offer: { id: offer, model: "example" } }),
    localRuntimeModels: async () => ({ models: [{ name: "example", installed: true, on_disk: 1, running: false, sizes: ["light"] }] }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    startLocalSetup: async (body: { offer_id: string }) => { submitted = body.offer_id; if (submitted === "offer-1") throw new DaemonError("changed", "Changed", 409); return { state: "done" }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  const start = await screen.findByRole("button", { name: "Start" });
  offer = "offer-2";
  fireEvent.click(start);
  await waitFor(() => expect(submitted).toBe("offer-1"));
  await screen.findByRole("alert");
  fireEvent.click(await screen.findByRole("button", { name: "Start" }));
  await waitFor(() => expect(submitted).toBe("offer-2"));
});

it("updates untouched assignments after another model takes a task", async () => {
  const url = "http://127.0.0.1:11434/v1";
  let profiles = [{ base_url: url, model: "one", profile: "one", sizes: [] as string[], context_tokens: null }, { base_url: url, model: "two", profile: "two", sizes: [] as string[], context_tokens: null }];
  const client = {
    routing: async () => ({}),
    localRuntime: async () => ({ refusal: null }), localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [{ name: "Ollama", base_url: url, models: ["one", "two"] }] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: profiles }), localSetupJob: async () => ({ job: null }),
    saveLocalModel: async (body: { model: string; sizes: string[] }) => { profiles = profiles.map((p) => ({ ...p, sizes: p.model === body.model ? [...body.sizes].sort() : p.sizes.filter((s) => !body.sizes.includes(s)) })); return profiles.find((p) => p.model === body.model); },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo="/project" /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  const rows = screen.getAllByLabelText("light") as HTMLInputElement[];
  fireEvent.click(screen.getAllByLabelText("medium")[0]);
  fireEvent.click(rows[0]);
  fireEvent.click(screen.getAllByRole("button", { name: "Use" })[0]);
  await waitFor(() => expect(profiles[0].sizes).toEqual(["light", "medium"]));
  await waitFor(() => expect(screen.getAllByRole("button", { name: "Use" })[1].hasAttribute("disabled")).toBe(false));
  fireEvent.click(rows[1]);
  fireEvent.click(screen.getAllByRole("button", { name: "Use" })[1]);
  await waitFor(() => expect(rows[0].checked).toBe(false));
  fireEvent.click(screen.getAllByRole("button", { name: "Use" })[0]);
  await waitFor(() => expect(profiles[1].sizes).toEqual(["light"]));
});

it("downloads, starts and assigns a model through the runtime panel", async () => {
  let assigned: string[] = [];
  let installed = false;
  let running = false;
  let lastJob: { id: string; kind: string; model: string; phase: string; state: string } | null = null;
  const model = () => ({ name: "example", size: 1024, min_memory_gb: 1, fits: true, installed, on_disk: installed ? 1024 : 0, in_use: false, sizes: ["light"], assigned, running, agents: 0, memory: 0 });
  const client = {
    routing: async () => ({}),
    localRuntime: async () => ({ offer: { id: "offer", model: "example", custom: false, size: 1024 }, refusal: null, engine: installed, installed, size: 1024, running, memory: 1024, removable: installed, routing: {}, overrides: {}, job: null }),
    localRuntimeModels: async () => ({ models: [model()] }),
    localRuntimeSettings: async () => ({}), localServers: async () => ({ servers: [] }),
    savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }),
    localSetupJob: async () => ({ job: lastJob }),
    startLocalDownload: async () => { installed = true; return lastJob = { id: "download", kind: "download", model: "example", phase: "install", state: "done" }; },
    startLocalSetup: async () => { running = true; return lastJob = { id: "setup", kind: "setup", model: "example", phase: "launch", state: "done" }; },
    turnOnLocalRouting: async (body: { offer_id: string; model: string; size: string }) => { if (body.offer_id === "offer" && body.model === "example") assigned = [body.size]; return { saved: true }; },
    turnOffLocalRouting: async (size: string) => { assigned = assigned.filter((s) => s !== size); return { saved: true }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo="/project" /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Set up" }));
  const item = () => within(document.querySelector('[data-model="example"]') as HTMLElement);
  fireEvent.click(await item().findByRole("button", { name: "Download" }));
  // Flush the action's reads and the offer effect before using the next control.
  await act(async () => { fireEvent.click(item().getByRole("button", { name: "Confirm download" })); });
  await act(async () => { fireEvent.click(item().getByRole("button", { name: "Start" })); });
  expect(item().getByRole("button", { name: "Stop" })).toBeTruthy();
  expect(item().queryByRole("status")).toBeNull();
  const light = () => item().getByLabelText("light") as HTMLInputElement;
  await act(async () => { fireEvent.click(light()); });
  expect(light().checked).toBe(true);
  expect(assigned).toEqual(["light"]);
  await act(async () => { fireEvent.click(light()); });
  expect(assigned).toEqual([]);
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
  expect(item.getByRole("status").textContent).toContain("Downloading");
  expect(item.getByRole("button", { name: "Download" }).hasAttribute("disabled")).toBe(true);
});

it("asks before connecting a remote server and shows its models after it is kept", async () => {
  const url = "https://models.example/v1";
  const repo = "/project with spaces";
  let kept = false;
  const server = { name: "models.example", base_url: url, models: ["remote-model"] };
  const client = new DaemonClient({
    baseUrl: "http://localhost:8080", token: "test",
    fetch: async (input, init) => {
      const request = new URL(String(input));
      const path = request.pathname.replace("/v1/local-models", "");
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        if (body.repo !== repo) return Response.json({ error: { code: "policy" } }, { status: 403 });
        if (!body.confirmed) return Response.json({ error: { code: "confirm_server" } }, { status: 409 });
        if (path === "/saved-servers") kept = true;
        return Response.json(server);
      }
      const results: Record<string, object> = {
        "/runtime": { refusal: null }, "/runtime/job": { job: null },
        "/runtime/models": { models: [] }, "/runtime/settings": {}, "/saved": { models: [] },
        "/servers": { servers: [{ name: "Ollama", base_url: "http://127.0.0.1:11434/v1", models: [] }] },
        "/saved-servers": { servers: kept ? [server] : [] },
      };
      if (path !== "/runtime/job" && request.searchParams.get("repo") !== repo) {
        return Response.json({ error: { code: "policy" } }, { status: 403 });
      }
      return Response.json(results[path]);
    },
  });
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo={repo} /></StoreContext.Provider>);
  expect(await screen.findByText("Ollama")).toBeTruthy();
  fireEvent.click(await screen.findByRole("button", { name: "Add another server" }));
  fireEvent.change(screen.getByLabelText("Server address"), { target: { value: url } });
  fireEvent.click(screen.getByRole("button", { name: "Connect" }));
  fireEvent.click(await screen.findByRole("button", { name: "Use this server" }));
  fireEvent.click(await screen.findByRole("button", { name: "Remove server" }).then((remove) =>
    within(remove.parentElement!).getByRole("button", { name: "Manage" })));
  expect(await screen.findByText("remote-model")).toBeTruthy();
});

it("does not overwrite another window's model assignment with an older draft", async () => {
  const url = "http://127.0.0.1:11434/v1";
  let sizes = ["light"];
  const profile = () => ({ base_url: url, model: "example", profile: "local-example", sizes: [...sizes], context_tokens: null });
  const client = {
    routing: async () => ({}),
    localRuntime: async () => ({ refusal: null, engine: false, installed: false, running: false, removable: false, memory: null, routing: {}, overrides: {}, job: null }),
    localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [{ name: "Ollama", base_url: url, models: ["example"] }] }),
    savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [profile()] }), localSetupJob: async () => ({ job: null }),
    saveLocalModel: async (body: { sizes: string[]; expected: { sizes: string[] }[] }) => {     // the daemon compares, under its lock
      if (JSON.stringify(body.expected) !== JSON.stringify([profile()])) throw new DaemonError("changed", "Changed elsewhere", 409);
      sizes = body.sizes; return profile();
    },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo="/project" /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  fireEvent.click(screen.getByLabelText("medium"));
  sizes = ["heavy"];
  fireEvent.click(screen.getByRole("button", { name: "Use" }));
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(sizes).toEqual(["heavy"]);
});

it.each([
  { change: "gave it to another model", had: [] as string[], now: { two: ["light"] } as Record<string, string[]>, then: null },
  { change: "removed the model that had it, before another task was ticked", had: ["light"], now: {} as Record<string, string[]>, then: "medium" },
])("refuses a draft's claim to a task once another window $change, though Settings reloaded since", async ({ had, now, then }) => {
  const url = "http://127.0.0.1:11434/v1";
  const store = createAppStore();
  const saved = (model: string, sizes: string[]) => ({ base_url: url, model, profile: model, sizes, context_tokens: null });
  let models = [saved("one", []), saved("two", had)];
  let reads = 0;
  const holders = (list: { profile: string; sizes: string[] }[], size: string) => list.filter((m) => m.sizes.includes(size)).map((m) => m.profile).join();
  const client = {
    localRuntime: async () => ({ refusal: null }), localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [{ name: "Ollama", base_url: url, models: ["one", "two"] }] }), savedLocalServers: async () => ({ servers: [] }),
    savedLocalModels: async () => { reads += 1; return { models }; }, localSetupJob: async () => ({ job: null }),
    saveLocalModel: async (body: { model: string; sizes: string[]; expected: { profile: string; sizes: string[] }[] }) => {
      if (body.sizes.some((size) => holders(body.expected, size) !== holders(models, size))) throw new DaemonError("changed", "Changed elsewhere", 409);
      models = models.map((m) => ({ ...m, sizes: m.model === body.model ? body.sizes : m.sizes.filter((s) => !body.sizes.includes(s)) }));
      return models.find((m) => m.model === body.model);
    },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={store}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  const light = () => screen.getAllByLabelText("light") as HTMLInputElement[];
  fireEvent.click(light()[0]);
  models = [saved("one", []), ...Object.entries(now).map(([model, sizes]) => saved(model, sizes))];
  const owner = holders(models, "light");
  const before = reads;
  act(() => store.dispatch({ type: "stream", message: { type: "event", id: 1, ts: 0, kind: "local_models.job", repo_root: null, root_id: null, agent_id: null, workspace_id: null, task_id: null, payload: { job: { id: "j", kind: "download", model: "example", state: "done", phase: "install" } } } }));
  await waitFor(() => expect(reads).toBeGreaterThan(before));
  await waitFor(() => expect(light()[1].checked).toBe(owner === "two"));
  if (then) fireEvent.click(screen.getAllByLabelText(then)[0]);
  fireEvent.click(screen.getAllByRole("button", { name: "Use" })[0]);
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(holders(models, "light")).toBe(owner);
  // Ticking it again, with the new owner on screen, is a choice to take it.
  await waitFor(() => expect(screen.getAllByRole("button", { name: "Use" })[0].hasAttribute("disabled")).toBe(false));
  fireEvent.click(light()[0]);
  fireEvent.click(light()[0]);
  fireEvent.click(screen.getAllByRole("button", { name: "Use" })[0]);
  await waitFor(() => expect(holders(models, "light")).toBe("one"));
});

it("does not overwrite another window's runtime setting on the next save", async () => {
  let stored: Record<string, unknown> = { context_tokens: 4096, parallel: 1 };
  let held!: () => void;
  const client = {
    localRuntime: async () => ({ refusal: null }), localRuntimeModels: async () => ({ models: [{ name: "example", installed: true, on_disk: 1, running: false, sizes: ["light"] }] }),
    localRuntimeSettings: async () => stored,
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    saveLocalRuntimeSettings: async (changes: Record<string, unknown>, expected: Record<string, unknown>) => {
      if (Object.keys(expected).some((key) => expected[key] !== (stored[key] ?? null)))throw new DaemonError("changed", "Changed elsewhere", 409);
      stored = { ...stored, ...changes };
      const saved = { ...stored };
      await new Promise<void>((resolve) => { held = resolve; });
      return saved;
    },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  fireEvent.click(screen.getByRole("button", { name: /settings/i }));
  const context = () => screen.getByLabelText("Context size") as HTMLInputElement;
  const parallel = () => screen.getByLabelText("Agents at once") as HTMLInputElement;
  const save = () => screen.getByRole("button", { name: "Save settings" });
  stored = { ...stored, parallel: 3 };                                    // another window
  fireEvent.change(context(), { target: { value: "8192" } });
  fireEvent.click(save());
  fireEvent.change(screen.getByLabelText("Threads"), { target: { value: "6" } });     // typed while saving
  await act(async () => { held(); });
  expect([context().value, parallel().value, (screen.getByLabelText("Threads") as HTMLInputElement).value]).toEqual(["8192", "3", "6"]);
  await waitFor(() => expect(save().hasAttribute("disabled")).toBe(false));
  fireEvent.click(save());
  await act(async () => { held(); });
  expect(stored).toEqual({ context_tokens: 8192, parallel: 3, extra: { threads: 6 } });
});

it("removes a saved model with no project open", async () => {
  const url = "http://127.0.0.1:11434/v1";
  let models = [{ base_url: url, model: "example", profile: "local-example", sizes: ["light"], context_tokens: null }];
  const client = {
    localRuntime: async () => ({ refusal: null }), localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [{ name: "Ollama", base_url: url, models: ["example"] }] }),
    savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models }), localSetupJob: async () => ({ job: null }),
    forgetLocalModel: async ({ profile }: { profile: string }) => { models = models.filter((m) => m.profile !== profile); return { removed: true }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Remove" })).toBeNull());
  expect(models).toEqual([]);
});

it("removes on a second try when the first is refused for a change made elsewhere", async () => {
  const url = "http://127.0.0.1:11434/v1";
  let models = [{ base_url: url, model: "example", profile: "local-example", sizes: ["light"], context_tokens: null as number | null }];
  const client = {
    localRuntime: async () => ({ refusal: null }), localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [{ name: "Ollama", base_url: url, models: ["example"] }] }),
    savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models }), localSetupJob: async () => ({ job: null }),
    forgetLocalModel: async (expected: { context_tokens: number | null }) => {     // the daemon compares
      if (expected.context_tokens !== models[0].context_tokens) throw new DaemonError("changed", "Changed elsewhere", 409);
      models = [];
      return { removed: true };
    },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  fireEvent.click(screen.getByRole("checkbox", { name: /light/i }));          // an unsaved edit
  models = [{ ...models[0], context_tokens: 4096 }];                          // another window
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  await screen.findByRole("alert");
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(models).toEqual([]));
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
    localRuntimeModels: async () => ({ models: [{ name: "custom-gguf", path: "/models/own.gguf", size: 1024, min_memory_gb: 1, fits: true, installed: false, on_disk: 1024, in_use: false, sizes: ["light"], assigned: [], running: started }] }),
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

it("shows the path and file ID from the same models response", async () => {
  const client = {
    localRuntime: async () => ({ refusal: null, engine: true }),
    localRuntimeModels: async () => ({ models: [{ name: "custom-gguf", sizes: [], path: "/models/b.gguf", file_id: "gguf-b" }] }),
    localRuntimeSettings: async () => ({ model_path: "/models/a.gguf" }),
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  const copy = await screen.findByRole("button", { name: "Copy" });
  const item = within(document.querySelector('[data-model="custom-gguf"]') as HTMLElement);
  expect(copy.closest("[data-file-id]")?.getAttribute("data-file-id")).toBe("gguf-b");
  expect(item.queryByText("/models/a.gguf")).toBeNull();
  expect(item.getByText("/models/b.gguf")).toBeTruthy();
});

it("chooses and identifies an own file when policy allows only its digest", async () => {
  const digest = `gguf-${"abdcef01".repeat(8)}`;
  let path: string | null = null;
  let fileId: string | null = null;
  let running = false;
  const refusal = { code: "policy", reason: "Not allowed" };
  const writeText = vi.fn(async () => undefined);
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  const client = {
    localRuntime: async () => ({ offer: fileId ? { id: "offer", model: "custom-gguf", custom: true, size: 1024 } : null, refusal: fileId ? null : refusal, engine: false, running: false, routing: {}, job: null }),
    localRuntimeModels: async () => ({ models: path ? [{ name: "custom-gguf", path: path, size: 1024, min_memory_gb: 0, fits: true, installed: false, on_disk: 1024, in_use: false, sizes: ["light"], assigned: [], running, file_id: fileId, refused: fileId ? null : refusal.reason }] : [] }),
    localRuntimeSettings: async () => ({ model_path: path }),
    saveLocalRuntimeSettings: async (value: { model_path: string }) => { path = value.model_path; return value; },
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    startLocalIdentify: async (expectedPath: string) => {
      if (expectedPath !== path) throw new Error("The model file selection changed");
      fileId = digest;
      return { id: "identify", kind: "identify", model: "custom-gguf", phase: "verify", state: "done", file_id: fileId };
    },
    startLocalSetup: async () => { running = true; return { state: "done" }; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Set up" }));
  fireEvent.click(await screen.findByRole("button", { name: "Choose file…" }));
  const identify = await screen.findByRole("button", { name: "Identify file" });
  const item = within(identify.closest('[data-model="custom-gguf"]') as HTMLElement);
  expect(item.queryByRole("button", { name: "Start" })).toBeNull();
  expect(item.queryByRole("checkbox", { name: "light" })).toBeNull();
  expect(item.queryByRole("button", { name: "Copy" })).toBeNull();
  path = "/models/other.gguf";
  fireEvent.click(identify);
  expect((await screen.findByRole("button", { name: "Look again" })).closest('[role="alert"]')).not.toBeNull();
  await item.findByText("/models/other.gguf");
  expect(item.queryByRole("button", { name: "Copy" })).toBeNull();
  await waitFor(() => expect((item.getByRole("button", { name: "Identify file" }) as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(item.getByRole("button", { name: "Identify file" }));
  await item.findByRole("button", { name: "Copy" });
  expect(item.queryByText(digest)).toBeNull();
  expect(item.queryByRole("button", { name: "Identify file" })).toBeNull();
  fireEvent.click(item.getByRole("button", { name: "Copy" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith(digest));
  fireEvent.click(await item.findByRole("button", { name: "Start" }));
  await waitFor(() => expect((item.getByRole("checkbox", { name: "light" }) as HTMLInputElement).disabled).toBe(false));
});

// The whole runtime refused by policy, or its settings broken (which leaves them configurable) while the file is refused.
it.each([
  { refusal: "policy", problem: null, storedPath: "/models/own.gguf" },
  { refusal: "settings", problem: "Invalid adapter", storedPath: "/models/own.gguf" },
  { refusal: "settings", problem: "Invalid model path", storedPath: 42 },
])("keeps Remove enabled on a refused own file, without Start or Choose file ($refusal, $storedPath)", async ({ refusal, problem, storedPath }) => {
  let path: string | number | null = storedPath;
  const client = {
    localRuntime: async () => ({ offer: null, refusal: { code: refusal, reason: "Not allowed" }, engine: true, installed: true, running: false, routing: {}, job: null }),
    localRuntimeModels: async () => ({ models: [{ name: "custom-gguf", path: typeof path === "string" ? path : null, size: 1024, min_memory_gb: 0, fits: true, installed: true, on_disk: 1024, in_use: false, sizes: ["light"], assigned: [], running: false, refused: "Your organization doesn't allow this model file." }] }),
    localRuntimeSettings: async () => ({ model_path: path, problem }),
    localServers: async () => ({ servers: [] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
    saveLocalRuntimeSettings: async (value: { model_path: string | null }) => { path = value.model_path; return value; },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  const row = await waitFor(() => document.querySelector('[data-model="custom-gguf"]') as HTMLElement);
  const item = within(row);
  expect(row.querySelector("[data-refused]")).toBeTruthy();
  expect(item.queryByRole("button", { name: "Start" })).toBeNull();
  expect(item.queryByRole("button", { name: "Choose file…" })).toBeNull();   // the policy hides choosing, not removing
  const remove = item.getByRole("button", { name: "Remove" }) as HTMLButtonElement;
  expect(remove.disabled).toBe(false);
  fireEvent.click(remove);
  await waitFor(() => expect(path).toBeNull());
});

it("shows the org block on runtime rows even when their servers are running", async () => {
  const client = {
    routing: async () => ({ policy: { applies: true, allowed_providers: ["hosted-api"] } }),
    localRuntime: async () => ({ refusal: null, running: true }),
    localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [{ name: "Ollama", base_url: "http://127.0.0.1:11434/v1", models: [], blocked_by_org: true }] }),
    savedLocalServers: async () => ({ servers: [{ name: "server", base_url: "https://server.example/v1", models: [], blocked_by_org: true }] }),
    savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo="/project" /></StoreContext.Provider>);
  await waitFor(() => {
    expect(screen.getByText("Ollama").querySelector('[data-state="blocked"]')).toBeTruthy();
    const savedRowTitle = screen.getAllByText("Another server").find((title) => title.querySelector("[data-state]"));
    expect(savedRowTitle?.querySelector('[data-state="blocked"]')).toBeTruthy();
    expect(screen.getByText("brindle local", { exact: true }).querySelector('[data-state="blocked"]')).toBeTruthy();
  });
});

it.each(["context", "added task"])("lets a newly refused model give tasks back with a draft %s", async (edit) => {
  const url = "http://127.0.0.1:11434/v1";
  let profile = { base_url: url, model: "one", profile: "one", sizes: ["light", "medium"], context_tokens: 4096, refused: null as string | null };
  const client = {
    routing: async () => ({ policy: { applies: true, allowed_providers: ["brindle-local", "ollama"] } }),
    localRuntime: async () => ({ refusal: null }), localRuntimeModels: async () => ({ models: [] }), localRuntimeSettings: async () => ({}),
    localServers: async () => ({ servers: [{ name: "Ollama", base_url: url, models: ["one"] }] }), savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [profile] }), localSetupJob: async () => ({ job: null }),
    saveLocalModel: async (body: { sizes: string[]; context_tokens: number }) => {
      profile = { ...profile, sizes: body.sizes, context_tokens: body.context_tokens };
      return profile;
    },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={createAppStore()}><LocalModels client={client} repo="/project" /></StoreContext.Provider>);
  await waitFor(() => {
    expect(document.querySelector('[data-kind="local-server"][data-state="allowed"]')).toBeTruthy();
    expect(document.querySelector('[data-kind="hosted-api"][data-state="blocked"]')).toBeTruthy();
  });
  fireEvent.click(await screen.findByRole("button", { name: "Manage" }));
  if (edit === "context") {
    fireEvent.change(await screen.findByRole("spinbutton"), { target: { value: "8192" } });
  } else {
    fireEvent.click(await screen.findByRole("checkbox", { name: "heavy" }));
  }
  profile = { ...profile, refused: "Not allowed" };
  fireEvent.click(screen.getByRole("button", { name: "Look again" }));
  await waitFor(() => expect(document.querySelector("[data-refused]")).toBeTruthy());
  expect(screen.queryByRole("checkbox", { name: "heavy" })).toBeNull();
  expect(screen.queryByRole("spinbutton")).toBeNull();
  expect(screen.queryByRole("button", { name: "Test tool calling" })).toBeNull();
  expect(screen.queryByRole("button", { name: /Use|Apply task changes/ })).toBeNull();
  fireEvent.click(screen.getByLabelText("medium"));
  fireEvent.click(screen.getByRole("button", { name: "Apply task changes" }));
  await waitFor(() => expect(profile.sizes).toEqual(["light"]));
  expect(profile.context_tokens).toBe(4096);
  profile = { ...profile, refused: null };
  fireEvent.click(screen.getByRole("button", { name: "Look again" }));
  const context = await screen.findByRole<HTMLInputElement>("spinbutton");
  expect(context.value).toBe(edit === "context" ? "8192" : "4096");
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "heavy" }).checked).toBe(edit === "added task");
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "medium" }).checked).toBe(false);
});
