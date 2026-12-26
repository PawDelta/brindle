import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { CliStatus } from "../../../store/overview";
import { Header, type HeaderProps } from "./Header";

afterEach(cleanup);

const working: CliStatus = { glyph: "●", label: "working", style: "busy", needs: false };

function header(agent: Partial<HeaderProps["agent"]>, status = working) {
  render(<Header agent={{ id: "dev1", status: "processing", ...agent }} name="developer" model="Claude Sonnet 5.5" status={status} since="38s" />);
}

describe("native header", () => {
  it("shows a billed route's tokens and estimated cost", () => {
    header({ route: "Bedrock us-east-1", local: false, tokens_total: 48_200, cost_usd: 0.31, cost_as_of: "2026-12-03" });
    expect(screen.getByTestId("native-route").textContent).toBe("Bedrock us-east-1");
    expect(screen.getByTestId("native-tokens").textContent).toBe("48k");
    expect(screen.getByTestId("native-cost").textContent).toBe("$0.31");
  });

  it("shows tokens and no cost for a model on this machine", () => {
    header({ route: "Ollama", local: true, tokens_total: 912, cost_usd: 0 });
    expect(screen.getByTestId("native-meter").dataset.local).toBe("true");
    expect(screen.getByTestId("native-tokens").textContent).toBe("912");
    expect(screen.queryByTestId("native-cost")).toBeNull();
  });

  it("marks the state as needing the person only when it does", () => {
    header({ route: "Ollama", local: true, status: "waiting" }, { glyph: "◆", label: "waiting on you", style: "alert", needs: true });
    expect(screen.getByTestId("native-state").dataset.needs).toBe("true");
    expect(screen.getByRole("img", { name: "waiting on you" })).toBeTruthy();
  });
});
