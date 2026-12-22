"""Release build contracts for assets outside Python coverage."""
import functools
import json
import os
import plistlib
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from conftest import sh


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS bundle check uses plutil")
@pytest.mark.variant("the macOS smoke script runs outside Python coverage")
def test_bundle_smoke_waits_for_listening_socket(tmp_path, monkeypatch):
    script = (Path(__file__).resolve().parents[1] / "app/scripts/smoke_bundle.sh").read_text()
    helper = script.split("wait_for_daemon() {", 1)[1].split("\n}", 1)[0]
    # Stop after one poll in each startup phase, without advancing wall time.
    probe = "wait_for_daemon() {" + helper + "\n}\nkill() { return 1; }\nwait_for_daemon . $$ || :"
    monkeypatch.chdir(tmp_path)
    info = tmp_path / "brindle" / "daemon.json"
    info.parent.mkdir()
    with socket.socket(socket.AF_UNIX) as server:
        server.bind("daemon.sock")
        info.write_text(json.dumps({"socket": "daemon.sock"}))
        assert sh("bash -c " + shlex.quote(probe), tmp_path) == ""
        server.listen()
        info.write_text(json.dumps({"socket": "daemon.sock", "listening": True}))
        assert sh("bash -c " + shlex.quote(probe), tmp_path) == "daemon.sock"


@pytest.mark.variant("release approval dependencies are outside Python coverage")
@pytest.mark.parametrize("workflow,gate_condition", [
    ("app-release.yml", "github.event_name == 'push' && github.ref_type == 'tag'"),
    ("app-feed-rollback.yml", "github.ref_type == 'tag' && startsWith(github.ref_name, 'app-v')"),
])
def test_single_release_approval_precedes_credentials(workflow, gate_condition):
    root = Path(__file__).resolve().parents[1]
    jobs = yaml.safe_load((root / ".github/workflows" / workflow).read_text())["jobs"]
    approval_jobs = [name for name, job in jobs.items() if "release-gate" in job.get("environment", "")]
    assert approval_jobs == ["release-gate"]
    gate = jobs["release-gate"]
    if workflow == "app-release.yml":
        assert gate["if"].startswith(gate_condition + " && ")
        assert "cancelled()" not in gate["if"] and "always()" not in gate["if"]
    else:
        assert gate["if"] == gate_condition
    assert "secrets." not in yaml.safe_dump(gate)
    if workflow == "app-release.yml":
        # Only rc-automation's exact auto=true on the first attempt drops the approval; any re-run
        # asks again, and its failure skips the gate (no !cancelled()/always()):
        # scripts/desktop_release_gate.py, tests/test_desktop_release_gate.py.
        assert gate["needs"] == "rc-automation"
        assert gate["environment"] == (
            "${{ (github.run_attempt != '1' || needs.rc-automation.outputs.auto != 'true') && 'release-gate' || '' }}")
        automation = jobs["rc-automation"]
        assert automation["if"] == gate_condition and "environment" not in automation
        assert "secrets." not in yaml.safe_dump(automation)
        assert automation["steps"][-1]["run"] == "python3 scripts/desktop_release_gate.py"
        # One writer of a tag's objects: no build job holds the production bucket's role,
        # and two tags' publishes of one channel never run at once.
        assert [name for name, job in jobs.items() if "AWS_DESKTOP_RELEASE_ROLE_ARN" in yaml.safe_dump(job)] == ["desktop-publish"]
        serial = jobs["desktop-publish"]["concurrency"]
        assert serial["cancel-in-progress"] is False and "github.ref_name" not in serial["group"].replace("contains(github.ref_name, '-rc')", "")

    def ancestors(name):
        needs = jobs[name].get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        return set(needs).union(*(ancestors(parent) for parent in needs))

    for name, job in jobs.items():
        environment = job.get("environment", "")
        if "desktop-release" in environment:
            assert "release-gate" in ancestors(name), name
            assert "needs.release-gate.result == 'success'" in job["if"], name
        if "secrets." in yaml.safe_dump(job):
            assert "desktop-release" in environment or environment == "desktop-staff-release", name


