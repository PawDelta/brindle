import { createRoot } from "react-dom/client";
import type { DaemonClient } from "../src/api/client";
import { applyTheme } from "../src/components/ThemeToggle";
import { LocalModels } from "../src/screens/Settings/LocalModels";
import { createAppStore } from "../src/store/store";
import { StoreContext } from "../src/store/useStore";
import "../src/styles.css";

applyTheme(new URLSearchParams(location.search).get("theme") === "light" ? "light" : "dark");
const client = {
  localRuntime: async () => ({ offer: { id: "example", model: "qwen", size: 6000000000, custom: false }, refusal: null, engine: true, installed: true, size: 6000000000, memory: 32000000000, machine_memory: 64000000000, running: true, removable: true, routing: {}, overrides: {}, job: null }),
  localRuntimeModels: async () => ({ models: [{ name: "qwen", size: 6000000000, min_memory_gb: 8, fits: true, installed: true, on_disk: 6000000000, in_use: true, sizes: ["light"], assigned: ["light"], running: true, agents: 1, memory: 8000000000 }] }),
  localRuntimeSettings: async () => ({}),
  localServers: async () => ({ servers: [{ name: "Ollama", base_url: "http://127.0.0.1:11434/v1", installed: true, models: ["qwen3:8b"] }, { name: "LM Studio", base_url: "http://127.0.0.1:1234/v1", installed: true, problem: "Start the server in LM Studio." }, { name: "llama.cpp", base_url: "http://127.0.0.1:8080/v1", installed: null, problem: "No server answered." }] }),
  savedLocalServers: async () => ({ servers: [] }), savedLocalModels: async () => ({ models: [] }), localSetupJob: async () => ({ job: null }),
} as unknown as DaemonClient;

createRoot(document.getElementById("root")!).render(<StoreContext.Provider value={createAppStore()}><main className="min-h-screen bg-canvas p-8 text-ink"><div className="mx-auto flex max-w-4xl flex-col gap-s3"><h1 className="text-[22px] font-semibold">Workers &amp; providers</h1><LocalModels client={client} repo="/preview" /></div></main></StoreContext.Provider>);
