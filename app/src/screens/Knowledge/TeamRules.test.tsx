import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient } from "../../api/client";
import { BASE_URL, TOKEN } from "../../test/fakeDaemon";
import { TeamRules } from "./TeamRules";

afterEach(cleanup);

it("F-library-rules-8 one open reads the rules once, though Strict Mode replays its effects", async () => {
  let reads = 0;
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async () => {
    reads++;
    return new Response(JSON.stringify({ rules: [], version: 0 }), { headers: { "content-type": "application/json" } });
  } });
  render(<StrictMode><TeamRules client={client} repos={[]} canEdit /></StrictMode>);
  await waitFor(() => expect(screen.getByTestId("team-rules").getAttribute("data-state")).toBe("loaded"));
  expect(reads).toBe(1);
});
