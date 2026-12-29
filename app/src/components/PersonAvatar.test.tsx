import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { createAppStore } from "../store/store";
import { FakeDaemon } from "../test/fakeDaemon";
import { inTestContext } from "../test/harness";
import { PersonAvatar } from "./PersonAvatar";

it("shows a teammate's shared photo and falls back to initials for missing or broken images", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", me: { sub: "sam", photo: null }, link: "live" } });
  const client = new FakeDaemon().client();
  const photo = "data:image/png;base64,iVBORw0KGgo=";
  vi.spyOn(client, "chatPersonPhoto").mockImplementation(async (sub) => ({ photo: sub === "maya" ? photo : null }));
  await act(async () => render(inTestContext(<>
    <div data-testid="maya"><PersonAvatar name="Maya Reyes" sub="maya" quiet /></div>
    <div data-testid="jon"><PersonAvatar name="Jon Park" sub="jon" quiet /></div>
  </>, { client, store }, { daemon: true })));

  const maya = screen.getByTestId("maya");
  const image = maya.querySelector("img")!;
  expect(image.getAttribute("src")).toBe(photo);
  expect(within(screen.getByTestId("jon")).getByText("JP")).toBeTruthy();
  fireEvent.error(image);
  expect(within(maya).getByText("MR")).toBeTruthy();
  expect(maya.querySelector("img")).toBeNull();
});

it("refreshes a missing teammate photo when the chat directory is read again", async () => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", me: { sub: "sam", photo: null }, link: "live",
    conversations: [{ conv: "c_general", type: "channel", name: "general" }] } });
  const client = new FakeDaemon().client();
  const photo = "data:image/png;base64,iVBORw0KGgo=";
  let uploaded = false;
  const read = vi.spyOn(client, "chatPersonPhoto").mockImplementation(async () => ({ photo: uploaded ? photo : null }));
  await act(async () => render(inTestContext(<PersonAvatar name="Maya Reyes" sub="maya" quiet />, { client, store }, { daemon: true })));
  expect(screen.getByText("MR")).toBeTruthy();
  expect(read).toHaveBeenCalledTimes(1);

  uploaded = true;
  await act(async () => store.dispatch({ type: "chat_directory", conv: "c_general", gen: 0, swept: 0, membership: undefined,
    rows: new Map([["maya", { sub: "maya", photo: 2 }]]), memberCount: 1, memberKey: "maya" }));
  expect(document.querySelector("img")?.getAttribute("src")).toBe(photo);
  expect(read).toHaveBeenCalledTimes(2);

  await act(async () => store.dispatch({ type: "chat_directory", conv: "c_general", gen: 0, swept: 0, membership: undefined,
    rows: new Map([["maya", { sub: "maya", photo: 2 }]]), memberCount: 1, memberKey: "maya" }));
  expect(read).toHaveBeenCalledTimes(2);
});
