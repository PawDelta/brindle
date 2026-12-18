import { connectDaemon, inTestContext } from "../../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AccountInfo } from "../../api/client";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO } from "../../test/fixtures";
import { AccountPanel, UsagePanel } from ".";
import { ACCOUNT_URL, DOCS_URL, ENTERPRISE_URL, PRICING_URL } from "./account";
import { UsageContext } from "../../store/usage";
import { usageScenario } from "../../test/usage";
import { UsageSection } from "./UsageSection";

afterEach(cleanup);

function setup() {
  // A Pro entitlement with every Pro feature; the Team org below has only part of its plan's.
  const pro = { signed_in: true, name: "sam@example.com", plan: "pro", org_id: "org_sam", status: "active", features: ["learning", "cost", "services", "multi_repo", "coordinator", "settings_sync", "federation", "ci_fix", "analysis_docs"], seats: 1, role: "owner", expires_at: 1_800_000_000, in_grace: false, grace_until: null, learning: true, learning_note: "not enough similar tasks yet: kept the default" };
  // Under the team org the engine lists the account's orgs; under the personal one it couldn't (offline).
  const listed = [
    { id: "org_sam", name: "Sam", role: "owner", plan: "pro", personal: true, current: false },
    { id: "org_acme", name: "Acme", role: "member", plan: "team", personal: false, current: true },
  ];
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }],
    account: { signed_in: false },
    accountAfterLogin: pro,
    orgs: {
      // A team org whose plan lapsed: no cost feature, hosted learning off.
      org_acme: { account: { ...pro, org_id: "org_acme", plan: "team", status: "past_due", features: ["team", "analysis_docs_team"], seats: 12, role: "member", learning: false, learning_note: null, orgs: listed }, costEntitled: false },
      org_sam: { account: pro, costEntitled: true },
    },
    cost: { days: 30, total: { dollars: 12.5, tokens: 1_200_000, unknown: 0, free: 200_000 }, by_model: { sonnet: { dollars: 12.5, tokens: 1_000_000, unknown: 0, free: 0 }, "qwen3-coder:30b": { dollars: 0, tokens: 200_000, unknown: 0, free: 200_000 } } },
  });
  const { client, store, sync } = connectDaemon(daemon);
  const openUrl = vi.fn((_url: string) => Promise.resolve());
  const onNavigate = vi.fn();
  const view = render(
    inTestContext(<><AccountPanel client={client} openUrl={openUrl} onNavigate={onNavigate} /></>, { client, store }, { sessions: true }),
  );
  return { daemon, openUrl, onNavigate, unmount: view.unmount, stop: () => sync.stop() };
}

const posts = (daemon: FakeDaemon, path: string) => daemon.requests.filter((r) => r.method === "POST" && r.path === path);

/* Signed in on the personal org, in one team (Acme); `link`: a brindle://org link's answer. */
function joinedTeam({ teamOffer = [] as string[], link, hold = false }: { teamOffer?: string[]; link?: { member: boolean; current?: boolean; switched?: boolean; offer?: string[] }; hold?: boolean } = {}) {
  const orgs = (current: string) => [
    { id: "org_sam", name: "Sam", role: "owner", plan: "free", personal: true, current: current === "org_sam" },
    { id: "org_acme", name: "Acme", role: "member", plan: "team", personal: false, current: current === "org_acme" },
  ];
  const personal = { signed_in: true, name: "sam@example.com", plan: "free", org_id: "org_sam", status: "active", features: [], seats: 1, role: "owner", orgs: orgs("org_sam"), team_offer: teamOffer };
  const team = { ...personal, plan: "team", org_id: "org_acme", features: ["team"], role: "member", orgs: orgs("org_acme"), team_offer: [] };
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }],
    account: personal,
    orgs: { org_acme: { account: team, costEntitled: false }, org_sam: { account: { ...personal, team_offer: [] }, costEntitled: false } },
    orgLinks: link ? { org_acme: { current: false, switched: false, offer: [], ...link } } : {},
  });
  const { client, store, sync } = connectDaemon(daemon);
  // The link's answer, held until the test lets it through.
  let release = () => {};
  if (link && hold) {
    const ask = client.orgLink.bind(client);
    client.orgLink = (org) => new Promise((resolve, reject) => { release = () => void ask(org).then(resolve, reject); });
  }
  render(inTestContext(<AccountPanel client={client} openUrl={vi.fn()} orgLink={link ? { org: "org_acme", ask: 1 } : undefined} />, { client, store }, { sessions: true }));
  let loads = 0;
  /* The CLI changed the account: the panel learns it on its next load (a stream that reopens). */
  const cli = async (account: AccountInfo) => {
    daemon.data.account = account;
    act(() => store.dispatch({ type: "connection", state: "closed" }));
    act(() => store.dispatch({ type: "connection", state: "open" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.path === "/account").length).toBeGreaterThan(loads));
    loads = daemon.requests.filter((r) => r.path === "/account").length;
  };
  return { daemon, personal, team, cli, release: () => act(async () => release()), stop: () => sync.stop() };
}

