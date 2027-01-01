import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useId, useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { openExternal } from "../../api/open";
import { chatPlainText } from "../Knowledge/Markdown";
import { Composer } from "../Session/Chat/Composer";
import { ChatProse } from "./ChatProse";
import { chatPreview } from "./chatPreview";
import { MessageRow } from "./MessageRow";
import type { DaemonClient } from "../../api/client";

afterEach(() => localStorage.clear());
vi.mock("../../api/open", () => ({ openExternal: vi.fn(async () => {}) }));

it("inserts a picked emoji at the caret and returns focus to the draft", async () => {
  render(<Draft initial="ab" />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(1, 1);
  fireEvent.click(screen.getByRole("button", { name: "Add emoji" }));
  const search = screen.getByRole("combobox", { name: "Search emoji" });
  fireEvent.change(search, { target: { value: "grinning face" } });
  fireEvent.click(await screen.findByRole("option", { name: /^grinning face$/i }));
  expect(box.value).toBe("a😀b");
  expect(box.selectionStart).toBe("a😀".length);
  expect(document.activeElement).toBe(box);

  fireEvent.click(screen.getByRole("button", { name: "Expand message" }));
  const expanded = screen.getByRole<HTMLTextAreaElement>("textbox");
  expanded.setSelectionRange(3, 4);
  fireEvent.click(screen.getByRole("button", { name: "Add emoji" }));
  const recent = screen.getByRole("combobox", { name: "Emoji group" });
  fireEvent.change(recent, { target: { value: "-1" } });
  fireEvent.click(await screen.findByRole("option", { name: /^grinning face$/i }));
  expect(expanded.value).toBe("a😀😀");
  expect(document.activeElement).toBe(expanded);
});

it("shows brindle's emoji in the message box before it is sent", async () => {
  render(<Draft initial="nice " />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  expect(screen.queryByTestId("typed-emoji")).toBeNull();
  fireEvent.change(box, { target: { value: "nice 😀 work" } });
  const typed = screen.getByTestId("typed-emoji");
  await waitFor(() => expect(typed.querySelector("img")?.src).toMatch(/^data:image\/svg/));
  expect(typed.textContent).toBe("nice 😀 work\u200b");
  // Hidden outright: the Mac's web view painted it behind our art when it was only transparent.
  expect(getComputedStyle(within(typed).getByText("😀")).visibility).toBe("hidden");
  expect(box.value).toBe("nice 😀 work");
  fireEvent.change(box, { target: { value: "nice" } });
  expect(screen.queryByTestId("typed-emoji")).toBeNull();
  // Drawing thousands of pictures, or a huge paste, again on each keystroke makes typing lag.
  for (const value of ["😀".repeat(4096), `${"word ".repeat(20_000)}😀`]) {
    fireEvent.change(box, { target: { value: "😀" } });
    expect(screen.getByTestId("typed-emoji")).toBeTruthy();
    fireEvent.change(box, { target: { value } });
    expect(screen.queryByTestId("typed-emoji")).toBeNull();
  }
});

it("preserves emoji sequences and literal code when rendering a highlighted preview", () => {
  const preview = chatPreview("**task** 1️⃣ `1️⃣`\n```text\n1️⃣\n```");
  const { container } = render(preview.render((text) => text === "task " ? <mark>{text.trim()}</mark> : text));
  expect(container.querySelector("mark")?.textContent).toBe("task");
  expect(screen.getAllByRole("img", { name: "1️⃣" })).toHaveLength(1);
  expect(container.textContent).toContain("1️⃣ 1️⃣");
  expect(container.textContent?.match(/1️⃣/g)).toHaveLength(3);
});

it.each([
  ["```npm test``` fails on main", "npm test fails on main"],
  ["…echo **target** `_literal_`\n```\nand **then**", "…echo **target** `_literal_`\n```\nand **then**"],
  ["…and **then**\n```sh\necho **target**", "…and then\n\necho **target**"],
])("preserves preview text when a triple-backtick line is not an opening fence (%j)", (source, expected) => {
  expect(chatPreview(source).text).toBe(expected);
});

it.each([
  ["see\n~~~\n**kept** @ana", "**kept** @ana"],
  ["type ` first\n```\n**kept**\n```\nthen ` again", "**kept**"],
  ["```python example\n**kept** @ana\n````\n_after_", "**kept** @ana"],
  ["~~~\r**kept**\r~~~\r_after_", "**kept**"],
])("keeps the code of a preview that ends inside it, or has stray backticks around it (%j)", (source, code) => {
  const preview = chatPreview(source);
  expect(preview.text).toContain(code);
  expect(preview.text).not.toMatch(/[\u{F0000}-\u{FFFFD}]/u);
  const { container } = render(<>{preview.render((text, inCode) => inCode ? <code>{text}</code> : text)}</>);
  expect(container.querySelector("code")?.textContent).toContain(code);
  expect(preview.text).not.toContain("_after_");   // prose again once the block has ended
});

it("shows a line that has its own closing backticks as text", () => {
  const { container } = render(<ChatProse text={"```npm test``` fails\non main"} />);
  expect(container.textContent).toContain("fails");
  expect(container.textContent).toContain("on main");
  expect(container.querySelector("pre")).toBeNull();
});

it("renders sent emoji art beside mentions and links and leaves code as Unicode", async () => {
  const { container } = render(<MessageRow me="u_ana" client={{} as DaemonClient} navigate={() => {}} message={{
    seq: 1, text: "**😀 @ana** [site](https://example.com) `😀`\n\n```\n😀\n```",
    mentions: [{ handle: "ana", sub: "u_ana" }],
  }} />);
  const art = await screen.findByRole("img", { name: "😀" });
  await vi.waitFor(() => expect(art.querySelector("img")?.src).toMatch(/^data:image\/svg\+xml,/));
  expect(art.closest("strong")?.querySelector('[data-mention="you"]')?.textContent).toBe("@ana");
  expect(screen.getByRole("link", { name: "site" }).getAttribute("href")).toBe("https://example.com/");
  expect(container.querySelector("code")?.textContent).toBe("😀");
  expect(container.querySelector("pre")?.textContent).toBe("😀");
});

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

it.each([
  ["**@**here", [], false],
  ["@ana**hello**", ["ana"], false],
  ["__@ana__ and *@here*", ["ana"], true],
  ["see `@here` and `@ana`", [], false],
  ["```py\n@here\n```\n@ana", ["ana"], false],
  ["a stray ` here\n\n@ana and another `", ["ana"], false],
  ["> `example\n> @here`", [], false],
  ["````md\n```\n@here\n```\n````\n@ana", ["ana"], false],
  ["- **@ana**\n> ask @here", ["ana"], true],
  ["**@anaé** and @here.example", [], false],
  ["Thanks @Ana. Tell @here.", ["ana"], true],
])("notifies the people %j shows as mentioned", async (text, named, here) => {
  const onSend = vi.fn(async (_message: { mentions: { handle: string }[]; here: boolean }) => {});
  render(<Composer compact="message" draftKey={text} placeholder="Message" value={text} onText={() => {}} onSend={onSend}
    people={{ repliesReach: false, here: true, people: [{ key: "u_ana", name: "ana", group: "member" }] }} />);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Send" })); });
  const [sent] = onSend.mock.calls[0];
  expect([sent.mentions.map((m) => m.handle), sent.here]).toEqual([named, here]);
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
  const key = useId();
  const [text, setText] = useState(initial);
  return <Composer compact="message" draftKey={key} placeholder="Message"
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
  ["C:\\files\\", "C:\\files\\"],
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

it("makes part of a file's name bold and leaves its underscores", () => {
  render(<Draft initial="__init__.py" />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(2, 6);
  fireEvent.keyDown(box, { key: "b", ctrlKey: true });
  expect(box.value).toBe("__**init**__.py");
});

it("leaves a numbered line in a code block as it is on a new line", () => {
  render(<Draft initial={"```\n1. one"} />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  box.setSelectionRange(box.value.length, box.value.length);
  expect(fireEvent.keyDown(box, { key: "Enter", shiftKey: true })).toBe(true);   // left to the text field
  expect(box.value).toBe("```\n1. one");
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
