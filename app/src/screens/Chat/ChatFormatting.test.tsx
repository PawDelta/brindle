import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { openExternal } from "../../api/open";
import { chatPlainText } from "../Knowledge/Markdown";
import { Composer } from "../Session/Chat/Composer";
import { ChatProse } from "./ChatProse";

afterEach(() => localStorage.clear());
vi.mock("../../api/open", () => ({ openExternal: vi.fn(async () => {}) }));

it("renders chat formatting, preserves line breaks and keeps unsafe addresses inert", () => {
  const { container } = render(<ChatProse
    text={"__bold__ <u>@ana</u> [site](https://example.com/page) [unsafe](javascript:alert(1)) [email](mailto:ana@example.com) <img src=x>\nwww.example.org/@ana\n- item"}
    renderText={(text, key) => text === "@ana" ? <span key={key} data-mention>{text}</span> : text} />);
  expect(container.querySelector("strong")?.textContent).toBe("bold");
  expect(container.querySelector("u [data-mention]")?.textContent).toBe("@ana");
  expect(container.querySelectorAll("[data-mention]")).toHaveLength(1);
  const site = screen.getByRole("link", { name: "site" });
  expect(site.title).toBe("https://example.com/page");
  expect(fireEvent.click(site)).toBe(false);
  const email = screen.getByRole("link", { name: "email" });
  expect(email.getAttribute("href")).toBe("mailto:ana@example.com");
  expect(screen.getByRole("link", { name: "www.example.org/@ana" }).getAttribute("href")).toBe("https://www.example.org/@ana");
  expect(screen.getAllByRole("link")).toHaveLength(3);
  expect(container.textContent).toContain("[unsafe](javascript:alert(1))");
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector("p br")).toBeTruthy();
  expect(screen.getByRole("listitem").textContent).toBe("item");
});

it("opens an address with characters the desktop's open_url refuses in their encoded form", () => {
  render(<ChatProse text="https://example.com/search?q={name}|all" />);
  fireEvent.click(screen.getByRole("link"));
  expect(openExternal).toHaveBeenLastCalledWith("https://example.com/search?q=%7Bname%7D%7Call", undefined);
});

it.each([
  ["[https://example.com]", "https://example.com/"],
  ["[https://example.com/path].", "https://example.com/path"],
  ["([http://[::1]:8080/a[1]])", "http://[::1]:8080/a[1]"],
])("links the address alone in %j", (text, href) => {
  const { container } = render(<ChatProse text={text} />);
  expect(screen.getByRole("link").getAttribute("href")).toBe(href);
  expect(container.textContent).toBe(text);
});

it("reduces live and clipped preview formatting to visible text", () => {
  expect(chatPlainText("…notes](https://example.com) <u>and [the agenda](https://example.com)</u> and [the debrief](https://exa…"))
    .toBe("…notes and the agenda and the debrief…");
  expect(chatPlainText("__init__.py and __this__.")).toBe("__init__.py and this.");
  expect(chatPlainText("handlers[name](event) [spec](docs/spec.md)")).toBe("handlers[name](event) [spec](docs/spec.md)");
});

