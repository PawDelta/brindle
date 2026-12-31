import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { setTimeFormat } from "../../lib/timeFormat";
import { FakeDaemon } from "../../test/fakeDaemon";
import { ConnectedLaunches } from "./ConnectedViews";
import { LaunchesView, type LaunchActions } from "./LaunchesPage";
import { localInput, type MovePreview } from "./made";
import { MOVE, READ_BACK, useFixtureMadeLaunches, WINTER } from "./madeFixtures";

afterEach(() => {
  cleanup();
  setTimeFormat("system");
});

async function connected() {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const client = daemon.client();
  render(<ConnectedLaunches client={client} />);
  await act(async () => {});
  return { daemon, client };
}

it("makes a launch from New launch and opens its plan", async () => {
  const { daemon } = await connected();
  fireEvent.click(screen.getByRole("button", { name: /New launch/ }));
  const form = screen.getByRole("dialog", { name: "New launch" });
  const create = within(form).getByRole("button", { name: "Create launch" }) as HTMLButtonElement;
  expect(create.disabled).toBe(true);
  fireEvent.change(within(form).getByPlaceholderText("Winter Blend"), { target: { value: "Spring Blend" } });
  // a page hold needs its page before the launch can be made
  fireEvent.click(within(form).getByRole("button", { name: "Until a page is live" }));
  expect(create.disabled).toBe(true);
  fireEvent.change(within(form).getByLabelText("Page that has to be live"), { target: { value: "fernhill.coffee/spring" } });
  await act(async () => { fireEvent.click(create); });

  expect(daemon.mediaLaunches.map((l) => [l.name, l.hold, l.pageUrl])).toEqual([["Spring Blend", "page", "fernhill.coffee/spring"]]);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByRole("heading", { level: 1 }).textContent).toContain("Spring Blend");
});

it.each(["Done", "Enter"])("keeps a launch hold incomplete until its displayed time is accepted with %s", async (method) => {
  const { daemon } = await connected();
  fireEvent.click(screen.getByRole("button", { name: /New launch/ }));
  const form = within(screen.getByRole("dialog", { name: "New launch" }));
  fireEvent.change(form.getByPlaceholderText("Winter Blend"), { target: { value: "Spring Blend" } });
  fireEvent.click(form.getByRole("button", { name: "Until a time" }));
  fireEvent.change(form.getByLabelText("Wait until date"), { target: { value: "2027-04-15" } });
  const create = form.getByRole("button", { name: "Create launch" }) as HTMLButtonElement;
  const releaseTime = form.getByRole("button", { name: "Wait until time" });
  fireEvent.click(releaseTime);
  fireEvent.click(form.getByLabelText("Wait until date"));
  expect(create.disabled).toBe(true);
  fireEvent.click(releaseTime);
  fireEvent.keyDown(form.getByRole("textbox", { name: "Type a time" }), { key: "Escape" });
  expect(create.disabled).toBe(true);
  fireEvent.click(releaseTime);
  const picker = within(form.getByRole("dialog", { name: "Wait until time" }));
  if (method === "Done") fireEvent.click(picker.getByRole("button", { name: "Done" }));
  else fireEvent.keyDown(picker.getByRole("textbox"), { key: "Enter" });
  expect(create.disabled).toBe(false);
  await act(async () => { fireEvent.click(create); });
  expect(localInput(daemon.mediaLaunches[0].holdUntil!)).toBe("2027-04-15T09:00");
});

it("moves a launch post to a new time on the same day", async () => {
  let saved = WINTER;
  function Plan() {
    const fixture = useFixtureMadeLaunches([WINTER]);
    return <LaunchesView launches={fixture.launches} actions={fixture.actions}
      onSaved={(launch) => { saved = launch; fixture.saved(launch); }} start={{ open: WINTER.id }} />;
  }
  render(<Plan />);
  const row = screen.getByRole("button", { name: /Winter Blend is here/ });
  act(() => setTimeFormat("24-hour"));
  const before = row.textContent;
  act(() => setTimeFormat("12-hour"));
  expect(row.textContent).not.toBe(before);   // an open plan follows the time format
  fireEvent.click(row);
  fireEvent.click(screen.getByRole("button", { name: "Move to time" }));
  const time = within(screen.getByRole("dialog", { name: "Move to time" })).getByRole("textbox");
  fireEvent.change(time, { target: { value: "14:37" } });
  fireEvent.keyDown(time, { key: "Enter" });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Move" })); });
  expect(localInput(saved.posts.find((post) => post.id === "day")!.at)).toBe("2026-12-17T14:37");
});