@pytest.mark.variant("partial Actions reruns reuse successful jobs and their outputs outside Python coverage")
def test_partial_rc_rerun():
    jobs = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/app-release.yml").read_text())["jobs"]
    bot = "release[bot]"

    def allowed(name, trigger, auto="true", event="push", ref_type="tag"):
        # Only direct dependencies are visible in a job's if. Model a partial
        # rerun with every prerequisite from the original tag run successful.
        job = jobs[name]
        needs = job["needs"]
        values = {"github.event_name": event, "github.ref_type": ref_type,
                  "github.actor": bot if auto == "true" else "author",
                  "github.triggering_actor": trigger, "inputs.nightly": False}
        for parent in [needs] if isinstance(needs, str) else needs:
            active = parent in ("macos", "linux", "windows") or (
                event == "push" and parent.startswith("staff-") == (ref_type == "branch"))
            values[f"needs.{parent}.result"] = "success" if active else "skipped"
            if "auto" in jobs[parent].get("outputs", {}):
                values[f"needs.{parent}.outputs.auto"] = auto if active else ""
        expr = re.sub(r"[\w-]+(?:\.[\w-]+)+", lambda m: repr(values[m[0]]), job["if"])
        expr = expr.replace("cancelled()", "False").replace("&&", " and ").replace("||", " or ")
        return eval(re.sub(r"!(?!=)", " not ", expr), {"__builtins__": {}})

    for name in ("release-gate", "macos", "windows", "linux", "desktop-publish"):
        assert not allowed(name, "maintainer"), name
        assert allowed(name, bot), name
        assert allowed(name, "maintainer", auto="false"), name
        if name != "release-gate":
            assert allowed(name, "maintainer", event="workflow_dispatch"), name
        if name in ("macos", "windows"):
            assert allowed(name, "maintainer", ref_type="branch"), name


@pytest.mark.variant("the staff Windows build's gates and key rules are workflow shell, outside Python coverage")
def test_windows_staff_build_has_the_macs_gates_and_refuses_the_production_key(tmp_path):
    root = Path(__file__).resolve().parents[1]
    jobs = yaml.safe_load((root / ".github/workflows/app-release.yml").read_text())["jobs"]
    mac, win, publish = jobs["macos"], jobs["windows"], jobs["release-publish"]
    # Built on the Mac's staff gate, in its environment; published only by
    # release-publish, which waits for it but whose go never depends on it.
    assert win["environment"] == mac["environment"]
    assert "staff-identity" in win["needs"] and "needs.staff-identity.result == 'success'" in win["if"]
    assert "windows" in publish["needs"] and "windows" not in publish["if"]

    step = next(s for s in win["steps"] if s.get("id") == "updater_key")["run"]
    src = tmp_path / "app/src-tauri"
    src.mkdir(parents=True)
    production = "cHJvZHVjdGlvbg=="
    (src / "tauri.conf.json").write_text(json.dumps({"plugins": {"updater": {"pubkey": production}}}))
    (src / "tauri.windows.conf.json").write_text("{}")
    version = "0.4.0+release.42.0123456789ab"

    def updater_key(staff_key):
        (src / "staff-updater.pub").write_text(staff_key + "\n")
        (tmp_path / "out").write_text("")
        env = {"RELEASE_VERSION": version, "TAURI_SIGNING_PRIVATE_KEY": "key", "TAURI_UPDATER_PUBKEY": "",
               "GITHUB_OUTPUT": "out"}
        exports = "".join(f"export {k}={shlex.quote(v)}; " for k, v in env.items())
        try:
            sh(f"bash --noprofile --norc -eo pipefail -c {shlex.quote(exports + step)}", tmp_path)
        except subprocess.CalledProcessError:
            return None
        return (tmp_path / "out").read_text()

    assert updater_key(production) is None
    assert json.loads((src / "tauri.windows.conf.json").read_text()) == {}
    assert "updater=true" in updater_key("c3RhZmY=")
    assert json.loads((src / "tauri.windows.conf.json").read_text())["version"] == version


