import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { MediaAnalyticsDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { InsightsArea } from "./InsightsArea";
import { groupKey } from "./analyticsData";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function open(daemon: FakeDaemon, onWentOut: () => void = () => {}) {
  daemon.mediaOn = true;
  render(<InsightsArea client={daemon.client() as DaemonClient} onWentOut={onWentOut} />);
  await act(async () => {});
}

it("asks for the range in this machine's time zone", async () => {
  vi.stubEnv("TZ", "America/Los_Angeles");
  const daemon = new FakeDaemon();
  const client = daemon.client() as DaemonClient;
  const asked = vi.spyOn(client, "mediaAnalytics");
  render(<InsightsArea client={client} />);
  await act(async () => {});
  vi.unstubAllEnvs();

  expect(asked.mock.calls[0][0].timeZone).toBe("America/Los_Angeles");
});

it("opens the sent list from the header", async () => {
  const daemon = new FakeDaemon();
  const onWentOut = vi.fn();
  await open(daemon, onWentOut);

  fireEvent.click(screen.getByRole("button", { name: "Everything that went out" }));

  expect(onWentOut).toHaveBeenCalledOnce();
});

it("shows the current posts below the pinned period comparison and can group them by network", async () => {
  const daemon = new FakeDaemon();
  await open(daemon);

  const table = screen.getByRole<HTMLTableElement>("table");
  const current = daemon.mediaAnalytics.posts.filter((post) => post.period === "this");
  const previous = daemon.mediaAnalytics.posts.filter((post) => post.period === "before");
  expect(screen.getAllByRole("table")).toHaveLength(1);
  expect(table.tHead?.rows[1].cells[0].textContent).toContain(String(current.length));
  expect(table.tHead?.rows[2].cells[0].textContent).toContain(String(previous.length));
  expect(within(table).queryByRole("columnheader", { name: "Posts" })).toBeNull();
  expect(table.tBodies[0].rows.length).toBeLessThan(current.length);
  fireEvent.click(screen.getByRole("button", { name: `Show all ${current.length} posts` }));
  expect(table.tBodies[0].rows).toHaveLength(current.length);

  fireEvent.click(within(screen.getByRole("group", { name: "Rows by" })).getByRole("button", { name: "Network" }));
  expect(Array.from(table.tBodies[0].rows, (row) => row.cells[0].textContent).sort()).toEqual(["Bluesky", "LinkedIn", "X"]);
});

it("sorts the table when a column header is pressed", async () => {
  const daemon = new FakeDaemon();
  await open(daemon);

  const table = screen.getByRole<HTMLTableElement>("table");
  const header = within(table).getByRole("button", { name: "Impressions" });
  fireEvent.click(header);
  const cell = () => table.tBodies[0].rows[0].cells[1].textContent;
  const impressions = daemon.mediaAnalytics.posts.flatMap((post) =>
    post.period === "this" && post.impressions !== null ? [post.impressions] : [],
  );
  expect(cell()).toBe(Math.max(...impressions).toLocaleString());
  fireEvent.click(header);
  expect(header.parentElement!.getAttribute("aria-sort")).toBe("ascending");
  expect(cell()).toBe(Math.min(...impressions).toLocaleString());
});

it("says so when there are not enough posts to compare", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaAnalytics = { ...daemon.mediaAnalytics, posts: [], takeaways: [] };
  await open(daemon);

  const findings = screen.getByRole("heading", { name: /What the data shows/ }).parentElement!;
  expect(within(findings).queryAllByRole("listitem")).toHaveLength(0);
});

