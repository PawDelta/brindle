import { expect, it } from "vitest";
import { guard, toCsv, toXlsx } from "./exportFile";

it.each(["=1+1", "+cmd", "-2", "@SUM(A1)", "\tx", "\rx"])("a cell starting %j is kept as text, not a formula", (text) => {
  expect(guard(text)).toBe(`'${text}`);
});

it("writes numbers as they are and unknown measures as empty cells", () => {
  expect(toCsv([["a", "b", "c"], [3, null, "x,\"y\""]])).toBe('a,b,c\r\n3,,"x,""y"""\r\n');
});

it("writes a real .xlsx zip whose sheets carry the table, with the formula guard applied", () => {
  const bytes = toXlsx([{ name: "Table", rows: [["=evil", 12, "a\u0001b"]] }]);
  const text = new TextDecoder("latin1").decode(bytes);

  expect(text.startsWith("PK\u0003\u0004")).toBe(true);
  expect(text).toContain("xl/worksheets/sheet1.xml");
  expect(text).toContain("&apos;=evil");
  expect(text).toContain(">ab<");     // a character XML forbids is left out
});
