/* The journeys of e2e/agents-journeys.e2e.ts, in jsdom: the same steps over
   the same replaying daemon, so their logic is proven without a browser. */

import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, onTestFinished, test, vi } from "vitest";
import App from "../App";
import { markOnboarded } from "../api/providers";
import { JOURNEY_NOW, JOURNEY_SESSION, journeyData, startJourney } from "../../shots/journeys";
import { JOURNEYS, type Journey, type Page } from "../../shots/journeySteps";
import type { Route } from "../routes";
import { FakeDaemon } from "./fakeDaemon";
import { connectDaemon, renderApp } from "./harness";

vi.mock("../components/PtyTerminal", () => import("./panes"));

const OPEN: Record<Journey["open"], Route> = { agents: { screen: "agents" }, inbox: { screen: "inbox" }, session: JOURNEY_SESSION };

beforeEach(() => {
  // The recordings' clock: their quota resets are still ahead.
  vi.useFakeTimers({ toFake: ["Date"], now: JOURNEY_NOW });
  markOnboarded();
  sessionStorage.clear();
});

/* The app as preview.tsx opens it for a journey. */
async function open(journey: Journey) {
  const daemon = new FakeDaemon(journeyData());
  const restore = await startJourney(daemon, journey);
  const { store, sync, client } = connectDaemon(daemon);
  const view = renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={OPEN[journey.open]} />);
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    view.unmount();
    sync.stop();
    restore();
  };
  // A journey that fails leaves no page behind for the next one to read.
  onTestFinished(close);
  return { daemon, close };
}

const found = (css: string) => Array.from(document.querySelectorAll<HTMLElement>(css));

/* The one element `css` names, once it is there. */
const one = (css: string) => waitFor(() => {
  const all = found(css);
  expect(all, css).toHaveLength(1);
  return all[0];
});

const holds = (css: string, got: string | null | undefined, value: string | RegExp, contains: boolean) => {
  if (value instanceof RegExp) expect(got, css).toMatch(value);
  else if (contains) expect(got, css).toContain(value);
  else expect(got, css).toBe(value);
};

test.each(JOURNEYS)("$name", async (journey) => {
  let app = await open(journey);
  const click = async (element: HTMLElement) => act(async () => void fireEvent.click(element));
  // As a person types: the field takes focus, leaving whichever had it.
  const type = async (css: string, next: (held: string) => string) => {
    const field = (await one(css)) as HTMLInputElement;
    await act(async () => {
      field.focus();
      fireEvent.change(field, { target: { value: next(field.value) } });
    });
  };
  const button = async (name: string, inside?: string) => (inside ? within(await one(inside)) : screen).findByRole("button", { name });
  const page: Page = {
    count: (css, n) => waitFor(() => expect(found(css), css).toHaveLength(n)),
    attr: (css, name, value) => waitFor(() => holds(css, document.querySelector(css)?.getAttribute(name), value, false)),
    text: (css, value) => waitFor(() => holds(css, document.querySelector(css)?.textContent, value, true)),
    click: async (css) => click(await one(css)),
    press: async (name, inside) => click(await button(name, inside)),
    select: async (css, value) => void fireEvent.change(await one(css), { target: { value } }),
    async reload() {
      app.close();
      app = await open(journey);
    },
    advance: async () => act(async () => app.daemon.advance()),
    refocus: async () => act(async () => void fireEvent.focus(window)),
    // No layout here: the browsers check what is shown and where.
    hover: async (_, shows) => void await one(shows),
    oneLine: async (row, parts) => {
      const line = await one(row);
      for (const part of parts) expect(line.contains(await one(part)), part).toBe(true);
    },
    fill: async (css, value) => type(css, () => value),
    edit: async (css, from, to) => type(css, (held) => held.replace(from, to)),
    value: (css, value) => waitFor(() => holds(css, (document.querySelector(css) as HTMLInputElement | null)?.value, value, false)),
    blur: async (css) => {
      const field = await one(css);
      await act(async () => {
        field.focus();
        field.blur();
      });
    },
    enabled: async (name, inside, is) => {
      const found = (await button(name, inside)) as HTMLButtonElement;
      await waitFor(() => expect(found.disabled, name).toBe(!is));
    },
  };
  await journey.run(page);
  expect(app.daemon.replayErrors).toEqual([]);
  await waitFor(() => app.daemon.assertReplayComplete());
});