@pytest.mark.variant("the Windows architecture matrix is workflow YAML, outside Python coverage")
def test_windows_builds_x64_and_arm64_natively_and_a_failed_arm64_leg_drops_only_itself():
    root = Path(__file__).resolve().parents[1]
    jobs = yaml.safe_load((root / ".github/workflows/app-release.yml").read_text())["jobs"]
    win = jobs["windows"]
    # Tags, release candidates and manual runs build both; a staff build x64 only.
    assert win["strategy"]["matrix"]["arch"] == (
        "${{ fromJSON(needs.staff-identity.result == 'success' && '[\"x86_64\"]' || '[\"x86_64\",\"aarch64\"]') }}")
    # One leg's failure never cancels the other's.
    assert win["strategy"]["fail-fast"] is False
    # ARM64 on the ARM64 runner, so its installer is smoke-tested where it runs, not cross-compiled.
    assert win["runs-on"] == "${{ matrix.arch == 'aarch64' && 'windows-11-arm' || 'windows-latest' }}"
    assert win["env"]["TARGET"] == "${{ matrix.arch }}-pc-windows-msvc"
    # A matrix job's outputs are one leg's: nothing may decide on them.
    assert "outputs" not in win
    steps = {step.get("name", step.get("uses")): step for step in win["steps"]}
    assert 'rustup set default-host "$TARGET"' in steps["Rust toolchain"]["run"]
    assert "${{ matrix.arch }}" in steps["actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"]["with"]["key"]
    assert 'check-arch --target "$TARGET"' in steps["Binary architecture"]["run"]
    # Every installer path is this leg's; nothing in the job still names x64 alone.
    assert "}_x64-setup.exe" not in yaml.safe_dump(win)   # ${VERSION}_x64-setup.exe, ${NAME}_x64-...
    assert '_${SETUP_ARCH}-setup.exe' in steps["Smoke test the installer"]["run"]
    uploads = [s["with"]["name"] for s in win["steps"] if s.get("uses", "").startswith("actions/upload-artifact")]
    assert uploads and all(name.startswith("brindle-desktop-windows-${{ matrix.arch }}-") for name in uploads)
    assert "windows-$ARCH.status.json" in steps["Updater entry (for latest.json)"]["run"]
    # The manifest writers take each leg's hand-over. The staff feed is never gated on the
    # matrix's overall result (a failed leg drops only itself); a tag publishes only when
    # every leg, and every other build, succeeded.
    for name in ("desktop-publish", "release-publish"):
        fetch = [s for s in jobs[name]["steps"]
                 if s.get("uses", "").startswith("actions/download-artifact")
                 and "windows" in s["with"].get("pattern", s["with"].get("name", ""))]
        assert len(fetch) == 1, name
        assert fetch[0]["with"]["pattern"].startswith("brindle-desktop-windows-*-updater-"), name
        assert fetch[0]["with"]["merge-multiple"] is True and fetch[0]["continue-on-error"] is True, name
    assert "needs.windows" not in yaml.safe_dump(jobs["release-publish"])
    tag = jobs["desktop-publish"]["if"].split("||")[0]
    for build in ("macos", "linux", "windows"):
        assert build in jobs["desktop-publish"]["needs"] and f"needs.{build}.result == 'success'" in tag, build


