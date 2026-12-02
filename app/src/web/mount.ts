/* What the website's page tells the reader, on its mount node: one element with
   data-brindle-reader and these attributes (the page renders them for the signed-in person):

     data-doc          the Library doc id
     data-org          the org the page was opened for (?org_id=), optional
     data-me           the signed-in account's id (its `sub`)
     data-api          where the Library's routes are served to the page, before /analysis-docs
     data-csrf         the site's CSRF token, sent as X-CSRF-Token on every write
     data-back         the page Back goes to (the docs list)
     data-export       the doc's export URL (GET ?format=md|docx; POST /{destination}), optional
     data-export-to    the sign-in destinations offered, comma separated (google_docs, sharepoint) */

import type { WebReaderProps } from "./WebReader";

export const MOUNT = "[data-brindle-reader]";

export function readMount(node: HTMLElement): WebReaderProps {
  const d = node.dataset;
  const missing = ["doc", "me", "api", "csrf", "back"].filter((k) => !d[k]);
  if (missing.length) throw new Error(`brindle reader: the mount node has no data-${missing.join(", data-")}`);
  return {
    doc: d.doc!, me: d.me!, api: d.api!, csrf: d.csrf!, back: d.back!,
    ...(d.org ? { org: d.org } : {}),
    ...(d.export ? { exportUrl: d.export } : {}),
    exportTo: (d.exportTo ?? "").split(",").map((s) => s.trim()).filter(Boolean),
  };
}
