import { LanguageDescription } from "@codemirror/language";
import { languages } from "@codemirror/language-data";

const common = ["Python", "TypeScript", "TSX", "JavaScript", "JSON", "YAML", "HTML", "CSS", "SQL", "Shell",
  "PowerShell", "Go", "Rust", "Java", "Kotlin", "Swift", "C", "C++", "C#", "Ruby", "PHP", "Markdown",
  "Dockerfile", "TOML", "diff"];

export const codeLanguages = [
  ...common.flatMap((name) => languages.filter((language) => language.name === name)),
  ...languages.filter((language) => !common.includes(language.name)),
];

export const namedLanguage = (name: string) => LanguageDescription.matchLanguageName(languages, name, false);
export const filenameLanguage = (name: string) => LanguageDescription.matchFilename(languages, name)
  ?? (/\.dockerfile$/i.test(name) ? namedLanguage("Dockerfile") : undefined);
export const terraform = (name: string) => /\.tf$/i.test(name);

export function defaultCodeName(language: string): string {
  if (language === "Dockerfile") return "snippet.Dockerfile";
  if (language === "Terraform") return "snippet.tf";
  const extension = namedLanguage(language)?.extensions[0];
  return `snippet.${extension ?? "txt"}`;
}

export function attachmentLanguage(name: string, type?: string): string | undefined {
  const mime = type?.split(";")[0].trim().toLowerCase();
  if (mime && !/^(text\/|application\/|image\/svg\+xml$)/.test(mime)) return;
  if (terraform(name) || name.toLowerCase() === "snippet.txt") return "";
  const language = filenameLanguage(name);
  if (language) return language.name;
  const subtype = mime?.split("/")[1]?.replace(/^x-/, "");
  if (subtype && !["plain", "octet-stream"].includes(subtype)) return namedLanguage(subtype)?.name;
}
