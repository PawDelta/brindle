import { connectDaemon, renderApp, trackedSync as startSync } from "../../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../../App";
import { createAppStore } from "../../store/store";
import { DaemonClient } from "../../api/client";
import { BASE_URL, FakeDaemon, TOKEN, flush, freshProviders, providerRow } from "../../test/fakeDaemon";
import { ONBOARDED_KEY } from "../../api/providers";
import { DaemonContext } from "../../api/context";
import { SessionsProvider } from "../../store/sessions";
import { StoreContext } from "../../store/useStore";
import { PracticeRow } from "./Demo";

vi.mock("../../components/PtyTerminal", () => import("../../test/panes"));

const PROJECT = "/home/u/Projects/proj";
const SIGNED_IN = { signed_in: true, name: "sam@example.com", plan: "pro" };
const SIGNED_OUT = { signed_in: false };

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
});

function launch(daemon: FakeDaemon, extra: { pickFolder?: (title: string) => Promise<string | null> } = {}) {
  const { client, store, sync } = connectDaemon(daemon);
  const openUrl = vi.fn(() => Promise.resolve());
  const pickFolder = extra.pickFolder ?? vi.fn(() => Promise.resolve(PROJECT));
  // The panes (a sign-in's CLI) through the fake daemon's pty views, as the shell's show them.
  renderApp(<App store={store} client={client} refresh={sync.refresh} openUrl={openUrl} pickFolder={pickFolder} />, daemon.ptyViews());
  return { openUrl, pickFolder };
}

const step = async (name: string) => waitFor(() => expect(screen.getByTestId("onboarding").getAttribute("data-step")).toBe(name), { timeout: 3000 });
const sidebar = () => screen.queryByRole("complementary", { name: "Sidebar" });
const posts = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.method === "POST").map((r) => r.path);

