import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { SessionDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { usageScenario } from "../../test/usage";
import { UsageProvider } from "../../store/usage";
import { SessionUsage } from "./SessionUsage";

afterEach(cleanup);

const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };

it("the hover counts the session's tokens without a plan reading", async () => {
  // An API-key agent has no plan to read, so the header's button has no reading of its own.
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root],
    usage: usageScenario("normal"), sessionTokens: { sup1: 12_400_000 },
  });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  render(inTestContext(
    <UsageProvider client={client} pollMs={60_000}>
      <SessionUsage repo={REPO} root="sup1" agent={{ provider: "openai", route: "OpenAI API" }} onOpen={() => {}} />
    </UsageProvider>,
    { client, store }, { daemon: true, sessions: true, providers: true },
  ));
  const button = await screen.findByRole("button", { name: "Usage" });
  expect(button.dataset.state).toBe("none");
  expect(screen.queryByTestId("usage-tokens")).toBeNull();
  fireEvent.mouseEnter(button);
  expect((await screen.findByTestId("usage-tokens")).textContent).toContain("12.4M");
  sync.stop();
});
