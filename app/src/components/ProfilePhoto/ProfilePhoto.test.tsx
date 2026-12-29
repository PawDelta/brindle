import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../../App";
import { ONBOARDED_KEY } from "../../api/providers";
import { MEDIA_KEY } from "../../media/enabled";
import type { ChatStateDTO } from "../../store/chat";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";
import { connectDaemon, inTestContext, renderApp } from "../../test/harness";
import { cropRect } from "./crop";
import { loadPhoto, renderPhoto, type Picked } from "./image";
import { ProfilePhotoSheet } from "./ProfilePhotoSheet";
import { ProfileAvatar } from "./ProfileAvatar";

vi.mock("../PtyTerminal", () => import("../../test/panes"));
// jsdom decodes and draws no pictures: the file is "read" as 800x400 and the crop "drawn" as a fixed JPEG.
const SAVED = "data:image/jpeg;base64,/9j/AAAA";
vi.mock("./image", async (original) => ({
  ...(await original<typeof import("./image")>()),
  loadPhoto: vi.fn(async () => ({ src: "data:image/png;base64,iVBORw0KGgo=", image: {}, width: 800, height: 400 })),
  renderPhoto: vi.fn(() => SAVED),
}));

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(ONBOARDED_KEY, "1");
  localStorage.setItem(MEDIA_KEY, "1");
  vi.mocked(loadPhoto).mockClear();
  vi.mocked(renderPhoto).mockClear();
});
afterEach(cleanup);

const png = (name = "me.png", type = "image/png") => new File([new Uint8Array([137, 80, 78, 71])], name, { type });

describe("the profile photo", () => {
  it("is chosen, cropped and saved from Dev's avatar, then shown in both sidebars, and removed from Media's", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root] });
    daemon.mediaOn = true;
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new" }} />);
    const dev = await screen.findByRole("complementary", { name: "Sidebar" });
    expect(dev.querySelector("[data-avatar=photo]")).toBeNull();

    // choose: a file that is no image is refused and nothing can be saved; one dropped on the sheet opens the editor
    fireEvent.click(await within(dev).findByRole("button", { name: "Profile photo" }));
    const sheet = await screen.findByRole("dialog", { name: "Profile photo" });
    fireEvent.change(within(sheet).getByLabelText("Choose image"), { target: { files: [png("notes.txt", "text/plain")] } });
    expect(await within(sheet).findByRole("alert")).toBeTruthy();
    expect(loadPhoto).not.toHaveBeenCalled();
    expect(within(sheet).getByRole("button", { name: "Save" }).hasAttribute("disabled")).toBe(true);
    fireEvent.drop(within(sheet).getByTestId("photo-crop"), { dataTransfer: { files: [png()] } });
    const zoom = await within(sheet).findByRole("slider", { name: "Zoom" });
    expect(within(sheet).queryByRole("alert")).toBeNull();

    // crop: zoomed to 2x and dragged 60px right, the window shows the 200px square that far left of the middle
    fireEvent.change(zoom, { target: { value: "2" } });
    const crop = within(sheet).getByTestId("photo-crop");
    fireEvent.pointerDown(crop, { pointerId: 1, clientX: 100, clientY: 100 });
    fireEvent.pointerMove(crop, { pointerId: 1, clientX: 160, clientY: 100 });
    fireEvent.pointerUp(crop, { pointerId: 1 });
    fireEvent.click(within(sheet).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(daemon.savedPhotos).toEqual([SAVED]));
    expect(vi.mocked(renderPhoto).mock.calls[0][1]).toEqual({ x: 250, y: 100, size: 200 });

    // saved: the sheet closes and Dev's avatar is the photo
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Profile photo" })).toBeNull());
    expect(dev.querySelector<HTMLImageElement>("[data-avatar=photo]")?.src).toBe(SAVED);

    // the same photo is Media's avatar, and Remove from there puts the initials back
    fireEvent.click(within(dev).getByTestId("product-switch"));
    fireEvent.click(within(dev).getByTestId("product-encore"));
    const media = await screen.findByRole("complementary", { name: "Media sidebar" });
    expect(within(media).getByTestId("media-profile").querySelector<HTMLImageElement>("[data-avatar=photo]")?.src).toBe(SAVED);
    fireEvent.click(within(media).getByRole("button", { name: "Profile photo" }));
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Profile photo" })).toBeNull());
    expect(daemon.data.profilePhoto).toBeNull();
    expect(media.querySelector("[data-avatar=photo]")).toBeNull();
    expect(media.querySelector("[data-avatar=person]")).toBeTruthy();
  });

  it("opens from the Profile photo row in Settings", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], profilePhoto: SAVED });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "settings", tab: "account" }} />);
    const row = await screen.findByTestId("profile-photo-row");
    await waitFor(() => expect(row.querySelector("[data-avatar=photo]")).toBeTruthy());
    fireEvent.click(within(row).getByRole("button", { name: "Change" }));
    expect(await screen.findByRole("dialog", { name: "Profile photo" })).toBeTruthy();
  });
});

