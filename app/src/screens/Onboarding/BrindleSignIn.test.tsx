import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestStore, renderApp } from "../../test/harness";
import { standInViews } from "../../test/panes";
import { BrindleSignIn } from "./Onboarding";

afterEach(cleanup);

it("switches to a different account while browser sign-in is pending", async () => {
  const daemon = new FakeDaemon({ account: { signed_in: false } });
  daemon.deferLogin = true;
  const { client, store } = connectDaemon(daemon);
  const openUrl = vi.fn(async () => {});
  const signedIn = vi.fn();
  let clipboard = "";
  renderApp(inTestStore(<BrindleSignIn client={client} openUrl={openUrl} onSignedIn={signedIn} />, store), {
    ...standInViews, copy: async (text) => { clipboard = text; },
  });

  fireEvent.click(screen.getByRole("button", { name: /sign in with your browser/i }));
  await waitFor(() => expect(openUrl).toHaveBeenCalledTimes(1));
  daemon.data.loginUrl = "https://example.org/fresh";
  fireEvent.click(screen.getByRole("button", { name: /different account/i }));
  expect(screen.queryByRole("textbox")).toBeNull();
  const input = await screen.findByDisplayValue(daemon.data.loginUrl);
  expect(store.getState().recent.some((event) => event.kind === "job.failed")).toBe(true);
  expect(openUrl).toHaveBeenCalledTimes(1);
  fireEvent.focus(input);
  expect((input as HTMLInputElement).selectionEnd).toBe(daemon.data.loginUrl.length);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: /copy link/i })));
  expect(clipboard).toBe(daemon.data.loginUrl);
  daemon.completeLogin();
  await waitFor(() => expect(signedIn).toHaveBeenCalledOnce());
  expect(screen.queryByRole("textbox")).toBeNull();
});

it("keeps the different account link when an earlier login request fails late", async () => {
  const daemon = new FakeDaemon({ account: { signed_in: false } });
  daemon.deferLogin = true;
  const { client, store } = connectDaemon(daemon);
  let fail!: () => void;
  vi.spyOn(client, "accountLogin").mockImplementationOnce(() => new Promise((_, reject) => {
    fail = () => reject(new Error("superseded"));
  }));
  render(inTestStore(<BrindleSignIn client={client} openUrl={vi.fn()} onSignedIn={vi.fn()} />, store));
  const switchAccount = () => fireEvent.click(screen.getByRole("button", { name: /different account/i }));
  switchAccount();
  switchAccount();
  await screen.findByDisplayValue(daemon.data.loginUrl);
  await act(async () => fail());
  expect(screen.getByDisplayValue(daemon.data.loginUrl)).toBeTruthy();
});
