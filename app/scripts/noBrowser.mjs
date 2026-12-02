/* Import this first in any script that launches a browser: it exits before anything else runs. */
import { browsersBlocked, NO_BROWSER_MESSAGE } from "./noBrowserGuard.mjs";

if (browsersBlocked(process.env)) {
  console.error(NO_BROWSER_MESSAGE);
  process.exit(1);
}
