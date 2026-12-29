import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { inertSource } from "../Session/Visuals/frame";

/** Load only visible revisions, using the reader's inert-document policy. */
export function InboxPreview({ client, id, rev }: { client: DaemonClient; id: string; rev: number }) {
  const host = useRef<HTMLSpanElement>(null);
  const [visible, setVisible] = useState(false);
  const [page, setPage] = useState<{ id: string; rev: number; source: string }>();
  useEffect(() => {
    const node = host.current;
    if (!node) return;
    if (typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) setVisible(true);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    if (!visible) return;
    let current = true;
    void client.visualPage(id, rev).then((html) => {
      if (current) setPage({ id, rev, source: inertSource(html).source });
    }, () => { if (current) setPage(undefined); });
    return () => { current = false; };
  }, [client, id, rev, visible]);
  const source = page?.id === id && page.rev === rev ? page.source : undefined;
  return <span ref={host} className="iq-doc-art" aria-hidden="true">
    {source && <iframe title="Design preview" tabIndex={-1} sandbox="" srcDoc={source} />}
  </span>;
}
