// @ts-nocheck: dev-only script, imported by its test; `frames` runs in the page, `browser` is Playwright's.
/* The driver loop of shots/release-shots.mjs, apart from the browser and the dev server so a test can run it
   over fakes (scripts/release_shots.test.ts). */

import { resolve } from "node:path";

const frames = () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));

/* The requested groups the registry doesn't have. Own names only: `constructor` is not a group. */
export const unknownGroups = (only, groups) => (only ?? []).filter((g) => !Object.hasOwn(groups, g));

/* Every requested scene in both themes. A scene that fails is recorded, with a FAILED-*.png, and the rest still
   run; the browser and server are closed either way. Returns the process exit code: 1 if anything failed. */
export async function runPass({ groups, only, browser, server, base, out, log = console.log }) {
  const problems = [];
  try {
    for (const theme of ["light", "dark"]) {
      for (const [group, scenes] of Object.entries(groups)) {
        if (only && !only.includes(group)) continue;
        for (const [flags, run] of scenes) {
          const context = await browser.newContext({ viewport: { width: 1440, height: 960 }, colorScheme: theme });
          const page = await context.newPage();
          page.on("pageerror", (e) => problems.push(`${group} ${flags} ${theme}: ${e.message}`));
          const snap = async (name, locator) => {
            await page.evaluate(frames);
            const file = `${name}-${theme}.png`;
            if (locator) await locator.screenshot({ path: resolve(out, file), animations: "disabled" });
            else await page.screenshot({ path: resolve(out, file), animations: "disabled" });
            log(file);
          };
          try {
            const url = flags === "scene" ? `${base}/shots/preview.html?scene=inbox-clear&theme=${theme}` : `${base}/shots/visuals.html?theme=${theme}&${flags}`;
            await page.goto(url);
            await page.waitForSelector("html[data-ready]");
            await run(page, snap);
          } catch (e) {
            problems.push(`${group} ${flags} ${theme}: ${String(e.message).split("\n")[0]}`);
            await page.screenshot({ path: resolve(out, `FAILED-${group}-${flags.replace(/[^a-z0-9]+/gi, "_")}-${theme}.png`) }).catch(() => {});
          }
          await context.close();
        }
      }
    }
  } finally {
    await browser.close();
    await server.close();
  }
  if (problems.length) log(`\nPROBLEMS\n${problems.join("\n")}`);
  return problems.length ? 1 : 0;
}
