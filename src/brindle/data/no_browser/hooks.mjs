import { realpathSync } from "node:fs";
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
  console.error("browsers are disabled for this worker; use vitest (jsdom) instead of Playwright");
  process.exit(1);
}
