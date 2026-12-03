import { realpathSync, writeSync } from "node:fs";
import { fileURLToPath } from "node:url";

// ESM resolve hook for Node 20.6+ (see preload.cjs): refuse Playwright by name or resolved path.
const NAME = /^(@playwright[\\/]test|playwright|playwright-core)([\\/]|$)/;
const IN_PACKAGE = /node_modules[\\/](@playwright[\\/]test|playwright|playwright-core)[\\/]/;
const isPlaywright = (s) => NAME.test(s) || IN_PACKAGE.test(s);
function isPlaywrightFile(url) {
  if (isPlaywright(url)) return true;
  try {
    return isPlaywright(realpathSync(url.startsWith("file:") ? fileURLToPath(url) : url));
  } catch {
    return false;
  }
}

export async function resolve(specifier, context, nextResolve) {
  if (isPlaywright(specifier)) block();
  const resolved = await nextResolve(specifier, context);
  if (resolved.url && isPlaywrightFile(resolved.url)) block();
  return resolved;
}

function block() {
  // Straight to the descriptor: hooks run on a thread of their own, whose console is relayed by the
  // main thread, and Node 24 exits before relaying it.
  writeSync(2, "browsers are disabled for this worker; use vitest (jsdom) instead of Playwright\n");
  process.exit(1);
}
