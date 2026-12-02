/* Node preload for sandboxed workers (brindle puts it in NODE_OPTIONS with BRINDLE_NO_BROWSER,
   whatever repo the worker is in): any node process that loads Playwright, by package name or by
   a path into its package, exits here before Playwright can resolve a browser, so a system
   channel, an executablePath or a brand new script can't launch one either.
   Node >= 22.15 hooks require() and import with registerHooks; older Node hooks CommonJS
   _load and registers an ESM resolve hook (hooks.mjs). */
const Module = require("node:module");
const { pathToFileURL } = require("node:url");
const path = require("node:path");
const fs = require("node:fs");
const { fileURLToPath } = require("node:url");

const NAME = /^(@playwright[\\/]test|playwright|playwright-core)([\\/]|$)/;
const IN_PACKAGE = /node_modules[\\/](@playwright[\\/]test|playwright|playwright-core)[\\/]/;
const isPlaywright = (s) => NAME.test(s) || IN_PACKAGE.test(s);
// The file's canonical target too: --preserve-symlinks leaves an alias path as it is.
function isPlaywrightFile(/** @type {string} */ file) {
  if (isPlaywright(file)) return true;
  try {
    return isPlaywright(fs.realpathSync(file.startsWith("file:") ? fileURLToPath(file) : file));
  } catch {
    return false;
  }
}
const MESSAGE = "browsers are disabled for this worker; use vitest (jsdom) instead of Playwright";

function block() {
  console.error(MESSAGE);
  process.exit(1);
}

if (process.env.BRINDLE_NO_BROWSER) {
  // BRINDLE_NO_BROWSER_LEGACY_HOOKS picks the Node 20 path on newer Node (tests).
  if (typeof Module.registerHooks === "function" && !process.env.BRINDLE_NO_BROWSER_LEGACY_HOOKS) {
    Module.registerHooks({
      resolve(specifier, context, nextResolve) {
        if (isPlaywright(specifier)) block();
        const resolved = nextResolve(specifier, context);
        if (resolved.url && isPlaywrightFile(resolved.url)) block();
        return resolved;
      },
    });
  } else {
    const internals = /** @type {any} */ (Module);
    // Check the resolved file as well as the request, so an alias or symlink into the package is caught.
    const resolveFilename = internals._resolveFilename;
    internals._resolveFilename = function (/** @type {string} */ request, /** @type {any[]} */ ...rest) {
      if (isPlaywright(request)) block();
      const filename = resolveFilename.call(this, request, ...rest);
      if (isPlaywrightFile(filename)) block();
      return filename;
    };
    if (typeof internals.register === "function") {
      internals.register(pathToFileURL(path.join(__dirname, "hooks.mjs")).href);
    }
  }
}
