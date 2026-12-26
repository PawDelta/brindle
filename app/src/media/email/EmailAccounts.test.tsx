import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useLayoutEffect } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import { ACCOUNTS } from "../fixtures";
import { AccountsView } from "../AccountsView";
import { EmailPane } from "./EmailAccounts";
import type { EmailAccount, EmailData } from "./types";

afterEach(cleanup);

const DATA: EmailData = {
  providers: [
    { key: "mailchimp", name: "Mailchimp", icon: "mailchimp", setupHelp: "Open your profile, then Extras, then API keys.", keyLabel: "API key", auth: "api_key", canSchedule: true, segments: true, stats: true },
    { key: "klaviyo", name: "Klaviyo", icon: "klaviyo", setupHelp: "Open Settings, then API keys.", keyLabel: "Private API key", auth: "api_key", canSchedule: false, segments: false, stats: true },
    { key: "stub", name: "Stubmail", icon: "stub", setupHelp: "Sign in with your Stubmail account.", keyLabel: "", auth: "oauth", canSchedule: true, segments: false, stats: false },
    { key: "listmonk", name: "listmonk", icon: "listmonk", setupHelp: "Create an API user.", keyLabel: "API username and token", requiresUrl: true, auth: "api_key", canSchedule: true, segments: false, stats: false },
  ],
  accounts: [],
};
const ACCOUNT: EmailAccount = {
  id: "mailchimp", provider: "mailchimp", name: "Mailchimp", icon: "mailchimp", state: "connected", live: false, audienceId: "L1", audienceName: "Readers",
  senderName: "Acme", senderEmail: "news@acme.test", replyTo: "", canSchedule: true, segments: true,
};

function open(connect = vi.fn().mockResolvedValue(ACCOUNT), account = ACCOUNT) {
  // the engine's list gains the account once the key has been taken
  const mediaEmail = vi.fn(async () => (connect.mock.calls.length ? { ...DATA, accounts: [account] } : DATA));
  const client = {
    mediaEmail, connectMediaEmail: connect,
    mediaEmailAudiences: vi.fn().mockResolvedValue({ canSegment: true, audiences: [] }),
    startMediaEmailSignIn: vi.fn().mockRejectedValue(new Error("Stubmail does not sign in this way yet.")),
  };
  render(<AccountsView accounts={ACCOUNTS} client={client as unknown as DaemonClient} />);
  return client;
}

