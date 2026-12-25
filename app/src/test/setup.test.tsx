import { render } from "@testing-library/react";
import { useEffect, useState } from "react";
import { expect, it } from "vitest";

let answer = () => {};
let turns = 0;
let queued = false;

/** Once answered, always has another update queued, like a screen still loading. */
function Loading() {
  const [turn, setTurn] = useState(0);
  answer = () => setTurn(1);
  useEffect(() => {
    turns = turn;
    if (turn && turn < 1000) setTurn(turn + 1);
  }, [turn]);
  return null;
}

it("ends while its page is still working", () => {
  render(<Loading />);
  answer(); // outside act(), as an answer from the engine arrives
  setImmediate(() => { queued = true; }); // how React queues its own work here
});

it("starts with nothing left over from the test before it", async () => {
  expect(queued).toBe(true);
  expect(document.body.childElementCount).toBe(0);
  const before = turns;
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(turns).toBe(before);
});
