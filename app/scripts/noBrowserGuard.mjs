/* Sandboxed workers (Codex) crash real browsers, and macOS shows the owner crash
   dialogs. brindle sets BRINDLE_NO_BROWSER for them; this is the one check every
   standalone Playwright runner makes before it sets anything up or launches
   (including --channel chrome and executablePath, which skip PLAYWRIGHT_BROWSERS_PATH). */

export const NO_BROWSER_MESSAGE = "browsers are disabled for this worker; use vitest (jsdom) instead of Playwright";

/** @param {Record<string, string | undefined>} env */
export function browsersBlocked(env) {
  return Boolean(env.BRINDLE_NO_BROWSER);
}
