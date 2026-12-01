// The page's side of the bridge to the host, run inside the visual prelude (visual_scheme.rs `prelude`).
// Also loaded as it is by the vitest suite (app/src/screens/Session/Visuals/NativeFrame.test.tsx), so it stays plain JS.
// `message` is the page's own <URL>/message, `max` the most the shell takes in one message (MAX_BYTES).
// Answers `send(payload, failed?)`: one POST to the shell; `failed` runs if it can't go.
(message, max) => {
  // A keepalive request (so an Esc or a choice still goes while the page unloads) may carry at most
  // 64 KiB in flight, and WebKit refuses a bigger one outright: a snapshot is far bigger, so it goes
  // as an ordinary request. Under the cap with room for another message in flight.
  const KEEPALIVE = 32 * 1024;
  const send = (payload, failed) => {
    const fail = () => { if (failed) failed(); };
    let body;
    try { body = JSON.stringify(payload); } catch (_) { return fail(); }
    const size = new Blob([body]).size;
    if (size > max) return fail();
    try {
      fetch(message, { method: "POST", mode: "no-cors", keepalive: size <= KEEPALIVE, body }).catch(fail);
    } catch (_) { fail(); }
  };
  // The host asks for the rendered DOM; the daemon sanitises what comes back. One that can't be
  // posted says so, so the host's Export shows why instead of waiting on it. Either answer carries
  // the ask's attempt: the shell and the host drop one that answers an earlier ask.
  window.addEventListener("message", (event) => {
    if (event.origin !== "brindle://host" || !event.data || event.data.type !== "brindle.snapshot.request") return;
    const attempt = event.data.attempt;
    send({ type: "brindle.snapshot", attempt, html: document.documentElement.outerHTML },
      () => send({ type: "brindle.snapshot.failed", attempt }));
  });
  return send;
}
