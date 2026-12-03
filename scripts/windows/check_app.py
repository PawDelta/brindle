"""Type-check the desktop app's Rust for Windows on a machine that isn't one.

Usage: check_app.py [extra cargo check arguments, e.g. --tests]

Runs `cargo check --target x86_64-pc-windows-msvc` on app/src-tauri (the target comes
from `rustup target add x86_64-pc-windows-msvc`). A check links nothing, so what needs
Windows' SDK is stood in for: the C compiler, the archiver and the resource compiler
write empty files. That covers every line of Rust, the app's and its crates', and no C
code: it is not a build, and nothing it leaves can be run.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET = "x86_64-pc-windows-msvc"
APP = Path(__file__).resolve().parents[2] / "app" / "src-tauri"
# A stand-in for cc, llvm-lib and llvm-rc: an empty file where the output belongs.
STUB = """#!{python}
import os, sys
args = sys.argv[1:]
if os.path.basename(sys.argv[0]) == "cc" and "-c" not in args:
    os.execv("/usr/bin/cc", ["cc", *args])      # cc-rs asking which compiler this is
out = next((a[5:] for a in args if a[:5].lower() in ("/out:", "-out:")), None)
for flag in ("-o", "/fo", "-fo"):
    if out is None and flag in [a.lower() for a in args]:
        out = args[[a.lower() for a in args].index(flag) + 1]
if out:
    open(out, "wb").close()
"""


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("cc", "llvm-lib", "llvm-rc"):
            stub = Path(tmp) / name
            stub.write_text(STUB.format(python=sys.executable))
            stub.chmod(0o755)
        suffix = TARGET.replace("-", "_")
        env = {**os.environ, "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
               f"CC_{suffix}": f"{tmp}/cc", f"AR_{suffix}": f"{tmp}/llvm-lib"}
        return subprocess.run(["cargo", "check", "--manifest-path", str(APP / "Cargo.toml"),
                               "--target", TARGET, *sys.argv[1:]], env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
