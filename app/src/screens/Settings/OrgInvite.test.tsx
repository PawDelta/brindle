import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient } from "../../api/client";
import { Organization } from "./Organization";

afterEach(cleanup);

const state = { org_id: "org_team", actor_sub: "admin", plan: "team", can_edit_org: false,
  can_edit_groups: true, policy: { switches: {}, groups: {} } };

function setup(invite: (email: string) => Promise<Response>) {
  const client = new DaemonClient({ baseUrl: "http://daemon", token: "t", fetch: async (url, init) => {
    if (String(url).endsWith("/org-settings")) return Response.json(state);
    if (!String(url).endsWith("/account/org-invite") || init?.method !== "POST") return new Response(null, { status: 404 });
    const { email, org_id, actor_sub } = JSON.parse(String(init.body));
    if (org_id !== state.org_id || actor_sub !== state.actor_sub) return new Response(null, { status: 409 });
    return invite(email);
  } });
  render(<Organization client={client} adminOrgId={state.org_id} />);
}

async function fillInvite() {
  const form = await screen.findByRole("form", { name: "Invite a teammate" });
  const email = within(form).getByRole<HTMLInputElement>("textbox", { name: "Email address" });
  fireEvent.change(email, { target: { value: "teammate@example.com" } });
  return { form, email };
}

it("sends a Team admin's invitation once while delivery is pending", async () => {
  let finish!: () => void;
  const pending = new Promise<void>(resolve => { finish = resolve; });
  const invited: string[] = [];
  setup(async email => {
    invited.push(email);
    await pending;
    return Response.json({ email_sent: true });
  });
  const { form, email } = await fillInvite();
  fireEvent.submit(form);
  fireEvent.submit(form);
  await act(async () => finish());
  expect(invited).toEqual(["teammate@example.com"]);
  expect(within(form).getByRole("status")).toBeTruthy();
  expect(email.value).toBe("");
});

it("shows the server's refusal and keeps the address available to correct", async () => {
  const reason = "All seats are filled. Add a seat to invite a teammate.";
  let calls = 0;
  setup(async () => calls++ === 0 ? Response.json({ email_sent: false, join_command: "brindle account org join c1" })
    : Response.json({ error: { code: "no_seats", message: reason } }, { status: 403 }));
  const { form, email } = await fillInvite();
  await act(async () => fireEvent.submit(form));
  await fillInvite();
  fireEvent.submit(form);
  expect((await within(form).findByRole("alert")).textContent).toBe(reason);
  expect(email.value).toBe("teammate@example.com");
  expect(email.disabled).toBe(false);
  expect(within(form).getByRole<HTMLInputElement>("textbox", { name: "Join command" }).value).toBe("brindle account org join c1");
});

it("shows a shareable link if the invitation was created but email failed", async () => {
  const joinUrl = "https://brindle.dev/join/example";
  setup(async () => Response.json({ email_sent: false, join_url: joinUrl }));
  const { form, email } = await fillInvite();
  fireEvent.submit(form);
  expect((await within(form).findByRole<HTMLInputElement>("textbox", { name: "Invitation link" })).value).toBe(joinUrl);
  expect(email.value).toBe("");
});
