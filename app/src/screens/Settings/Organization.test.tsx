import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonClient, DaemonError, isChatSetting, type DiskPolicy, type OrgSettings } from "../../api/client";
import { Organization } from "./Organization";
import { MemberDiskPolicyEditor } from "./DiskPolicyRow";
import { SettingsRail } from "../../components/SettingsRail";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";

afterEach(cleanup);

function chatStore(state: OrgSettings) {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: state.org_id, me: { sub: state.actor_sub }, link: "live", conversations: [] } });
  return store;
}

it.each(["admin", "custom"])("disk_modes reconciles conflicts and saves exact people and teams for %s", async actor => {
  const key = "agent_disk_policy";
  const policy: DiskPolicy = { mode: "blocked", principals: [], can_edit: true, authority: "control" };
  const chat = { settings: { team_chat: true }, available: true, version: 3, [key]: policy };
  const state = { org_id: "org", actor_sub: actor, can_edit_org: false, can_edit_groups: true,
    policy: { switches: {}, groups: {} }, chat };
  const client = new DaemonClient({ baseUrl: "http://daemon", token: "t", fetch: async (url, init) => {
    if (String(url).includes("/chat/people")) return Response.json({ people: [
      { kind: "person", sub: "u", name: "Uma" }, { kind: "team", sub: "t", name: "Ops" },
    ] });
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      if (chat.version === 3) {
        chat.version++;
        chat[key] = { ...policy, mode: "selected", principals: [{ kind: "team", id: "t", label: "Ops" }] };
      }
      if (body.previous !== chat.version) return Response.json({ error: { code: "conflict" } }, { status: 409 });
      chat.version++;
      const { mode, principals } = body.value;
      if (body.name !== key || principals.some((p: object) => "label" in p)) return new Response(null, { status: 400 });
      chat[key] = { ...policy, mode, can_edit: mode !== "blocked",
        principals: principals.map((p: { id: string }) => ({ ...p, label: p.id === "u" ? "Uma" : "Ops" })) };
      if (mode === "everyone") chat.settings.team_chat = false;
      if (actor === "custom") return Response.json({ version: chat.version });
    }
    if (actor === "custom") {
      if (!String(url).includes("disk=1")) return new Response(null, { status: 403 });
      return Response.json({ org_id: state.org_id, actor_sub: actor, version: chat.version, [key]: chat[key] });
    }
    return Response.json(state);
  } });
  render(actor === "custom" ? <MemberDiskPolicyEditor client={client} response={await client.diskPolicy()} chatAvailable />
    : <Organization client={client} />);
  const row = await screen.findByTestId(`org-setting-${key}`);
  const choose = (mode: string) => fireEvent.click(within(row).getByDisplayValue(mode));
  const edit = async () => {
    fireEvent.click(within(row).getByRole("button"));
    choose("selected");
    const picker = within(within(row).getByTestId("principal-picker"));
    await picker.findByRole("option", { name: "Uma" });
    fireEvent.change(picker.getByRole("combobox"), { target: { value: "person:u" } });
    fireEvent.click(picker.getByRole("button", { name: "Add" }));
    fireEvent.click(within(row).getByRole("button", { name: /Save/ }));
  };
  await edit();
  await screen.findByRole("alert");
  expect(within(row).getByRole("listitem").textContent).toBe("Ops");
  await edit();
  await waitFor(() => expect(row.dataset.state).toBe("reading"));
  expect(chat[key]).toMatchObject({ mode: "selected", principals: [{ kind: "team", id: "t" }, { kind: "person", id: "u" }] });
  expect(within(row).getAllByRole("listitem").map(item => item.textContent)).toEqual(["Ops", "Uma"]);
  fireEvent.click(within(row).getByRole("button"));
  choose("everyone");
  fireEvent.click(within(row).getByRole("button", { name: /Save/ }));
  await waitFor(() => expect(row.dataset.state).toBe("reading"));
  expect(chat[key]).toMatchObject({ mode: "everyone", principals: [] });
  fireEvent.click(within(row).getByRole("button"));
  expect(within(row).queryByRole("combobox")).toBeNull();
  choose("blocked");
  fireEvent.click(within(row).getByRole("button", { name: /Save/ }));
  await waitFor(() => expect(within(row).queryByRole("button")).toBeNull());
  expect(chat[key]).toMatchObject({ mode: "blocked", principals: [] });
});