it("lists the tools the engine offers, narrows them by search, and takes a pasted key with a line on where to find it", async () => {
  const connect = vi.fn().mockResolvedValue(ACCOUNT);
  open(connect);
  fireEvent.click(await screen.findByRole("button", { name: /Connect an email tool/ }));
  expect(screen.getAllByRole("button", { name: /Mailchimp|Klaviyo|Stubmail/ }).length).toBe(3);
  fireEvent.change(screen.getByRole("searchbox", { name: "Search email tools" }), { target: { value: "klav" } });
  expect(screen.queryByRole("button", { name: /Mailchimp/ })).toBeNull();
  fireEvent.change(screen.getByRole("searchbox", { name: "Search email tools" }), { target: { value: "" } });

  fireEvent.click(screen.getByRole("button", { name: /Mailchimp/ }));
  expect(screen.getByText(/Extras, then API keys/)).toBeTruthy();
  const key = screen.getByLabelText(/Mailchimp api key/i) as HTMLInputElement;
  expect(key.type).toBe("password");
  expect((screen.getByRole("button", { name: "Connect" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(key, { target: { value: " abc-us21 " } });
  fireEvent.click(screen.getByRole("button", { name: "Connect" }));
  await waitFor(() => expect(connect).toHaveBeenCalledWith("mailchimp", "abc-us21"));
  // once connected the key box is gone and the tool's own settings are open
  expect(await screen.findByRole("region", { name: "Mailchimp details" })).toBeTruthy();
});

it("shows a refused key as a plain sentence without the key, and a sign-in tool as a Connect button with no key box", async () => {
  const client = open(vi.fn().mockRejectedValue(new Error("Mailchimp did not accept the key. Paste it again.")));
  fireEvent.click(await screen.findByRole("button", { name: /Connect an email tool/ }));
  fireEvent.click(screen.getByRole("button", { name: /Klaviyo/ }));
  fireEvent.change(screen.getByLabelText(/Klaviyo private api key/i), { target: { value: "pk_secret_value" } });
  fireEvent.click(screen.getByRole("button", { name: "Connect" }));
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).not.toContain("pk_secret_value");

  fireEvent.click(screen.getByRole("button", { name: /Stubmail/ }));
  expect(screen.queryByLabelText(/api key/i)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Connect" }));
  await waitFor(() => expect(client.startMediaEmailSignIn).toHaveBeenCalled());
  expect((await screen.findByRole("alert")).textContent).toContain("does not sign in this way yet");
});

it("saves the sender on Enter, without leaving the field", async () => {
  let saved = ACCOUNT;
  const client = {
    mediaEmailAudiences: async () => ({ canSegment: true, audiences: [] }),
    updateMediaEmailAccount: async (_id: string, changes: Partial<EmailAccount>) => {
      saved = { ...saved, ...changes };
      return saved;
    },
  } as unknown as DaemonClient;

  function OpenAccount({ account }: { account: EmailAccount }) {
    useLayoutEffect(() => {
      // Type after the field is mounted, before passive mount effects run.
      fireEvent.change(screen.getByLabelText("Sender name"), { target: { value: "Fernhill" } });
    }, []);
    return <EmailPane client={client} data={{ ...DATA, accounts: [account] }} selected={account.id} reload={async () => true} onSelect={() => {}} />;
  }

  const view = render(null);
  await act(async () => { view.rerender(<OpenAccount account={ACCOUNT} />); });
  const name = screen.getByLabelText<HTMLInputElement>("Sender name");
  expect(name.value).toBe("Fernhill");
  await act(async () => { fireEvent.keyDown(name, { key: "Enter" }); });
  expect(saved.senderName).toBe("Fernhill");

  fireEvent.change(name, { target: { value: "Draft" } });
  view.rerender(<OpenAccount account={{ ...ACCOUNT, live: true }} />);
  expect(name.value).toBe("Draft");
  view.rerender(<OpenAccount account={saved} />);
  expect(name.value).toBe("Draft");

  fireEvent.change(name, { target: { value: "Another draft" } });
  await act(async () => { view.rerender(<OpenAccount account={{ ...saved, id: "another-account" }} />); });
  expect(screen.getByLabelText<HTMLInputElement>("Sender name").value).toBe("Fernhill");
});

/** Mailchimp connected and its sender form open; each save waits for `finish`. */
async function openSender() {
  let saved = ACCOUNT;
  const waiting: ((fails: boolean) => void)[] = [];
  const client = open() as ReturnType<typeof open> & { updateMediaEmailAccount: ReturnType<typeof vi.fn> };
  client.mediaEmail.mockImplementation(async () => ({ ...DATA, accounts: [saved] }));
  client.updateMediaEmailAccount = vi.fn((_id: string, changes: Partial<EmailAccount>) => new Promise((resolve, reject) => {
    waiting.push((fails) => {
      if (fails) return reject(new Error("The save failed."));
      saved = { ...saved, ...changes };
      resolve(saved);
    });
  }));
  fireEvent.click(await screen.findByRole("button", { name: /Connect an email tool/ }));
  fireEvent.click(screen.getByRole("button", { name: /Mailchimp/ }));
  fireEvent.change(screen.getByLabelText(/Mailchimp api key/i), { target: { value: "abc-us21" } });
  fireEvent.click(screen.getByRole("button", { name: "Connect" }));
  const name = await screen.findByLabelText<HTMLInputElement>("Sender name");
  return {
    client, name, replyTo: screen.getByLabelText<HTMLInputElement>("Reply-to address"),
    finish: (fails = false) => act(async () => { waiting.shift()!(fails); }),
    saved: () => saved, elsewhere: (changes: Partial<EmailAccount>) => { saved = { ...saved, ...changes }; },
  };
}

it("keeps what is typed in the next field while the last one saves", async () => {
  const { name, replyTo, finish } = await openSender();
  fireEvent.change(name, { target: { value: "Fernhill" } });
  fireEvent.keyDown(name, { key: "Enter" });
  fireEvent.change(replyTo, { target: { value: "hello@acme.test" } });
  await finish();
  expect([name.value, replyTo.value]).toEqual(["Fernhill", "hello@acme.test"]);
});

it("saves a name put back while the change to it was still saving", async () => {
  const { client, name, finish, saved } = await openSender();
  const before = name.value;
  fireEvent.change(name, { target: { value: "Fernhill" } });
  fireEvent.keyDown(name, { key: "Enter" });
  fireEvent.change(name, { target: { value: before } });
  fireEvent.blur(name);
  await finish();
  expect(client.updateMediaEmailAccount).toHaveBeenCalledTimes(2);
  await finish();
  expect([name.value, saved().senderName]).toEqual([before, before]);
});

it("keeps the first name typed again while two saves are still on their way", async () => {
  const { name, finish, saved } = await openSender();
  for (const value of ["Fernhill", "Oakhill"]) {
    fireEvent.change(name, { target: { value } });
    fireEvent.keyDown(name, { key: "Enter" });
  }
  fireEvent.change(name, { target: { value: "Fernhill" } });
  await finish();
  await finish();
  expect(name.value).toBe("Fernhill");
  fireEvent.blur(name);
  await finish();
  expect([name.value, saved().senderName]).toEqual(["Fernhill", "Fernhill"]);
});

it("shows a saved name changed elsewhere, though a newer save of another field failed", async () => {
  const { name, replyTo, finish, elsewhere } = await openSender();
  fireEvent.change(name, { target: { value: "Fernhill" } });
  fireEvent.keyDown(name, { key: "Enter" });
  fireEvent.change(replyTo, { target: { value: "hello@acme.test" } });
  fireEvent.keyDown(replyTo, { key: "Enter" });
  await finish();
  await finish(true);
  elsewhere({ senderName: "Renamed" });
  fireEvent.click(screen.getByRole("switch", { name: "Pause emails" }));
  await finish();
  expect([name.value, replyTo.value]).toEqual(["Renamed", "hello@acme.test"]);
});

it("shows a name changed elsewhere after one typed here was undone", async () => {
  const { name, replyTo, finish, elsewhere } = await openSender();
  const before = name.value;
  fireEvent.change(name, { target: { value: "Fernhill" } });
  fireEvent.change(name, { target: { value: before } });
  fireEvent.blur(name);
  elsewhere({ senderName: "Renamed" });
  fireEvent.click(screen.getByRole("switch", { name: "Pause emails" }));
  await finish();
  expect([name.value, replyTo.value]).toEqual(["Renamed", ""]);
});

it("connects a self-hosted tool with the installation URL and the complete credential", async () => {
  const install = "https://newsletter.example.com/listmonk";
  const credential = "brindle:test-token ";
  const account = { ...ACCOUNT, id: "listmonk-install", provider: "listmonk", name: "listmonk", icon: "listmonk" };
  open(vi.fn(async (_provider, key, baseUrl) => {
    if (baseUrl !== install || key !== credential) throw new Error("Incomplete connection details");
    return account;
  }), account);
  fireEvent.click(await screen.findByRole("button", { name: /Connect an email tool/ }));
  fireEvent.click(screen.getByRole("button", { name: /listmonk/ }));
  fireEvent.change(screen.getByLabelText(/API username and token/i), { target: { value: credential } });
  const connect = screen.getByRole("button", { name: "Connect" }) as HTMLButtonElement;
  expect(connect.disabled).toBe(true);
  fireEvent.change(screen.getByLabelText(/installation URL/i), { target: { value: install } });
  fireEvent.click(connect);
  expect(await screen.findByRole("region", { name: "listmonk details" })).toBeTruthy();
});
