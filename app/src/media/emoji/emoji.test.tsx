import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useRef, useState } from "react";
import { afterEach, expect, it } from "vitest";
// the strings the engine's tests (tests/media/test_emoji.py) check the same way
import cases from "../../../../tests/media/emoji_cases.json";
import { engineTrim, normalizeLink, outgoingText } from "../calendar/compose";
import { countFor } from "../composer/counting";
import { shorten } from "../review/state";
import type { Platform } from "../types";
import { countText, prefixWithin } from "./count";
import { EmojiButton } from "./EmojiButton";

afterEach(cleanup);

const FAMILY = "\u{1F468}‍\u{1F469}‍\u{1F467}";

it.each(cases.counts)("counts $name as the engine does on every platform", (c) => {
  for (const platform of ["x", "bluesky", "linkedin", "youtube"] as const) expect(countText(platform, c.text), platform).toBe(c[platform]);
});

it.each(cases.cuts)("cuts at the limit, keeping exactly the whole pieces that fit: $name", (c) => {
  const platform = c.platform as Platform;
  const pad = "x".repeat(c.pad);
  const kept = prefixWithin(platform, pad + c.text, c.limit);
  expect(kept).toBe(pad + c.kept);
  expect(countText(platform, kept)).toBe(c.used);
  expect(countText(platform, kept + c.next)).toBeGreaterThan(c.limit);
  // Shorten, the real entry point, leaves room for its full stop and never splits what it keeps
  const text = pad + c.text;
  expect(shorten({ platform, limit: c.limit }, text)?.text).toBe(`${pad}.`);
});

it("Shorten keeps a ZWJ family whole and cuts at the word before it is full", () => {
  const text = `${"ab ".repeat(92)}${FAMILY} end`;
  const cut = shorten({ platform: "x", limit: 280 }, text);
  expect(cut?.text).toBe(`${"ab ".repeat(92)}${FAMILY}.`);
  expect(cut?.cut).toBe("end");
});

it.each([
  { platform: "x", body: "x".repeat(253), link: "example.com:8080", count: 253 + 2 + 23 },      // saved with https://, which X weighs 23
  { platform: "linkedin", body: "x".repeat(2990), link: "example.com/a", count: 2990 + 2 + "https://example.com/a".length },
] as const)("counts a $platform post as the engine schedules it: the saved link after a blank line", ({ platform, body, link, count }) => {
  expect(outgoingText(`${body} `, link)).toBe(`${body}\n\n${normalizeLink(link)}`);
  expect(countFor(platform, body, link)).toBe(count);
});

it.each(cases.strip)("strips the ends of a post as the engine does: $name", (c) => {
  expect(engineTrim(c.text)).toBe(c.stripped);
  expect(countFor("linkedin", c.text, "")).toBe(countText("linkedin", c.stripped));
});

it.each([
  { platform: "x", cluster: FAMILY },
  { platform: "bluesky", cluster: "\u{1F1FA}\u{1F1F8}" },
  { platform: "linkedin", cluster: "\u{1F44D}\u{1F3FD}" },
  { platform: "youtube", cluster: FAMILY },
] as const)("Shorten keeps a whole $platform cluster that fits beside its full stop", ({ platform, cluster }) => {
  const pad = "x".repeat(20);
  // the limit leaves room for exactly the pad, the cluster and the full stop Shorten adds
  const limit = countText(platform, pad + cluster) + 1;
  const text = `${pad}${cluster} and the rest of it`;
  const cut = shorten({ platform, limit }, text);
  expect(cut?.text).toBe(`${pad}${cluster}.`);
  expect(cut?.cut).toBe("and the rest of it");
});

function Field({ platform }: { platform: Platform }) {
  const [text, setText] = useState("ab");
  const ref = useRef<HTMLTextAreaElement>(null);
  return (
    <div>
      <textarea ref={ref} aria-label="Post" value={text} onChange={(e) => setText(e.target.value)} />
      <EmojiButton field={ref} value={text} onChange={setText} />
      <span data-testid="count">{countText(platform, text)}</span>
    </div>
  );
}

it("picks an emoji at the caret and the count follows the platform's rule", async () => {
  render(<Field platform="x" />);
  const post = screen.getByLabelText("Post") as HTMLTextAreaElement;
  expect(screen.getByTestId("count").textContent).toBe("2");
  post.focus();
  post.setSelectionRange(1, 1);

  fireEvent.click(screen.getByRole("button", { name: "Add an emoji" }));
  fireEvent.change(screen.getByLabelText("Search emoji"), { target: { value: "woman girl" } });
  fireEvent.click(await screen.findByRole("button", { name: /^family: man, woman, girl$/ }));

  // the whole family went in between the letters, and counts 2 on X however many code points it joins
  expect(post.value).toBe(`a${FAMILY}b`);
  expect(screen.getByTestId("count").textContent).toBe("4");
  expect(screen.queryByRole("dialog")).toBeNull();
  // the caret sits after the emoji, so the next thing typed follows it
  expect(post.selectionStart).toBe(1 + FAMILY.length);
});
