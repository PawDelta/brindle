import { highlightTree, tagHighlighter, tags } from "@lezer/highlight";
import { namedLanguage } from "./codeLanguages";

const highlighter = tagHighlighter([
  { tag: [tags.keyword, tags.operatorKeyword], class: "text-sap" },
  { tag: [tags.string, tags.regexp], class: "text-pass" },
  { tag: [tags.number, tags.bool, tags.null, tags.atom], class: "text-fail" },
  { tag: [tags.comment, tags.meta], class: "text-ink-3" },
  { tag: [tags.typeName, tags.tagName, tags.attributeName], class: "text-work" },
]);

export type CodeHighlight = [from: number, to: number, className: string];

self.onmessage = async ({ data }: MessageEvent<{ text: string; language: string }>) => {
  let spans: CodeHighlight[] = [];
  try {
    const support = await namedLanguage(data.language)?.load();
    if (support) {
      const tree = support.language.parser.parse(data.text);
      highlightTree(tree, highlighter, (from, to, style) => {
        if (spans.length > 3000) throw new Error("Too many highlighted ranges");
        spans.push([from, to, style]);
      });
    }
  } catch {
    spans = [];
  }
  self.postMessage(spans);
};
