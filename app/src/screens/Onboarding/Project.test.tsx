import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonContext } from "../../api/context";
import { SessionsProvider } from "../../store/sessions";
import { StoreContext } from "../../store/useStore";
import { createAppStore } from "../../store/store";
import { connectDaemon } from "../../test/harness";
import { FakeDaemon } from "../../test/fakeDaemon";
import { Project } from "./Project";

afterEach(cleanup);

function launch() {
  const daemon = new FakeDaemon();
  const { client } = connectDaemon(daemon);
  const onPicked = vi.fn();
  const onStarted = vi.fn();
  render(<DaemonContext.Provider value={client}><StoreContext.Provider value={createAppStore()}><SessionsProvider client={client}>
    <Project client={client} pickFolder={async () => "/home/u/Projects/proj"} openUrl={async () => {}} ready onPicked={onPicked} onStarted={onStarted} />
  </SessionsProvider></StoreContext.Provider></DaemonContext.Provider>);
  return { daemon, onPicked, onStarted };
}

it("selects a folder and starts in the selected project", async () => {
  const { onPicked } = launch();
  fireEvent.click(screen.getByRole("button", { name: "Open a folder…" }));
  fireEvent.click(await screen.findByRole("button", { name: "Start in proj" }));
  expect(onPicked.mock.calls[0][0].repo_root).toBe("/home/u/Projects/proj");
});

it("starts the practice run", async () => {
  const { daemon, onStarted } = launch();
  fireEvent.click(screen.getByRole("button", { name: "Watch demo" }));
  await waitFor(() => expect(onStarted).toHaveBeenCalled());
  expect(daemon.demos).toHaveLength(1);
});
