import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Detection, InstallPane, Setup, SignIn, ToolName } from "../../api/setup";
import { FirstRun, Launch } from ".";

afterEach(cleanup);

const REQUIRED: ToolName[] = ["uv", "tmux", "brindle", "claude"];

function detection(found: ToolName[], more: Partial<Detection> = {}): Detection {
  return {
    os: "mac",
    tools: [...REQUIRED, "codex", "agy"].map((name) => ({
      name: name as ToolName,
      required: REQUIRED.includes(name as ToolName),
      path: found.includes(name as ToolName) ? `/opt/homebrew/bin/${name}` : null,
      version: found.includes(name as ToolName) ? `${name} 1.0` : null,
    })),
    homebrew: "/opt/homebrew/bin/brew",
    claude_signin: found.includes("claude") ? ("signed_in" as SignIn) : null,
    ...more,
  };
}

/* The shell's setup, scripted: each detect answers the next detection (the
   last one again once they run out), each connect the next outcome (a
   string as the shell's invoke rejects with one). */
function fakeSetup(detections: Detection[], connects: Array<Error | string | null>) {
  const panes: InstallPane[] = [];
  const setup: Setup = {
    detect: vi.fn(async () => (detections.length > 1 ? detections.shift()! : detections[0])),
    canInstall: async () => true,
    connect: vi.fn(async () => {
      const outcome = connects.length > 1 ? connects.shift() : connects[0];
      if (outcome) throw outcome;
    }),
    install: vi.fn(async () => {}),
    attach: vi.fn((pane: InstallPane) => {
      panes.push(pane);
      return { close() {} };
    }),
  };
  /* The install prints a line, and ends, as the last pane hears it. */
  const print = (text: string) => panes.at(-1)!.onData(new TextEncoder().encode(text));
  const exit = (code: number) => panes.at(-1)!.onExit(code);
  return { setup, print, exit, panes };
}

const NOT_INSTALLED = "brindle isn't installed: no `brindle` on PATH, in ~/.local/bin or in Homebrew's bin";

/* Any instruction to go and type a command. */
const COMMANDS = /npm install|brew install|apt-get|dnf install|uv tool (upgrade|update-shell)|source \S+env|Install it with|run:/i;

function quietStartup() {
  const status = screen.getByTestId("starting");
  const logo = within(status).getByRole("img");
  expect(logo.querySelector("svg")).toBeTruthy();
  expect(status.querySelector(".onb-bar > i")).toBeTruthy();
  const content = status.cloneNode(true) as HTMLElement;
  content.querySelector('[role="img"]')!.remove();
  expect(content.textContent?.trim()).toBe("");
  expect(screen.getByRole("status", { name: "Starting brindle" })).toBe(status);
}

/* setup.rs's INSTALL_SCRIPT on a clean Mac with Homebrew, as its pty prints it (uv's installer runs quiet). */
const INSTALL_OUTPUT = [
  "\x1b[32m==>\x1b[0m installing uv (Python tool installer, https://docs.astral.sh/uv)\r\n",
  "\x1b[32m==>\x1b[0m installing tmux\r\n",
  "==> Fetching tmux\r\n==> Pouring tmux--3.5a.arm64_sequoia.bottle.tar.gz\r\n🍺  /opt/homebrew/Cellar/tmux/3.5a: 11 files, 1.2MB\r\n",
  "\x1b[32m==>\x1b[0m installing brindle\r\n",
  "Resolved 24 packages in 412ms\r\nInstalled 24 packages in 88ms\r\nInstalled 1 executable: brindle\r\n",
  "\x1b[32m==>\x1b[0m brindle 0.9.2 is installed.\r\n",
];