@pytest.mark.variant("release workflow and shell build assets are outside Python coverage")
def test_intel_builds_on_apple_silicon():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/app-release.yml").read_text())
    job = workflow["jobs"]["macos"]
    matrix = job["strategy"]["matrix"]["arch"]
    assert matrix == "${{ fromJSON(needs.staff-identity.result == 'success' && '[\"aarch64\"]' || '[\"aarch64\",\"x86_64\"]') }}"
    assert 'TARGET: ${{ matrix.arch }}-apple-darwin' in yaml.safe_dump(job)
    publish = workflow["jobs"]["desktop-publish"]
    combine = next(step for step in publish["steps"] if step.get("name") == "Combine (latest.json)")["run"]
    assert 'arches=(aarch64)' in combine and 'arch_args+=(--arch "$arch")' in combine
    release_publish = (root / "app/scripts/release_publish.mjs").read_text()
    assert 'for (const arch of ["aarch64"])' in release_publish
    steps = {step.get("id", step.get("name")): step for step in job["steps"]}
    assert "--install-rosetta" in steps["Runner architecture"]["run"]
    smoke = steps["Binary architectures"]["run"]
    assert "lipo -archs" in smoke
    for binary in ("Contents/MacOS/brindle-desktop", "engine/bin/tmux", "engine/python/bin/python3",
                   "Library/LoginItems/brindle.app/Contents/MacOS/brindle"):
        assert binary in smoke
    assert '"$expected"' in smoke
    assert steps["Staple the app"]["run"].endswith('--staple-only "$APP"')
    names = [step.get("name") for step in job["steps"]]
    assert names.index("Staple the app") < names.index("Package the stapled app") < names.index("Notarize and staple the DMG")
    assert steps["Package the stapled app"]["run"] == "bash app/scripts/package_macos.sh"
    assert steps["Notarize and staple the DMG"]["run"].endswith('notarize_dmg.sh "$DMG"')
    assert steps["collect"]["env"]["NOTARIZED"] == "${{ steps.gatekeeper.outputs.verified == 'true' }}"
    gate = steps["gatekeeper"]["run"]
    assert 'xcrun stapler validate "$packaged/updater/brindle.app"' in gate
    assert 'xcrun stapler validate "$packaged/mount/brindle.app"' in gate
    assert steps["gatekeeper"]["env"]["UPDATER"] == "${{ steps.signing.outputs.updater }}"
    build = (root / "app/scripts/build_engine.sh").read_text()
    assert 'ARCH="${TAURI_ENV_TARGET_TRIPLE%-apple-darwin}"' in build
    assert 'export CC="clang -arch $MACH_ARCH"' in build
    assert build.count('--host="$CONFIGURE_HOST" --build="$CONFIGURE_BUILD"') == 2
    assert '-arch "$MACH_ARCH"' in build
    # configure's triples use autoconf's name: tmux 3.8's config.sub rejects arm64.
    triple = re.search(r"^gnu_triple\(\) \{.*\}$", build, re.M).group(0)
    for machine, want in (("arm64", "aarch64"), ("aarch64", "aarch64"), ("x86_64", "x86_64")):
        out = sh(f"bash -c {shlex.quote(f'{triple}; gnu_triple {machine}')}", root)
        assert out == f"{want}-apple-darwin"
    staple =(root / "app/scripts/notarize_dmg.sh").read_text()
    assert 'tries="${STAPLE_TRIES:-12}"' in staple
    assert 'xcrun stapler staple "$dmg" && xcrun stapler validate "$dmg"' in staple
    assert '"--staple-only"' in staple

    # The helper whose architecture we check must also retain its bundle identity
    # and privacy grants across app updates.
    app_root = root / "app"
    info = plistlib.loads((app_root / "scripts/engine/helper/Info.plist").read_bytes())
    app = json.loads((app_root / "src-tauri/tauri.conf.json").read_text())
    mac = json.loads((app_root / "src-tauri/tauri.macos.conf.json").read_text())["bundle"]["macOS"]
    usage = [f"NS{what}UsageDescription" for what in (
        "DesktopFolder", "DocumentsFolder", "DownloadsFolder", "RemovableVolumes", "NetworkVolumes",
        "FileProviderDomain", "LocalNetwork", "AppleEvents", "Microphone")]
    assert info["CFBundlePackageType"] == "APPL" and info["LSBackgroundOnly"] is True
    assert info["CFBundleIdentifier"].startswith(app["identifier"] + ".")
    assert info["CFBundleName"] == info["CFBundleDisplayName"] == app["productName"]
    assert info["LSMinimumSystemVersion"] == mac["minimumSystemVersion"]
    assert [key for key in usage if not info.get(key, "").strip()] == []
    assert set(usage) <= set(plistlib.loads((app_root / "src-tauri/Info.plist").read_bytes()))
    signed = [app_root / "scripts/engine/helper/helper.entitlements", app_root / "src-tauri" / mac["entitlements"]]
    for entitlements in map(plistlib.loads, (path.read_bytes() for path in signed)):
        assert entitlements["com.apple.security.automation.apple-events"] is True
        assert entitlements["com.apple.security.device.audio-input"] is True
    place = f"Library/LoginItems/{info['CFBundleName']}.app"
    assert place in mac["files"]
    executable = f"{place}/Contents/MacOS/{info['CFBundleExecutable']}"
    assert executable in (app_root / "src-tauri/src/engine.rs").read_text()
    assert mac["files"][place] in build and f"Contents/MacOS/{info['CFBundleExecutable']}" in build


