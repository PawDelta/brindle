// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { EmojiText, EmojiPicker } from "./index";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

it("renders whole sequences, preserves the selection, and keeps plain digits and unknown symbols as text", async () => {
  const emoji = ["👩🏽‍💻", "🇦🇨", "1️⃣", "#⃣", "*️⃣", "♥"];
  const text = `1 # * ${emoji.join(" ")} 🇦🇦`;
  const { container } = render(<EmojiText text={text} />);
  await waitFor(() => {
    const images = screen.getAllByRole("img");
    expect(images.map((item) => item.getAttribute("aria-label"))).toEqual(emoji);
    expect(images.every((item) => item.querySelector("img")?.src.startsWith("data:image/svg+xml,"))).toBe(true);
  });
  const range = document.createRange();
  range.selectNodeContents(container);
  const selection = window.getSelection()!;
  selection.removeAllRanges();
  selection.addRange(range);
  expect(selection.toString()).toBe(text);
  selection.removeAllRanges();
});

it("searches tags, picks a tone with the keyboard and recalls the chosen character", async () => {
  const picked: string[] = [];
  render(<EmojiPicker anchor={document.body} onDismiss={() => {}} onPick={(emoji) => picked.push(emoji)} />);
  const search = screen.getByRole("combobox", { name: "Search emoji" });
  const list = screen.getByRole("listbox");
  fireEvent.change(search, { target: { value: "thumbs" } });
  expect(await within(list).findAllByRole("option")).toHaveLength(2);
  fireEvent.keyDown(search, { key: "ArrowRight" });
  fireEvent.keyDown(search, { key: "Enter" });
  expect(picked).toEqual(["👎"]);

  fireEvent.change(search, { target: { value: "+1" } });
  const option = await within(list).findByRole("option");
  expect(within(list).getAllByRole("option")).toEqual([option]);
  fireEvent.change(screen.getByRole("combobox", { name: "Skin tone" }), { target: { value: "🏽" } });
  fireEvent.keyDown(search, { key: "Enter" });
  expect(picked).toEqual(["👎", "👍🏽"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Emoji group" }), { target: { value: "-1" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Skin tone" }), { target: { value: "🏻" } });
  fireEvent.click(within(list).getAllByRole("option")[0]);
  expect(picked).toEqual(["👎", "👍🏽", "👍🏽"]);
});
