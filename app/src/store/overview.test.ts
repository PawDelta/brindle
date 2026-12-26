import { expect, it } from "vitest";
import type { AgentDTO } from "../api/schema";
import { rootOf } from "./overview";

it("finds every agent's session without going over the whole list again for each one", () => {
  let reads = 0;
  const agents = Array.from({ length: 200 }, (_, i) => ({
    get id() { reads++; return `a${i}`; },
    parent_id: i % 2 ? `a${i - 1}` : null,
  }) as AgentDTO);
  const roots = Array.from({ length: 200 }, (_, i) => rootOf(agents, `a${i}`));
  expect(roots).toEqual(agents.map((_, i) => `a${i - (i % 2)}`));
  // Building the lookup per question reads 200 ids 200 times.
  expect(reads).toBeLessThan(200 * 10);
});