ROOT = Path(__file__).resolve().parents[1]
RELEASE_PUBLISH = ROOT / "app/scripts/release_publish.mjs"
WORKFLOW_IDS = {".github/workflows/ci.yml": 1, ".github/workflows/app.yml": 2, ".github/workflows/app-release.yml": 3}


class _FakeActions(BaseHTTPRequestHandler):
    """The few Actions API calls release_publish.mjs makes, answered from the server's `state`."""

    def _answer(self, status, body=None):
        self.server.requests.append((self.command, urlsplit(self.path).path))
        data = json.dumps(body or {}).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlsplit(self.path).path
        if self.headers.get("authorization") != "Bearer t":
            return self._answer(401)
        if path == "/repos/o/r/actions/workflows":
            return self._answer(200, {"workflows": [{"id": i, "path": p, "state": "active"} for p, i in WORKFLOW_IDS.items()]})
        runs = re.fullmatch(r"/repos/o/r/actions/workflows/(\d+)/runs", path)
        if runs:
            return self._answer(200, {"workflow_runs": self.server.state.get(int(runs.group(1)), [])})
        # Each job's latest execution; one attempt's listing answers alike.
        if re.fullmatch(r"/repos/o/r/actions/runs/\d+(/attempts/\d+)?/jobs", path):
            return self._answer(200, {"jobs": self.server.state.get("jobs", [])})
        self._answer(404)

    def do_POST(self):
        if re.fullmatch(r"/repos/o/r/actions/jobs/\d+/rerun", urlsplit(self.path).path):
            return self._answer(201)
        self._answer(404)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def actions(tmp_path_factory):
    """A fake Actions API and a repository whose main is A-B, with X off A, as release_publish.mjs sees them."""
    repo = tmp_path_factory.mktemp("release-repo")

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo,
                              check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "main")
    commit = lambda m: (git("commit", "-q", "--allow-empty", "-m", m), git("rev-parse", "HEAD"))[1]  # noqa: E731
    commit("A")
    git("checkout", "-q", "-b", "side")
    off_main = commit("X")
    git("checkout", "-q", "main")
    sha = commit("B")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeActions)
    server.state, server.requests = {}, []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def run(command, state, commit=sha):
        server.state, server.requests = state, []
        env = {k: v for k, v in os.environ.items() if k != "GITHUB_OUTPUT"}
        env.update(GITHUB_API_URL=f"http://127.0.0.1:{server.server_port}", GITHUB_REPOSITORY="o/r",
                   GITHUB_TOKEN="t", MAIN_REF="main", GITHUB_SHA=commit, HEAD_SHA=commit)
        done = subprocess.run([shutil.which("node"), str(RELEASE_PUBLISH), command], cwd=repo, env=env,
                              capture_output=True, text=True)
        return done.returncode, done.stdout + done.stderr, list(server.requests)

    yield {"run": run, "sha": sha, "off_main": off_main}
    server.shutdown()


def _run(run_id, sha, *, conclusion="success", status="completed", updated="2026-12-08T10:10:00Z", event="push",
         attempt=1):
    return {"id": run_id, "head_sha": sha, "head_branch": "main", "event": event, "status": status,
            "conclusion": conclusion if status == "completed" else None, "run_attempt": attempt,
            "created_at": f"2026-12-08T10:00:{run_id:02d}Z", "updated_at": updated}


# The staff-gate job's conclusion and its pending step's, for each state the gate records ("pending, red":
# as the workflow recorded a pending gate before it ended green).
_GATE = {"pending": ("success", "success"), "pending, red": ("failure", "success"), "go": ("success", "skipped"),
         "refused": ("failure", "skipped")}


def _release_jobs(*, mac="success", gate="pending", looked="2026-12-08T10:04:00.000-00:00"):
    """The App release run's jobs: its Mac build, and a staff-gate that recorded `gate`, its look step
    starting at `looked` (the jobs API's step shape; the checks finish at 10:10)."""
    conclusion, pending = _GATE[gate]
    return [
        {"id": 11, "name": "macos (aarch64)", "conclusion": mac},
        {"id": 12, "name": "staff-gate", "conclusion": conclusion,
         "steps": [{"name": "On main, CI and App passed", "conclusion": conclusion, "started_at": looked},
                   {"name": _step_name("PENDING_STEP"), "conclusion": pending}]},
    ]