it("keeps a crop through a reconnect and discards it and any pending read across account changes in both entry points", async () => {
  for (const entry of ["sidebar", "settings"] as const) {
    const account = { on: true, link: "live" as const, org: "org_a", me: { sub: "sam", photo: null } };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], profilePhoto: SAVED,
      chat: { state: account, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
    const { client, store, sync } = connectDaemon(daemon);
    store.dispatch({ type: "chat_state", state: account });
    const app = renderApp(<App store={store} client={client} refresh={sync.refresh}
      initialRoute={entry === "settings" ? { screen: "settings", tab: "account" } : { screen: "new" }} />);
    const trigger = entry === "settings"
      ? within(await screen.findByTestId("profile-photo-row")).getByRole("button", { name: "Change" })
      : await screen.findByTestId("profile-photo-button");
    fireEvent.click(trigger);
    const sheet = within(await screen.findByRole("dialog", { name: "Profile photo" }));
    const pick = () => fireEvent.change(sheet.getByLabelText("Choose image"), { target: { files: [png()] } });
    const save = () => sheet.getByRole("button", { name: "Save" });
    const switchTo = (state: ChatStateDTO) => store.dispatch({ type: "chat_state", state });
    pick();
    await sheet.findByRole("slider", { name: "Zoom" });
    await act(async () => switchTo({ ...account, link: "connecting" }));
    await act(async () => switchTo(account));
    expect(sheet.getByRole("slider", { name: "Zoom" })).toBeTruthy();

    for (const [changed, reset] of [
      [{ ...account, org: "org_b" }, false],
      [{ ...account, org: "org_b", me: { sub: "lei", photo: null } }, false],
      [{ ...account, org: "org_b", me: { sub: "lei", photo: null } }, true],
    ] as const) {
      let finishRead!: (p: Picked) => void;
      vi.mocked(loadPhoto).mockImplementationOnce(() => new Promise((resolve) => { finishRead = resolve; }));
      pick();
      await act(async () => {
        if (reset) switchTo({ ...changed, on: false });
        switchTo(changed);
      });
      expect(sheet.queryByRole("slider", { name: "Zoom" })).toBeNull();
      expect(save().hasAttribute("disabled")).toBe(true);
      await act(async () => finishRead({ src: "data:image/png;base64,STALE", image: {} as CanvasImageSource, width: 800, height: 400 }));
      expect(sheet.queryByRole("slider", { name: "Zoom" })).toBeNull();
      expect(save().hasAttribute("disabled")).toBe(true);
      fireEvent.click(save());
      expect(daemon.savedPhotos).toEqual([]);
      pick();
      await sheet.findByRole("slider", { name: "Zoom" });
    }
    fireEvent.click(save());
    await waitFor(() => expect(daemon.savedPhotos).toEqual([SAVED]));
    app.unmount();
  }
});

