"""Copy the repo's HEAD to the Windows VM and run a command there in the checkout.

Usage: winvm_run.py <repo-root> [--no-sync] -- <command to run in the VM's copy via PowerShell>
Prints the tail of the command's output and exits with its status.

Each checkout gets its own folder in the VM (C:\\bw\\<id>, the id derived from the
checkout's path), so worktrees running side by side never overwrite each other. The
first sync also installs brindle there with `uv sync`.

A development aid for the native Windows port: it needs a Windows machine reachable
over SSH. BRINDLE_WINVM_SSH_CONFIG names an ssh config file (default
~/.brindle-vm/config) and BRINDLE_WINVM_HOST the host alias in it (default winvm).
The VM needs uv. The x64 Python is used: on ARM64 Windows loro and cryptography have
no ARM64 wheels.
"""
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CONFIG = os.environ.get("BRINDLE_WINVM_SSH_CONFIG") or str(Path.home() / ".brindle-vm" / "config")
HOST = os.environ.get("BRINDLE_WINVM_HOST") or "winvm"
PYTHON = "cpython-3.12-windows-x86_64-none"
NOISE = ("post-quantum", "store now, decrypt later", "may need to be upgraded")


def remote_dir(repo: Path) -> str:
    return "C:\\bw\\" + hashlib.sha256(str(repo.resolve()).encode()).hexdigest()[:8]


def ssh(command: str) -> subprocess.CompletedProcess:
    # The VM's output isn't always UTF-8 (Windows code pages).
    return subprocess.run(["ssh", "-F", CONFIG, HOST, command], capture_output=True, text=True, errors="replace")


def sync(repo: Path, remote: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tar = Path(tmp) / "src.tar"
        subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", "-o", str(tar), "HEAD"], check=True)
        ssh(f"Remove-Item -Recurse -Force {remote}\\src,{remote}\\tests,{remote}\\scripts -ErrorAction SilentlyContinue; "
            f"New-Item -ItemType Directory -Force -Path {remote} | Out-Null")
        target = remote.replace("\\", "/") + "/src.tar"
        subprocess.run(["scp", "-F", CONFIG, "-q", str(tar), f"{HOST}:{target}"], check=True)
        done = ssh(f"cd {remote}; tar -xf src.tar; Remove-Item src.tar; "
                   f"if (-not (Test-Path .venv)) {{ uv sync --python {PYTHON} 2>&1 | Select-Object -Last 3 }}; "
                   "if ((Test-Path .venv) -and (Test-Path src)) { exit 0 } else { exit 1 }")
        if done.returncode:
            sys.exit(f"unpack failed: {(done.stdout + done.stderr)[-800:]}")


def main() -> int:
    args = sys.argv[1:]
    split = args.index("--")
    repo, flags, command = Path(args[0]), args[1:split], " ".join(args[split + 1:])
    remote = remote_dir(repo)
    if "--no-sync" not in flags:
        sync(repo, remote)
    run = ssh(f"cd {remote}; {command}; exit $LASTEXITCODE")
    lines = [line for line in (run.stdout + run.stderr).splitlines() if not any(n in line for n in NOISE)]
    print("\n".join(line[:300] for line in lines[-60:]))
    return run.returncode


if __name__ == "__main__":
    sys.exit(main())