describe("Onboarding", () => {
  it("keeps an installed tool unready before sign-in and can sign it in during another install", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ codex: { path: "/opt/homebrew/bin/codex", version: "0.46.0", signed_in: false } }) });
    daemon.deferInstall = true;
    const { openUrl } = launch(daemon);
    await step("connect");
    fireEvent.click(screen.getByRole("checkbox", { name: /Claude Code/ }));
    fireEvent.click(screen.getByRole("button", { name: "Install Claude Code" }));
    const codex = await screen.findByTestId("onb-tool-codex");
    expect(codex.getAttribute("data-ready")).toBe("false");
    const claude = screen.getByTestId("onb-tool-claude");
    fireEvent.click(await within(claude).findByRole("button", { name: "Show log" }));
    const install = within(claude).getByTestId("onb-install-claude");
    await waitFor(() => expect(install.getAttribute("data-state")).toBe("running"));
    fireEvent.click(within(codex).getByRole("radio", { name: "With a code" }));
    const signIn = await within(codex).findByRole("button", { name: "Get a code" });
    fireEvent.click(signIn);
    await waitFor(() => expect(daemon.requests.find((r) => r.path === "/providers/codex/login")?.body).toEqual({ method: "device" }));
    await waitFor(() => expect(within(codex).getByTestId("onb-provider-signin").getAttribute("data-phase")).toBe("waiting"));
    expect(within(codex).getByRole("button", { name: "Cancel" })).toBe(signIn);
    const login = daemon.actions.find((a) => a.kind === "login codex")!;
    daemon.print(login.id, "\r\n1. Open this URL in your browser\r\n   https://auth.openai.com/codex/device\r\n2. Enter this one-time code (expires in 15 minutes)\r\n   ABCD-12345\r\n");
    expect(await within(codex).findByText("ABCD-12345")).toBeTruthy();
    expect(within(codex).queryByRole("textbox", { name: "Code from the browser" })).toBeNull();
    fireEvent.click(within(codex).getByRole("button", { name: "Open browser" }));
    expect(openUrl).toHaveBeenCalledWith("https://auth.openai.com/codex/device");
    daemon.signInProvider("codex");
    await waitFor(() => expect(codex.getAttribute("data-ready")).toBe("true"));
    expect(install.getAttribute("data-state")).toBe("running");
  });

  it("keeps the saved sign-in ready after closing an unsaved API key choice", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ codex: { path: "/opt/homebrew/bin/codex", version: "0.46.0", signed_in: false } }) });
    launch(daemon);
    await step("connect");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const codex = await screen.findByTestId("onb-tool-codex");
    fireEvent.click(within(codex).getByRole("button", { name: "Sign in with ChatGPT" }));
    await waitFor(() => expect(within(codex).getByTestId("onb-provider-signin").getAttribute("data-phase")).toBe("waiting"));
    daemon.signInProvider("codex");
    await waitFor(() => expect(within(codex).getByRole("button", { name: "Close" })).toHaveProperty("disabled", false));
    fireEvent.click(within(codex).getByRole("radio", { name: "API key" }));
    await within(codex).findByLabelText("Paste your key");
    fireEvent.click(within(codex).getByRole("button", { name: "Close" }));
    expect(codex.getAttribute("data-ready")).toBe("true");
    fireEvent.click(within(codex).getByRole("button", { name: "Change" }));
    expect(within(codex).queryByRole("button", { name: "Sign in with ChatGPT" })).toBeNull();
    expect(within(codex).getByRole("radio", { name: "ChatGPT plan" }).getAttribute("aria-checked")).toBe("true");
  });

  it("opens standalone permissions without navigation into tools when a CLI is already signed in", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ claude: { path: "/home/u/.local/bin/claude", version: "2.1.47", signed_in: true } }) });
    launch(daemon);
    await step("permissions");
    expect(screen.queryByRole("navigation", { name: "Setup" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Continue with Autonomous" }));
    await waitFor(() => expect(sidebar()).toBeTruthy());
  });

  it("keeps a replacement device sign-in waiting while the previous credentials are still valid", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ codex: { path: "/opt/homebrew/bin/codex", version: "0.46.0", signed_in: false } }) });
    launch(daemon);
    await step("connect");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const codex = await screen.findByTestId("onb-tool-codex");
    fireEvent.click(within(codex).getByRole("button", { name: "Sign in with ChatGPT" }));
    const phase = () => within(codex).getByTestId("onb-provider-signin").getAttribute("data-phase");
    await waitFor(() => expect(phase()).toBe("waiting"));
    daemon.signInProvider("codex");
    await waitFor(() => expect(phase()).toBe("done"));
    fireEvent.click(within(codex).getByRole("button", { name: "Change" }));
    const device = within(codex).getByRole("radio", { name: "With a code" });
    await waitFor(() => expect(device).toHaveProperty("disabled", false));
    fireEvent.click(device);
    await waitFor(() => expect(device.getAttribute("aria-checked")).toBe("true"));

    vi.useFakeTimers();
    try {
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Get a code" })); });
      const login = daemon.actions.at(-1)!;
      await act(async () => {
        daemon.print(login.id, "\r\nhttps://auth.openai.com/codex/device\r\n2. Enter this one-time code (expires in 15 minutes)\r\n   ABCD-12345\r\n");
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(within(codex).getByText("ABCD-12345")).toBeTruthy();
      await act(async () => { await vi.advanceTimersByTimeAsync(3100); });
      expect(phase()).toBe("waiting");
      expect(within(codex).getByText("ABCD-12345")).toBeTruthy();
      daemon.signInProvider("codex");
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(phase()).toBe("done");
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Change" })); });
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Get a code" })); });
      await act(async () => {
        daemon.exitAction(daemon.actions.at(-1)!.id, "Login failed: access denied.");
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(phase()).toBe("failed");
      expect(codex.getAttribute("data-ready")).toBe("true");
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Try again" })); });
      const failedLogin = daemon.actions.at(-1)!;
      await act(async () => {
        daemon.print(failedLogin.id, "\r\nLogin failed: access denied.\r\n");
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(phase()).toBe("failed");
      expect(failedLogin.alive).toBe(true);
      await act(async () => {
        daemon.exitAction(failedLogin.id, "Login successful.");
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(phase()).toBe("done");
      // Ended without saying it worked: the old credentials still verify, and must not speak for it.
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Change" })); });
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Get a code" })); });
      await act(async () => {
        daemon.views.at(-1)!.handlers.onExit(1);
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(phase()).toBe("failed");
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Try again" })); });
      await act(async () => {
        daemon.exitAction(daemon.actions.at(-1)!.id, "Login successful.");
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(phase()).toBe("done");
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Change" })); });
      await act(async () => { fireEvent.click(within(codex).getByRole("button", { name: "Get a code" })); });
      const abandonedLogin = daemon.actions.at(-1)!;
      await act(async () => {
        daemon.print(abandonedLogin.id, "\r\nLogin failed: access denied.\r\n");
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(phase()).toBe("failed");
      expect(abandonedLogin.alive).toBe(true);
      await act(async () => { fireEvent.click(within(codex).getByRole("radio", { name: "ChatGPT plan" })); });
      expect(abandonedLogin.alive).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps credential choices available without offering a second Google login to signed-in Antigravity", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ antigravity: { path: "/home/u/.local/bin/agy", version: "1.0.0", signed_in: false } }) });
    launch(daemon);
    await step("connect");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const agy = await screen.findByTestId("onb-tool-antigravity");
    fireEvent.click(within(agy).getByRole("button", { name: "Sign in with Google" }));
    await waitFor(() => expect(within(agy).getByTestId("onb-provider-signin").getAttribute("data-phase")).toBe("waiting"));
    daemon.signInProvider("antigravity");
    await waitFor(() => expect(within(agy).getByRole("button", { name: "Close" })).toHaveProperty("disabled", false));
    fireEvent.click(within(agy).getByRole("button", { name: "Close" }));
    fireEvent.click(within(agy).getByRole("button", { name: "Change" }));
    expect(within(agy).queryByRole("button", { name: "Change" })).toBeNull();
    expect(within(agy).queryByRole("button", { name: "Sign in with Google" })).toBeNull();
    fireEvent.click(within(agy).getByRole("radio", { name: "Gemini API key" }));
    expect(await within(agy).findByLabelText("Paste your key")).toBeTruthy();
  });

  it("counts Antigravity on its ready automatic route without assuming Google sign-in", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ antigravity: { path: "/home/u/.local/bin/agy", version: "1.0.0", signed_in: false } }) });
    launch(daemon);
    await step("connect");
    daemon.data.providers = freshProviders({ antigravity: { path: "/home/u/.local/bin/agy", version: "1.0.0", signed_in: true } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const agy = await screen.findByTestId("onb-tool-antigravity");
    await waitFor(() => expect(agy.getAttribute("data-ready")).toBe("true"));
    expect(localStorage.getItem(ONBOARDED_KEY)).toBe("1");
    expect(within(agy).getByRole("button", { name: "Sign in with Google" })).toBeTruthy();
  });

  it("waits for Antigravity Google credentials when the install probe sees an exported key", async () => {
    const daemon = new FakeDaemon({
      account: SIGNED_IN,
      providers: freshProviders({ antigravity: { path: "/home/u/.local/bin/agy", version: "1.0.0", signed_in: false } }),
      connections: { antigravity: { method: "sign_in", ready: { ok: false, reason: "Antigravity isn't signed in", action: "sign_in" } } },
    });
    launch(daemon);
    await step("connect");
    daemon.data.providers = freshProviders({ antigravity: { path: "/home/u/.local/bin/agy", version: "1.0.0", signed_in: true } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const agy = await screen.findByTestId("onb-tool-antigravity");
    await waitFor(() => expect(agy.textContent).toContain("Not signed in"));
    expect(agy.getAttribute("data-ready")).toBe("false");
    const signIn = within(agy).getByRole("button", { name: "Sign in with Google" });
    vi.useFakeTimers();
    try {
      await act(async () => { fireEvent.click(signIn); });
      await act(async () => { await vi.advanceTimersByTimeAsync(3100); });
      const phase = () => within(agy).getByTestId("onb-provider-signin").getAttribute("data-phase");
      expect(phase()).toBe("waiting");
      expect(agy.getAttribute("data-ready")).toBe("false");

      daemon.data.connections.antigravity.ready = { ok: true, reason: null, action: null };
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      expect(phase()).toBe("done");
      expect(agy.getAttribute("data-ready")).toBe("true");
    } finally {
      vi.useRealTimers();
    }
  });

  it("step_count: first launch through account sign-in, provider setup, permissions and project selection", async () => {
    const visit = async (id: string, label?: string) => {
      await step(id);
      if (label) expect(within(screen.getByRole("navigation", { name: "Setup" })).getByText(label).getAttribute("aria-current")).toBe("step");
    };
    const daemon = new FakeDaemon({ account: SIGNED_OUT, providers: freshProviders() });
    daemon.deferInstall = true;
    daemon.deferLogin = true;
    const { openUrl } = launch(daemon);

    // Starting brindle, then sign in to brindle (the app's sign-in gate, the flow's step 1): one button, the browser does it.
    await visit("signin");
    expect(screen.getByTestId("signin-gate")).toBeTruthy();
    expect(sidebar()).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign in with your browser" }));
    await waitFor(() => expect(openUrl).toHaveBeenCalledWith(daemon.data.loginUrl));
    expect(screen.getByRole("status").textContent).toBe("Waiting for the browser…");
    fireEvent.click(screen.getByRole("button", { name: "Open the tab again" }));
    expect(openUrl).toHaveBeenCalledTimes(2);
    daemon.completeLogin();

    await visit("connect", "Tools");
    expect(screen.getByRole("button", { name: "Continue" })).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("checkbox", { name: /Claude Code/ }));
    fireEvent.click(screen.getByRole("button", { name: "Install Claude Code" }));
    await visit("provider-signin", "Sign in");

    const claude = screen.getByTestId("onb-tool-claude");
    fireEvent.click(await within(claude).findByRole("button", { name: "Show log" }));
    const log = within(claude).getByTestId("onb-install-claude");
    await waitFor(() => expect(within(log).getByTestId("onb-install-claude-lines").textContent).toContain("Downloading Claude Code 2.1.47"));
    expect(log.getAttribute("data-state")).toBe("running");
    expect(within(log).getByText("claude.ai/install.sh")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Continue" })).toHaveProperty("disabled", true);
    daemon.completeInstall();

    fireEvent.click(await within(claude).findByRole("button", { name: "Sign in" }));
    fireEvent.click(within(claude).getByRole("radio", { name: "API billing" }));
    fireEvent.click(await within(claude).findByRole("button", { name: "Sign in to Console" }));
    await waitFor(() => expect(daemon.requests.find((r) => r.path === "/providers/claude/login")?.body).toEqual({ method: "console" }));
    await waitFor(() => expect(within(claude).getByTestId("onb-provider-signin").getAttribute("data-phase")).toBe("waiting"));
    daemon.signInProvider("claude");
    await waitFor(() => expect(claude.getAttribute("data-ready")).toBe("true"));
    expect(sidebar()).toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: "Continue" })).toHaveProperty("disabled", false));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    // Permissions: Autonomous is preselected and recommended; continuing applies it.
    await visit("permissions", "Permissions");
    expect(screen.getByTestId("onb-preset-autonomous").getAttribute("aria-checked")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Continue with Autonomous" }));
    await visit("project", "Project");
    expect(daemon.requests.filter((r) => r.method === "PUT" && r.path === "/permissions/preset").map((r) => r.body)).toEqual([{ preset: "autonomous" }]);
    fireEvent.click(screen.getByRole("button", { name: "Open a folder…" }));
    fireEvent.click(await screen.findByRole("button", { name: "Start in proj" }));

    // The app opens on New session, in the project picked.
    await waitFor(() => expect(sidebar()).toBeTruthy());
    expect(daemon.demos).toEqual([]);
    expect(daemon.opened).toEqual([PROJECT]);
    expect(screen.queryByTestId("onboarding")).toBeNull();
    // The composer, in the project just opened (the app's repo list has it, though no event said so).
    const composer = await screen.findByRole("form", { name: "Start a session" });
    expect(within(composer).getByLabelText("What should brindle work on?")).toBeTruthy();
    expect(within(composer).getByRole("button", { name: "Project: proj" })).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Welcome" })).toBeNull();
    expect(daemon.installs).toEqual(["claude"]);
    // The one thing over it: the first-time walkthrough, offered once now that setup is done.
    expect(screen.getByRole("dialog").getAttribute("aria-label")).toBe("Walkthrough");
  });

  it("onboarding uses a CLI found on this Mac as-is: it says where it was found, installs nothing, and asks only for its sign-in", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: [...freshProviders({ codex: { path: "/opt/homebrew/bin/codex", version: "0.46.0", signed_in: false } }), providerRow("goose", { path: "/opt/homebrew/bin/goose", signed_in: true })] });
    launch(daemon);

    await step("connect");
    expect(screen.getByRole("checkbox", { name: /Codex/ }).getAttribute("aria-checked")).toBe("true");
    // A tool setup can't sign in to is left for Settings.
    expect(screen.queryByRole("checkbox", { name: /goose/i })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await step("provider-signin");
    const codex = screen.getByTestId("onb-tool-codex");
    expect(within(codex).getByTitle("/opt/homebrew/bin/codex")).toBeTruthy();
    fireEvent.click(within(codex).getByRole("button", { name: "Sign in with ChatGPT" }));
    await waitFor(() => expect(within(codex).getByTestId("onb-provider-signin").getAttribute("data-phase")).toBe("waiting"));
    daemon.signInProvider("codex");
    await waitFor(() => expect(codex.getAttribute("data-ready")).toBe("true"));
    expect(daemon.installs).toEqual([]);
    expect(posts(daemon).some((p) => p.endsWith("/install"))).toBe(false);

    // A different choice is the one applied, and the cards are locked while the request is pending.
    daemon.holdPreset = true;
    await waitFor(() => expect(screen.getByRole("button", { name: "Continue" })).toHaveProperty("disabled", false));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await step("permissions");
    fireEvent.click(screen.getByTestId("onb-preset-secure"));
    fireEvent.click(screen.getByRole("button", { name: "Continue with Secure" }));
    await waitFor(() => expect(daemon.pendingPreset).not.toBeNull());
    fireEvent.click(screen.getByTestId("onb-preset-autonomous"));
    expect(screen.getByTestId("onb-preset-secure").getAttribute("aria-checked")).toBe("true");
    daemon.pendingPreset?.();
    await step("project");
    expect(daemon.requests.filter((r) => r.path === "/permissions/preset").map((r) => r.body)).toEqual([{ preset: "secure" }]);
    expect(daemon.data.policy.preset).toBe("secure");
  });

  const puts = (daemon: FakeDaemon, path: string) => daemon.requests.filter((r) => r.method === "PUT" && r.path === path).map((r) => r.body);
  const checked = (row: HTMLElement, name: string) => within(row).getByRole("radio", { name }).getAttribute("aria-checked");

  it("offers no account switch where the app can't watch the sign-in, which could never finish", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ claude: { path: "/usr/local/bin/claude", version: "2.1.0", signed_in: false }, codex: { path: "/opt/homebrew/bin/codex", version: "0.46.0", signed_in: false } }) });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} openUrl={async () => {}} pickFolder={async () => PROJECT} />, null as never);   // a browser tab: no pty views
    await step("connect");
    daemon.signInProvider("claude");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const claude = await screen.findByTestId("onb-tool-claude");
    await waitFor(() => expect(claude.getAttribute("data-ready")).toBe("true"));
    const panel = within(claude).getByTestId("onb-provider-signin");   // the lead tool's, already open
    expect(within(panel).queryByRole("button", { name: "Change" })).toBeNull();
  });

  it("drops a signed-in tool from ready once its saved route is a cloud that isn't signed in", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ claude: { path: "/usr/local/bin/claude", version: "2.1.0", signed_in: false }, codex: { path: "/opt/homebrew/bin/codex", version: "0.46.0", signed_in: false } }) });
    launch(daemon);
    await step("connect");
    daemon.signInProvider("claude");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const claude = await screen.findByTestId("onb-tool-claude");
    await waitFor(() => expect(claude.getAttribute("data-ready")).toBe("true"));
    fireEvent.click(within(claude).getByRole("button", { name: "Change" }));
    fireEvent.click(await within(claude).findByRole("radio", { name: "Your cloud" }));
    const setup = await within(claude).findByTestId("cloud-setup");
    await waitFor(() => expect(within(setup).getByLabelText("AWS profile")).toHaveProperty("value", "work-sso"));
    fireEvent.click(within(within(setup).getByTestId("cloud-sign-in")).getByRole("button"));
    await waitFor(() => expect(daemon.cloudSignIns).toEqual(["claude"]));
    daemon.completeCloudSignIn("failed");
    await waitFor(() => expect(claude.getAttribute("data-ready")).toBe("false"));
  });

  it("onboarding's connect method choice: cloud setup and API key import count only once the engine reads the tools ready", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ codex: { path: "/opt/homebrew/bin/codex", version: "0.46.0", signed_in: false } }) });
    daemon.rejectedKeys.add("OPENAI_API_KEY");
    daemon.shellKeys.add("OPENAI_API_KEY");
    daemon.codexChatGPT = true;
    const { openUrl } = launch(daemon);
    await step("connect");

    fireEvent.click(screen.getByRole("checkbox", { name: /Claude Code/ }));
    fireEvent.click(screen.getByRole("button", { name: "Install Claude Code" }));
    const claude = await screen.findByTestId("onb-tool-claude");
    const codex = screen.getByTestId("onb-tool-codex");
    fireEvent.click(await within(claude).findByRole("button", { name: "Sign in" }));
    fireEvent.click(await within(claude).findByRole("radio", { name: "Your cloud" }));
    const setup = await within(claude).findByTestId("cloud-setup");
    await waitFor(() => expect(within(setup).getByLabelText("AWS profile")).toHaveProperty("value", "work-sso"));
    expect(within(setup).getByLabelText("Region")).toHaveProperty("value", "us-east-1");
    // While the route is being saved, the route, its fields and the method are held: nothing can write over it.
    daemon.holdConnections = true;
    fireEvent.click(within(within(setup).getByTestId("cloud-sign-in")).getByRole("button"));
    await waitFor(() => expect(within(setup).getByRole("radio", { name: "Google Vertex AI" })).toHaveProperty("disabled", true));
    fireEvent.click(within(setup).getByRole("radio", { name: "Google Vertex AI" }));
    expect(within(setup).getByLabelText("Region")).toHaveProperty("disabled", true);
    expect(within(claude).getByRole("radio", { name: "API key" })).toHaveProperty("disabled", true);
    expect(setup.getAttribute("data-route")).toBe("bedrock");
    daemon.holdConnections = false;
    daemon.releaseKeys();
    await waitFor(() => expect(daemon.cloudSignIns).toEqual(["claude"]));
    expect(puts(daemon, "/providers/claude/connection")).toEqual([{ method: "cloud", cloud: "bedrock", settings: { AWS_PROFILE: "work-sso", AWS_REGION: "us-east-1" } }]);
    await waitFor(() => expect(openUrl).toHaveBeenCalledWith("https://device.sso.us-east-1.amazonaws.com/?user_code=ABCD-EFGH"));
    daemon.completeCloudSignIn();
    await waitFor(() => expect(within(setup).getByTestId("cloud-sign-in").getAttribute("data-state")).toBe("signed in"));
    await waitFor(() => expect(claude.getAttribute("data-ready")).toBe("true"));

    expect(within(codex).queryByRole("radio", { name: "Your cloud" })).toBeNull();
    // API key: another maker's key can't be saved here; OpenAI refuses this one, and nothing is stored.
    fireEvent.click(within(codex).getByRole("radio", { name: "API key" }));
    const key = await within(codex).findByLabelText("Paste your key");
    fireEvent.change(key, { target: { value: "sk-ant-api03-zzzz" } });
    expect(within(codex).getByRole("button", { name: "Save" })).toHaveProperty("disabled", true);
    fireEvent.change(key, { target: { value: "sk-proj-abcd-x9Qa" } });
    fireEvent.click(within(codex).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(within(codex).getByTestId("key-state").getAttribute("data-status")).toBe("rejected"));
    expect(daemon.keysStored).toEqual([]);
    // The shell's key is good: imported, verified, the method saved; but Codex's ChatGPT login still wins, so it isn't connected yet.
    daemon.rejectedKeys.clear();
    fireEvent.click(within(codex).getByRole("button", { name: "Use OPENAI_API_KEY from my shell" }));
    await waitFor(() => expect(within(codex).getByTestId("key-state").getAttribute("data-status")).toBe("verified"));
    expect(puts(daemon, "/providers/codex/connection")).toEqual([{ method: "api_key" }]);
    const blocked = await within(codex).findByTestId("provider-ready");
    expect(blocked.getAttribute("data-action")).toBe("sign_out");
    expect(codex.getAttribute("data-ready")).toBe("false");
    // Its fix, signing ChatGPT out: now Codex is ready, and the first launch done.
    fireEvent.click(within(blocked).getByRole("button"));
    await waitFor(() => expect(within(codex).queryByTestId("provider-ready")).toBeNull());
    expect(daemon.codexSignOuts).toBe(1);
    await waitFor(() => expect(localStorage.getItem(ONBOARDED_KEY)).toBe("1"));

    expect(claude.getAttribute("data-ready")).toBe("true");
    expect(codex.getAttribute("data-ready")).toBe("true");
    expect(posts(daemon).some((p) => p.endsWith("/login"))).toBe(false);
  });

  it("onboarding saves an explicit Sign in even over auto with a key stored, shows a refused one, and stops counting an API key once the method changes", async () => {
    const daemon = new FakeDaemon({
      account: SIGNED_IN,
      providers: freshProviders({
        claude: { path: "/home/u/.local/bin/claude", version: "2.1.47", signed_in: false },
        codex: { path: "/opt/homebrew/bin/codex", version: "0.46.0", signed_in: false },
        antigravity: { path: "/home/u/.local/bin/agy", version: "1.0.0", signed_in: false },
      }),
      config: { user: {}, repo: {}, local: {}, keys: [{ name: "ANTHROPIC_API_KEY", set: true, last4: "WXYZ", status: "verified" }] },
      connections: { codex: { managed: "org acme decides how Codex connects" } },
    });
    launch(daemon);
    await step("connect");

    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await step("provider-signin");
    const claude = screen.getByTestId("onb-tool-claude");
    // While that Sign in is being saved, no other choice can land before it and be undone by its answer.
    daemon.holdConnections = true;
    fireEvent.click(within(claude).getByRole("radio", { name: "Claude plan" }));
    await waitFor(() => expect(within(claude).getByRole("radio", { name: "API key" })).toHaveProperty("disabled", true));
    fireEvent.click(within(claude).getByRole("radio", { name: "API key" }));
    expect(within(claude).queryByLabelText("Paste your key")).toBeNull();
    daemon.holdConnections = false;
    daemon.releaseKeys();
    await waitFor(() => expect(checked(claude, "Claude plan")).toBe("true"));
    expect(puts(daemon, "/providers/claude/connection")).toEqual([{ method: "sign_in" }]);

    // A key save still waiting on its check holds the choices: a Sign in can't race it and be overwritten after.
    const agy = screen.getByTestId("onb-tool-antigravity");
    fireEvent.click(within(agy).getByRole("button", { name: "Sign in" }));
    fireEvent.click(await within(agy).findByRole("radio", { name: "Gemini API key" }));
    daemon.holdKeys = true;
    fireEvent.change(await within(agy).findByLabelText("Paste your key"), { target: { value: "AIzaSyHeld0001" } });
    fireEvent.click(within(agy).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(within(agy).getByRole("radio", { name: "Google account" })).toHaveProperty("disabled", true));
    fireEvent.click(within(agy).getByRole("radio", { name: "Google account" }));
    expect(within(agy).getByRole("button", { name: "Close" })).toHaveProperty("disabled", true);
    daemon.holdKeys = false;
    daemon.releaseKeys();
    await waitFor(() => expect(puts(daemon, "/providers/antigravity/connection")).toEqual([{ method: "api_key" }]));
    // Picked once the save answered, Sign in is saved last and is the method that stands.
    await waitFor(() => expect(within(agy).getByRole("radio", { name: "Google account" })).toHaveProperty("disabled", false));
    fireEvent.click(within(agy).getByRole("radio", { name: "Google account" }));
    await waitFor(() => expect(checked(agy, "Google account")).toBe("true"));
    expect(puts(daemon, "/providers/antigravity/connection")).toEqual([{ method: "api_key" }, { method: "sign_in" }]);
    expect(agy.getAttribute("data-ready")).toBe("false");

    // The org decides Codex's: Sign in is refused, said in the section, and nothing is picked.
    const codex = screen.getByTestId("onb-tool-codex");
    fireEvent.click(within(codex).getByRole("button", { name: "Sign in" }));
    fireEvent.click(await within(codex).findByRole("radio", { name: "ChatGPT plan" }));
    expect((await within(codex).findByRole("alert")).textContent).toContain("org acme decides how Codex connects");
    expect(posts(daemon)).not.toContain("/providers/codex/login");
  });

  it("onboarding: an install that fails says what the installer said on its card, and Retry runs it again inline", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders() });
    daemon.installFails.claude = 1;
    launch(daemon);

    await step("connect");
    fireEvent.click(screen.getByRole("checkbox", { name: /Claude Code/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Install Claude Code" }));

    const failed = await screen.findByTestId("onb-install-claude-failed");
    expect(failed.textContent).toContain("Install failed.");
    expect(failed.textContent).toContain("Recv failure: Connection reset by peer");
    expect(screen.getByTestId("onb-install-claude").getAttribute("data-state")).toBe("failed");
    expect(screen.getByTestId("onb-install-claude-lines").textContent).toContain("curl: (56)");
    expect(screen.getByRole("button", { name: "Continue" })).toHaveProperty("disabled", true);
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(within(failed).getByRole("button", { name: "Retry" }));
    await within(screen.getByTestId("onb-tool-claude")).findByRole("button", { name: "Sign in" });
    expect(screen.queryByTestId("onb-install-claude-failed")).toBeNull();
    expect(daemon.installs).toEqual(["claude", "claude"]);
  });

  /* The app over a daemon whose GET /providers/installed answers `answer()` while it returns a Response. */
  function launchWith(daemon: FakeDaemon, answer: () => Response | null) {
    const store = createAppStore();
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: TOKEN,
      fetch: (input, init) => {
        const got = String(input).includes("/v1/providers/installed") ? answer() : null;
        return got ? Promise.resolve(got) : daemon.fetch(input, init);
      },
    });
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} />, daemon.ptyViews());
  }
  const refusal = (status: number, code: string, message: string) => new Response(JSON.stringify({ error: { code, message } }), { status, headers: { "Content-Type": "application/json" } });

  it("onboarding isn't skipped when the first lookup fails: it says so with Retry, and the retry opens the first launch", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders() });
    let failing = true;
    launchWith(daemon, () => (failing ? refusal(500, "internal", "the engine hit an error") : null));
    const starting = screen.getByRole("status", { name: "Starting brindle" });
    expect(starting.textContent).toBe(within(starting).getByRole("img").textContent);
    expect(starting.querySelector(".onb-bar > i")).toBeTruthy();
    const failed = await screen.findByTestId("starting-failed");
    expect(failed.getAttribute("role")).toBe("alert");
    expect(failed.textContent).toContain("the engine hit an error");
    expect(sidebar()).toBeNull();
    failing = false;
    fireEvent.click(within(failed).getByRole("button", { name: "Retry" }));
    await step("connect");
    expect(sidebar()).toBeNull();
  });

  it("onboarding stays done once a provider was confirmed signed in: a relaunch after it signed out goes straight to the app", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ claude: { path: "/home/u/.local/bin/claude", version: "2.1.47", signed_in: false } }) });
    launch(daemon);
    await step("connect");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await step("provider-signin");
    expect(localStorage.getItem(ONBOARDED_KEY)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Claude" }));
    await waitFor(() => expect(screen.getByTestId("onb-provider-signin").getAttribute("data-phase")).toBe("waiting"));
    daemon.signInProvider("claude");
    await waitFor(() => expect(localStorage.getItem(ONBOARDED_KEY)).toBe("1"));
    cleanup();

    // Claude Code signs out (its token lapsed) before the next launch: still the app, not the first launch.
    daemon.data.providers = daemon.data.providers.map((r) => (r.provider === "claude" ? { ...r, signed_in: false } : r));
    const asked = daemon.requests.filter((r) => r.path === "/providers/installed").length;
    launch(daemon);
    await waitFor(() => expect(sidebar()).toBeTruthy(), { timeout: 3000 });
    expect(screen.queryByTestId("onboarding")).toBeNull();
    // The gate asked nothing; provider status stays out of the sidebar.
    expect(screen.queryByTestId("provider-problem")).toBeNull();
    // The feed's own ask comes from an effect, which may run after the sidebar has painted.
    await waitFor(() => expect(daemon.requests.filter((r) => r.path === "/providers/installed").length).toBe(asked + 1));
  });

  it("onboarding's brindle sign-in never hangs and can't be skipped: a failed or abandoned browser login offers Try again, never Skip for now", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_OUT, providers: freshProviders() });
    daemon.deferLogin = true;
    let refuse = true;
    const store = createAppStore();
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: TOKEN,
      fetch: (input, init) => (refuse && String(input).includes("/v1/account/login") ? Promise.resolve(refusal(502, "upstream", "pawdelta.com didn't answer")) : daemon.fetch(input, init)),
    });
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} openUrl={vi.fn(() => Promise.resolve())} />, daemon.ptyViews());
    await step("signin");
    const logins = () => posts(daemon).filter((p) => p === "/account/login").length;
    // An account is required: no way past the step but signing in, and the screen says it's free.
    const noSkip = () => {
      expect(screen.queryByRole("button", { name: "Skip for now" })).toBeNull();
      expect(screen.queryByText(/sign in later/)).toBeNull();
    };
    noSkip();
    expect(screen.getByTestId("signin-free").textContent).toBe("Free account, no payment details. Your code stays on this Mac.");

    // The login fails: Try again starts it afresh.
    fireEvent.click(screen.getByRole("button", { name: "Sign in with your browser" }));
    await screen.findByRole("alert");
    noSkip();
    refuse = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(logins()).toBe(1));

    // The browser never comes back: Try again ends that sign-in and starts a fresh one (the old one's end isn't a failure here).
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(logins()).toBe(2));
    expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/account/login").at(-1)?.body).toEqual({ device: false, restart: true });
    await flush();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("status")).toBeTruthy();
    noSkip();
    // Only finishing it goes on, to the cards.
    expect(sidebar()).toBeNull();
    daemon.completeLogin();
    await step("connect");
  });

  it("onboarding's provider sign-in can be cancelled or restarted after a failed browser login", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_IN, providers: freshProviders({ claude: { path: "/home/u/.local/bin/claude", version: "2.1.47", signed_in: false } }) });
    // Requests `holding` matches wait until release(): the daemon answers them only then.
    let holding: (path: string) => boolean = () => false;
    const held: Array<() => void> = [];
    const release = () => held.splice(0).forEach((go) => go());
    const store = createAppStore();
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: TOKEN,
      fetch: (input, init) => (holding(String(input)) ? new Promise((ok) => held.push(() => ok(daemon.fetch(input, init)))) : daemon.fetch(input, init)),
    });
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} openUrl={vi.fn(() => Promise.resolve())} />, daemon.ptyViews());
    await step("connect");
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await step("provider-signin");
    const phase = () => screen.getByTestId("onb-provider-signin").getAttribute("data-phase");
    const logins = () => posts(daemon).filter((p) => p === "/providers/claude/login").length;
    const runs = () => daemon.actions.filter((a) => a.kind === "login claude");
    const restart = () => fireEvent.click(screen.getByRole("button", { name: "Try again" }));

    // A fresh login: one more CLI than before, the only one running, and the step following it.
    const fresh = async (count: number) => {
      await waitFor(() => expect(runs()).toHaveLength(count));
      expect(runs().filter((a) => a.alive)).toEqual([runs()[count - 1]]);
      await waitFor(() => expect(daemon.viewers(runs()[count - 1].id).length).toBeGreaterThan(0));
      expect(phase()).toBe("waiting");
    };

    // Cancel closes the live CLI. A second sign-in starts a fresh one.
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Claude" }));
    await fresh(1);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(runs()[0].alive).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Claude" }));
    await fresh(2);
    expect(logins()).toBe(2);

    // While the exit check is running the user can cancel and start again.
    holding = (path) => path.includes("/v1/providers/installed");
    daemon.exitAction(runs()[1].id, "Login cancelled.");
    await waitFor(() => expect(phase()).toBe("checking"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Claude" }));
    await fresh(3);
    holding = () => false;
    release();
    await flush();
    expect(phase()).toBe("waiting");

    daemon.exitAction(runs()[2].id, "Login cancelled.");
    await waitFor(() => expect(phase()).toBe("failed"));
    expect(screen.getByRole("button", { name: "Sign in later" })).toHaveProperty("disabled", false);
    restart();
    await fresh(4);
    fireEvent.click(screen.getByRole("button", { name: "Sign in later" }));
    await step("permissions");
    // Passed with nothing signed in: the rail doesn't tick Sign in.
    expect(screen.getByRole("button", { name: "Sign in" }).querySelector("[data-done]")?.getAttribute("data-done")).toBe("false");
    daemon.signInProvider("claude");
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    await step("provider-signin");
    await waitFor(() => expect(screen.getByTestId("onb-tool-claude").getAttribute("data-ready")).toBe("true"));
  });

  it("consent: the demo's consent is a checkbox you tick; a failed recording leaves it open to tick again, then the demo starts", async () => {
    const daemon = new FakeDaemon({ preflight: { claude: [{ id: "claude.onboarding", kind: "consent", label: "Claude Code's security notes", done: false }] } });
    let failNext = true;
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: TOKEN,
      fetch: (input, init) => {
        if (failNext && String(input).includes("/preflight/")) {
          failNext = false;
          return Promise.resolve(Response.json({ error: { code: "internal", message: "could not write the file" } }, { status: 500 }));
        }
        return daemon.fetch(input, init);
      },
    });
    const onStarted = vi.fn();
    render(
      <DaemonContext.Provider value={client}>
        <StoreContext.Provider value={createAppStore()}>
          <SessionsProvider client={client}>
            <PracticeRow client={client} onStarted={onStarted} />
          </SessionsProvider>
        </StoreContext.Provider>
      </DaemonContext.Provider>,
    );
    fireEvent.click(within(screen.getByRole("region", { name: "Practice run" })).getByRole("button"));
    const card = await screen.findByTestId("preflight");
    const box = within(card).getByRole("checkbox", { name: /Claude Code's security notes/ }) as HTMLInputElement;
    fireEvent.click(box);
    await within(card).findByText(/could not write the file/);
    expect(box.checked).toBe(false);
    expect(within(card).getByRole("button", { name: "Start the demo" })).toHaveProperty("disabled", true);
    fireEvent.click(box);
    await waitFor(() => expect(within(card).getByRole("button", { name: "Start the demo" })).toHaveProperty("disabled", false));
    fireEvent.click(within(card).getByRole("button", { name: "Start the demo" }));
    await waitFor(() => expect(onStarted).toHaveBeenCalled());
  });

});