@functools.cache
def _step_name(constant):
    """A staff-gate step name release_publish.mjs reads the jobs API by."""
    script = "import(process.argv[1]).then((m) => process.stdout.write(m[process.argv[2]]))"
    return subprocess.run([shutil.which("node"), "-e", script, RELEASE_PUBLISH.as_uri(), constant],
                          check=True, capture_output=True, text=True).stdout


def _pending_step():
    return _step_name("PENDING_STEP")


def _workflows():
    return {name: yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
            for name in ("ci.yml", "app.yml", "app-release.yml", "app-staff-gate.yml")}


def _ancestors(jobs, name):
    needs = jobs[name].get("needs", [])
    needs = [needs] if isinstance(needs, str) else needs
    return set(needs).union(*(_ancestors(jobs, parent) for parent in needs))


@pytest.mark.variant("the staff gate's wiring is workflow YAML and release_publish.mjs, outside Python coverage")
def test_staff_gate_holds_no_runner_while_ci_runs():
    flows = _workflows()
    jobs = flows["app-release.yml"]["jobs"]
    # The build starts at once on the push; the gate looks once, after it, so no job waits beside it.
    for build in ("staff-identity", "macos", "windows"):
        assert "staff-gate" not in _ancestors(jobs, build), build
    assert {"macos", "windows"} <= _ancestors(jobs, "staff-gate")
    assert "needs.macos.result == 'success'" in jobs["staff-gate"]["if"]
    # The re-run comes from CI, App or App release completing, never from a runner left waiting.
    trigger = flows["app-staff-gate.yml"][True]["workflow_run"]
    names = {flows[name]["name"] for name in ("ci.yml", "app.yml", "app-release.yml")}
    assert set(trigger["workflows"]) == names and trigger["types"] == ["completed"]


@pytest.mark.variant("the staff gate's wiring is workflow YAML and release_publish.mjs, outside Python coverage")
def test_pending_gate_ends_green_and_is_re_run_by_its_recorded_state(actions):
    jobs = _workflows()["app-release.yml"]["jobs"]
    # A check still running: one look at each workflow, then pending at once, never a second look, and
    # the step passes: an ordinary push whose build beats CI is no failed run and sends no failure notice.
    sha = actions["sha"]
    code, out, requests = actions["run"]("ci-gate", {1: [_run(1, sha)], 2: [_run(2, sha, status="in_progress")]})
    assert code == 0 and "go=false" in out and "state=pending" in out and "::error::" not in out, out
    assert sorted(p for _, p in requests if p.endswith("/runs")) == [
        "/repos/o/r/actions/workflows/1/runs", "/repos/o/r/actions/workflows/2/runs"]
    # Its pending step runs on the recorded state, the job having passed; publishing still keys on go alone.
    pending = next(s for s in jobs["staff-gate"]["steps"] if s.get("name") == _pending_step())
    assert pending["if"] == "steps.gate.outputs.state == 'pending'"
    assert "needs.staff-gate.result" not in yaml.safe_dump(jobs)
    # rerun-gate finds that green pending gate by its pending step, not by a failed job.
    state = {1: [_run(1, sha)], 2: [_run(2, sha)], 3: [_run(3, sha)], "jobs": _release_jobs(gate="pending")}
    code, out, requests = actions["run"]("rerun-gate", state)
    assert code == 0, out
    assert [p for m, p in requests if m == "POST"] == ["/repos/o/r/actions/jobs/12/rerun"], out