describe("joined a team", () => {
  it.each([
    ["switched", { member: true, current: true, switched: true }, "org_acme"],
    ["offered", { member: true, offer: ["org_acme"] }, "org_sam"],
    ["not-member", { member: false }, "org_sam"],
  ])("a brindle://org link the engine answers %s", async (state, link, working) => {
    const { daemon, stop } = joinedTeam({ link });
    await waitFor(() => expect(screen.getByTestId("org-link").getAttribute("data-state")).toBe(state));
    expect(daemon.orgLinkAsks).toEqual(["org_acme"]);
    await waitFor(() => expect((screen.getByTestId("org-picker") as HTMLSelectElement).value).toBe(working));
    // Only an offer shows the switch; switching from it goes through the engine's switch-org.
    expect(screen.queryByTestId("team-offer") !== null).toBe(state === "offered");
    if (state === "offered") {
      fireEvent.click(screen.getByTestId("team-offer-switch"));
      await waitFor(() => expect(daemon.orgSwitches).toEqual(["org_acme"]));
    }
    stop();
  });

  it("a link's offer goes once the person switches org themselves, and doesn't come back", async () => {
    const { daemon, stop } = joinedTeam({ link: { member: true, offer: ["org_acme"] } });
    await screen.findByTestId("team-offer");
    const form = screen.getByRole("form", { name: "Switch org" });
    for (const org of ["org_acme", "org_sam"]) {
      fireEvent.change(within(form).getByTestId("org-picker"), { target: { value: org } });
      fireEvent.click(within(form).getByRole("button", { name: "Switch org" }));
      await waitFor(() => expect((within(form).getByTestId("org-picker") as HTMLSelectElement).value).toBe(org));
    }
    expect(daemon.orgSwitches).toEqual(["org_acme", "org_sam"]);
    expect(screen.queryByTestId("team-offer")).toBeNull();
    expect(screen.queryByTestId("org-link")).toBeNull();
    stop();
  });

  it("a link's offer goes when the CLI signs out, and the same account signing in again doesn't bring it back", async () => {
    const { personal, cli, stop } = joinedTeam({ link: { member: true, offer: ["org_acme"] } });
    await screen.findByTestId("team-offer");
    await cli({ signed_in: false });
    await screen.findByTestId("sign-in");
    await cli(personal);
    await screen.findByTestId("plan");
    expect(screen.queryByTestId("team-offer")).toBeNull();
    expect(screen.queryByTestId("org-link")).toBeNull();
    stop();
  });

  it("a link's answer that arrives after the CLI switched org is dropped", async () => {
    const { team, cli, release, stop } = joinedTeam({ link: { member: true, offer: ["org_acme"] }, hold: true });
    await screen.findByTestId("plan");
    await cli(team);
    await waitFor(() => expect((screen.getByTestId("org-picker") as HTMLSelectElement).value).toBe("org_acme"));
    await release();
    expect(screen.queryByTestId("org-link")).toBeNull();
    stop();
  });

  it("the engine's offer lets the person stay on personal, which picks the personal org explicitly", async () => {
    const { daemon, stop } = joinedTeam({ teamOffer: ["org_acme"] });
    fireEvent.click(await screen.findByTestId("team-offer-stay"));
    await waitFor(() => expect(daemon.orgSwitches).toEqual(["org_sam"]));
    await waitFor(() => expect(screen.queryByTestId("team-offer")).toBeNull());
    expect(daemon.orgLinkAsks).toEqual([]);
    stop();
  });
});