it("replaces the daily impression bars with the selected metric", async () => {
  const daemon = new FakeDaemon();
  const { end } = daemon.mediaAnalytics;
  daemon.mediaAnalytics.posts = [{
    id: "sample", sentAt: `${end}T12:00:00`, period: "this", platform: "x", title: "Sample", format: "text", url: null,
    impressions: 264, likes: 17, reposts: null, replies: null, clicks: null,
  }];
  await open(daemon);

  const impressions = screen.getByRole("img", { name: "Daily impressions" });
  expect(within(impressions).getByTitle(/ · 264$/)).toBeTruthy();
  fireEvent.click(within(screen.getByRole("group", { name: "Chart metric" })).getByRole("button", { name: "Likes" }));
  const likes = screen.getByRole("img", { name: "Daily likes" });
  expect(within(likes).getByTitle(/ · 17$/)).toBeTruthy();
  expect(within(likes).queryByTitle(/ · 264$/)).toBeNull();
});

it("shows a rounded-zero engagement change without a direction", async () => {
  const daemon = new FakeDaemon();
  const { end, priorEnd } = daemon.mediaAnalytics;
  const post = {
    platform: "x", title: "Sample", format: "text", url: null,
    impressions: 10000, likes: 101, reposts: 0, replies: 0, clicks: null,
  };
  daemon.mediaAnalytics.posts = [
    { ...post, id: "now", sentAt: `${end}T12:00:00`, period: "this" },
    { ...post, id: "before", sentAt: `${priorEnd}T12:00:00`, period: "before", likes: 102 },
  ];
  await open(daemon);

  const change = screen.getByRole<HTMLTableElement>("table").tHead!.rows[3].cells;
  expect(change[change.length - 1].textContent).toBe("no change");
});

it("does not show the previous range while a newer selection is pending", async () => {
  const daemon = new FakeDaemon();
  const client = daemon.client() as DaemonClient;
  let resolveFirst!: (data: MediaAnalyticsDTO) => void;
  let resolveSecond!: (data: MediaAnalyticsDTO) => void;
  const first = new Promise<MediaAnalyticsDTO>((resolve) => { resolveFirst = resolve; });
  const second = new Promise<MediaAnalyticsDTO>((resolve) => { resolveSecond = resolve; });
  vi.spyOn(client, "mediaAnalytics")
    .mockResolvedValueOnce(daemon.mediaAnalytics).mockReturnValueOnce(first).mockReturnValueOnce(second);
  render(<InsightsArea client={client} />);
  await act(async () => {});

  fireEvent.click(screen.getByRole("button", { name: "7 days" }));
  fireEvent.click(screen.getByRole("button", { name: "90 days" }));
  expect(screen.queryByRole("table")).toBeNull();
  fireEvent.click(screen.getByText("Export", { selector: "summary" }));
  expect(screen.queryByRole("button", { name: "Download Posts CSV" })).toBeNull();
  await act(async () => { resolveFirst(daemon.mediaAnalytics); });
  expect(screen.queryByRole("table")).toBeNull();
  await act(async () => { resolveSecond({ ...daemon.mediaAnalytics, posts: [], takeaways: [] }); });
  expect(screen.getByRole<HTMLTableElement>("table").tBodies[0].rows).toHaveLength(0);
});

it("downloads current posts for the selected network from the Export menu", async () => {
  const daemon = new FakeDaemon();
  const post = { ...daemon.mediaAnalytics.posts[0], title: "Café tasting…", platform: "x" };
  daemon.mediaAnalytics.posts = [
    post,
    { ...post, id: "other", platform: "linkedin", title: "Another network" },
    { ...post, id: "before", period: "before", title: "Previous period" },
  ];
  const createObjectURL = vi.fn((_blob: Blob) => "blob:analytics");
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = createObjectURL;
    static revokeObjectURL = vi.fn();
  });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  await open(daemon);
  fireEvent.click(within(screen.getByRole("group", { name: "Network" })).getByRole("button", { name: "X" }));
  await act(async () => {});
  fireEvent.click(screen.getByText("Export", { selector: "summary" }));
  fireEvent.click(screen.getByRole("button", { name: "Download Posts CSV" }));

  const blob = createObjectURL.mock.calls[0][0];
  const bytes = await new Promise<ArrayBuffer>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(blob);
  });
  const csv = new TextDecoder("utf-8", { ignoreBOM: true }).decode(bytes);
  const [header, row, end] = csv.split("\r\n");
  expect(header).toBe("\uFEFFDate,Network,Post,Format,Impressions,Likes,Reposts,Replies,Clicks,Engagement,Link");
  expect(row).toContain(",X,Café tasting…,");
  expect(end).toBe("");
});

