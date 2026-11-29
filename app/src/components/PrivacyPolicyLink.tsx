import { invoke } from "@tauri-apps/api/core";
import { useState, type ReactNode } from "react";

export function PrivacyPolicyLink({ url, children }: { url: string; children: ReactNode }) {
  const [failed, setFailed] = useState(false);
  if (!/^https:\/\//i.test(url)) return null;

  return (
    <>
      <a href={url} className="text-pass underline underline-offset-2" onClick={(event) => {
        event.preventDefault();
        setFailed(false);
        void invoke("open_privacy_policy", { url }).catch(() => setFailed(true));
      }}>
        {children}
      </a>
      {failed && <span role="alert" className="ml-s1 text-sap">Couldn’t open the privacy policy.</span>}
    </>
  );
}