it("lets an existing local photo be shared explicitly and shows when delivery is pending", async () => {
  const daemon = new FakeDaemon({ profilePhoto: SAVED });
  const { client, store } = connectDaemon(daemon);
  const read = client.profilePhoto.bind(client);
  let finishAccountRead!: (value: { photo: string | null }) => void;
  vi.spyOn(client, "profilePhoto").mockImplementation((account) => account
    ? new Promise((resolve) => { finishAccountRead = resolve; })
    : read());
  const save = client.saveProfilePhoto.bind(client);
  vi.spyOn(client, "saveProfilePhoto").mockImplementation(async (image, account) => ({
    ...await save(image, account), team_pending: true,
  }));
  store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", me: { sub: "sam", photo: null } } });
  render(inTestContext(<ProfilePhotoSheet client={client} onClose={cleanup} />, { client, store }, { daemon: true }));
  const sheet = await screen.findByRole("dialog", { name: "Profile photo" });
  await waitFor(() => expect(finishAccountRead).toBeTypeOf("function"));
  expect(within(sheet).getByRole("button", { name: "Save" }).hasAttribute("disabled")).toBe(true);
  expect(within(sheet).getByTestId("photo-crop").querySelector("img")).toBeNull();
  await act(async () => finishAccountRead({ photo: null }));
  await waitFor(() => expect(within(sheet).getByRole("button", { name: "Save" }).hasAttribute("disabled")).toBe(false));
  expect(within(sheet).getByTestId("photo-crop").querySelector("img")?.src).toBe(SAVED);
  expect(within(sheet).getByText("Your team sees this in Team chat, the Inbox and plans.")).toBeTruthy();
  expect(daemon.savedPhotos).toEqual([]);

  fireEvent.click(within(sheet).getByRole("button", { name: "Save" }));
  expect((await within(sheet).findByRole("status")).textContent).toContain("Waiting to sync your new photo with your account.");
  expect(daemon.savedPhotos).toEqual([SAVED]);
  expect(within(sheet).getByTestId("photo-crop").querySelector("img")?.src).toBe(SAVED);

  vi.spyOn(client, "removeProfilePhoto").mockResolvedValue({ photo: null, team_pending: true });
  await act(async () => fireEvent.click(within(sheet).getByRole("button", { name: "Remove" })));
  expect(within(sheet).getByRole("button", { name: "Save" }).hasAttribute("disabled")).toBe(true);
  expect(within(sheet).getByTestId("photo-crop").querySelector("img")).toBeNull();
});

it("shows the Team account photo only while Team chat is served", async () => {
  const daemon = new FakeDaemon({ profilePhoto: SAVED });
  const { client, store } = connectDaemon(daemon);
  const teamPhoto = "data:image/png;base64,TEAM";
  vi.spyOn(client, "profilePhoto").mockImplementation(async (account) => ({ photo: account ? teamPhoto : SAVED }));
  store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", me: { sub: "sam", photo: 4 }, link: "live" } });
  render(inTestContext(<ProfileAvatar size={24} fallback={<span>SM</span>} />, { client, store }, { daemon: true }));
  await waitFor(() => expect(document.querySelector("img")?.getAttribute("src")).toBe(teamPhoto));

  await act(async () => store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", me: { sub: "sam", photo: 4 }, link: "unavailable" } }));
  await waitFor(() => expect(document.querySelector("img")?.getAttribute("src")).toBe(SAVED));

  await act(async () => store.dispatch({ type: "chat_state", state: { on: false, org: "org_a", me: { sub: "sam", photo: null }, link: "offline" } }));
  await waitFor(() => expect(document.querySelector("img")?.getAttribute("src")).toBe(SAVED));
});

it("does not offer the local photo when a refreshed account read fails", async () => {
  const daemon = new FakeDaemon({ profilePhoto: SAVED });
  const { client, store } = connectDaemon(daemon);
  let accountReads = 0;
  let failNextAccountRead = false;
  vi.spyOn(client, "profilePhoto").mockImplementation(async (account) => {
    if (!account) return { photo: SAVED };
    accountReads += 1;
    if (failNextAccountRead) {
      failNextAccountRead = false;
      throw new Error("offline");
    }
    return { photo: null };
  });
  store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", me: { sub: "sam", photo: null }, link: "live",
    conversations: [{ conv: "c_general", type: "channel", name: "general" }] } });
  render(inTestContext(<ProfilePhotoSheet client={client} onClose={cleanup} />, { client, store }, { daemon: true }));
  const sheet = await screen.findByRole("dialog", { name: "Profile photo" });
  await waitFor(() => expect(within(sheet).getByRole("button", { name: "Save" }).hasAttribute("disabled")).toBe(false));

  failNextAccountRead = true;
  await act(async () => store.dispatch({ type: "chat_directory", conv: "c_general", gen: 0, swept: 0, membership: undefined,
    rows: new Map([["maya", { sub: "maya", photo: 1 }]]), memberCount: 1, memberKey: "maya" }));
  await waitFor(() => expect(accountReads).toBeGreaterThan(1));
  expect(within(sheet).getByRole("button", { name: "Save" }).hasAttribute("disabled")).toBe(true);
  expect(within(sheet).getByTestId("photo-crop").querySelector("img")).toBeNull();
});

