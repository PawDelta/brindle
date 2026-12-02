/* The doc reader on the website (pawdelta.com/brindle/account/docs/{id}): the app's reader for a
   shared design (SharedDesignReader.tsx), filling the window under the site's header (the owner's
   layout B), on the web client (webClient.ts). Export is the website's own download and sign-in
   exports, offered in the reader's toolbar. */

import { useMemo, useState } from "react";
import { quiet } from "../components/ui";
import { SharedDesignReader } from "../screens/Session/Visuals/SharedDesignReader";
import { Menu, menuTitle } from "../screens/Session/Visuals/PlanDesignDoc";
import { webReaderClient, type WebReaderConfig } from "./webClient";
import { PERSON } from "./libraryView";

export interface WebReaderProps extends WebReaderConfig {
  doc: string;
  /* The page Back goes to (the website's docs list), and what it is called there. */
  back: string;
  /* Where Back goes, in words; the app's: "Back" for the author, "Inbox" for a reviewer. */
  backLabel?: string;
  /* The website's export: its download URL for this doc, and the sign-in destinations it offers. */
  exportUrl?: string;
  exportTo?: string[];
}

const DESTINATIONS: Record<string, string> = { google_docs: "Google Docs", sharepoint: "SharePoint" };

function WebExport({ url, to, org }: { url: string; to: string[]; org?: string }) {
  const [open, setOpen] = useState(false);
  const download = (format: string) => `${url}?${new URLSearchParams({ format, ...(org ? { org_id: org } : {}) })}`;
  return (
    <Menu label="Export" buttonClass={quiet} place="down" open={open} onOpenChange={setOpen} testid="web-export" panelClass="w-[280px]">
      <h4 className={menuTitle}>Download</h4>
      <a className={quiet} href={download("md")} data-format="md">Markdown</a>
      <a className={quiet} href={download("docx")} data-format="docx">Word</a>
      {to.filter((d) => d in DESTINATIONS).map((d) => (
        <form key={d} method="post" action={`${url}/${d}`} className="grid gap-1" data-destination={d}>
          {org && <input type="hidden" name="org_id" value={org} />}
          {d === "sharepoint" && <>
            <input name="site" required maxLength={400} placeholder="https://contoso.sharepoint.com/sites/Team" aria-label="SharePoint site" />
            <input name="folder" maxLength={300} placeholder="Folder (optional)" aria-label="Folder" />
          </>}
          <button type="submit" className={quiet}>{`Export to ${DESTINATIONS[d]}`}</button>
        </form>
      ))}
    </Menu>
  );
}

export function WebReader({ doc, back, backLabel, exportUrl, exportTo = [], api, csrf, me, org, fetch, open }: WebReaderProps) {
  const client = useMemo(() => webReaderClient({ api, csrf, me, org, fetch, open }, doc), [api, csrf, me, org, fetch, open, doc]);
  return (
    <div className="flex h-full min-h-0 w-full flex-col bg-canvas text-ink" data-testid="web-reader">
      <SharedDesignReader client={client} docId={doc} hideSidebar backLabel={backLabel ?? ((d) => (d?.author === PERSON ? "Back" : "Inbox"))}
        onBack={() => window.location.assign(back)}
        actions={(d) => exportUrl && d.author === PERSON && <WebExport url={exportUrl} to={exportTo} org={org} />} />
    </div>
  );
}
