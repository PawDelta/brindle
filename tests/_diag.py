"""TEMPORARY diagnostics for the Windows stalls: prints each test's wall time and every
slow child process to the real stderr (the runner's .log). Not to be merged."""
import subprocess
import sys
import time

import pytest


def _say(text):
    print(f"DIAG {text}", file=sys.__stderr__, flush=True)


@pytest.fixture(autouse=True)
def _diag(request, monkeypatch):
    start = time.monotonic()
    for name in ("communicate", "wait"):
        real = getattr(subprocess.Popen, name)

        def slow(self, *a, _real=real, _name=name, **k):
            t = time.monotonic()
            try:
                return _real(self, *a, **k)
            finally:
                took = time.monotonic() - t
                if took > 2:
                    _say(f"{request.node.name}: {_name} of {str(self.args)[:160]} took {took:.1f}s")

        monkeypatch.setattr(subprocess.Popen, name, slow)
    yield
    _say(f"{request.node.name}: {time.monotonic() - start:.1f}s")
