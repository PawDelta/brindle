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

it("holds the practice run and Back from the moment the folder picker opens", async () => {
  const { client, store } = connectDaemon(new FakeDaemon());
  let answer!: (path: string | null) => void;
  render(<DaemonContext.Provider value={client}><StoreContext.Provider value={store}><SessionsProvider client={client}>
    <Project client={client} pickFolder={() => new Promise((resolve) => { answer = resolve; })} openUrl={async () => {}} ready onPicked={async () => {}} onStarted={() => {}} onBack={() => {}} />
  </SessionsProvider></StoreContext.Provider></DaemonContext.Provider>);
  fireEvent.click(screen.getByRole("button", { name: "Open a folder…" }));
  expect(screen.getByRole("button", { name: "Watch demo" })).toHaveProperty("disabled", true);
  expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
  await act(async () => answer(null));
  expect(screen.getByRole("button", { name: "Watch demo" })).toHaveProperty("disabled", false);
});

it("does not launch the demo while the selected project is opening", async () => {
  let release!: () => void;
  const onPicked = vi.fn(() => new Promise<void>((resolve) => { release = resolve; }));
  const daemon = new FakeDaemon({ preflight: { claude: [{ id: "claude.onboarding", kind: "consent", label: "Security notes", done: false }] } });
  launch(daemon, onPicked);
  fireEvent.click(screen.getByRole("button", { name: "Open a folder…" }));
  await screen.findByRole("button", { name: "Start in proj" });
  await waitFor(() => expect(screen.getByRole("button", { name: "Watch demo" })).toHaveProperty("disabled", false));
  fireEvent.click(screen.getByRole("button", { name: "Watch demo" }));
  const preflight = await screen.findByTestId("preflight");
  fireEvent.click(within(preflight).getByRole("checkbox", { name: /Security notes/ }));
  await waitFor(() => expect(within(preflight).getByRole("button", { name: "Start the demo" })).toHaveProperty("disabled", false));
  fireEvent.click(screen.getByRole("button", { name: "Start in proj" }));
  expect(screen.getByRole("button", { name: "Watch demo" })).toHaveProperty("disabled", true);
  expect(within(preflight).getByRole("button", { name: "Start the demo" })).toHaveProperty("disabled", true);
  fireEvent.click(within(preflight).getByRole("button", { name: "Start the demo" }));
  fireEvent.click(screen.getByRole("button", { name: "Watch demo" }));
  expect(daemon.demos).toEqual([]);
  await act(async () => release());
});

it("does not clone after the failed clone is dismissed during GitHub connection", async () => {
  const daemon = new FakeDaemon();
  const url = "https://github.com/sam/private.git";
  daemon.privateRepos = [url];
  launch(daemon);
  fireEvent.change(screen.getByRole("textbox", { name: "Repository URL" }), { target: { value: url } });
  fireEvent.click(screen.getByRole("button", { name: "Clone" }));
  const failed = await screen.findByTestId("clone-failed");
  fireEvent.click(within(failed).getByRole("button", { name: "Connect GitHub" }));
  daemon.holdGithub = true;
  fireEvent.click(await screen.findByRole("button", { name: "the GitHub CLI" }));
  fireEvent.click(await screen.findByRole("button", { name: "Use my GitHub CLI sign-in" }));
  fireEvent.click(within(failed).getByRole("button", { name: "Dismiss" }));
  await act(async () => daemon.releaseGithub());
  expect(daemon.clones).toHaveLength(1);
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
  fireEvent.click(await screen.findByRole("button", { name: "the GitHub CLI" }));
  fireEvent.click(screen.getByRole("button", { name: "Use my GitHub CLI sign-in" }));
  fireEvent.click(await screen.findByRole("button", { name: "Continue" }));
  await screen.findByRole("button", { name: "Start in private" });
  expect(daemon.clones).toHaveLength(2);
});

it("offers no way back while a clone is running", async () => {
  const daemon = new FakeDaemon();
  const { client, store } = connectDaemon(daemon);
  render(<DaemonContext.Provider value={client}><StoreContext.Provider value={store}><SessionsProvider client={client}>
    <Project client={client} openUrl={async () => {}} ready onBack={() => {}} onPicked={async () => {}} onStarted={() => {}} />
  </SessionsProvider></StoreContext.Provider></DaemonContext.Provider>);
  await screen.findByRole("button", { name: "Back" });
  fireEvent.change(screen.getByRole("textbox", { name: "Repository URL" }), { target: { value: "https://github.com/sam/app.git" } });
  vi.useFakeTimers();      // the fake daemon finishes a clone on a timer: held until advanced
  try {
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Clone" })); });
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByRole("button", { name: "Back" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Start in app" })).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

it("starts the practice run", async () => {
  const { daemon, onStarted } = launch();
  fireEvent.click(screen.getByRole("button", { name: "Watch demo" }));
  await waitFor(() => expect(onStarted).toHaveBeenCalled());
  expect(daemon.demos).toHaveLength(1);
});
