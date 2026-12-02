/* Node preload for sandboxed workers (brindle puts it in NODE_OPTIONS with BRINDLE_NO_BROWSER):
   any node process that tries to load Playwright, from a script that was never wired to
   noBrowser.mjs, a --channel chrome run or an executablePath launch, exits here, before
   Playwright can resolve a browser. require() and import both go through the resolve hook. */
const Module = require("node:module");

const PLAYWRIGHT = /^(@playwright\/test|playwright|playwright-core)(\/.*)?$/;
const MESSAGE = "browsers are disabled for this worker; use vitest (jsdom) instead of Playwright";

function block() {
  console.error(MESSAGE);
  process.exit(1);
}

if (process.env.BRINDLE_NO_BROWSER) {
  if (typeof Module.registerHooks === "function") {
    Module.registerHooks({
      resolve(specifier, context, nextResolve) {
        if (PLAYWRIGHT.test(specifier)) block();
        return nextResolve(specifier, context);
      },
    });
  } else {
    const internals = /** @type {any} */ (Module);
    const load = internals._load;
    internals._load = function (/** @type {string} */ request, /** @type {any[]} */ ...rest) {
      if (PLAYWRIGHT.test(request)) block();
      return load.call(this, request, ...rest);
    };
  }
}
