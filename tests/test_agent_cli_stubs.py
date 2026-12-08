import shutil
import subprocess
from pathlib import Path

import pytest

import conftest


@pytest.mark.variant("tests claude_installed and no_real_agent_cli in tests/conftest.py, which coverage does not measure")
def test_the_installed_stand_in_answers_its_version_and_is_never_launched(_claude_stub_dir):
    from brindle import providers

    claude = shutil.which("claude")
    assert Path(claude).resolve().parent == _claude_stub_dir.resolve()
    subprocess.run([claude, "--version"], capture_output=True)     # brindle's probe may ask it
    if conftest._WINDOWS:     # where brindle reads that version before every launch
        providers.ClaudeCode._require_exec_hooks()
    with pytest.raises(AssertionError):
        subprocess.run([claude, "-p", "the task"], capture_output=True)