it.each(["malformed", "failed conflict refresh"])("shows an unreadable disk policy as blocked without edit controls for %s", async scenario => {
  let conflicted = false;
  const client = new DaemonClient({ baseUrl: "http://daemon", token: "t", fetch: async (_, init) => {
    if (init?.method === "PUT") {
      conflicted = true;
      return Response.json({ error: { code: "conflict" } }, { status: 409 });
    }
    if (conflicted) return Response.json({ error: { code: "unavailable", message: "Offline" } }, { status: 500 });
    return Response.json({
      org_id: "org", actor_sub: "admin", can_edit_org: true, can_edit_groups: true,
      policy: { switches: {}, groups: {} },
      chat: { settings: { team_chat: true }, version: 3, agent_disk_policy: {
        mode: "everyone", can_edit: true, authority: "control", principals: scenario === "malformed" ? null : [],
      } },
    });
  } });
  render(<Organization client={client} />);
  const row = await screen.findByTestId("org-setting-agent_disk_policy");
  if (scenario === "failed conflict refresh") {
    fireEvent.click(within(row).getByRole("button"));
    fireEvent.click(within(row).getByDisplayValue("blocked"));
    fireEvent.click(within(row).getByRole("button", { name: /Save/ }));
    expect(within(await screen.findByRole("alert")).getByRole("button")).toBeTruthy();
  }
  expect(row.querySelector('[data-state="blocked"]')).not.toBeNull();
  expect(within(row).queryByRole("button")).toBeNull();
});

it("org_settings_error_plain", async () => {
  const client = new DaemonClient({ baseUrl: "http://daemon", token: "t", fetch: vi.fn(async () =>
    Response.json({ error: { code: "not_found", message: "no route /org-settings" } }, { status: 404 }),
  ) });
  render(<Organization client={client} />);

  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("/org-settings");
  expect(alert.textContent).not.toMatch(/^DaemonError:/);
});

it("reads the admin rows, edits one at a time and saves an enforced value", async () => {
  let state: OrgSettings = { org_id: "org_test", actor_sub: "u_admin", can_edit_org: true, can_edit_groups: true, policy: {
    switches: { share: "enforced_on", prompt_analysis: "enforced_off", store: "off", assist: "default_on", import_upload: "off" },
    groups: {}, share_links: "org",
  } };
  const client = new DaemonClient({ baseUrl: "http://daemon", token: "t", fetch: vi.fn(async (_url, init) => {
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      const change = body.name === "provider_cli_updates" ? { provider_cli_updates: body.value }
        : { switches: { ...state.policy.switches, [body.name]: body.value } };
      state = { ...state, policy: { ...state.policy, ...change } };
    }
    return Response.json(state);
  }) as typeof fetch });
  const store = createAppStore();
  store.dispatch({ type: "account", account: { signed_in: true, role: "admin" } });
  render(<StoreContext.Provider value={store}><SettingsRail tab="organization" onTab={() => undefined} onBack={() => undefined} /><Organization client={client} adminOrgId={state.org_id} /></StoreContext.Provider>);
  expect(screen.getByRole("tab", { name: "Organization" })).toBeTruthy();
  expect(await screen.findByTestId("org-setting-share")).toBeTruthy();
  expect(screen.queryByTestId("outside-agents")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Change Where plans are kept" }));
  expect(screen.getByTestId("org-setting-store").getAttribute("data-state")).toBe("editing");
  fireEvent.click(screen.getByRole("button", { name: "Change Prompt analysis" }));
  expect(screen.getByTestId("org-setting-store").getAttribute("data-state")).toBe("reading");
  expect(screen.getAllByRole("group")).toHaveLength(1);
  fireEvent.click(screen.getByRole("radio", { name: /^On/ }));
  fireEvent.click(screen.getByRole("button", { name: "Save for everyone" }));
  await waitFor(() => expect(screen.getByTestId("org-setting-prompt_analysis").getAttribute("data-state")).toBe("reading"));
  expect(state.policy.switches.prompt_analysis).toBe("enforced_on");
  expect(within(screen.getByTestId("org-setting-prompt_analysis")).queryByRole("radio")).toBeNull();

  const updates = within(screen.getByTestId("org-setting-provider_cli_updates"));
  fireEvent.click(updates.getByRole("button", { name: "Change Provider CLI updates" }));
  fireEvent.click(updates.getByRole("radio", { name: /^Ask/ }));
  fireEvent.click(updates.getByRole("checkbox"));
  fireEvent.click(updates.getByRole("button", { name: "Save for everyone" }));
  await waitFor(() => expect(state.policy.provider_cli_updates).toEqual({ mode: "ask", locked: true }));

  act(() => store.dispatch({ type: "account", account: { signed_in: true, role: "member" } }));
  expect(screen.queryByRole("tab", { name: "Organization" })).toBeNull();
});

