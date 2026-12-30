import { act, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import { InboxPreview } from "./InboxPreview";

it("loads an inert preview when visible and ignores a stale revision", async () => {
  let visible!: IntersectionObserverCallback;
  vi.stubGlobal("IntersectionObserver", class {
    constructor(callback: IntersectionObserverCallback) { visible = callback; }
    observe() {}
    disconnect() {}
  });
  let first!: (html: string) => void;
  let second!: (html: string) => void;
  const visualPage = vi.fn().mockImplementationOnce(() => new Promise<string>((resolve) => { first = resolve; }))
    .mockImplementationOnce(() => new Promise<string>((resolve) => { second = resolve; }));
  const client = { visualPage } as unknown as DaemonClient;
  const view = render(<InboxPreview client={client} id="v1" rev={1} />);
  expect(screen.queryByTitle("Design preview")).toBeNull();
  act(() => visible([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver));
  view.rerender(<InboxPreview client={client} id="v1" rev={2} />);
  await act(async () => first("<p>Old</p>"));
  expect(screen.queryByTitle("Design preview")).toBeNull();
  await act(async () => second('<p>New</p><script>bad()</script>'));
  const frame = screen.getByTitle<HTMLIFrameElement>("Design preview");
  expect(frame.srcdoc).toContain("New");
  expect(frame.srcdoc).not.toContain("<script");
  expect(frame.getAttribute("sandbox")).toBe("");
  view.unmount();
  vi.unstubAllGlobals();
});
