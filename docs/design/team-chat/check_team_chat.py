"""Checks for the team chat mock-up (docs/design/team-chat/mock.html).

With no arguments: exit 0 only if the mock-up carries every data-screen value
and no src or href attribute points at the network.

With --review: exit 0 only if design/team-chat/team-chat-review.md exists and has at
least 12 headings starting "## Task", each followed, before the next heading,
by a line starting "Outcome:".

Standard library only.
"""

import sys
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).resolve().parent
MOCKUP = HERE / "mock.html"
REVIEW = HERE.parents[2] / "design" / "team-chat" / "team-chat-review.md"

SCREENS = [
    "sidebar", "channel", "thread", "dm", "active-work", "picker", "ask",
    "tell", "inbox", "permission", "transcript", "notifications",
    "org-settings", "slack", "a2a", "members", "session-tag", "backlog",
]
MIN_TASKS = 12


class Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.screens = set()
        self.remote = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            value = value or ""
            if name == "data-screen":
                self.screens.add(value.strip())
            elif name in ("src", "href"):
                lowered = value.lower()
                if "http://" in lowered or "https://" in lowered:
                    line = self.getpos()[0]
                    self.remote.append(f"line {line}: <{tag} {name}=\"{value}\">")

    handle_startendtag = handle_starttag


def check_mockup():
    if not MOCKUP.is_file():
        return [f"missing file: {MOCKUP}"]
    parser = Collector()
    parser.feed(MOCKUP.read_text(encoding="utf-8"))
    parser.close()
    problems = [f"no element with data-screen=\"{s}\"" for s in SCREENS if s not in parser.screens]
    problems += [f"network address in an attribute, {r}" for r in parser.remote]
    return problems


def check_review():
    if not REVIEW.is_file():
        return [f"missing file: {REVIEW}"]
    tasks = []  # [heading, has_outcome]
    current = None
    for raw in REVIEW.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        if line.startswith("#"):
            current = None
            if line.startswith("## Task"):
                current = [line, False]
                tasks.append(current)
        elif current is not None and line.startswith("Outcome:"):
            current[1] = True
    problems = []
    if len(tasks) < MIN_TASKS:
        problems.append(f"{len(tasks)} headings start with \"## Task\"; at least {MIN_TASKS} are needed")
    problems += [f"no \"Outcome:\" line under: {heading}" for heading, done in tasks if not done]
    return problems


def main(argv):
    review = "--review" in argv
    problems = check_review() if review else check_mockup()
    name = REVIEW.name if review else MOCKUP.name
    if problems:
        for p in problems:
            print(f"FAIL {name}: {p}")
        return 1
    print(f"OK {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