it("keeps Team organization rows read-only while allowing group settings", async () => {
  const state: OrgSettings & { plan: string } = { org_id: "org_team", actor_sub: "u_admin", can_edit_org: false, can_edit_groups: true, plan: "team",
    policy: { switches: {}, groups: { engineering: { switches: { assist: "default_on" } } }, share_links: "org" } };
  const chat = { available: true, settings: { team_chat: true, outside_agents: true }, version: 1 };
  const client = {
    orgSettings: async () => ({ ...state, chat }),
    chatAgents: async () => ({ agents: [] }), chatState: async () => ({ conversations: [] }),
    setOrgSetting: vi.fn(async (_state, name, value, group) => {
      state.policy.groups[group].switches[name as "assist"] = value;
      return state;
    }),
  };
  render(<StoreContext.Provider value={chatStore(state)}><Organization client={client} adminOrgId={state.org_id} /></StoreContext.Provider>);
  await screen.findByTestId("org-setting-share");
  expect(within(screen.getByTestId("org-setting-store")).getByText(/brindle servers/i, { selector: "span" })).toBeTruthy();
  expect(within(screen.getByTestId("org-setting-share")).getByText(/people, teams/i, { selector: "span" })).toBeTruthy();
  for (const row of screen.getAllByTestId(/^org-setting-/)) {
    if (!isChatSetting(row.dataset.testid!.slice("org-setting-".length))) expect(within(row).queryByRole("button")).toBeNull();
  }
  fireEvent.change(screen.getByRole("combobox", { name: "Settings for" }), { target: { value: "engineering" } });
  fireEvent.click(screen.getByRole("button", { name: "Change Briefs" }));
  fireEvent.click(screen.getByRole("radio", { name: /^Off/ }));
  fireEvent.click(screen.getByRole("button", { name: "Save for group" }));
  await waitFor(() => expect(screen.getByTestId("org-setting-assist").getAttribute("data-state")).toBe("reading"));
  expect(state.policy.groups.engineering.switches.assist).toBe("off");
  fireEvent.change(screen.getByRole("combobox", { name: "Settings for" }), { target: { value: "" } });
  expect(within(screen.getByTestId("outside-agents")).getByRole("button")).toBeTruthy();
});

it("drops the previous group when a failed save reloads a different account", async () => {
  let state: OrgSettings = { org_id: "org_team", actor_sub: "u_admin", can_edit_org: false, can_edit_groups: true,
    policy: { switches: {}, groups: { engineering: { switches: {} } } } };
  const client = {
    orgSettings: async () => state,
    setOrgSetting: async () => {
      state = { org_id: "org_new", actor_sub: "u_owner", can_edit_org: true, can_edit_groups: true,
        policy: { switches: {}, groups: {} }, chat: { settings: { team_chat: true }, available: true, version: 1 } };
      throw new DaemonError("identity_changed", "Account changed", 409);
    },
  };
  render(<Organization client={client} />);
  fireEvent.change(await screen.findByRole("combobox"), { target: { value: "engineering" } });
  fireEvent.click(within(screen.getByTestId("org-setting-assist")).getByRole("button"));
  fireEvent.click(screen.getByRole("button", { name: "Save for group" }));
  fireEvent.click(within(await screen.findByRole("alert")).getByRole("button"));
  await screen.findByTestId("org-setting-assist");
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(within(screen.getByTestId("org-setting-team_chat")).getByRole("button")).toBeTruthy();
});

