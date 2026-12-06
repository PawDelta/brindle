"""Diagnostics for local models, the daemon, and first-run setup."""

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import company_identity, doctor, providers, providers_install, quota
from brindle.native import runner


class FakeOllama:
    """Answers /v1/models always; /api/version and /api/show only when
    ``ollama`` is set. ``parameters`` is the string /api/show reports."""

    def __init__(self, ollama=True, parameters=""):
        self.ollama = ollama
        self.parameters = parameters
        self.show_requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/v1/models":
                    self._send(200, {"data": [{"id": "tiny"}]})
                elif self.path == "/api/version" and outer.ollama:
                    self._send(200, {"version": "0.9.0"})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.show_requests.append(json.loads(self.rfile.read(n)))
                if self.path == "/api/show" and outer.ollama:
                    self._send(200, {"parameters": outer.parameters})
                else:
                    self._send(404, {"error": "not found"})

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def serve():
    servers = []

    def make(**kw):
        s = FakeOllama(**kw)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


def add_profile(repo, fake, context="8k"):
    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    (d / "local.md").write_text(
        f"---\nname: local\ndescription: a local model\nprovider: native\napi: openai\n"
        f"base_url: {fake.base_url}/v1\nmodel: tiny\ncontext_tokens: {context}\n"
        "permission_mode: acceptEdits\n---\nYou are a local worker.\n"
    )


def context_checks(repo):
    return [c for c in doctor.native_checks(str(repo)) if c.name == "context local"]


def test_small_num_ctx_warns_with_the_fix(repo, serve, monkeypatch):
    # The built-in local profiles point at Ollama's port, which may hang or not answer here.
    probe = runner.probe
    monkeypatch.setattr(runner, "probe", lambda ep, *a: (False, "not reachable: refused")
                        if "11434" in ep.base_url else probe(ep, *a))
    fake = serve(parameters="num_ctx                        4096\nstop  <|im_end|>")
    add_profile(repo, fake)
    [c] = context_checks(repo)
    assert c.level == doctor.WARN
    assert "4096" in c.detail and "8000" in c.detail
    assert "OLLAMA_CONTEXT_LENGTH=16192 ollama serve" in c.detail
    assert fake.show_requests == [{"model": "tiny"}]


def test_doctor_daemon_reports_live_and_stale_pid(tmp_path, monkeypatch):
    from brindle import procs

    (tmp_path / "daemon.json").write_text(json.dumps({"pid": 4242, "port": 51234}))
    monkeypatch.setattr(procs, "alive", lambda pid: True)
    [live] = doctor.daemon_checks(tmp_path)
    monkeypatch.setattr(procs, "alive", lambda pid: False)
    [stale] = doctor.daemon_checks(tmp_path)
    assert (live.level, stale.level) == (doctor.OK, doctor.WARN)
    assert "127.0.0.1:51234" in live.detail


def _clean_mac_checks(monkeypatch, *names, cwd=None):
    steps = doctor._steps
    monkeypatch.setattr(doctor, "_steps", lambda root, db: [
        step for step in steps(root, db) if step[0] == "python" or step[0] in names
    ])
    return {c.name: c for group in doctor.stream(None, db=object(), cwd=cwd) for c in group}


def test_clean_mac_doctor_guides_missing_tmux(monkeypatch):
    monkeypatch.setattr(doctor.sys, "platform", "darwin")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    mux = doctor.mux_name()     # the step is named for the multiplexer of the machine the test runs on
    tmux = _clean_mac_checks(monkeypatch, mux)[mux]
    assert tmux.level == doctor.FAIL
    assert all(hint in tmux.detail for hint in ("brew.sh", "brew install tmux", "Mac app"))


