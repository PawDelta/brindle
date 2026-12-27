// Up and down step a kept doc's History (KeptVisuals.tsx), but keys pressed inside the page never
// reach the host: forward them as brindle.step, unless the page wants them (it took the key, a
// control has the focus, or there is something there to scroll). Run inside the visual prelude
// (visual_scheme.rs `prelude`) with its `send`.
(send) => {
  const own = "input, textarea, select, video, audio, [contenteditable]:not([contenteditable='false']), "
    + "[role=slider], [role=listbox], [role=menu], [role=radiogroup], [role=tablist], [role=grid]";
  // WebKit scrolls what was last pressed, even with the focus left on the body.
  let pressed = null;
  window.addEventListener("pointerdown", (event) => { pressed = event.target; }, true);
  const scrolls = (from) => {
    for (let el = from; el instanceof Element; el = el.parentElement) {
      if (el.scrollHeight <= el.clientHeight) continue;
      const overflow = getComputedStyle(el).overflowY;
      if (el === document.scrollingElement ? overflow !== "hidden" : overflow === "auto" || overflow === "scroll") return true;
    }
    return false;
  };
  const step = (event) => {
    // A page that stopped an arrow on the way here leaves this waiting for whatever key is next.
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    if (event.target instanceof Element && event.target.closest(own)) return;
    if (scrolls(event.target) || scrolls(pressed) || scrolls(document.scrollingElement)) return;
    send({ type: "brindle.step", dir: event.key === "ArrowUp" ? "up" : "down" });
  };
  window.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    // Added now, so it runs after every listener the page has and sees whether one took the key.
    window.removeEventListener("keydown", step);
    window.addEventListener("keydown", step, { once: true });
  }, true);
}