it("offers a connected network with no posts in the range", async () => {
  const daemon = new FakeDaemon();
  const client = daemon.client() as DaemonClient;
  const post = daemon.mediaAnalytics.posts[0];
  vi.spyOn(client, "mediaAnalytics").mockResolvedValue({ ...daemon.mediaAnalytics, posts: [{ ...post, platform: "x" }] });
  vi.spyOn(client, "mediaAccounts").mockResolvedValue({ accounts: [{ platform: "instagram" }] } as Awaited<ReturnType<DaemonClient["mediaAccounts"]>>);
  render(<InsightsArea client={client} />);
  await act(async () => {});

  const networks = within(screen.getByRole("group", { name: "Network" }));
  expect(networks.getByRole("button", { name: "Instagram" })).toBeTruthy();
  fireEvent.click(networks.getByRole("button", { name: "X" }));
  await act(async () => {});
  expect(networks.getByRole<HTMLButtonElement>("button", { name: "Instagram" }).disabled).toBe(false);
});

it("groups a post by the engine's clock, whatever zone this machine is in", () => {
  const post = { sentAt: "2026-12-14T09:00:00+14:00" } as MediaAnalyticsDTO["posts"][number];
  expect([groupKey(post, "weekday"), groupKey(post, "time of day")]).toEqual(["Mon", "Morning"]);
});

it("keeps a disconnected account's network offered after filtering to another", async () => {
  const daemon = new FakeDaemon();
  const client = daemon.client() as DaemonClient;
  const post = daemon.mediaAnalytics.posts[0];
  vi.spyOn(client, "mediaAccounts").mockResolvedValue({ accounts: [] });
  vi.spyOn(client, "mediaAnalytics")
    .mockResolvedValueOnce({ ...daemon.mediaAnalytics, posts: [{ ...post, platform: "instagram" }] })
    .mockResolvedValue({ ...daemon.mediaAnalytics, posts: [] });
  render(<InsightsArea client={client} />);
  await act(async () => {});

  const networks = within(screen.getByRole("group", { name: "Network" }));
  fireEvent.click(networks.getByRole("button", { name: "X" }));
  await act(async () => {});
  expect(networks.getByRole("button", { name: "Instagram" })).toBeTruthy();
});

it("keeps the range and network controls when a filtered query fails", async () => {
  const daemon = new FakeDaemon();
  const client = daemon.client() as DaemonClient;
  vi.spyOn(client, "mediaAnalytics")
    .mockResolvedValueOnce(daemon.mediaAnalytics)
    .mockRejectedValueOnce(new Error("too much"))
    .mockResolvedValue(daemon.mediaAnalytics);
  render(<InsightsArea client={client} />);
  await act(async () => {});

  fireEvent.click(screen.getByRole("button", { name: "90 days" }));
  await act(async () => {});
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.queryByText("Export", { selector: "summary" })).toBeNull();
  expect(screen.queryByRole("table")).toBeNull();
  expect(screen.getByRole("group", { name: "Network" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "30 days" }));
  await act(async () => {});
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByRole("table")).toBeTruthy();
  expect(screen.getByText("Export", { selector: "summary" })).toBeTruthy();
});

it("keeps a post on its written day when this machine's clocks skip it", () => {
  vi.stubEnv("TZ", "Pacific/Apia");     // went from 29 to 31 December 2011
  const post = { sentAt: "2011-12-30T09:00:00+00:00" } as MediaAnalyticsDTO["posts"][number];
  expect([groupKey(post, "weekday"), groupKey(post, "time of day")]).toEqual(["Fri", "Morning"]);
  vi.unstubAllEnvs();
});