@pytest.mark.parametrize("git_usable", [
    True,
    pytest.param(False, marks=pytest.mark.variant("an unusable Git binary remains a blocking problem")),
])
def test_clean_mac_doctor_checks_git_outside_repo(tmp_path, monkeypatch, git_usable):
    monkeypatch.chdir(tmp_path)
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(name, raising=False)

    def read(args, **kwargs):
        if args[1:3] == ["-c", "core.longpaths=true"]:      # what git.run adds on Windows (git.long_paths_config)
            args = [args[0], *args[3:]]
        if args == ["git", "--version"]:
            if not git_usable:
                return SimpleNamespace(returncode=1, stdout="", stderr="unusable Git")
            return SimpleNamespace(returncode=0, stdout="git version 2.50.0", stderr="")
        # git is read as bytes on Windows, and its result rebuilt from the process's own (git.run_env).
        empty = b"" if kwargs.get("text") is False else ""
        if args[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(args, 128, empty, empty or "not a git repository")
        if args[:3] == ["git", "config", "--get-regexp"]:
            return subprocess.CompletedProcess(args, 1, empty, empty)
        pytest.fail(f"unexpected git read: {args}")

    monkeypatch.setattr(doctor.spawn, "read", read)
    rows = _clean_mac_checks(monkeypatch, "git", cwd=str(tmp_path))
    git_rows = {name: c.level for name, c in rows.items() if name.startswith("git")}
    assert git_rows == ({"git": doctor.OK, "git identity": doctor.WARN} if git_usable else {"git": doctor.FAIL})


@pytest.mark.parametrize(("provider", "label", "location"), [
    pytest.param("codex", "Codex", "ChatGPT.app/Contents/Resources/codex-cli/bin", marks=pytest.mark.variant(
        "the reported bug: Codex bundled in ChatGPT.app read as missing in the tool row but signed in"
    )),
])
def test_clean_mac_doctor_finds_cli_outside_path(monkeypatch, tmp_path, provider, label, location):
    binary = str(tmp_path / location / provider)
    monkeypatch.setattr(providers_install, "found", lambda name: binary if name == provider else None)
    for cli in ("CLAUDE", "CODEX", "OPENCODE", "AGY"):
        monkeypatch.delenv(f"BRINDLE_{cli}_BIN", raising=False)
    monkeypatch.setattr(providers, "claude_binary", lambda: "claude")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: binary if name == binary else None)
    monkeypatch.setattr(doctor, "_version", lambda args: "v1")
    monkeypatch.setattr(providers, "signed_out", lambda name: None)
    monkeypatch.setattr(providers, "seen_signed_in", lambda name: True)
    monkeypatch.setattr(doctor, "_profile_keys", lambda name, root: {})
    monkeypatch.setattr(quota, "note", lambda name: None)
    rows = _clean_mac_checks(monkeypatch, provider, "sign-in")
    assert rows[f"{label} sign-in"].level == doctor.OK
    assert rows[provider].level == doctor.OK
    assert binary in rows[provider].detail


@pytest.mark.variant("a CLI that isn't installed gets no identity warning, so a clean install can read all good")
def test_clean_mac_doctor_skips_identity_for_missing_cli(monkeypatch):
    monkeypatch.setattr(doctor, "signin_providers", lambda: [])
    monkeypatch.setattr(company_identity, "_setup", lambda: ("org", SimpleNamespace(claude=object(), enforce=True)))
    monkeypatch.setattr(company_identity, "claude_identity", lambda *args: pytest.fail("probed missing Claude CLI"))
    rows = _clean_mac_checks(monkeypatch, "sign-in", "company identity")
    assert rows.keys() == {"python"}


@pytest.fixture
def clean_mac_install(tmp_path):
    if sys.platform == "win32":
        pytest.skip("scripts/install.sh is the POSIX installer; Windows installs with scripts/install.ps1")

    def run(*, git_installed=True, doctor_exit=0):
        tools = {
            "uname": "echo Darwin",
            "uv": f'if [ "$2" = dir ]; then echo "{tmp_path}"; fi',
            "brindle": f'if [ "$1" = doctor ]; then exit {doctor_exit}; fi; echo "brindle 1.0"',
            "cut": "echo 1.0",
            "claude": "exit 0",
        }
        if git_installed:
            tools["git"] = "exit 0"
        for name, body in tools.items():
            path = tmp_path / name
            path.write_text(f"#!/bin/sh\n{body}\n")
            path.chmod(0o755)
        installer = Path(__file__).resolve().parents[1] / "scripts" / "install.sh"
        result = doctor.spawn.read(["/bin/sh", str(installer)], env={"PATH": str(tmp_path), "HOME": str(tmp_path)})
        assert result.returncode == 0, result.stderr
        return result.stdout

    return run


@pytest.mark.variant("the shell installer must give macOS-specific tmux guidance without Homebrew")
def test_clean_mac_installer_guides_missing_tmux(clean_mac_install):
    output = clean_mac_install()
    assert all(hint in output for hint in ("brew.sh", "brew install tmux", "Mac app"))
    assert "brindle init" in output


@pytest.mark.variant("the shell installer must detect missing Git independently of doctor")
def test_clean_mac_installer_checks_git(clean_mac_install):
    output = clean_mac_install(git_installed=False)
    assert "xcode-select --install" in output
    assert "brindle init" not in output


@pytest.mark.variant("the shell installer must honor doctor's blocking exit status")
def test_clean_mac_installer_withholds_next_steps_when_doctor_fails(clean_mac_install):
    output = clean_mac_install(doctor_exit=1)
    assert "brindle init" not in output
    assert "fix" in output.lower()