describe("account screen", () => {
  it("lets a signed-in user log out from usage", async () => {
    const daemon = new FakeDaemon();
    const { client, store } = connectDaemon(daemon);
    store.dispatch({ type: "account", account: await client.account() });
    render(inTestContext(<UsagePanel />, { client, store }, { daemon: true }));

    fireEvent.click(screen.getByTestId("usage-logout"));
    // A profile refresh while logout is pending can change the display name.
    act(() => store.dispatch({ type: "account", account: { ...store.getState().account!, name: "Sam" } }));
    await waitFor(() => expect(store.getState().account?.signed_in).toBe(false));
    expect(daemon.data.account.signed_in).toBe(false);
    expect(screen.queryByTestId("usage-logout")).toBeNull();
  });

  it("renders Antigravity model quotas with the same meters as Claude windows", () => {
    const now = Date.now() / 1000;
    const usage = usageScenario("normal");
    const claude = usage.providers[0];
    claude.windows[0].used = 92;
    claude.windows[0].resets_at = now + 7200;
    const antigravity = usage.providers.find((q) => q.provider === "antigravity")!;
    Object.assign(antigravity, {
      known: true,
      updated_at: now,
      windows: [
        { name: "Gemini Pro 5h", short: "Gemini Pro 5h", minutes: 300, used: 42, resets_at: claude.windows[0].resets_at },
        { name: "Gemini Flash wk", short: "Gemini Flash wk", minutes: 10080, used: 67, resets_at: null },
      ],
    });
    render(
      <UsageContext.Provider value={{ usage, saved: [], checking: false, error: null, reload: async () => {} }}>
        <UsageSection />
      </UsageContext.Provider>,
    );
    const claudeCard = screen.getByRole("article", { name: "Claude" });
    expect(claudeCard.getAttribute("data-state")).toBe("ok");
    const agyCard = screen.getByRole("article", { name: "Antigravity" });
    const claudeRow = within(claudeCard).getAllByRole("meter")[0].parentElement!;
    const meters = within(agyCard).getAllByRole("meter");
    expect(meters).toHaveLength(2);
    expect(meters.map((meter) => meter.getAttribute("aria-label"))).toEqual(["Gemini Pro, 5-hour", "Gemini Flash, weekly"]);
    meters.forEach((meter, i) => {
      const row = meter.parentElement!;
      expect(row.className).toBe(claudeRow.className);
      expect(row.getAttribute("data-window")).toBe(antigravity.windows[i].short);
      expect(meter.getAttribute("aria-valuenow")).toBe(String(antigravity.windows[i].used));
      expect(within(row).getByTestId("usage-percent")).toBeTruthy();
      expect(within(row).getByTestId("usage-reset").className).toBe(within(claudeRow).getByTestId("usage-reset").className);
    });
    expect(within(meters[0].parentElement!).getByTestId("usage-reset").textContent).toBe(within(claudeRow).getByTestId("usage-reset").textContent);
  });

  it("signs in through the system browser, shows the plan and what it unlocks, the spend the engine allows, switches org and signs out", async () => {
    const { daemon, openUrl, onNavigate, unmount, stop } = setup();
    // Signed out: the free tier's features locked, cost reports locked by the engine, the plans a click away.
    await screen.findByTestId("sign-in");
    // The plans as the pricing page has them: the free one in a sentence, the four cards as columns
    const plans = screen.getByTestId("plans");
    expect([...plans.querySelectorAll("th[data-plan]")].map((th) => th.getAttribute("data-plan"))).toEqual(["free", "pro", "team", "enterprise"]);
    expect(plans.querySelector("th[data-current]")!.getAttribute("data-plan")).toBe("free");
    expect(plans.querySelectorAll("tbody")).toHaveLength(4);
    fireEvent.click(screen.getByTestId("upgrade"));
    expect(openUrl).toHaveBeenLastCalledWith(ACCOUNT_URL);
    fireEvent.click(screen.getByTestId("pricing"));
    expect(openUrl).toHaveBeenLastCalledWith(PRICING_URL);
    await screen.findByTestId("spend-locked");
    fireEvent.click(screen.getByTestId("spend-pricing"));
    expect(openUrl).toHaveBeenLastCalledWith(PRICING_URL);

    // The browser sign-in: the daemon's authorize URL opens outside the app; the page waits, then follows.
    daemon.deferLogin = true;
    fireEvent.click(screen.getByRole("button", { name: "Sign in with your browser" }));
    await waitFor(() => expect(openUrl).toHaveBeenCalledWith(daemon.data.loginUrl));
    expect(posts(daemon, "/account/login")[0].body).toEqual({ device: false });
    const state = screen.getByTestId("sign-in-state");
    expect(state.textContent).toContain(daemon.data.loginUrl);
    expect(openUrl).toHaveBeenCalledTimes(4);
    expect(posts(daemon, "/active-ping/funnel")).toHaveLength(0);
    daemon.data.costEntitled = true;
    daemon.completeLogin();
    const plan = await screen.findByTestId("plan");
    expect(posts(daemon, "/active-ping/funnel").map((request) => request.body)).toEqual([{ step: "signed_in" }]);
    expect(plan.textContent).toContain("sam@example.com");
    expect(daemon.requests.filter((r) => r.path === "/account").at(-1)?.query).toEqual({ repo: REPO });
    fireEvent.click(within(plan).getByTestId("manage-billing"));
    expect(openUrl).toHaveBeenLastCalledWith("https://getbrindle.io/account");
    // The entitlement as the engine holds it: org and role, status and seats, renewal, hosted learning on with the learner's note.
    const entitlement = screen.getByTestId("entitlement");
    expect(entitlement.textContent).toContain("org_sam (owner)");
    expect(entitlement.textContent).toContain("active · 1 seat");
    expect(screen.getByTestId("learning").textContent).toBe("onnot enough similar tasks yet: kept the default");
    // A paying customer: the header names the plan, the plan card is the pricing page's, and nothing is sold:
    // no comparison, no pricing link, no banner; just one quiet link up a tier in the plan card's header.
    expect(screen.getByTestId("plan-features").querySelectorAll('li[data-available="false"]')).toHaveLength(0);
    expect(screen.queryByTestId("unavailable-note")).toBeNull();
    expect(screen.queryByTestId("plans")).toBeNull();
    expect(screen.queryByTestId("upgrade")).toBeNull();
    expect(screen.queryByTestId("pricing")).toBeNull();
    // The plan card: no price, one quiet link up a tier and one to the plan's guide, and each feature a link to where it is used.
    const card = screen.getByTestId("features");
    expect(within(plan).queryByTestId("upgrade-next")).toBeNull();
    fireEvent.click(within(card).getByTestId("upgrade-next"));
    expect(openUrl).toHaveBeenLastCalledWith(ACCOUNT_URL);
    fireEvent.click(within(card).getByTestId("plan-guide"));
    expect(openUrl).toHaveBeenLastCalledWith(`${DOCS_URL}recommended-use/`);
    fireEvent.click(within(card).getByRole("button", { name: "Hosted learning" }));
    expect(onNavigate).toHaveBeenLastCalledWith("agents");
    fireEvent.click(within(card).getByRole("button", { name: "Settings sync" }));
    expect(onNavigate).toHaveBeenLastCalledWith("settings");
    fireEvent.click(within(card).getByRole("button", { name: /Federated cloud credentials/ }));
    expect(openUrl).toHaveBeenLastCalledWith(`${DOCS_URL}commands/#paid-commands`);
    fireEvent.click(screen.getByRole("button", { name: /See everything your plan includes/ }));
    await waitFor(() => expect(screen.getByTestId("spend-total").textContent).toContain("$12.50"));
    expect(screen.getByTestId("spend").querySelector('tr[data-model="sonnet"]')!.textContent).toContain("1.0M");
    expect(daemon.requests.filter((r) => r.path === "/cost").at(-1)?.query).toEqual({ repo: REPO, days: "30" });
    fireEvent.click(screen.getByRole("button", { name: "7 days" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.path === "/cost").at(-1)?.query).toEqual({ repo: REPO, days: "7" }));

    // Switching org takes the org id (typed, while the engine lists no orgs); the engine's words come back, and what
    // it allows is asked again: this org has no cost feature, so the spend locks, and hosted learning reads off.
    const form = screen.getByRole("form", { name: "Switch org" });
    fireEvent.change(within(form).getByLabelText("Org id"), { target: { value: "org_acme" } });
    fireEvent.click(within(form).getByRole("button", { name: "Switch org" }));
    await waitFor(() => expect(screen.getByRole("status").textContent).toContain("Switched to org org_acme."));
    expect(daemon.orgSwitches).toEqual(["org_acme"]);
    await screen.findByTestId("spend-locked");
    await waitFor(() => expect(screen.getByTestId("plan-pill").textContent).toBe("brindle Team"));
    expect(screen.getByTestId("entitlement").textContent).toContain("past_due · 12 seats");
    expect(screen.getByTestId("learning").textContent).toBe("off");
    // Still a paying customer: the engine's refusal stands alone, with nothing to buy beside it.
    // The engine's refusal, without the command it ends with.
    expect(screen.queryByTestId("spend-pricing")).toBeNull();
    expect(screen.queryByTestId("upgrade")).toBeNull();
    // Team's quiet link goes up to Enterprise, on the enterprise page.
    fireEvent.click(within(screen.getByTestId("features")).getByTestId("upgrade-next"));
    expect(openUrl).toHaveBeenLastCalledWith(ENTERPRISE_URL);
    // The engine lists this account's orgs now: a picker, the current one marked, instead of a typed id.
    const picker = within(form).getByTestId("org-picker") as HTMLSelectElement;
    expect([...picker.options].map((o) => o.textContent)).toEqual(["Sam · personal · owner", "Acme · team · member (current)"]);
    expect(picker.value).toBe("org_acme");
    expect(within(form).getByRole("button", { name: "Switch org" })).toHaveProperty("disabled", true);
    // Its entitlement is partial: unavailable lines are dimmed, including Pro's below.
    const lines = screen.getByTestId("plan-features");
    expect(lines.querySelector('li[data-feature="team"]')!.getAttribute("data-available")).toBe("true");
    expect(lines.querySelector('li[data-feature="federation"]')!.getAttribute("data-available")).toBe("false");
    expect(lines.querySelector('li[data-feature="org_budgets"]')!.getAttribute("data-available")).toBe("false");
    // The tiers below are still open from before: Pro's lines read unavailable too, the free ones never.
    expect(screen.getByRole("button", { name: "Hide the rest" })).toBeTruthy();
    expect(screen.getByTestId("features").querySelector('[data-tier="pro"] li[data-feature="learning"]')!.getAttribute("data-available")).toBe("false");
    expect(screen.getByTestId("features").querySelector('[data-tier="free"] li[data-feature="core"]')!.getAttribute("data-available")).toBe("true");
    // A line the entitlement lacks is no link; one it has goes where it is used (Agents for the org policy).
    expect(within(lines).queryByRole("button", { name: /Org-wide federation/ })).toBeNull();
    fireEvent.click(within(lines).getByRole("button", { name: "Org policy and required review" }));
    expect(onNavigate).toHaveBeenLastCalledWith("agents");
    fireEvent.click(within(lines).getByRole("button", { name: "Shared team library" }));
    expect(onNavigate).toHaveBeenLastCalledWith("knowledge");
    // And back, from the picker: the report is fetched afresh and shows again.
    fireEvent.change(picker, { target: { value: "org_sam" } });
    fireEvent.click(within(form).getByRole("button", { name: "Switch org" }));
    await waitFor(() => expect(screen.getByTestId("spend-total").textContent).toContain("$12.50"));
    expect(daemon.orgSwitches).toEqual(["org_acme", "org_sam"]);
    // An org the person isn't in is refused by the engine, in its words (typed again: the personal org lists none).
    fireEvent.change(within(form).getByLabelText("Org id"), { target: { value: "org_nope" } });
    fireEvent.click(within(form).getByRole("button", { name: "Switch org" }));
    await waitFor(() => expect(within(plan).getByRole("alert").textContent).toContain("not a member of org_nope"));

    // Signing out brings the sign-in back, with the device code as the other way in.
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await screen.findByTestId("sign-in");
    expect(posts(daemon, "/account/logout")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Use a device code instead" }));
    await waitFor(() => expect(screen.getByTestId("sign-in-state").textContent).toContain("enter the code ABCD-EFGH"));
    expect(posts(daemon, "/account/login").at(-1)?.body).toEqual({ device: true });
    expect(openUrl.mock.calls.map((c) => c[0])).toEqual([ACCOUNT_URL, PRICING_URL, PRICING_URL, daemon.data.loginUrl, ACCOUNT_URL, ACCOUNT_URL, `${DOCS_URL}recommended-use/`, `${DOCS_URL}commands/#paid-commands`, ENTERPRISE_URL]);
    unmount();
    daemon.completeLogin();
    await waitFor(() => expect(posts(daemon, "/active-ping/funnel").map((request) => request.body))
      .toEqual([{ step: "signed_in" }, { step: "signed_in" }]));
    stop();
  });

  it("offers Enterprise nothing to buy, not even the quiet link", async () => {
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      account: { signed_in: true, name: "cto@sovereign.example", plan: "enterprise", org_id: "org_sov", status: "active", features: ["team", "airgap", "audit"], seats: 400, role: "admin" },
    });
    const { client, store } = connectDaemon(daemon);
    render(
      inTestContext(<><AccountPanel client={client} openUrl={vi.fn(() => Promise.resolve())} /></>, { client, store }, { sessions: true }),
    );
    await screen.findByTestId("plan");
    expect(screen.getByTestId("plan-pill").textContent).toBe("brindle Enterprise");
    expect(screen.queryByTestId("upgrade-next")).toBeNull();
  });
});