it("loads outside agents only when chat is available at organization scope", async () => {
  const state: OrgSettings = { org_id: "org_team", actor_sub: "u_admin", can_edit_org: false, can_edit_groups: true,
    policy: { switches: {}, groups: { engineering: { switches: {} } } } };
  const settings = { team_chat: true, outside_agents: true };
  const client = {
    orgSettings: async () => ({ ...state, chat: { settings, available: false, version: 1 } }),
    setOrgSetting: vi.fn(),
    chatAgents: vi.fn(async () => ({ agents: [] })),
    chatState: vi.fn(async () => ({ conversations: [] })),
  };
  const store = chatStore(state);
  const { rerender } = render(<Organization client={client} adminOrgId={state.org_id} />, {
    wrapper: ({ children }) => <StoreContext.Provider value={store}>{children}</StoreContext.Provider>,
  });
  await screen.findByTestId("org-setting-team_chat");
  expect(client.chatAgents).not.toHaveBeenCalled();
  expect(client.chatState).not.toHaveBeenCalled();

  const off = { ...client, orgSettings: async () => ({ ...state, chat: { settings: { ...settings, team_chat: false }, available: true, version: 2 } }) };
  rerender(<Organization client={off} adminOrgId={state.org_id} />);
  await screen.findByTestId("org-setting-team_chat");
  expect(client.chatAgents).not.toHaveBeenCalled();

  const enabled = { ...client, orgSettings: async () => ({ ...state, chat: { settings, available: true, version: 3 } }) };
  rerender(<Organization client={enabled} adminOrgId="another_org" />);
  await screen.findByTestId("org-setting-team_chat");
  expect(screen.queryByTestId("outside-agents")).toBeNull();
  rerender(<Organization client={enabled} adminOrgId={state.org_id} />);
  const panel = within(await screen.findByTestId("outside-agents"));
  fireEvent.click(panel.getByRole("button"));
  expect(panel.getAllByRole("textbox").length).toBeGreaterThan(0);
  act(() => store.dispatch({ type: "chat_state", state: { on: true, org: state.org_id, me: { sub: "another_admin" }, link: "live", conversations: [] } }));
  expect(screen.queryByTestId("outside-agents")).toBeNull();
  act(() => store.dispatch({ type: "chat_state", state: { on: true, org: state.org_id, me: { sub: state.actor_sub }, link: "live", conversations: [] } }));
  expect(within(await screen.findByTestId("outside-agents")).queryByRole("textbox")).toBeNull();
  fireEvent.change(screen.getByRole("combobox", { name: "Settings for" }), { target: { value: "engineering" } });
  expect(screen.queryByTestId("outside-agents")).toBeNull();
});

it("r2 the chat switches save", async () => {
  // The daemon forwards a chat setting to the server's chat settings, from the version shown.
  let state: OrgSettings = { org_id: "org_test", actor_sub: "u_admin", can_edit_org: false, can_edit_groups: true,
    policy: { switches: {}, groups: {} },
    chat: { settings: { team_chat: true, agent_work_requests: false, create_channels: "everyone" }, version: 4 } };
  const puts: Record<string, unknown>[] = [];
  const client = new DaemonClient({ baseUrl: "http://daemon", token: "t", fetch: vi.fn(async (_url, init) => {
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      puts.push(body);
      const value = body.name === "create_channels" ? body.value : body.value === "on";
      state = { ...state, chat: { settings: { ...state.chat!.settings, [body.name]: value }, version: state.chat!.version + 1 } };
    }
    return Response.json(state);
  }) as typeof fetch });
  render(<Organization client={client} />);

  const requests = within(await screen.findByTestId("org-setting-agent_work_requests"));
  expect(screen.queryByTestId("org-setting-agent_disk_access_exceptions")).toBeNull();
  fireEvent.click(requests.getByRole("button", { name: "Change Agent work requests" }));
  expect(requests.queryByRole("checkbox")).toBeNull();       // the org's own setting: members never choose it
  fireEvent.click(requests.getByRole("radio", { name: /^On/ }));
  fireEvent.click(requests.getByRole("button", { name: "Save for everyone" }));
  await waitFor(() => expect(screen.getByTestId("org-setting-agent_work_requests").getAttribute("data-state")).toBe("reading"));
  expect(puts.at(-1)).toMatchObject({ name: "agent_work_requests", value: "on", previous: 4 });

  const create = within(screen.getByTestId("org-setting-create_channels"));
  fireEvent.click(create.getByRole("button", { name: "Change Who creates channels" }));
  fireEvent.click(create.getByRole("radio", { name: /^Admins only/ }));
  fireEvent.click(create.getByRole("button", { name: "Save for everyone" }));
  await waitFor(() => expect(state.chat?.settings.create_channels).toBe("admins"));
  expect(puts.at(-1)).toMatchObject({ previous: 5 });      // each save from the version the last one left
});

it("shows enforced organization values over opposing group choices", async () => {
  const state: OrgSettings = { org_id: "org_enterprise", actor_sub: "u_admin", can_edit_org: true, can_edit_groups: true,
    policy: { switches: { assist: "enforced_off", store: "enforced_on" },
      groups: { engineering: { switches: { assist: "default_on", store: "enforced_off" } } } } };
  render(<Organization client={{ orgSettings: vi.fn().mockResolvedValue(state), setOrgSetting: vi.fn() }} />);
  fireEvent.change(await screen.findByRole("combobox", { name: "Settings for" }), { target: { value: "engineering" } });
  const briefs = within(screen.getByTestId("org-setting-assist"));
  const storage = within(screen.getByTestId("org-setting-store"));
  expect(briefs.getByText("Off", { exact: true })).toBeTruthy();
  expect(storage.getByText("brindle servers", { exact: true })).toBeTruthy();
  expect(briefs.queryByRole("button")).toBeNull();
  expect(storage.queryByRole("button")).toBeNull();
});
