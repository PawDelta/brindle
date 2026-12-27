"""Screenshot the app's main screens in Edge, on a GitHub runner, and say what could not be reached.

    uv run --no-project --with playwright python scripts/windows/screen_pass.py OUT

Needs brindle installed, `claude` on PATH, `npm ci` done in app/, git, and psmux or tmux.

Real screens run over this machine's daemon and Claude Code, whose model is a stand-in served here,
so no key is used. The app stops at brindle's sign-in until signed in, which a runner can't be
(entitlements are signed by brindle's server): the gate is taken as it is, and after it only
GET /v1/account is answered by this script. Screens that need brindle's server are taken over the
app's fake daemon (app/shots/preview.html), and say so. Writes OUT/results.json and a PNG a screen.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "app"
PORT = 5201
URL = f"http://127.0.0.1:{PORT}"
KEY = "sk-ant-api03-" + "screen" * 15 + "placeholder-not-a-key"
PROMPT = "screen probe: draft a plan, ask me one question, then run one command"
QUESTION = "Which folder should the report go in?"
LONG, SHORT, SETTLE = 90_000, 20_000, 1_500

PLAN = {
    "title": "Screen probe plan",
    "markdown": "Check each screen of the app on Windows.",
    "sections": [
        {"id": "context", "title": "Context", "markdown": "The app runs on Windows. Files: `app/src/App.tsx`."},
        {"id": "goals", "title": "Goals", "markdown": "- Every screen renders\n- Shortcuts say Ctrl"},
        {"id": "proposed-design", "title": "Proposed design", "kind": "mermaid",
         "markdown": "flowchart LR\n  A[Runner] --> B[Daemon] --> C[Edge]"},
        {"id": "open-questions", "title": "Open questions", "markdown": "None."},
    ],
    "decisions": [{"id": "d1", "title": "Which browser stands for the app's webview?", "mine": "edge",
                   "options": [{"id": "edge", "label": "Edge"}, {"id": "chrome", "label": "Chrome"}]}],
    "split": [{"id": "w1", "title": "Take screenshots", "files": ["scripts/windows/screen_pass.py"]}],
}
# What the stand-in model does, one a turn, each once.
SCRIPT = (
    ("mcp__brindle__propose_plan", PLAN),
    ("mcp__brindle__need_user", {"question": QUESTION}),
    ("Bash", {"command": "curl -s http://127.0.0.1:9/probe", "description": "Ask a closed port"}),
)


def reply(asked: dict) -> list[dict]:
    """The model's next content blocks for a request."""
    tools = {t.get("name") for t in asked.get("tools") or []}
    if "mcp__brindle__propose_plan" in tools:
        used = [b.get("name") for m in asked.get("messages", []) if isinstance(m.get("content"), list)
                for b in m["content"] if b.get("type") == "tool_use"]
        for name, given in SCRIPT:
            if name not in used and name in tools:
                return [{"type": "tool_use", "id": f"toolu_probe{len(used)}", "name": name, "input": given}]
    return [{"type": "text", "text": "Screen probe done."}]


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.end_headers()

    do_GET = do_HEAD

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        asked = json.loads(body or b"{}")
        if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
            return self.send(json.dumps({"input_tokens": 10}), "application/json")
        content = reply(asked)
        self.server.asked.append(f"{len(asked.get('messages', []))} messages, "
                                 f"tools {[t.get('name') for t in asked.get('tools') or []]} ->{content[0].get('name') or content[0]['type']}; last: "
                                 f"{json.dumps((asked.get('messages') or [{}])[-1].get('content'))[:600]}")
        stop ="tool_use" if content[0]["type"] == "tool_use" else "end_turn"
        message = {"id": f"msg_probe{len(asked.get('messages', []))}", "type": "message", "role": "assistant",
                   "model": asked.get("model"), "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 10, "output_tokens": 5}}
        if not asked.get("stream"):
            return self.send(json.dumps({**message, "content": content, "stop_reason": stop}), "application/json")
        events = [("message_start", {"message": message})]
        for i, block in enumerate(content):
            tool = block["type"] == "tool_use"
            start = {**block, "input": {}} if tool else {**block, "text": ""}
            delta = ({"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if tool
                     else {"type": "text_delta", "text": block["text"]})
            events += [("content_block_start", {"index": i, "content_block": start}),
                       ("content_block_delta", {"index": i, "delta": delta}), ("content_block_stop", {"index": i})]
        events += [("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None},
                                      "usage": {"output_tokens": 5}}), ("message_stop", {})]
        self.send("".join(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n" for kind, data in events),
                  "text/event-stream")

    def send(self, text: str, kind: str) -> None:
        data = text.encode()
        self.send_response(200)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


# What a screen's text shouldn't say on Windows, and text cut off without an ellipsis.
SCAN = r"""() => {
  const said = document.body.innerText.split("\n").concat(
    [...document.querySelectorAll("[title],[aria-label],[placeholder]")].flatMap((e) =>
      [e.getAttribute("title"), e.getAttribute("aria-label"), e.getAttribute("placeholder")]).filter(Boolean));
  const some = (re) => [...new Set(said.filter((s) => re.test(s)).map((s) => s.trim().slice(0, 160)))];
  const clipped = [...document.querySelectorAll("body *")].filter((e) => {
    if (e.childElementCount || !e.textContent.trim() || !e.clientWidth || e.closest(".sr-only,.xterm")) return false;
    const s = getComputedStyle(e);
    return s.overflowX === "hidden" && s.textOverflow !== "ellipsis" && e.scrollWidth > e.clientWidth + 1;
  }).map((e) => e.textContent.trim().slice(0, 80));
  return {
    mac: some(/[⌘⌥⇧]|\bMac\b|macOS|Finder|\bDock\b|Keychain|menu bar/),
    paths: some(/[A-Za-z]:[\\/]|\\[\w.-]+\\|\/(Users|home|var)\//),
    clipped: [...new Set(clipped)],
    font: getComputedStyle(document.body).fontFamily,
  };
}"""


class Pass:
    def __init__(self, out: Path) -> None:
        self.out = out
        out.mkdir(parents=True, exist_ok=True)
        self.results: list[dict] = []
        self.console: list[str] = []
        base = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()) / f"sp{os.getpid()}"
        self.home, self.repo, self.claude = base / "home", base / "repo", base / "claude"
        self.info: dict = {}
        self.procs: list[subprocess.Popen] = []

    # The engine

    def engine(self, model: str) -> None:
        self.home.mkdir(parents=True)
        self.claude.mkdir()
        (self.repo / ".brindle").mkdir(parents=True)
        (self.repo / "NOTES.md").write_text("# Notes\n", encoding="utf-8")
        (self.repo / ".brindle" / "config.json").write_text(json.dumps({
            "supervisor_profile": "dev.claude-haiku", "local_models": False, "fetch": False}), encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["config", "user.name", "brindle demo"],
                     ["config", "user.email", "demo@brindle.invalid"], ["add", "-A"],
                     ["commit", "-q", "-m", "a file of notes"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True)
        (self.claude / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True, "theme": "dark", "numStartups": 5,
            "customApiKeyResponses": {"approved": [KEY[-20:]], "rejected": []},
            "projects": {self.repo.as_posix(): {"hasTrustDialogAccepted": True,
                                                "hasCompletedProjectOnboarding": True}}}), encoding="utf-8")
        claude_env = {"ANTHROPIC_API_KEY": KEY, "ANTHROPIC_BASE_URL": model, "DISABLE_AUTOUPDATER": "1",
                      "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                      "ENABLE_TOOL_SEARCH": "false"}     # the stand-in calls brindle's tools by name
        (self.claude / "settings.json").write_text(json.dumps({"env": claude_env}), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BRINDLE_", "TMUX", "PSMUX"))}
        env |= claude_env | {"BRINDLE_HOME": str(self.home), "BRINDLE_TMUX_SOCKET": f"sp{os.getpid()}",
                             "BRINDLE_CLAUDE_CONFIG_HOME": str(self.claude), "CLAUDE_CONFIG_DIR": str(self.claude),
                             "BRINDLE_PRO_CREDENTIAL_STORE": "file", "DO_NOT_TRACK": "1",
                             "BRINDLE_NO_ACTIVE_PING": "1"}
        self.start("daemon", [shutil.which("brindle"), "daemon", "--tcp"], env, self.repo)
        self.wait("the daemon", lambda: self.call("/v1/meta"))
        for consent in ("claude.onboarding", "claude.api_key"):
            try:
                self.call("/v1/providers/claude/consent", {"id": consent, "accept": True})
            except OSError as e:
                print(f"consent {consent}: {e}", flush=True)
        env = os.environ | {"E2E_DAEMON_URL": f"http://127.0.0.1:{self.info['port']}",
                            "VITE_BRINDLE_DAEMON_URL": URL, "VITE_BRINDLE_DAEMON_TOKEN": self.info["token"]}
        self.start("vite", [shutil.which("node"), str(APP / "node_modules" / "vite" / "bin" / "vite.js"),
                            "--config", "e2e/real/vite.config.ts", "--host", "127.0.0.1", "--port", str(PORT),
                            "--strictPort"], env, APP)
        self.wait("Vite", lambda: urllib.request.urlopen(f"{URL}/shots/screenPass.html").read())

    def start(self, name: str, argv: list[str], env: dict, cwd: Path) -> None:
        with open(self.out / f"{name}.log", "wb") as log:
            self.procs.append(subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                                               stdout=log, stderr=subprocess.STDOUT))

    def call(self, path: str, body: dict | None = None):
        if not self.info:
            self.info = json.loads((self.home / "daemon.json").read_text(encoding="utf-8"))
        ask = urllib.request.Request(f"http://127.0.0.1:{self.info['port']}{path}",
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {self.info['token']}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(ask) as answer:
            return json.load(answer)

    def wait(self, what: str, look, seconds: int = 120):
        tick, last = threading.Event(), None
        for _ in range(seconds):
            try:
                if found := look():
                    return found
            except (OSError, ValueError, KeyError) as e:
                last = e
            tick.wait(1)
        raise RuntimeError(f"no {what} after {seconds} seconds: {last}")

    # A screen

    def shot(self, page, screen: str, engine: str, do=None, why: str = "") -> bool:
        """``do`` gets to the screen; it is photographed either way."""
        error = ""
        try:
            if do:
                do()
            page.wait_for_timeout(SETTLE)
        except Exception as e:  # noqa: BLE001 - a screen that can't be reached is the finding
            error = f"{type(e).__name__}: {str(e)[:900]}"
        name = f"{engine}-{re.sub(r'[^a-z0-9]+', '-', screen.lower()).strip('-')}.png"
        scan = {}
        try:
            page.screenshot(path=str(self.out / name))
            scan = page.evaluate(SCAN)
        except Exception as e:  # noqa: BLE001
            error = error or f"screenshot: {e}"
        self.results.append({"screen": screen, "engine": engine, "reached": not error, "error": error,
                             "note": why, "file": name, "scan": scan, "console": self.console[-6:]})
        self.console.clear()
        print(("ok   " if not error else "FAIL ") + f"{engine} {screen} {error[:200]}", flush=True)
        return not error

    def page(self, browser, offered: bool = True):
        context = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
        if offered:     # past the first-launch demo offer, as the e2e specs start
            context.add_init_script("localStorage.setItem('brindle.demo.offered', '1')")
        page = context.new_page()
        page.set_default_timeout(SHORT)
        page.on("console", lambda m: m.type == "error" and self.console.append(m.text[:300]))
        page.on("pageerror", lambda e: self.console.append(f"pageerror: {str(e)[:300]}"))
        return page

    # The real engine

    def real(self, browser) -> None:
        page = self.page(browser, offered=False)
        app = f"{URL}/shots/screenPass.html"
        self.shot(page, "Sign-in (first run)", "real",
                  lambda: (page.goto(app), page.get_by_test_id("signin-gate").wait_for(timeout=LONG)))

        def account(route):
            if route.request.method != "GET":
                return route.continue_()
            route.fulfill(json={"signed_in": True, "name": "probe", "plan": "free"})

        page.context.route(re.compile(r".*/v1/account(\?.*)?$"), account)
        self.shot(page, "First run: setup step 1", "real",
                  lambda: (page.reload(), page.get_by_test_id("onboarding").wait_for(timeout=LONG)))
        self.onboarding(page)

        side = page.get_by_test_id("sidebar")
        mod = "Meta" if sys.platform == "darwin" else "Control"
        self.shot(page, "New session", "real", lambda: (
            page.goto(app), side.wait_for(timeout=LONG), page.wait_for_timeout(SETTLE),
            page.keyboard.press(f"{mod}+n"), page.get_by_role("region", name="New session").wait_for()))

        started = {}

        def start():
            started.update(self.call("/v1/sessions", {"repo": str(self.repo), "prompt": PROMPT, "name": "screen probe",
                                                      "provider": "claude", "watch": False}))
            row = side.locator('[data-testid^="tree-session-"]').get_by_test_id("session-title").first
            row.wait_for(timeout=LONG)
            row.click()
            page.get_by_test_id("terminal").first.wait_for(timeout=LONG)
            # Until the model's script has run out: the command waits on the person.
            page.wait_for_timeout(45_000)

        self.shot(page, "Session with its terminal view", "real", start)
        print(f"session: {json.dumps(started)[:400]}", flush=True)
        self.diagnose()
        send = page.get_by_role("button", name=re.compile("^Send")).first
        self.shot(page, "New session: shortcut from a session's terminal", "real", lambda: (
            page.get_by_test_id("terminal").first.click(), page.keyboard.press(f"{mod}+n"), send.wait_for()))
        self.shot(page, "New session: shortcut from the sidebar", "real", lambda: (
            side.get_by_role("heading", name="Sessions").click(), page.keyboard.press(f"{mod}+n"), send.wait_for()))
        self.shot(page, "Inbox","real", lambda: (
            page.get_by_test_id("inbox-link").click(), page.get_by_test_id("inbox-row").first.wait_for()))
        self.shot(page, "Library", "real", lambda: (
            page.get_by_test_id("library-button").click(),
            page.get_by_test_id(re.compile("^library-(list|board)$")).first.wait_for()))
        self.shot(page, "Library: board", "real", lambda: (
            page.get_by_role("button", name="Board").or_(page.get_by_role("tab", name="Board")).first.click(),
            page.get_by_test_id("library-board").wait_for()))
        self.shot(page, "Plan reader", "real", lambda: (
            page.get_by_test_id("library-board").get_by_text("Screen probe plan").first.click(),
            page.get_by_role("button", name="Open the plan").click(),
            page.get_by_test_id("plan-reader").wait_for()))
        self.settings(page, app)
        page.context.close()

    def diagnose(self) -> None:
        """What brindle and the pane say of the session, for a session that didn't come to its screen."""
        said = []
        try:
            with closing(sqlite3.connect(f"{(self.home / 'brindle.db').as_uri()}?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                agents = [dict(row) for row in db.execute("SELECT * FROM agents")]
                said += [f"agent: {json.dumps(agent, default=str)[:3000]}" for agent in agents]
                said += [f"event: {tuple(row)}" for row in db.execute("SELECT * FROM events ORDER BY id")]
            mux = shutil.which("psmux") or shutil.which("tmux")
            for agent in agents:
                done = subprocess.run([mux, "-L", f"sp{os.getpid()}", "capture-pane", "-p", "-S", "-200", "-t",
                                       str(agent.get("tmux_window"))], capture_output=True, encoding="utf-8",
                                      errors="replace")
                said.append(f"pane of {agent.get('id')}:\n{done.stdout}\n{done.stderr}")
        except Exception:  # noqa: BLE001 - diagnostics only
            said.append(traceback.format_exc())
        (self.out / "session.txt").write_text("\n".join(said), encoding="utf-8")

    def onboarding(self, page) -> None:
        """Each later step of the first run, as far as its own buttons lead."""
        onboarding = page.get_by_test_id("onboarding")
        seen = set()
        for number in range(2, 9):
            try:
                if not onboarding.count():
                    return
                seen.add(onboarding.first.get_attribute("data-step"))
                pressed = False
                for label in ("Continue", "Next", "Skip for now", "Skip", "Start", "Done"):
                    button = page.get_by_role("button", name=label, exact=True)
                    if button.count() and button.first.is_enabled():
                        button.first.click()
                        pressed = True
                        break
                page.wait_for_timeout(4_000)
                step = onboarding.first.get_attribute("data-step") if onboarding.count() else None
                if not pressed or step in seen:
                    return
                self.shot(page, f"First run: setup step {number} ({step or 'welcome and tour'})", "real")
            except Exception:  # noqa: BLE001 - the steps already taken stay
                traceback.print_exc()
                return

    def settings(self, page, app: str) -> None:
        side = page.get_by_test_id("sidebar")
        loaded = {"Agents": "Task size", "General": "Your settings", "Workers & providers": "Connection details"}

        def open_rail():
            page.goto(app)
            page.evaluate("localStorage.setItem('brindle.onboarded', '1')")
            page.goto(app)
            side.wait_for(timeout=LONG)
            page.wait_for_timeout(SETTLE)
            side.get_by_role("button", name="Settings").first.click()

        for label in ("Agents", "General", "Workers & providers", "Permissions", "Plan format",
                      "Storage", "Privacy", "Project", "About", "Usage", "Account"):
            took: list[float] = []

            def go(label=label):
                entry =side.get_by_role("button", name=label, exact=True).or_(
                    side.get_by_role("link", name=label, exact=True)).or_(side.get_by_text(label, exact=True))
                if not entry.count():
                    open_rail()
                entry.first.click()
                if label in loaded:     # what the engine has to answer before the page is there
                    began = time.monotonic()
                    page.get_by_text(loaded[label], exact=True).first.wait_for(timeout=LONG)
                    took.append(time.monotonic() - began)
                page.wait_for_timeout(2_500)

            name = "Agents" if label == "Agents" else f"Settings: {label}"
            note = "GET /v1/account is this script's answer" if label == "Account" else ""
            self.shot(page, name, "real", go, note)
            if took:
                self.results[-1]["seconds"] = round(took[0], 1)
                print(f"     {name} loaded in {took[0]:.1f} s", flush=True)

    # The fake daemon

    def fake(self, browser) -> None:
        def scene(name: str, screen: str, then=None, path: str = ""):
            page = self.page(browser)

            def go():
                page.goto(f"{URL}/shots/{path or f'preview.html?scene={name}&theme=dark'}")
                if not path:
                    page.wait_for_function(
                        "document.documentElement.dataset.ready !== undefined || "
                        "document.documentElement.dataset.setupError !== undefined", timeout=LONG)
                    failed = page.evaluate("document.documentElement.dataset.setupError")
                    if failed is not None:
                        raise RuntimeError(f"the preview couldn't be set up: {failed}")
                page.wait_for_timeout(4_000)
                if then:
                    then(page)

            self.shot(page, screen, "fake", go)
            page.context.close()

        def channel(page):
            page.locator('[data-place="chat"]').click()
            page.locator('button[data-conv="c_general"]').click()
            page.get_by_role("region", name="#general").wait_for()

        def attach(page):
            channel(page)
            composer = page.get_by_test_id("composer")
            composer.get_by_test_id("chat-file-picker").set_input_files(
                [{"name": f"notes-{n}.txt", "mimeType": "text/plain", "buffer": b"a note"} for n in (1, 2, 3)])
            composer.get_by_test_id("attachment-chip").nth(2).wait_for()

        def message(page):
            channel(page)
            # The scene's two people are marked as already in: nobody would be offered.
            page.evaluate("window.fake.data.chat.people.forEach((p) => delete p.member)")
            page.get_by_role("button", name="New message").click()
            sheet = page.get_by_test_id("create-channel")
            sheet.locator("select").select_option(index=1)
            sheet.get_by_role("button", name="Add", exact=True).click()
            sheet.get_by_role("button", name="Start").click()
            page.get_by_test_id("composer").wait_for()

        scene("chat", "Team chat: channel", channel)
        scene("chat", "Team chat: direct message", message)
        scene("chat", "Team chat: plans panel", lambda page: (
            channel(page),
            page.get_by_test_id("channel-header").get_by_role("button", name="Plans", exact=True).click(),
            page.get_by_test_id("plans-panel").wait_for()))
        scene("chat", "Team chat: attachments", attach)
        scene("media-calendar", "Media: calendar", path="media-calendar.html?theme=dark&view=calendar")
        scene("media-composer", "Media: composer", path="media-composer.html?theme=dark&scene=new")
        scene("media-review", "Media: review", path="media-composer.html?theme=dark&scene=review")
        scene("media-setup", "Media: setup")
        for name, screen in (("plan-parts-panel", "Plan parts: panel"), ("plan-parts-board", "Plan parts: board"),
                             ("account", "Account (signed in)"), ("account-signed-out", "Account (signed out)"),
                             ("flow", "First run walkthrough"), ("session", "Session with its terminal view"),
                             ("inbox", "Inbox"), ("library-board", "Library: board"), ("library-plan", "Plan reader"),
                             ("agents", "Agents"), ("settings", "Settings")):
            scene(name, screen)

    def run(self) -> None:
        model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        model.asked = []
        threading.Thread(target=model.serve_forever, daemon=True).start()
        try:
            self.engine(f"http://127.0.0.1:{model.server_address[1]}")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                for part in (self.real, self.fake):
                    try:
                        part(browser)
                    except Exception:  # noqa: BLE001 - what was taken is still written
                        traceback.print_exc()
                browser.close()
        finally:
            (self.out / "results.json").write_text(json.dumps(
                {"platform": sys.platform, "screens": self.results}, indent=2), encoding="utf-8")
            (self.out / "model.log").write_text("\n".join(model.asked), encoding="utf-8")
            for proc in reversed(self.procs):
                proc.terminate()
            model.shutdown()


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    Pass(Path(sys.argv[1]).resolve()).run()
