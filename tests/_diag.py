"""TEMPORARY diagnostics for the Windows stalls: prints each test's wall time and every
slow child process past pytest's capture (the runner's .log). Not to be merged."""
import subprocess
import time

import pytest

_CONFIG = []


def _say(text):
    cap = _CONFIG[0].pluginmanager.getplugin("capturemanager")
    cap.suspend_global_capture(in_=False)
    try:
        print(f"DIAG {text}", flush=True)
    finally:
        cap.resume_global_capture()


@pytest.fixture(autouse=True)
def _diag(request, monkeypatch):
    _CONFIG[:] = [request.config]
    start = time.monotonic()
    for name in ("communicate", "wait"):
        real = getattr(subprocess.Popen, name)

        def slow(self, *a, _real=real, _name=name, **k):
            t = time.monotonic()
            try:
                return _real(self, *a, **k)
            finally:
                took = time.monotonic() - t
                if took > 1:
                    _say(f"{request.node.name}: {_name} of {str(self.args)[:160]} took {took:.1f}s")

        monkeypatch.setattr(subprocess.Popen, name, slow)
    import shutil

    from brindle import db as brindle_db

    for owner, name in ((shutil, "copytree"), (brindle_db.DB, "__init__")):
        real_fn = getattr(owner, name)

        def timed(*a, _real=real_fn, _name=name, **k):
            t = time.monotonic()
            try:
                return _real(*a, **k)
            finally:
                if time.monotonic() - t > 0.3:
                    _say(f"{request.node.name}: {_name} {time.monotonic() - t:.1f}s")

        monkeypatch.setattr(owner, name, timed)
    started = []
    real_init = subprocess.Popen.__init__

    def counting(self, args, *a, **k):
        t = time.monotonic()
        try:
            return real_init(self, args, *a, **k)
        finally:
            started.append((time.monotonic() - t, str(args)[:70]))

    monkeypatch.setattr(subprocess.Popen, "__init__", counting)
    yield
    spent = sum(t for t, _ in started)
    _say(f"{request.node.name}: {time.monotonic() - start:.1f}s; {len(started)} processes, {spent:.1f}s starting them; "
         f"first {started[:2]}")
