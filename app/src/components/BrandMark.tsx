import codexDark from "../assets/setup-codex-dark.svg";
import codexLight from "../assets/setup-codex-light.svg";
import githubDark from "../assets/setup-github-dark.svg";
import llamacppDark from "../assets/setup-llamacpp-dark.svg";
import llamacppLight from "../assets/setup-llamacpp-light.svg";
import lmstudio from "../assets/setup-lmstudio.svg";
import githubLight from "../assets/setup-github-light.svg";
import opencodeDark from "../assets/setup-opencode-dark.svg";
import opencodeLight from "../assets/setup-opencode-light.svg";

const marks: Record<string, { dark: string; light: string; height: number }> = {
  codex: { dark: codexDark, light: codexLight, height: 36 },
  github: { dark: githubDark, light: githubLight, height: 18 },
  "llama.cpp": { dark: llamacppDark, light: llamacppLight, height: 18 },
  "LM Studio": { dark: lmstudio, light: lmstudio, height: 18 },
  opencode: { dark: opencodeDark, light: opencodeLight, height: 19 },
};

/* `height`: the logo's own, where it stands larger than a row's. */
export function BrandMark({ name, height }: { name: string; height?: number }) {
  const mark = marks[name];
  return (
    <span aria-hidden className={`inline-flex shrink-0 items-center justify-center text-[17px] font-semibold leading-none ${height ? "size-8" : "size-6"}`}>
      {mark ? (
        <>
          <img className="brand-mark-dark max-w-none" src={mark.dark} alt="" style={{ height: height ?? mark.height }} />
          <img className="brand-mark-light max-w-none" src={mark.light} alt="" style={{ height: height ?? mark.height }} />
        </>
      ) : name[0]?.toUpperCase()}
    </span>
  );
}
