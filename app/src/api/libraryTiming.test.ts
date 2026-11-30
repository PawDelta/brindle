import { expect, it, vi } from "vitest";
import { DaemonClient } from "./client";

it("logs only an opted-in Library read with a fixed route label", async () => {
  const log = vi.spyOn(console, "info").mockImplementation(() => {});
  const client = new DaemonClient({ baseUrl: "http://daemon.test", token: "private-token", fetch: async () => Response.json({}) });
  try {
    vi.stubEnv("VITE_BRINDLE_TIMING", undefined);
    await client.doc("private-doc", "private-repo");
    expect(log).not.toHaveBeenCalled();

    vi.stubEnv("VITE_BRINDLE_TIMING", "1");
    await client.doc("private-doc", "private-repo");
    expect(log.mock.calls).toEqual([[expect.stringMatching(/^brindle-library-timing app doc start=\d+ ms=[\d.]+ decode=[\d.]+ status=200$/)]]);
  } finally {
    vi.unstubAllEnvs();
    log.mockRestore();
  }
});
