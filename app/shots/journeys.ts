/* The end-to-end journeys' daemon (e2e/agents-journeys.e2e.ts and its vitest
   mirror): the sessions the recordings name, and the engine's recorded replies
   (tests/fixtures/agents_routing/transcripts) replayed strictly over it. */

import { BASE_URL, FakeDaemon, type ReplayPlace } from "../src/test/fakeDaemon";
import type { Usage } from "../src/api/client";
import type { AgentDTO, SessionDTO, WorkspaceDTO } from "../src/api/schema";
import type { Route } from "../src/routes";
import { JOURNEY_NOW } from "./journeyClock";

export { JOURNEY_NOW };

const REPO = "demo";
const SESSIONS: [id: string, name: string][] = [
  ["session", "First session"],
  ["other", "Second session"],
  ["waiting", "Waiting session"],
  // The one a handoff starts (J8).
  ["new1", "Replacement session"],
];

export function journeyData(): ConstructorParameters<typeof FakeDaemon>[0] {
  const at = JOURNEY_NOW / 1000 - 600;
  const agents = SESSIONS.map(([id]): AgentDTO => ({
    id, profile: "supervisor", provider: "claude", surface: "terminal", model: "claude-sonnet-5-5", model_display: "Claude Sonnet",
    role: "supervisor", mode: "supervisor", status: "idle", status_since: at, subagents: [], window: `brindle:${id}`, tmux_server: "brindle",
  }));
  const workspace: WorkspaceDTO = {
    id: "workspace", name: REPO, branch: "main", base_branch: null, path: REPO, ahead: 0, behind: 0, dirty: 0,
    agents, review: null, review_state: null, autopilot: false, asking: null,
  };
  const sessions = SESSIONS.map(([id, name], i): SessionDTO => ({
    id, workspace_id: "workspace", profile: "supervisor", status: "idle", mode: "interactive", created_at: at - i, goal: name, name,
  }));
  // A session's repo is the one named as its workspace is (the recordings call that "workspace").
  return { repos: [{ repo_root: REPO, name: workspace.id }], workspaces: [workspace], sessions };
}

/* Where a journey that starts in a session opens. */
export const JOURNEY_SESSION: Route = { screen: "session", root: "session", repo: REPO, agent: "session" };

/* Where a reload finds how far a recording had got. */
const placeKey = (transcript: string) => `brindle.journey.${transcript}`;

interface Readings {
  providers: Record<string, { updated_at: number; windows: { minutes: number; used: number; resets_at: number }[] }>;
}

const readings = Object.entries(import.meta.glob<Readings>("../../tests/fixtures/agents_routing/*/usage.json", { import: "default" }));

/* The subscription readings a scenario was recorded with, as GET /v1/usage gives them. */
async function scenarioUsage(scenario: string): Promise<Usage | undefined> {
  const load = readings.find(([file]) => file === `../../tests/fixtures/agents_routing/${scenario}/usage.json`)?.[1];
  if (!load) return undefined;
  const { providers } = await load();
  return {
    providers: Object.entries(providers).map(([provider, { updated_at, windows }]) => ({
      provider, known: true, limited: false, limited_until: null, updated_at,
      // Every recorded window is a weekly one.
      windows: windows.map((w) => ({ ...w, name: "weekly", short: "wk" })),
    })),
    near: [],
  };
}

/* Loads what the URL names and replays it through `daemon`; the app's own calls to the daemon's address that
   don't go through its client (a provider-switch answer) reach it too. Returns what undoes that. */
export async function startJourney(
  daemon: FakeDaemon,
  { scenario, transcript }: { scenario?: string | null; transcript?: string | null },
): Promise<() => void> {
  if (scenario) {
    await daemon.loadScenario(scenario);
    daemon.data.usage = (await scenarioUsage(scenario)) ?? daemon.data.usage;
  }
  if (transcript) {
    const kept = sessionStorage.getItem(placeKey(transcript));
    await daemon.replayTranscript(transcript, {
      app: true,
      from: kept ? (JSON.parse(kept) as ReplayPlace) : undefined,
      onMove: (place) => sessionStorage.setItem(placeKey(transcript), JSON.stringify(place)),
    });
  }
  const real = window.fetch;
  window.fetch = (input, init) => (String(input instanceof Request ? input.url : input).startsWith(BASE_URL) ? daemon.fetch(input, init) : real(input, init));
  return () => void (window.fetch = real);
}
