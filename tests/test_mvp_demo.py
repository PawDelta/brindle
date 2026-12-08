"""scripts/windows/mvp_demo.py writes its report into a public repository."""
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "windows" / "mvp_demo.py"


def test_the_report_holds_no_account_name_plan_or_email(monkeypatch):
    spec = importlib.util.spec_from_file_location("mvp_demo", SCRIPT)
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    monkeypatch.setenv("USERPROFILE", r"C:\Users\Pat")
    monkeypatch.setenv("USERNAME", "pat")
    screen = ("▝▜█████▛▘  Haiku · Some Plan\n"
              "pat@example.com's Organization\n"
              "❯ This is a tiny demo. Make one assign call\n")

    got = demo.redacted({"steps": [{"detail": r'C:\Users\Pat\repo, {"p": "C:\\Users\\PAT"} USER=pat path a@b.io'}],
                         "pane": demo.excerpt(screen)})

    assert got == {"steps": [{"detail": r'<user>\repo, {"p": "C:\\Users\\<user>"} USER=<user> path <email>'}],
                   "pane": "❯ This is a tiny demo. Make one assign call"}