it("leaves a Mac's own Ctrl+K to the text field", () => {
  const platform = vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
  render(<Draft initial="words" />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  fireEvent.keyDown(box, { key: "k", ctrlKey: true });
  expect(box.value).toBe("words");
  fireEvent.keyDown(box, { key: "k", metaKey: true });
  expect(box.value).not.toBe("words");
  platform.mockRestore();
});

function Draft({ initial = "" }: { initial?: string }) {
  const [text, setText] = useState(initial);
  return <Composer compact="message" draftKey="chat-format-test" placeholder="Message"
    value={text} onText={setText} onSend={() => {}} />;
}

it("toggles the toolbar and remembers its state across composers", () => {
  const { unmount } = render(<Draft initial="words" />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  const toggle = screen.getByRole("button", { name: "Formatting" });
  expect(screen.queryByRole("toolbar")).toBeNull();
  box.setSelectionRange(0, box.value.length);
  fireEvent.click(toggle);
  fireEvent.click(screen.getByRole("button", { name: "Bold" }));
  expect(box.value).toBe("**words**");
  expect(document.activeElement).toBe(box);
  fireEvent.click(screen.getByRole("button", { name: "Bold" }));
  expect(box.value).toBe("words");
  unmount();
  render(<Draft />);
  expect(screen.getByRole("toolbar")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Formatting" }));
  expect(screen.queryByRole("toolbar")).toBeNull();
});

it("consumes the link shortcut in the field with the toolbar closed", () => {
  render(<Draft initial="notes" />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(0, box.value.length);
  const appShortcut = vi.fn();
  window.addEventListener("keydown", appShortcut);
  try {
    fireEvent.keyDown(box, { key: "k", ctrlKey: true });
    expect(box.value).toBe("[notes](https://)");
    expect(box.value.slice(box.selectionStart, box.selectionEnd)).toBe("https://");
    expect(appShortcut).not.toHaveBeenCalled();
  } finally {
    window.removeEventListener("keydown", appShortcut);
  }
});

it.each([
  ["see [draft]", "see [draft]"],
  ["two\nlines", "two lines"],
  ["1] first", "1] first"],
])("links %j so that it shows as a link", (picked, shown) => {
  render(<Draft initial={picked} />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(0, picked.length);
  fireEvent.keyDown(box, { key: "k", ctrlKey: true });
  render(<ChatProse text={box.value.replace("https://", "https://example.com")} />);
  expect(screen.getByRole("link").textContent).toBe(shown);
  fireEvent.keyDown(box, { key: "k", ctrlKey: true });
  expect(box.value).toBe(shown);
});

it("adds bold around italic so that both show, and takes the bold off again", () => {
  render(<Draft initial="*snake_case*" />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(0, box.value.length);
  fireEvent.keyDown(box, { key: "b", ctrlKey: true });
  const { container } = render(<ChatProse text={box.value} />);
  expect(container.querySelector("strong em")?.textContent).toBe("snake_case");
  expect(container.textContent).toBe("snake_case");
  fireEvent.keyDown(box, { key: "b", ctrlKey: true });
  expect(box.value).toBe("*snake_case*");
});

it("continues a numbered list and exits on an empty item", () => {
  render(<Draft initial="3. third" />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(box.value.length, box.value.length);
  fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
  expect(box.value).toBe("3. third\n4. ");
  fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
  expect(box.value).toBe("3. third\n");
});

it("italicizes a name with underscores so that it shows, and takes it off again", () => {
  render(<Draft initial="snake_case" />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(0, box.value.length);
  fireEvent.keyDown(box, { key: "i", ctrlKey: true });
  const { container } = render(<ChatProse text={box.value} />);
  expect(container.querySelector("em")?.textContent).toBe("snake_case");
  fireEvent.keyDown(box, { key: "i", ctrlKey: true });
  expect(box.value).toBe("snake_case");
});

it("toggles italic across list items and paragraphs without changing the blocks", () => {
  const initial = "- one\n- two\n\nparagraph\n\nlast";
  render(<Draft initial={initial} />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(0, box.value.length);
  fireEvent.click(screen.getByRole("button", { name: "Formatting" }));
  const italic = screen.getByRole("button", { name: "Italic" });
  fireEvent.click(italic);
  expect(box.value).toBe("- _one_\n- _two_\n\n_paragraph_\n\n_last_");
  fireEvent.click(italic);
  expect(box.value).toBe(initial);

  fireEvent.change(box, { target: { value: "- _one_\n- two" } });
  box.setSelectionRange(0, box.value.length);
  fireEvent.click(italic);
  expect(box.value).toBe("- _one_\n- _two_");
  fireEvent.click(italic);
  expect(box.value).toBe("- one\n- two");
});
