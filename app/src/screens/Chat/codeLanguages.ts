import { LanguageDescription } from "@codemirror/language";
import { languages } from "@codemirror/language-data";
import { CHAT_FILENAME_LIMIT, storedName } from "./chatFiles";

const common = ["Python", "TypeScript", "TSX", "JavaScript", "JSON", "YAML", "HTML", "CSS", "SQL", "Shell",
  "PowerShell", "Go", "Rust", "Java", "Kotlin", "Swift", "C", "C++", "C#", "Ruby", "PHP", "Markdown",
  "Dockerfile", "TOML", "diff"];

export const codeLanguages = [
  ...common.flatMap((name) => languages.filter((language) => language.name === name)),
  ...languages.filter((language) => !common.includes(language.name)),
];

export const namedLanguage = (name: string) => LanguageDescription.matchLanguageName(languages, name, false);
export const filenameLanguage = (name: string) => LanguageDescription.matchFilename(languages, name)
  ?? LanguageDescription.matchFilename(languages, name.replace(/\.[^.]+$/, (suffix) => suffix.toLowerCase()))
  ?? (/\.dockerfile$/i.test(name) ? namedLanguage("Dockerfile") : undefined);
export const terraform = (name: string) => /\.tf$/i.test(name);

const wholeNames = new Map([
  ["Asterisk", "extensions.conf"],
  ["CMake", "CMakeLists.txt"],
  ["Dockerfile", "Dockerfile"],
  ["Nginx", "nginx.conf"],
]);

export function codeFileName(name: string | undefined, language: string): string {
  const typed = name?.trim();
  const stem = typed ? storedName(typed) : "snippet";
  if (typed && (terraform(stem) || filenameLanguage(stem))) return stem;
  const wholeName = wholeNames.get(language);
  if (wholeName) return wholeName;
  const extensions = namedLanguage(language)?.extensions ?? [];
  const extension = language === "Terraform" ? "tf" : language === "Python" ? "py"
    : extensions.find((ext) => filenameLanguage(`snippet.${ext}`)?.name === language)
      ?? extensions[0] ?? (language.includes("SQL") ? "sql" : "txt");
  const suffix = `.${extension}`;
  return stem.toLowerCase().endsWith(suffix) ? stem : `${stem.slice(0, CHAT_FILENAME_LIMIT - suffix.length)}${suffix}`;
}

export function attachmentLanguage(name: string, type?: string): string | undefined {
  if (terraform(name) || name.toLowerCase() === "snippet.txt") return "";
  const language = filenameLanguage(name);
  if (language) return language.name;
  const mime = type?.split(";")[0].trim().toLowerCase();
  if (mime && !/^(text\/|application\/|image\/svg\+xml$)/.test(mime)) return;
  const subtype = mime?.split("/")[1]?.replace(/^x-/, "");
  if (subtype && !["plain", "octet-stream"].includes(subtype)) return namedLanguage(subtype)?.name;
}
