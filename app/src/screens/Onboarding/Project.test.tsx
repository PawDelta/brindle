import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonContext } from "../../api/context";
import type { Repo } from "../../api/client";
import { SessionsProvider } from "../../store/sessions";
import { StoreContext } from "../../store/useStore";
import { connectDaemon } from "../../test/harness";
import { FakeDaemon } from "../../test/fakeDaemon";
import { Project } from "./Project";

afterEach(cleanup);

function launch(daemon = new FakeDaemon(), onPicked = vi.fn((_repo: Repo) => Promise.resolve())) {
  const { client, store } = connectDaemon(daemon);
  const onStarted = vi.fn();
  render(<DaemonContext.Provider value={client}><StoreContext.Provider value={store}><SessionsProvider client={client}>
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

it("does not launch the demo while the selected project is opening", async () => {
  let release!: () => void;
  const onPicked = vi.fn(() => new Promise<void>((resolve) => { release = resolve; }));
  const { daemon } = launch(new FakeDaemon(), onPicked);
  fireEvent.click(screen.getByRole("button", { name: "Open a folder…" }));
  fireEvent.click(await screen.findByRole("button", { name: "Start in proj" }));
  expect(screen.getByRole("button", { name: "Watch demo" })).toHaveProperty("disabled", true);
  fireEvent.click(screen.getByRole("button", { name: "Watch demo" }));
  expect(daemon.demos).toEqual([]);
  await act(async () => release());
});

it("uses one GitHub form to recover a failed private clone", async () => {
  const daemon = new FakeDaemon();
  const url = "https://github.com/sam/private.git";
  daemon.privateRepos = [url];
  launch(daemon);
  await screen.findByRole("button", { name: "Connect GitHub" });
  fireEvent.change(screen.getByRole("textbox", { name: "Repository URL" }), { target: { value: url } });
  fireEvent.click(screen.getByRole("button", { name: "Clone" }));
  const failed = await screen.findByTestId("clone-failed");
  fireEvent.click(within(screen.getByRole("region", { name: "GitHub" })).getByRole("button", { name: "Connect GitHub" }));
  fireEvent.click(within(failed).getByRole("button", { name: "Connect GitHub" }));
  expect(screen.getAllByRole("region", { name: "Connect GitHub" })).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Use my GitHub CLI sign-in" }));
  await screen.findByRole("button", { name: "Start in private" });
  expect(daemon.clones).toHaveLength(2);
});

it("starts the practice run", async () => {
  const { daemon, onStarted } = launch();
  fireEvent.click(screen.getByRole("button", { name: "Watch demo" }));
  await waitFor(() => expect(onStarted).toHaveBeenCalled());
  expect(daemon.demos).toHaveLength(1);
});