@pytest.mark.variant("the staff gate's wiring is workflow YAML and release_publish.mjs, outside Python coverage")
def test_pending_gate_that_looked_after_the_checks_finished_is_re_run_once(actions):
    sha = actions["sha"]
    checks = {1: [_run(1, sha)], 2: [_run(2, sha)]}  # both finished at 10:10
    # The gate looked at 10:20, after both finished, yet the runs it read still showed one running: it
    # recorded pending. The App release run's own completion is the last trigger; it must re-run the gate.
    stranded = _release_jobs(gate="pending, red", looked="2026-12-08T10:20:00.000-00:00")
    code, out, requests = actions["run"]("rerun-gate", {**checks, 3: [_run(3, sha)], "jobs": stranded})
    assert code == 0, out
    assert [p for m, p in requests if m == "POST"] == ["/repos/o/r/actions/jobs/12/rerun"], out
    # A second trigger for the same finish finds that re-run attempt running and leaves it, looking once.
    running = {**checks, 3: [_run(3, sha, status="in_progress", attempt=2)], "jobs": stranded}
    code, out, requests = actions["run"]("rerun-gate", running)
    assert code == 0 and "rerun=false" in out, out
    assert not [r for r in requests if r[0] == "POST"] and len(requests) == len(set(requests)), out
    # The re-run attempt went: its own completion re-runs nothing.
    went = {**checks, 3: [_run(3, sha, attempt=2)], "jobs": _release_jobs(gate="go")}
    code, out, requests = actions["run"]("rerun-gate", went)
    assert code == 0 and "rerun=false" in out, out
    assert not [r for r in requests if r[0] == "POST"], out


@pytest.mark.variant("the staff gate's wiring is workflow YAML and release_publish.mjs, outside Python coverage")
@pytest.mark.parametrize("case,ci,app,jobs,commit,reruns", [
    ("both passed after a pending gate", "success", "success", {}, "sha", True),
    ("CI failed", "failure", "success", {}, "sha", False),
    ("App has no run for the commit", "success", None, {}, "sha", False),
    ("the gate refused rather than waited", "success", "success", {"gate": "refused"}, "sha", False),
    ("no Mac build kept", "success", "success", {"mac": "failure"}, "sha", False),
    ("a commit off main", "success", "success", {}, "off_main", False),
])
def test_staff_gate_publishes_only_when_ci_and_app_passed_for_the_commit(actions, case, ci, app, jobs, commit, reruns):
    flows = _workflows()
    release = flows["app-release.yml"]["jobs"]
    # Only release-publish publishes staff, and only past the gate's go on a main push.
    staff = [n for n, j in release.items() if j.get("environment") == "desktop-staff-release"]
    assert staff == ["release-publish"]
    assert "staff-gate" in release["release-publish"]["needs"]
    assert "needs.staff-gate.outputs.go == 'true'" in release["release-publish"]["if"]
    # A re-run attempt queues outside the ref's group, so it cannot cancel a newer commit's pending run.
    group = flows["app-release.yml"]["concurrency"]["group"]
    assert group.startswith("app-release-${{ github.ref }}")
    assert "github.run_attempt != '1'" in group and "github.run_id" in group
    # The re-run workflow can publish nothing: no environment, no secrets, a token that only reads and re-runs.
    gate = flows["app-staff-gate.yml"]
    assert gate["permissions"] == {"contents": "read"}
    assert [j["permissions"] for j in gate["jobs"].values()] == [{"contents": "read", "actions": "write"}]
    assert "environment" not in yaml.safe_dump(gate) and "secrets." not in yaml.safe_dump(gate)
    # It never checks out the triggering run's head, and the head's commit reaches no script but as data.
    for job in gate["jobs"].values():
        assert "github.event.workflow_run.event == 'push'" in job["if"]
        assert "head_repository.full_name == github.repository" in job["if"]
        for step in job["steps"]:
            assert not {"ref", "repository"} & set(step.get("with", {})), step
            assert "github.event" not in step.get("run", ""), step
    # rerun-gate re-runs the gate only once CI and App both passed for that commit, on main.
    sha = actions[commit]
    state = {1: [_run(1, sha, conclusion=ci)], 2: [_run(2, sha, conclusion=app)] if app else [],
             3: [_run(3, sha)], "jobs": _release_jobs(**jobs)}
    code, out, requests = actions["run"]("rerun-gate", state, sha)
    assert code == 0, out
    posts = [path for method, path in requests if method == "POST"]
    assert posts == (["/repos/o/r/actions/jobs/12/rerun"] if reruns else []), (case, out)
