/* The Agents redesign's journeys (shots/journeySteps.ts) in real browser engines,
   over shots/preview.html's fake daemon replaying what the engine recorded.
   src/test/agentsJourneys.test.tsx runs the same steps in jsdom. */

import { expect, test, type Page as Browser } from "@playwright/test";
import { JOURNEY_NOW } from "../shots/journeyClock";
import { JOURNEYS, type Journey, type Page } from "../shots/journeySteps";

const ready = (browser: Browser) => browser.locator("html[data-ready]").waitFor();

async function open(browser: Browser, journey: Journey, theme: string) {
  // The recordings' clock: their quota resets are still ahead.
  await browser.clock.setFixedTime(JOURNEY_NOW);
  await browser.goto(`/shots/preview.html?scene=journey-${journey.open}&scenario=${journey.scenario}&transcript=${journey.transcript}&theme=${theme}`);
  await ready(browser);
}

/* The parts that are off the row's line, outside it, or cut off; and a sidebar wider than 352px. */
async function offLine(browser: Browser, row: string, parts: string[]) {
  return browser.evaluate(([row, parts]) => {
    const line = document.querySelector(row as string)!.getBoundingClientRect();
    const middle = line.top + line.height / 2;
    const wrong = (parts as string[]).filter((css) => {
      const part = document.querySelector(css)!;
      const box = part.getBoundingClientRect();
      const cut = [part, ...part.querySelectorAll(".truncate")].some((e) => e.scrollWidth > e.clientWidth);
      return !box.width || cut || box.left < line.left - 1 || box.right > line.right + 1 || Math.abs(box.top + box.height / 2 - middle) > 4;
    });
    return line.width > 352 ? [...wrong, row as string] : wrong;
  }, [row, parts] as const);
}

function driver(browser: Browser): Page {
  return {
    count: (css, n) => expect(browser.locator(css)).toHaveCount(n),
    attr: (css, name, value) => expect(browser.locator(css).first()).toHaveAttribute(name, value),
    text: (css, value) => expect(browser.locator(css).first()).toContainText(value),
    click: (css) => browser.locator(css).click(),
    press: (name, within) => (within ? browser.locator(within) : browser).getByRole("button", { name, exact: true }).click(),
    select: async (css, value) => void (await browser.locator(css).selectOption(value)),
    async reload() {
      await browser.reload();
      await ready(browser);
    },
    advance: () => browser.evaluate(() => (window as unknown as { fake: { advance(): void } }).fake.advance()),
    refocus: () => browser.evaluate(() => void window.dispatchEvent(new Event("focus"))),
    async hover(css, shows) {
      await browser.locator(css).hover();
      await expect(browser.locator(shows)).toBeVisible();
    },
    oneLine: (row, parts) => expect(async () => expect(await offLine(browser, row, parts)).toEqual([])).toPass(),
    fill: (css, value) => browser.locator(css).fill(value),
    async edit(css, from, to) {
      const field = browser.locator(css);
      await field.fill((await field.inputValue()).replace(from, to));
    },
    value: (css, value) => expect(browser.locator(css)).toHaveValue(value),
    async blur(css) {
      await browser.locator(css).focus();
      await browser.locator(css).blur();
    },
    enabled: (name, within, is) => expect(browser.locator(within).getByRole("button", { name, exact: true })).toBeEnabled({ enabled: is }),
  };
}

for (const journey of JOURNEYS) {
  for (const theme of journey.themes ?? ["dark"]) {
    test(journey.themes ? `${journey.name} (${theme})` : journey.name, async ({ page }) => {
      await open(page, journey, theme);
      await journey.run(driver(page));
      const left = () => page.evaluate(() => {
        const { fake } = window as unknown as { fake: { replayErrors: string[]; assertReplayComplete(): void } };
        fake.assertReplayComplete();
        return fake.replayErrors;
      });
      await expect(async () => expect(await left()).toEqual([])).toPass();
    });
  }
}