describe("FirstRun", () => {
  it("onboarding's engine step says when the install fails, keeps its lines, and Retry runs it again inline", async () => {
    const { setup, print, exit } = fakeSetup([detection([])], [null]);
    const onReady = vi.fn();
    render(<FirstRun setup={setup} reason={NOT_INSTALLED} onReady={onReady} />);
    fireEvent.click(await screen.findByRole("button", { name: "Install brindle's engine" }));
    await waitFor(() => expect(setup.attach).toHaveBeenCalled());
    print("error: Failed to download brindle: network unreachable\n");
    exit(1);
    const failed = await screen.findByTestId("engine-install-failed");
    expect(failed.textContent).toContain("It stopped (exit 1)");
    expect(screen.getByTestId("engine-install-lines").textContent).toContain("network unreachable");
    expect(setup.connect).not.toHaveBeenCalled();
    // A second exit for the same run changes nothing.
    exit(0);
    expect(setup.connect).not.toHaveBeenCalled();

    fireEvent.click(within(failed).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(setup.install).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(setup.attach).toHaveBeenCalledTimes(2));
    expect(screen.queryByTestId("engine-install-failed")).toBeNull();
    expect(onReady).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

});

describe("Launch", () => {
  it("asks to move a bundled app opened from the DMG without offering an engine install", async () => {
    const { setup } = fakeSetup([detection([])], ["move to applications: brindle is running from a mounted disk image"]);
    const bundled = { ...setup, canInstall: async () => false };
    render(<Launch setup={bundled}>{() => <p>the app</p>}</Launch>);

    const firstRun = await screen.findByTestId("onboarding");
    expect(within(firstRun).queryByRole("button", { name: /install/i })).toBeNull();
    expect(firstRun.getAttribute("data-step")).toBe("move-to-applications");
    expect(within(firstRun).getAllByRole("button")).toHaveLength(1);
  });

  it("onboarding starts through Launch: the app when the engine is found, else the engine step, which goes on into the app once installed", async () => {
    const found = fakeSetup([detection([...REQUIRED])], [null]);
    render(<Launch setup={found.setup}>{() => <p>the app</p>}</Launch>);
    quietStartup();
    expect(await screen.findByText("the app")).toBeTruthy();
    expect(found.setup.detect).not.toHaveBeenCalled();
    cleanup();

    const missing = fakeSetup([detection([]), detection([...REQUIRED])], [new Error(NOT_INSTALLED), null]);
    render(<Launch setup={missing.setup}>{() => <p>the app</p>}</Launch>);
    expect((await screen.findByTestId("first-run-reason")).textContent).toBe(NOT_INSTALLED);
    expect(screen.getByTestId("onboarding").getAttribute("data-step")).toBe("engine");
    expect(screen.queryByText("the app")).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "Install brindle's engine" }));
    await waitFor(() => expect(missing.setup.attach).toHaveBeenCalled());

    // What setup.rs's INSTALL_SCRIPT prints on a clean Mac (its own steps, uv's and Homebrew's lines), as the pty sends it.
    for (const chunk of INSTALL_OUTPUT) missing.print(chunk);
    const lines = await screen.findByTestId("engine-install-lines");
    await waitFor(() => expect(lines.textContent).toContain("==> brindle 0.9.2 is installed."));
    // The card keeps the last lines: uv's, as it printed them.
    expect(lines.textContent).toContain("Installed 1 executable: brindle");
    expect(screen.getByTestId("onboarding").textContent).not.toMatch(COMMANDS);

    expect(screen.getByTestId("engine-install").getAttribute("data-state")).toBe("running");
    expect(missing.setup.connect).toHaveBeenCalledTimes(1);
    expect(lines.textContent).not.toContain("\x1b");
    // The same install path calls through to Launch's child once it finishes.
    missing.exit(0);
    expect(await screen.findByText("the app")).toBeTruthy();
    expect(document.body.textContent).not.toMatch(COMMANDS);
  });

  it("waits out an engine's slow first start behind \"Starting brindle…\", and reports only a real failure", async () => {
    // The shell answers that the engine it started is still starting, three times over (its first
    // start, past the shell's own wait), then it listens: never an error, never the setup.
    const STARTING = "engine starting: `brindle daemon` (pid 4242) has been starting for 20s";
    const slow = fakeSetup([detection([...REQUIRED])], [STARTING, STARTING, STARTING, null]);
    render(<Launch setup={slow.setup}>{() => <p>the app</p>}</Launch>);
    const shown: string[] = [];
    await waitFor(
      () => {
        if (screen.queryByTestId("starting")) quietStartup();
        shown.push(screen.queryByRole("status") ? "starting" : (screen.queryByTestId("first-run-reason") ? "setup" : "app"));
        expect(screen.getByText("the app")).toBeTruthy();
      },
      { timeout: 3000, interval: 20 },
    );
    expect(slow.setup.connect).toHaveBeenCalledTimes(4);
    expect(new Set(shown.slice(0, -1))).toEqual(new Set(["starting"]));
    expect(slow.setup.detect).not.toHaveBeenCalled();
    cleanup();

    // One that exits while starting is a failure, with what it said.
    const CRASHED = "`brindle daemon` exited (exit status: 1): Traceback: the engine crashed";
    const crashed = fakeSetup([detection([...REQUIRED])], [STARTING, CRASHED]);
    render(<Launch setup={crashed.setup}>{() => <p>the app</p>}</Launch>);
    expect((await screen.findByTestId("first-run-reason", {}, { timeout: 3000 })).textContent).toBe(CRASHED);
    expect(crashed.setup.connect).toHaveBeenCalledTimes(2);
    cleanup();

    // Shell progress details stay out of the loading screen.
    let connected = () => {};
    const replacing = fakeSetup([detection([...REQUIRED])], [null]);
    replacing.setup.connect = () => new Promise<void>((resolve) => (connected = resolve));
    replacing.setup.startStep = vi.fn(async () => ({ step: "stopping" as const, pid: 4242, secs: 2 }));
    render(<Launch setup={replacing.setup}>{() => <p>the app</p>}</Launch>);
    quietStartup();
    connected();
    expect(await screen.findByText("the app")).toBeTruthy();
  });
});
