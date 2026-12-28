import codexDark from "../assets/setup-codex-dark.svg";
import codexLight from "../assets/setup-codex-light.svg";
import githubDark from "../assets/setup-github-dark.svg";
import githubLight from "../assets/setup-github-light.svg";
import opencodeDark from "../assets/setup-opencode-dark.svg";
import opencodeLight from "../assets/setup-opencode-light.svg";

const marks: Record<string, { dark: string; light: string; height: number }> = {
  codex: { dark: codexDark, light: codexLight, height: 36 },
  github: { dark: githubDark, light: githubLight, height: 18 },
  opencode: { dark: opencodeDark, light: opencodeLight, height: 19 },
};

export function BrandMark({ name }: { name: string }) {
  const mark = marks[name];
  return (
    <span aria-hidden className="inline-flex size-6 shrink-0 items-center justify-center text-lg font-semibold">
      {mark ? (
        <>
          <img className="brand-mark-dark max-w-none" src={mark.dark} alt="" style={{ height: mark.height }} />
          <img className="brand-mark-light max-w-none" src={mark.light} alt="" style={{ height: mark.height }} />
        </>
      ) : name[0]?.toUpperCase()}
    </span>
  );
}
