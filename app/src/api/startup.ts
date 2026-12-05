import { invoke, isTauri } from "@tauri-apps/api/core";

type StartupStep = "webview" | "meta" | "snapshot" | "sessions_feed" | "shell_painted" | "panes_ready" | "recovery_complete" | "terminal_attached";

// Native monotonic time starts at app startup. Only fixed labels and the
// webview's elapsed boot duration cross this route.
const seen = new Set<StartupStep>();
export function startupStep(step: StartupStep, inlineToModuleMs?: number): void {
  if (!isTauri() || seen.has(step)) return;
  seen.add(step);
  void invoke("app_startup_step", { step, inlineToModuleMs }).catch(() => {});
}
