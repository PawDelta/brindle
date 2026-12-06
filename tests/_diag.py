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
    yield
    _say(f"{request.node.name}: {time.monotonic() - start:.1f}s")
