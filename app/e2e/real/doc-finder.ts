import { expect, type Page } from "@playwright/test";

/* Link the Library document `doc` to the message being written: the finder must offer it once. */
export async function linkDoc(p: Page, doc: string) {
  await p.getByRole("button", { name: "Add to message" }).click();
  await p.getByRole("button", { name: "Link a Library document" }).click();
  const offered = p.getByRole("dialog", { name: "Find a Library document" }).locator(`[role="option"][data-doc="${doc}"]`);
  await expect(offered).toHaveCount(1);
  await offered.click();
  await expect(p.getByTestId("library-linked")).toHaveAttribute("data-doc", doc);
}
