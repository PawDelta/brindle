import { describe, expect, it } from "vitest";
import { pickerOrder } from "./RepoSelect";

const repo = (name: string, last_used: number | null, demo = false) => ({ repo_root: `/r/${name}`, name, last_used, demo });

describe("pickerOrder", () => {
  it("leads with the three last used, then the rest A-Z, practice repos last", () => {
    const listed = [repo("old", 1), repo("demo", 9, true), repo("zeta", 5), repo("alpha", 2), repo("mid", 4), repo("beta", 3), repo("legacy", null)];
    expect(pickerOrder(listed).map((r) => r.name)).toEqual(["zeta", "mid", "beta", "alpha", "legacy", "old", "demo"]);
  });
});
