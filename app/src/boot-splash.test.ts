import { clearMocks, mockIPC } from "@tauri-apps/api/mocks";
import { act } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import html from "../index.html?raw";

it("shows the splash before JavaScript and replaces it when the desktop app mounts", async () => {
  const page = new DOMParser().parseFromString(html, "text/html");
  const root = page.querySelector("#root")!;
  const splash = root.querySelector("[data-boot-splash]");
  expect(splash?.querySelector("svg")).toBeTruthy();
  expect(splash?.querySelector(".onb-bar > i")).toBeTruthy();

  document.body.append(root);
  vi.stubGlobal("isTauri", true);
  // The terminal probes canvas on import. This test runs without a renderer.
  const canvas = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  // Hold the engine startup open so the app's first screen stays mounted.
  const pending = new Promise<never>(() => {});
  mockIPC(() => pending);
  try {
    await act(async () => { await import("./main"); });
    expect(root.contains(splash)).toBe(false);
    expect(root.querySelector('[data-testid="starting"]')).toBeTruthy();
  } finally {
    clearMocks();
    canvas.mockRestore();
    vi.unstubAllGlobals();
    root.remove();
  }
});
