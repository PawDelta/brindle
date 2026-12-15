#!/usr/bin/env python3
"""Fetch AWS's DynamoDB Local into the harness cache and check Java is there to run it.

Nothing is installed on the system and nothing goes into a repo: DynamoDB Local
lands under ``~/.cache/plan-ownership-e2e`` (``PLAN_E2E_CACHE`` overrides it).

* Java: the system's own (``/usr/libexec/java_home`` on macOS, else ``java``
  on PATH; ``PLAN_E2E_JAVA`` overrides). Nothing is downloaded for it.
* DynamoDB Local: ``dynamodb_local_latest.tar.gz`` from AWS's download host,
  checked against the ``.sha256`` file AWS publishes beside it.

A file whose checksum doesn't match is deleted and the script fails. Running it
again reuses what is already there and verified. It writes
``dynamodb-local.json`` (the java binary and the DynamoDB Local folder), which
``run.py --store dynamodb-local`` reads.

    python scripts/plan_ownership_e2e/setup_dynamodb_local.py
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import Blocked, cache_dir  # noqa: E402

DYNAMO = "https://d1ni2b6xgvw0s0.cloudfront.net/v2.x/dynamodb_local_latest.tar.gz"
MANIFEST = "dynamodb-local.json"
DOWNLOAD_LIMIT = 600.0     # seconds for one download


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "plan-ownership-e2e-setup"})
    with urllib.request.urlopen(req, timeout=DOWNLOAD_LIMIT) as resp:
        return resp.read()


def _download(url: str, dest: Path, sha256: str) -> Path:
    if dest.exists() and _sha(dest) == sha256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    print(f"downloading {url}", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "plan-ownership-e2e-setup"})
    with urllib.request.urlopen(req, timeout=DOWNLOAD_LIMIT) as resp, open(part, "wb") as out:
        shutil.copyfileobj(resp, out)
    got = _sha(part)
    if got != sha256:
        part.unlink()
        raise Blocked(f"checksum mismatch for {url}: published {sha256}, downloaded {got}; nothing kept")
    part.replace(dest)
    return dest


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract(archive: Path, into: Path) -> Path:
    if into.exists():
        return into
    tmp = into.with_name(into.name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        try:
            tar.extractall(tmp, filter="data")
        except TypeError:          # Python before 3.12: check every member stays inside by hand
            base = tmp.resolve()
            for m in tar.getmembers():
                target = (tmp / m.name).resolve()
                if base not in (target, *target.parents) or m.isdev():
                    raise Blocked(f"{archive.name}: unsafe member {m.name!r}") from None
                if m.issym() or m.islnk():
                    link = (target.parent / m.linkname).resolve()
                    if base not in (link, *link.parents):
                        raise Blocked(f"{archive.name}: link {m.name!r} leaves the folder") from None
            tar.extractall(tmp)
    tmp.replace(into)
    return into


def find_java() -> Path:
    """The system's Java: PLAN_E2E_JAVA, else what /usr/libexec/java_home names (macOS),
    else ``java`` on PATH. It must run (``java -version``); nothing is downloaded."""
    candidates = []
    if os.environ.get("PLAN_E2E_JAVA"):
        candidates.append(Path(os.environ["PLAN_E2E_JAVA"]).expanduser())
    if Path("/usr/libexec/java_home").exists():
        got = subprocess.run(["/usr/libexec/java_home"], capture_output=True, text=True)
        if got.returncode == 0 and got.stdout.strip():
            candidates.append(Path(got.stdout.strip()) / "bin" / "java")
    on_path = shutil.which("java")
    if on_path:
        candidates.append(Path(on_path))
    for java in candidates:
        if java.exists() and subprocess.run([str(java), "-version"], capture_output=True).returncode == 0:
            return java
    raise Blocked("no working Java: install one system-wide (e.g. Eclipse Temurin) or set PLAN_E2E_JAVA "
                  "to a java binary")


def dynamodb_local() -> Path:
    published = _get(DYNAMO + ".sha256").decode().split()[0].strip().lower()
    root = cache_dir() / "dynamodb-local"
    archive = _download(DYNAMO, root / f"dynamodb_local_{published[:12]}.tar.gz", published)
    folder = _extract(archive, root / published[:12])
    if not (folder / "DynamoDBLocal.jar").exists():
        raise Blocked(f"no DynamoDBLocal.jar in {folder}")
    return folder


def main() -> int:
    try:
        manifest = {"java": str(find_java()), "dynamodb_local": str(dynamodb_local())}
    except Blocked as e:
        print(f"BLOCKED: {e}", file=sys.stderr)
        return 2
    path = cache_dir() / MANIFEST
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"ready: {path}\n{json.dumps(manifest, indent=2)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
