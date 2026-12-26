import { useState } from "react";
import { openExternal, type OpenUrl } from "../api/open";
import { privacyPolicy } from "../content/privacyPolicy";

/* Opens the policy's web page, or gives its address when the browser can't be opened. */
export function PrivacyPolicyLink({ children, openUrl = openExternal }: { children: string; openUrl?: OpenUrl }) {
  const [failed, setFailed] = useState(false);
  return (
    <>
      <a
        href={privacyPolicy.webUrl}
        className="text-pass underline underline-offset-2"
        onClick={(event) => {
          event.preventDefault();
          setFailed(false);
          void openUrl(privacyPolicy.webUrl).catch(() => setFailed(true));
        }}
      >
        {children}
      </a>
      {failed && <span role="alert"> (couldn’t open your browser: go to {privacyPolicy.webUrl})</span>}
    </>
  );
}