it("keeps the file chosen last when an earlier one is still being read, and can't be saved meanwhile", async () => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root] });
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "settings", tab: "account" }} />);
  fireEvent.click(within(await screen.findByTestId("profile-photo-row")).getByRole("button", { name: "Change" }));
  const sheet = await screen.findByRole("dialog", { name: "Profile photo" });
  const picked = (src: string): Picked => ({ src, image: {} as CanvasImageSource, width: 800, height: 400 });
  let finishFirst!: (p: Picked) => void;
  vi.mocked(loadPhoto).mockImplementationOnce(() => new Promise((resolve) => (finishFirst = resolve)));
  vi.mocked(loadPhoto).mockImplementationOnce(async () => picked("data:image/png;base64,SECOND"));
  const input = within(sheet).getByLabelText("Choose image");
  fireEvent.change(input, { target: { files: [png("first.png")] } });
  fireEvent.change(input, { target: { files: [png("second.png")] } });
  const shown = () => sheet.querySelector<HTMLImageElement>("[data-testid=photo-crop] img")?.getAttribute("src");
  await waitFor(() => expect(shown()).toBe("data:image/png;base64,SECOND"));
  await act(async () => finishFirst(picked("data:image/png;base64,FIRST")));
  expect(shown()).toBe("data:image/png;base64,SECOND");

  // a file still being read can't be saved over the crop that was on screen
  let finishThird!: (p: Picked) => void;
  vi.mocked(loadPhoto).mockImplementationOnce(() => new Promise((resolve) => (finishThird = resolve)));
  fireEvent.change(input, { target: { files: [png("third.png")] } });
  expect(within(sheet).getByRole("button", { name: "Save" }).hasAttribute("disabled")).toBe(true);
  await act(async () => finishThird(picked("data:image/png;base64,THIRD")));
  expect(within(sheet).getByRole("button", { name: "Save" }).hasAttribute("disabled")).toBe(false);
});

it("sends one change at a time: Save pressed again, or Remove, while a Save is out does nothing", async () => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], profilePhoto: SAVED });
  daemon.holdPhoto = true;
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "settings", tab: "account" }} />);
  fireEvent.click(within(await screen.findByTestId("profile-photo-row")).getByRole("button", { name: "Change" }));
  const sheet = await screen.findByRole("dialog", { name: "Profile photo" });
  fireEvent.change(within(sheet).getByLabelText("Choose image"), { target: { files: [png()] } });
  await within(sheet).findByRole("slider", { name: "Zoom" });
  fireEvent.click(within(sheet).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(daemon.photoWrites).toEqual(["PUT"]));
  fireEvent.click(within(sheet).getByRole("button", { name: "Save" }));
  fireEvent.click(within(sheet).getByRole("button", { name: "Remove" }));
  expect(daemon.photoWrites).toEqual(["PUT"]);
  await act(async () => daemon.releasePhoto());
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Profile photo" })).toBeNull());
  expect(daemon.photoWrites).toEqual(["PUT"]);
  expect(daemon.data.profilePhoto).toBe(SAVED);
});

describe("cropRect", () => {
  // the 240px window covers the picture's short side at zoom 1; zoom and pan move what it shows, never past an edge
  it.each([
    ["centred, no zoom", { zoom: 1, x: 0, y: 0 }, { x: 200, y: 0, size: 400 }],
    ["dragged past the edge", { zoom: 1, x: 500, y: 500 }, { x: 0, y: 0, size: 400 }],
  ])("%s", (_, framing, crop) => {
    expect(cropRect({ width: 800, height: 400 }, framing)).toEqual(crop);
  });
});