it("reads a sentence back before making anything, and makes it only on Start the launch", async () => {
  const { daemon } = await connected();
  daemon.mediaTell = (sentence) => ({ ...READ_BACK, sentence });
  fireEvent.change(screen.getByRole("textbox", { name: "Tell Encore" }), { target: { value: "Winter Blend is out Thursday 9am." } });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Tell Encore" })); });

  const read = screen.getByRole("region", { name: "What Encore understood" });
  expect(read.textContent).toContain("Winter Blend");
  expect(daemon.mediaLaunches).toEqual([]);
  await act(async () => { fireEvent.click(within(read).getByRole("button", { name: "Start the launch" })); });
  expect(daemon.mediaLaunches.map((l) => l.name)).toEqual(["Winter Blend"]);

  // a sentence Media can't read says so and makes nothing
  daemon.mediaTell = undefined;
  fireEvent.click(screen.getByRole("button", { name: /Launches/ }));
  fireEvent.change(screen.getByRole("textbox", { name: "Tell Encore" }), { target: { value: "hmm" } });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Tell Encore" })); });
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(daemon.mediaLaunches).toHaveLength(1);
});

it("keeps one launch creation in flight when leaving the form", async () => {
  const { client, daemon } = await connected();
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  const create = client.createMediaLaunch.bind(client);
  vi.spyOn(client, "createMediaLaunch").mockImplementation(async (fields) => { await held; return create(fields); });
  const start = () => {
    fireEvent.click(screen.getByRole("button", { name: /New launch/ }));
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByPlaceholderText("Winter Blend"), { target: { value: "Spring Blend" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create launch" }));
    return dialog;
  };
  const dialog = start();
  fireEvent.keyDown(within(dialog).getByPlaceholderText("Winter Blend"), { key: "Escape" });
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  if (!screen.queryByRole("dialog")) start();
  await act(async () => release());
  expect(daemon.mediaLaunches.map((launch) => launch.name)).toEqual(["Spring Blend"]);
});

function Demo({ preview }: { preview: LaunchActions["preview"] }) {
  const fixture = useFixtureMadeLaunches([WINTER]);
  return <LaunchesView launches={fixture.launches} actions={{ ...fixture.actions, preview }} onSaved={fixture.saved} start={{ open: WINTER.id, dialog: { kind: "edit" } }} />;
}

it("shows what moving the day would move for the day still in the field, not an earlier answer", async () => {
  const answers: Record<string, (p: MovePreview) => void> = {};
  render(<Demo preview={(_, launchAt) => new Promise((resolve) => { answers[launchAt] = resolve; })} />);
  const day = within(screen.getByRole("dialog")).getByLabelText("Launch day");
  const friday = localInput(MOVE.to).slice(0, 10);
  fireEvent.change(day, { target: { value: localInput(new Date(new Date(MOVE.to).getTime() + 86_400_000).toISOString()).slice(0, 10) } });
  fireEvent.change(day, { target: { value: friday } });
  const [first, second] = Object.keys(answers);
  await act(async () => { answers[second]({ ...MOVE, posts: 4 }); });
  await act(async () => { answers[first]({ ...MOVE, posts: 9 }); });
  const summary = document.querySelector("[data-move-preview]")!;
  expect(summary.textContent).toContain("4 unsent posts");
  expect(summary.textContent).toContain(MOVE.flagged[0].line);
  const save = within(screen.getByRole("dialog")).getByRole("button", { name: "Save" }) as HTMLButtonElement;
  fireEvent.click(screen.getByRole("button", { name: "Launch time" }));
  const time = within(screen.getByRole("dialog", { name: "Launch time" })).getByRole("textbox");
  fireEvent.change(time, { target: { value: "21:05" } });
  fireEvent.keyDown(time, { key: "Enter" });
  expect(localInput(Object.keys(answers).at(-1)!)).toBe(`${friday}T21:05`);
  expect(document.querySelector("[data-move-preview]")).toBeNull();
  expect(save.disabled).toBe(true);
  await act(async () => { Object.values(answers).at(-1)!({ ...MOVE, posts: 2 }); });
  expect(save.disabled).toBe(false);
});
