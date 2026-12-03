"""Copy the repo's HEAD to the Windows VM and run a command there in the checkout.

Usage: winvm_run.py <repo-root> [--no-sync] -- <command to run in C:\\brindle-src via PowerShell>
Prints the tail of the command's output and exits with its status.

A development aid for the native Windows port: it needs a Windows machine reachable
over SSH. BRINDLE_WINVM_SSH_CONFIG names an ssh config file (default
~/.brindle-vm/config) and BRINDLE_WINVM_HOST the host alias in it (default winvm).
The VM needs uv; `uv sync --python cpython-3.12-windows-x86_64-none` there installs
brindle (on ARM64 Windows the x64 Python is needed: loro and cryptography have no
ARM64 wheels).
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CONFIG = os.environ.get("BRINDLE_WINVM_SSH_CONFIG") or str(Path.home() / ".brindle-vm" / "config")
HOST = os.environ.get("BRINDLE_WINVM_HOST") or "winvm"
REMOTE = "C:\\brindle-src"
NOISE = ("post-quantum", "store now, decrypt later", "may need to be upgraded")


def ssh(command: str) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh", "-F", CONFIG, HOST, command], capture_output=True, text=True)


def sync(repo: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tar = Path(tmp) / "src.tar"
        subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", "-o", str(tar), "HEAD"], check=True)
        ssh(f"Remove-Item -Recurse -Force {REMOTE}\\src,{REMOTE}\\tests,{REMOTE}\\scripts -ErrorAction SilentlyContinue; "
            f"New-Item -ItemType Directory -Force -Path {REMOTE} | Out-Null")
        subprocess.run(["scp", "-F", CONFIG, "-q", str(tar), f"{HOST}:C:/brindle-src/src.tar"], check=True)
        done = ssh(f"cd {REMOTE}; tar -xf src.tar; Remove-Item src.tar")
        if done.returncode:
            sys.exit(f"unpack failed: {done.stderr[-800:]}")


def main() -> int:
    args = sys.argv[1:]
    split = args.index("--")
    repo, flags, command = Path(args[0]), args[1:split], " ".join(args[split + 1:])
    if "--no-sync" not in flags:
        sync(repo)
    run = ssh(f"cd {REMOTE}; {command}; exit $LASTEXITCODE")
    lines = [line for line in (run.stdout + run.stderr).splitlines() if not any(n in line for n in NOISE)]
    print("\n".join(line[:300] for line in lines[-60:]))
    return run.returncode


if __name__ == "__main__":
    sys.exit(main())
