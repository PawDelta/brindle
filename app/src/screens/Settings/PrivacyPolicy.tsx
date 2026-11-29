import { openExternal, type OpenUrl } from "../../api/open";
import { card } from "../../components/ui";
import { privacyPolicy, type PolicyText } from "../../content/privacyPolicy";

const linkStyle = "text-pass underline underline-offset-2";
const summaryStyle = "cursor-pointer py-s1 font-medium";

function sectionId(id: string) {
  return `privacy-policy-${id}`;
}

function PolicyLink({ href, children, openUrl }: { href: string; children: string; openUrl: OpenUrl }) {
  if (href.startsWith("#")) {
    const target = `#${sectionId(href.slice(1))}`;
    return (
      <a href={target} className={linkStyle} onClick={(event) => {
        const section = event.currentTarget.closest("#privacy-policy")?.querySelector<HTMLDetailsElement>(target);
        if (!section) return;
        event.preventDefault();
        section.open = true;
        section.querySelector("summary")?.focus();
      }}>{children}</a>
    );
  }

  if (href.startsWith("mailto:")) return <a href={href} className={linkStyle}>{children}</a>;

  return (
    <a href={href} className={linkStyle} onClick={(event) => {
      event.preventDefault();
      void openUrl(href).catch(() => undefined);
    }}>{children}</a>
  );
}

function PolicyCopy({ text, openUrl }: { text: PolicyText; openUrl: OpenUrl }) {
  if (typeof text === "string") return text;
  return text.map((part, index) => typeof part === "string" ? part : (
    <PolicyLink key={index} href={part.href} openUrl={openUrl}>{part.text}</PolicyLink>
  ));
}

export function PrivacyPolicy({ initiallyOpen = false, openUrl = openExternal }: { initiallyOpen?: boolean; openUrl?: OpenUrl }) {
  return (
    <details id="privacy-policy" className={`${card} px-s2 text-sm`} open={initiallyOpen}>
      <summary className={summaryStyle}>{privacyPolicy.title}</summary>
      <div className="flex flex-col gap-s2 pb-s2 text-ink-2">
        <p className="text-xs text-ink-3">
          Last updated {privacyPolicy.lastUpdated} · <PolicyLink href={privacyPolicy.webUrl} openUrl={openUrl}>also on the web</PolicyLink>
        </p>
        <p><PolicyCopy text={privacyPolicy.introduction} openUrl={openUrl} /></p>
        <div className="divide-y divide-line border-t border-line">
          {privacyPolicy.sections.map(({ id, heading, blocks }) => (
            <details key={id} id={sectionId(id)}>
              <summary className={`${summaryStyle} text-ink`}>{heading}</summary>
              <div className="flex flex-col gap-s1 pb-s2">
                {blocks.map((block, index) => "paragraph" in block ? (
                  <p key={index}><PolicyCopy text={block.paragraph} openUrl={openUrl} /></p>
                ) : (
                  <ul key={index} className="list-disc space-y-s1 pl-s3">
                    {block.list.map((item, itemIndex) => (
                      <li key={itemIndex}><PolicyCopy text={item} openUrl={openUrl} /></li>
                    ))}
                  </ul>
                ))}
              </div>
            </details>
          ))}
        </div>
      </div>
    </details>
  );
}
