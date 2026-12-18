#!/usr/bin/env python3
"""desktop_publish.py: a tagged desktop release's one publish, as
app-release.yml's `desktop-publish` job runs it once every build has passed:
both Macs, both Windows installers and the Linux AppImage and .deb, or
nothing at all.

`plan` checks the hand-over and writes the ordered upload list. Each build
job hands over only what passed its own checks (the Macs' Gatekeeper and
staple checks, the Windows installers' smoke tests and Authenticode
verification, the Linux smoke), with a status naming the SHA-256 of each file
it tested. `plan` refuses unless every architecture is there, of this
version, signed where its platform signs (Macs notarized, both with an updater
bundle), each file exactly the bytes its build tested, and the manifest
(latest.json, scripts/desktop_manifest.py) names exactly the four updater
platforms, each a file of this release with that file's own signature.

`publish` is the only writer of a tagged release's objects, in this order:

  1. versioned  first <path>/release.json (the release record), then every
                file under <prefix>/<path>/ (path: the version, or
                rc/<version> for a release candidate), immutable; for a
                release candidate its own rc/<version>/latest.json too
  2. alias      a final release's stable names the site links to:
                brindle_aarch64.dmg, brindle_x86_64.dmg, brindle.dmg (Apple
                Silicon), brindle_amd64.AppImage, brindle_amd64.deb,
                brindle_x64-setup.exe, brindle_arm64-setup.exe; none for a
                release candidate
  3. feed       the channel's pointer: latest.json for a final release,
                rc/latest.json (the rc channel) for a release candidate; a
                release candidate never writes the stable latest.json
  4. record     last, <path>/promoted.json: the channel named this version

Every object is read back from the bucket and must be the planned bytes
before the next is written, and every versioned file is downloaded through
its public URL (the site's route customers use, anonymously) and must be the
tested bytes, all before a stable name or the feed moves; a failure there
leaves them as they were. S3 can't move the stable names and the feed
together: each stable name's bytes are kept before any is written, each is
written only if unchanged since, and if a write among them fails, each one
this publish moved and that still holds this release is put back to exactly
what it held (conditionally, so another writer's change is left alone). A
stable name that didn't exist before stays (the role can't delete) and is
named in the error; app/README.md has the recovery.

A version directory that already holds files and no release.json is a
release from before this writer: the publish stops without writing into it.
app-feed-rollback.yml rolls back only to a version with promoted.json when it
has release.json (a version this writer staged but never promoted has the
first alone); a release published before this writer has neither and keeps
the old rules.

A version's files never change once published. Each versioned object is
created only if absent (an S3 conditional put); one already there must be the
same bytes (a re-run of this job on the same builds) or the publish stops: a
rebuilt release is a new version. Its manifest may differ only in what a
re-run writes anew (pub_date, notes) and must name the same files and
signatures.

The channel only moves forward. Before the aliases, `publish` reads the
pointer and goes on only if this release's version is not older (semver
precedence, allowing equal re-runs except during rollback, when only a
release above the recorded high-water mark can advance); otherwise the
versioned files stay published and the stable names and the feed are left
alone. The pointer is then written conditionally on what was read (its ETag,
or absent), so a publish that moved it meanwhile stops this one. app-release.yml
also runs one desktop-publish per channel at a time.

Standard library only: the job runs it with the runner's python3 and the AWS
CLI (whose own attempts AWS_MAX_ATTEMPTS sets).

Usage:
  python3 scripts/desktop_publish.py plan --version V --rc true|false --path P
      --dir DIR --status-dir DIR --windows-dir DIR --feed FILE --site URL
      --prefix PREFIX --out PLAN
  python3 scripts/desktop_publish.py publish --plan PLAN --bucket BUCKET
  python3 scripts/desktop_publish.py markers --version V --bucket BUCKET
      --prefix PREFIX --out DIR
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

MAC_ARCHES = ("aarch64", "x86_64")
# The Tauri updater's {arch} of each Windows build -> the arch in its NSIS installer's name.
WINDOWS_ARCHES = {"x86_64": "x64", "aarch64": "arm64"}
PLATFORMS = {f"darwin-{arch}" for arch in MAC_ARCHES} | {f"windows-{arch}" for arch in WINDOWS_ARCHES}
IMMUTABLE = "public, max-age=31536000, immutable"
NO_CACHE = "no-cache"
JSON = "application/json"
# Each file's Content-Type, by its last suffix.
TYPES = {
    ".dmg": "application/x-apple-diskimage",
    ".exe": "application/vnd.microsoft.portable-executable",
    ".AppImage": "application/vnd.appimage",
    ".deb": "application/vnd.debian.binary-package",
    ".gz": "application/gzip",
    ".sig": "text/plain",
    ".json": JSON,
}
PHASES = ("versioned", "alias", "feed", "record")
# How each upload is written: create (a versioned file: only if absent, else the same bytes),
# manifest (a version's own latest.json: only if absent, else naming the same files),
# alias (a stable name: overwritten only if unchanged since read), pointer (the channel's feed: forward only, conditional).
MODES = {"versioned": ("create", "manifest"), "alias": ("alias",), "feed": ("pointer",), "record": ("create",)}
# Each version this writer publishes carries these, read by app-feed-rollback.yml (feed_rollback.mjs):
# the release record, written before any of the version's files, and the promoted record, written
# only once the channel's feed names the version. Repair a missing second record while the
# stable feed still proves the promotion, before replacing that evidence.
RELEASE_RECORD = "release.json"
PROMOTED_RECORD = "promoted.json"
WRITER = "scripts/desktop_publish.py"
# How long one public download of a versioned file may take, end to end, in seconds.
PUBLIC_READ_SECONDS = 600


class PublishError(Exception):
    """A release that must not be published, or a publish that went wrong."""


@dataclass(frozen=True)
class Upload:
    file: str
    key: str
    sha256: str
    size: int
    cache_control: str
    content_type: str
    phase: str
    mode: str
    url: str = ""       # where customers download it (the site's route), checked before the feed moves


def content_type(name: str) -> str:
    return TYPES.get(Path(name).suffix, "application/octet-stream")


def parse_version(text: object) -> tuple[tuple[int, int, int], list[str]] | None:
    """A semver version's core and pre-release parts (build metadata dropped), or None."""
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", text) \
        if isinstance(text, str) else None
    if not match:
        return None
    return (int(match[1]), int(match[2]), int(match[3])), match[4].split(".") if match[4] else []


def precedence(a: tuple[tuple[int, int, int], list[str]], b: tuple[tuple[int, int, int], list[str]]) -> int:
    """Semver precedence of two parsed versions: <0, 0 or >0 (as release_publish.mjs's precedence)."""
    if a[0] != b[0]:
        return -1 if a[0] < b[0] else 1
    if not a[1] or not b[1]:
        return (-1 if a[1] else 0) + (1 if b[1] else 0)
    for x, y in zip(a[1], b[1]):
        if x == y:
            continue
        nx, ny = x.isdigit(), y.isdigit()
        if nx and ny:
            return -1 if int(x) < int(y) else 1
        if nx != ny:
            return -1 if nx else 1
        return -1 if x < y else 1
    return len(a[1]) - len(b[1])


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _status(path: Path, version: str, what: str) -> dict:
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PublishError(f"the {what} build handed nothing over (no readable {path.name})") from None
    if not isinstance(status, dict) or status.get("version") != version:
        raise PublishError(f"the {what} build is not {version}")
    return status


def _tested(directory: Path, status: dict, names: list[str], what: str) -> list[Path]:
    """`names` in `directory`, each the very bytes the build's status says it tested."""
    tested = status.get("sha256")
    if not isinstance(tested, dict):
        raise PublishError(f"the {what} build recorded no SHA-256 of what it tested")
    files = []
    for name in names:
        path = directory / name
        if not path.is_file():
            raise PublishError(f"the {what} build handed over no {name}")
        if tested.get(name) != sha256(path):
            raise PublishError(f"{name} is not the file the {what} build tested")
        files.append(path)
    return files


def handed_over(*, version: str, directory: Path, status_dir: Path, windows_dir: Path) -> list[Path]:
    """Every architecture's files, in publish order; raises PublishError unless all passed."""
    files = []
    for arch in MAC_ARCHES:
        status = _status(status_dir / f"macos-{arch}.status.json", version, f"macOS {arch}")
        for field in ("plist_version", "app_version"):
            if status.get(field) != version:
                raise PublishError(f"macOS {arch} {field} is {status.get(field)!r}, expected {version}")
        for check in ("signed", "notarized", "updater"):
            if status.get(check) is not True:
                raise PublishError(f"the macOS {arch} build is not {check}")
        bundle = f"brindle_{version}_{arch}.app.tar.gz"
        files += _tested(directory, status, [f"brindle_{version}_{arch}.dmg", bundle, f"{bundle}.sig"], f"macOS {arch}")
    for arch, setup_arch in WINDOWS_ARCHES.items():
        status = _status(windows_dir / f"windows-{arch}.status.json", version, f"Windows {arch}")
        for check in ("signed", "updater"):
            if status.get(check) is not True:
                raise PublishError(f"the Windows {arch} build is not {check}")
        installer = f"brindle_{version}_{setup_arch}-setup.exe"
        files += _tested(directory, status, [installer, f"{installer}.sig"], f"Windows {arch}")
    status = _status(status_dir / "linux.status.json", version, "Linux")
    files += _tested(directory, status, [f"brindle_{version}_amd64.AppImage", f"brindle_{version}_amd64.deb"], "Linux")
    return files


def bundle_of(platform: str, version: str) -> str:
    """The one updater bundle a manifest's platform entry must name."""
    kind, arch = platform.split("-", 1)
    return f"brindle_{version}_{arch}.app.tar.gz" if kind == "darwin" else f"brindle_{version}_{WINDOWS_ARCHES[arch]}-setup.exe"


def check_feed(feed: Path, version: str, base: str, versioned: dict[str, Path]) -> None:
    """The manifest names exactly the four updater platforms, each its own architecture's file of this release,
    with that file's signature."""
    try:
        manifest = json.loads(feed.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PublishError(f"no readable manifest {feed.name}") from None
    if manifest.get("version") != version:
        raise PublishError(f"{feed.name} is not {version}")
    platforms = manifest.get("platforms")
    if not isinstance(platforms, dict) or set(platforms) != PLATFORMS:
        raise PublishError(f"{feed.name} names {sorted(platforms or {})}, not every platform {sorted(PLATFORMS)}")
    for platform, entry in platforms.items():
        url = entry.get("url", "") if isinstance(entry, dict) else ""
        name = bundle_of(platform, version)
        if url != f"{base}/{name}" or name not in versioned or f"{name}.sig" not in versioned:
            raise PublishError(f"{feed.name}'s {platform} names {url or 'nothing'}, not this release's {name}")
        if entry.get("signature") != versioned[f"{name}.sig"].read_text(encoding="utf-8").strip():
            raise PublishError(f"{feed.name}'s {platform} signature is not {name}.sig")


def _record(version: str, name: str) -> dict:
    return {"version": version, "record": name, "writer": WRITER}


def plan(*, version: str, rc: bool, path: str, directory: Path, status_dir: Path, windows_dir: Path,
         feed: Path, site: str, prefix: str, work: Path) -> list[Upload]:
    """The uploads, in order. Raises PublishError when the release must not be published.
    `work`: where the release's two records (RELEASE_RECORD, PROMOTED_RECORD) are written to upload."""
    files = handed_over(version=version, directory=directory, status_dir=status_dir, windows_dir=windows_dir)
    versioned = {file.name: file for file in files}
    base = f"{site.rstrip('/')}/{path}"
    check_feed(feed, version, base, versioned)
    work.mkdir(parents=True, exist_ok=True)
    records = {}
    for name in (RELEASE_RECORD, PROMOTED_RECORD):
        records[name] = work / name
        # The same bytes on every run of this version, so a re-run's create finds them already there.
        records[name].write_text(json.dumps(_record(version, name)) + "\n", encoding="utf-8")

    def upload(file: Path, key: str, cache_control: str, phase: str, mode: str, public: bool = False) -> Upload:
        return Upload(str(file), f"{prefix}/{key}", sha256(file), file.stat().st_size, cache_control,
                      content_type(key), phase, mode, f"{base}/{Path(key).name}" if public else "")

    # The release record first: a version with any object of this writer's has it, so rollback can
    # tell one this writer never promoted (no PROMOTED_RECORD) from a release published before it.
    uploads = [upload(records[RELEASE_RECORD], f"{path}/{RELEASE_RECORD}", NO_CACHE, "versioned", "create")]
    uploads += [upload(file, f"{path}/{file.name}", IMMUTABLE, "versioned", "create", public=True) for file in files]
    record = upload(records[PROMOTED_RECORD], f"{path}/{PROMOTED_RECORD}", NO_CACHE, "record", "create")
    if rc:
        uploads.append(upload(feed, f"{path}/latest.json", IMMUTABLE, "versioned", "manifest"))
        uploads.append(upload(feed, "rc/latest.json", NO_CACHE, "feed", "pointer"))
        uploads.append(record)
        return uploads
    aliases = [(f"brindle_{version}_{arch}.dmg", f"brindle_{arch}.dmg") for arch in MAC_ARCHES]
    aliases += [
        (f"brindle_{version}_aarch64.dmg", "brindle.dmg"),
        (f"brindle_{version}_amd64.AppImage", "brindle_amd64.AppImage"),
        (f"brindle_{version}_amd64.deb", "brindle_amd64.deb"),
    ]
    aliases += [(f"brindle_{version}_{setup_arch}-setup.exe", f"brindle_{setup_arch}-setup.exe")
                for setup_arch in WINDOWS_ARCHES.values()]
    uploads += [upload(versioned[name], alias, NO_CACHE, "alias", "alias") for name, alias in aliases]
    uploads.append(upload(feed, "latest.json", NO_CACHE, "feed", "pointer"))
    uploads.append(record)
    return uploads


class AwsBucket:
    """The downloads bucket, through the AWS CLI's s3api (single PUTs, so S3's conditional writes apply)."""

    def __init__(self, bucket: str):
        self.bucket = bucket

    def _s3api(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["aws", "s3api", *args], capture_output=True, text=True, check=False)

    def _put(self, upload: Upload, *condition: str) -> bool:
        """True once written; False when S3 refused it on its condition (412, or 409 for a racing write)."""
        done = self._s3api("put-object", "--bucket", self.bucket, "--key", upload.key, "--body", upload.file,
                           "--cache-control", upload.cache_control, "--content-type", upload.content_type,
                           *condition)
        if done.returncode == 0:
            return True
        if "PreconditionFailed" in done.stderr or "ConditionalRequestConflict" in done.stderr:
            return False
        raise PublishError(f"could not upload {upload.key}: {_last_line(done.stderr)}")

    def create(self, upload: Upload) -> bool:
        """Write it only if nothing is at its key: False when something already is."""
        return self._put(upload, "--if-none-match", "*")

    def replace(self, upload: Upload, etag: str | None) -> None:
        """Write it only if its key still holds what was read (etag), or still nothing (None)."""
        condition = ("--if-match", etag) if etag else ("--if-none-match", "*")
        if not self._put(upload, *condition):
            raise PublishError(f"{upload.key} changed while this publish ran (another publish moved it): not overwritten")

    def holds_any(self, prefix: str) -> bool:
        """True if any object's key starts with prefix."""
        return bool(self._list(prefix))

    def read(self, key: str, dest: Path) -> str | None:
        """The object at key, into dest, and its ETag; None if there is none."""
        done = self._s3api("get-object", "--bucket", self.bucket, "--key", key, str(dest))
        if done.returncode == 0:
            return json.loads(done.stdout)["ETag"]
        if "NoSuchKey" in done.stderr:
            return None
        if "AccessDenied" in done.stderr or "Forbidden" in done.stderr or "(403)" in done.stderr:
            # With ListBucket scoped to the desktop prefix, S3 answers a missing key with 403
            # (its implicit check has no prefix). A 403 alone is never "not there": list the
            # exact key, and call it missing only if the listing works and lacks it.
            if self._absent(key):
                return None
            raise PublishError(f"could not read {key}: access denied (the release role needs s3:GetObject"
                               " on brindle/downloads/desktop/*, see deploy/aws/desktop-release.json)")
        raise PublishError(f"could not read {key}: {_last_line(done.stderr)}")

    def _absent(self, key: str) -> bool:
        """True only if listing `key` as a prefix works and shows no object named exactly `key`
        (the key itself, if present, sorts first among the keys it prefixes)."""
        return not any(isinstance(item, dict) and item.get("Key") == key for item in self._list(key))

    def _list(self, prefix: str) -> list:
        """The first object whose key starts with prefix, as a one-item listing ([] for none)."""
        listed = self._s3api("list-objects-v2", "--bucket", self.bucket, "--prefix", prefix, "--max-keys", "1",
                             "--no-paginate", "--output", "json")
        if listed.returncode != 0:
            raise PublishError(f"could not list {prefix}: {_last_line(listed.stderr)}"
                               " (the release role needs s3:GetObject and s3:ListBucket on"
                               " brindle/downloads/desktop/*, see deploy/aws/desktop-release.json)")
        try:
            contents = (json.loads(listed.stdout) if listed.stdout.strip() else {}).get("Contents") or []
        except (ValueError, AttributeError):
            raise PublishError(f"could not read the listing of {prefix}") from None
        if not isinstance(contents, list):
            raise PublishError(f"could not read the listing of {prefix}")
        return contents


def public_digest(url: str) -> tuple[str, int]:
    """The SHA-256 and size of what a customer downloads from url, read anonymously through the
    site's route (its redirects followed), streamed and never kept."""
    request = urllib.request.Request(url, headers={"User-Agent": "brindle-desktop-publish", "Cache-Control": "no-cache"})
    digest, size = hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(request, timeout=PUBLIC_READ_SECONDS) as response:
            for chunk in iter(lambda: response.read(1 << 20), b""):
                digest.update(chunk)
                size += len(chunk)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise PublishError(f"{url} is not downloadable: {e}") from None
    return digest.hexdigest(), size


def _last_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "no error output"


def _manifest(path: Path, *, expected_sha256: str | None = None) -> dict:
    try:
        data = path.read_bytes()
        if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
            raise PublishError(f"{path} changed since it was planned")
        manifest = json.loads(data.decode("utf-8"))
    except (OSError, ValueError):
        manifest = None
    if not isinstance(manifest, dict):
        raise PublishError(f"{path.name} is not a manifest")
    return manifest


def _hosted(upload: Upload, bucket, hosted: Path, *, created: bool) -> str:
    """Read upload's key back: it must be the planned bytes (or, for an existing manifest, name the same
    files). Its ETag."""
    hosted.unlink(missing_ok=True)
    etag = bucket.read(upload.key, hosted)
    if etag is None or not hosted.is_file():
        raise PublishError(f"{upload.key} is not hosted after it was written")
    if hosted.stat().st_size == upload.size and sha256(hosted) == upload.sha256:
        return etag
    if created or upload.mode in ("alias", "pointer"):
        raise PublishError(f"{upload.key} as hosted is not the file uploaded: stopping before the feed")
    if upload.mode == "manifest":
        ours, theirs = _manifest(Path(upload.file)), _manifest(hosted)
        if all(ours.get(field) == theirs.get(field) for field in ("version", "platforms")):
            return etag
    raise PublishError(f"{upload.key} is already published with other content: a version's files never change"
                       " (a rebuilt release needs a new version)")


def _keep_alias(bucket, upload: Upload, saved: Path | None, generation: str,
                scratch: Path) -> tuple[Path | None, bool]:
    """Return the original alias (None for absence) and whether an interrupted attempt moved it."""
    prefix, name = upload.key.rsplit("/", 1)
    key = f"{prefix}/alias-recovery/{generation}/{name}"
    # Claim the same create-only key for either state. A rerun must never
    # save the installer it just published as a formerly absent alias's backup.
    marker = b"brindle: absent alias\n"
    absent = hashlib.sha256(marker).hexdigest()
    source = saved if saved is not None else scratch / "absent"
    if saved is None:
        source.write_bytes(marker)
    digest = sha256(source)
    if saved is not None and digest == absent:
        raise PublishError(f"{upload.key} contains the recovery marker")
    backup = Upload(str(source), key, digest, source.stat().st_size, NO_CACHE,
                    upload.content_type, "backup", "create")
    if bucket.create(backup):
        _hosted(backup, bucket, scratch / "verified-backup", created=True)
        return saved, False
    original = scratch / "original"
    if bucket.read(key, original) is None:
        raise PublishError(f"Missing recovery copy for {upload.key}")
    original_digest = sha256(original)
    if digest == original_digest:
        return saved, False
    if saved is None or digest != upload.sha256:
        raise PublishError(f"{upload.key} changed outside this publish")
    if original_digest == absent:
        return None, True
    original.replace(saved)
    return saved, True


def _restore_aliases(tried: dict[Upload, Path | None], bucket, scratch: Path) -> str:
    """Put each stable name this publish tried to move back to the bytes it held before (`tried`: each
    alias and its earlier bytes, None if it had none). One is put back only while it still holds this
    release's bytes, conditionally on that, so a change another writer made meanwhile is left alone.
    What happened, for the error."""
    restored, left = [], []
    now = scratch / "restore"
    for upload, before in tried.items():
        try:
            now.unlink(missing_ok=True)
            etag = bucket.read(upload.key, now)
            if etag is None or sha256(now) != upload.sha256:
                continue    # never moved (the write failed), or another writer's since: not ours to undo
            if before is None:
                # The release role can't delete: app/README.md says how to recover.
                left.append(f"{upload.key} (nothing was there before, and the role can't delete it)")
                continue
            back = Upload(str(before), upload.key, sha256(before), before.stat().st_size, upload.cache_control,
                          upload.content_type, upload.phase, upload.mode)
            bucket.replace(back, etag)
            _hosted(back, bucket, now, created=True)
            restored.append(upload.key)
        except (PublishError, OSError) as e:
            left.append(f"{upload.key} ({e})")
    summary = f"stable names put back as they were: {', '.join(restored) or 'none'}"
    return summary + (f"; left on this release: {'; '.join(left)}" if left else "")


def _recover_promotion(bucket, prefix: str, manifest: dict, scratch: Path) -> None:
    """Only the stable pointer itself proves which staged release went live."""
    version = manifest.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise PublishError("the stable feed names no stable version")
    directory = f"{prefix}/{version}"
    release = scratch / "live-release"
    if bucket.read(f"{directory}/{RELEASE_RECORD}", release) is None:
        return  # Legacy release, never write into it.
    if _manifest(release) != _record(version, RELEASE_RECORD):
        raise PublishError(f"invalid release record for {directory}")
    marker = scratch / "live-promoted"
    key = f"{directory}/{PROMOTED_RECORD}"
    expected = _record(version, PROMOTED_RECORD)
    if bucket.read(key, marker) is not None:
        if _manifest(marker) != expected:
            raise PublishError(f"invalid promotion record for {directory}")
        return
    marker.write_text(json.dumps(expected) + "\n", encoding="utf-8")
    upload = Upload(str(marker), key, sha256(marker), marker.stat().st_size,
                    NO_CACHE, JSON, "record", "create")
    created = bucket.create(upload)
    _hosted(upload, bucket, scratch / "verified", created=created)
    if created:
        print(f"Recovered {upload.key}")


def publish(uploads: list[Upload], bucket, public=public_digest) -> bool:
    """Each upload in phase order, each read back and checked before the next is written.
    True when the channel moved to this release; False when the feed stayed as it was.
    `public(url)` gives the SHA-256 and size a customer downloads from url."""
    if [u.phase for u in uploads] != sorted((u.phase for u in uploads), key=PHASES.index):
        raise PublishError("the plan is out of order")
    if any(u.mode not in MODES[u.phase] for u in uploads) or [u.mode for u in uploads].count("pointer") != 1:
        raise PublishError("the plan's writes are not one release's")
    pointer = next(u for u in uploads if u.mode == "pointer")
    if not isinstance(pointer.sha256, str):
        raise PublishError(f"missing or invalid digest for {pointer.key}")
    candidate = _manifest(Path(pointer.file), expected_sha256=pointer.sha256)
    pointer_version = candidate.get("version")
    ours = parse_version(pointer_version)
    if ours is None:
        raise PublishError(f"{pointer.file} names no version")
    # A saved plan reaches publish without going through plan again. Check the
    # actual feed and its destination before staging even the release record.
    aliases = [u for u in uploads if u.phase == "alias"]
    record = next((u for u in uploads if u.phase == "versioned" and u.key.endswith(f"/{RELEASE_RECORD}")), None)
    if record is None or not record.key.endswith(f"/{pointer_version}/{RELEASE_RECORD}"):
        raise PublishError("the release directory does not match the candidate")
    channel = record.key.rsplit("/", 2)[0]
    if pointer.key != f"{channel}/latest.json":
        raise PublishError(f"the feed {pointer.key} does not match the release directory")
    rc = channel.endswith("/rc")
    if (rc and aliases) or (not rc and not aliases) or any(u.key.rsplit("/", 1)[0] != channel for u in aliases):
        raise PublishError(f"the plan's aliases do not match the channel {pointer.key}")
    number = r"(?:0|[1-9][0-9]*)"
    stable = rf"{number}\.{number}\.{number}"
    expected = rf"{stable}-rc\.[1-9][0-9]*" if rc else stable
    if not re.fullmatch(expected, pointer_version):
        raise PublishError(f"invalid candidate {pointer_version!r} for {pointer.key}")
    with tempfile.TemporaryDirectory() as scratch:
        hosted, current = Path(scratch) / "hosted", Path(scratch) / "current"

        def write(upload: Upload, etag: str | None = None, *, verify_only: bool = False) -> None:
            if sha256(Path(upload.file)) != upload.sha256:
                raise PublishError(f"{upload.file} changed since it was planned")
            created = True
            if verify_only:
                created = False
            elif upload.mode in ("create", "manifest"):
                created = bucket.create(upload)
            else:
                bucket.replace(upload, etag)
            _hosted(upload, bucket, hosted, created=created)
            print(f"{upload.phase}: {upload.key} ({upload.sha256}{'' if created else ', already published'})")

        # Before anything is written: the role can read the channel back (or a missing feed reads as
        # missing, not denied), so a publish that could never verify writes nothing.
        initial_etag = bucket.read(pointer.key, current)
        # A version directory with files and no release record is a release from before this writer:
        # never written into, so it stays exactly as it was (and a rollback target, by the old rules).
        recorded = bucket.read(record.key, hosted) is not None
        if not recorded:
            directory = record.key.rsplit("/", 1)[0] + "/"
            if bucket.holds_any(directory):
                raise PublishError(f"{directory} already holds files published before this writer: nothing written"
                                   " (a rebuilt release needs a new version)")
        # The live stable feed proves its aliases were written first. A release record must
        # already exist, and the feed must name the same platform bundles and signatures.
        already_live = False
        if aliases and recorded and initial_etag is not None:
            initial = _manifest(current)
            already_live = (initial.get("rollback", False) is False and initial.get("version") == pointer_version
                            and initial.get("platforms") == candidate.get("platforms"))
        for upload in (u for u in uploads if u.phase == "versioned"):
            write(upload, verify_only=already_live)
        # Everything versioned is hosted. Customers download through the site, not the bucket: each
        # file the feed and the stable names lead to must come through that route as tested.
        for upload in (u for u in uploads if u.url):
            if public(upload.url) != (upload.sha256, upload.size):
                raise PublishError(f"{upload.url} does not download as {upload.key} was tested: stopping before the feed")
            print(f"public: {upload.url}")
        # Move the channel only forward.
        etag = bucket.read(pointer.key, current)
        if already_live:
            if etag != initial_etag:
                raise PublishError(f"{pointer.key} changed while verifying {pointer_version}")
            _recover_promotion(bucket, channel, initial, Path(scratch))
            print(f"{pointer.key} already holds {pointer_version}")
            return False
        live = None
        if etag is not None:
            manifest = _manifest(current)
            live = manifest.get("version")
            theirs = parse_version(live)
            if theirs is None:
                raise PublishError(f"the published {pointer.key} names no version ({live!r})")
            rollback = manifest.get("rollback", False)
            if not isinstance(rollback, bool):
                raise PublishError(f"invalid rollback flag in {pointer.key}")
            if rollback:
                floor = manifest.get("rollback_floor")
                parsed = parse_version(floor)
                if (parsed is None or not re.fullmatch(stable, floor) or not re.fullmatch(stable, live)
                        or precedence(parsed, theirs) < 0):
                    raise PublishError(f"unknown rollback floor in {pointer.key}")
                if precedence(ours, parsed) <= 0:
                    print(f"{pointer.key} is rolled back to {live}: only a stable release newer than {floor} may replace it")
                    return False
            elif precedence(ours, theirs) < 0:
                print(f"{pointer.key} already holds {live}, newer: the stable names and the feed are left as they are")
                return False
            if aliases and (live != pointer_version or recorded):
                _recover_promotion(bucket, channel, manifest, Path(scratch))
        # The stable names and then the feed. S3 can't swap them together: each stable name's bytes are
        # kept first, each is written only if unchanged since, and if any write fails the ones this
        # publish moved go back to exactly what they held (whatever release that was).
        tried: dict[Upload, Path | None] = {}
        before = Path(scratch) / "before"
        before.mkdir()
        kept = []
        # A rerun can regenerate pub_date and notes, but the versioned files are immutable.
        generation = hashlib.sha256(f"{etag}:{pointer_version}".encode()).hexdigest()
        try:
            for n, upload in enumerate(aliases):
                saved = before / str(n)
                was = bucket.read(upload.key, saved)
                prior, moved = _keep_alias(bucket, upload, saved if was is not None else None, generation, Path(scratch))
                if moved:
                    # The rerun can fail before it reaches this alias again.
                    tried[upload] = prior
                kept.append((upload, was, prior))
            for upload, was, prior in kept:
                tried[upload] = prior
                write(upload, was)
        except (PublishError, OSError) as failure:
            # The feed was never written: whatever it names (this version too, after a rollback to
            # it), the stable names go back to what they held with it.
            raise PublishError(f"{failure}; {_restore_aliases(tried, bucket, Path(scratch))}") from None
        verification_error = None
        try:
            write(pointer, etag)
        except (PublishError, OSError) as failure:
            # Did the feed write land (its read-back failed) or not? Only this publish's own write
            # counts: the planned bytes under an ETag other than the one read before it.
            try:
                now = bucket.read(pointer.key, current)
                ours_now = now is not None and now != etag and sha256(current) == pointer.sha256
            except (PublishError, OSError) as e:
                raise PublishError(f"{failure}; could not read {pointer.key}, so the stable names were not put"
                                   f" back: {e}") from None
            if not ours_now:
                if now is not None and now != etag:
                    raise PublishError(f"{failure}; the feed moved meanwhile, leaving stable names alone") from None
                raise PublishError(f"{failure}; {_restore_aliases(tried, bucket, Path(scratch))}") from None
            verification_error = failure
        for upload in (u for u in uploads if u.phase == "record"):
            write(upload)
        if verification_error:
            raise PublishError(f"{verification_error}; the feed holds this publish's {pointer_version}:"
                               " its stable names stay")
    return True


def rollback_markers(bucket, prefix: str, version: str, out: Path) -> str:
    """Save the feed and its ETag together, repairing its promotion before checking the target.
    Read records from the bucket itself (never through the site,
    where a 403 or a cached 404 would pass for "none") into out, for feed_rollback.mjs; a record the
    bucket has not is left out of out. Raises when the records are unknown or disagree. What was found."""
    out.mkdir(parents=True, exist_ok=True)
    current, condition = out / "current.json", out / "current.etag"
    current.unlink(missing_ok=True)
    condition.unlink(missing_ok=True)
    etag = bucket.read(f"{prefix}/latest.json", current)
    if etag is not None:
        if not isinstance(etag, str) or not etag:
            raise PublishError("missing stable feed ETag")
        with tempfile.TemporaryDirectory() as scratch:
            _recover_promotion(bucket, prefix, _manifest(current), Path(scratch))
        condition.write_text(etag, encoding="utf-8")
    found = {}
    for name in (RELEASE_RECORD, PROMOTED_RECORD):
        dest = out / name
        dest.unlink(missing_ok=True)
        if bucket.read(f"{prefix}/{version}/{name}", dest) is None:
            dest.unlink(missing_ok=True)
            continue
        try:
            record = json.loads(dest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = None
        if record != _record(version, name):
            raise PublishError(f"{prefix}/{version}/{name} is not {version}'s {name}")
        found[name] = record
    if PROMOTED_RECORD in found and RELEASE_RECORD not in found:
        raise PublishError(f"{version} has {PROMOTED_RECORD} and no {RELEASE_RECORD}: not a release this writer made")
    if not found:
        return f"{version}: no release records (published before desktop_publish.py)"
    return f"{version}: " + ", ".join(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("plan")
    p.add_argument("--version", required=True)
    p.add_argument("--rc", required=True, choices=("true", "false"))
    p.add_argument("--path", required=True, help="the version's directory under the prefix")
    p.add_argument("--dir", required=True, type=Path, help="the version's files, every platform's")
    p.add_argument("--status-dir", required=True, type=Path, help="the Mac and Linux builds' status files")
    p.add_argument("--windows-dir", required=True, type=Path, help="the Windows builds' status files")
    p.add_argument("--feed", required=True, type=Path)
    p.add_argument("--site", required=True)
    p.add_argument("--prefix", required=True)
    p.add_argument("--out", required=True, type=Path)
    u = commands.add_parser("publish")
    u.add_argument("--plan", required=True, type=Path)
    u.add_argument("--bucket", required=True)
    m = commands.add_parser("markers", help="a stable version's release records, for app-feed-rollback.yml")
    m.add_argument("--version", required=True)
    m.add_argument("--bucket", required=True)
    m.add_argument("--prefix", required=True)
    m.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "markers":
            print(rollback_markers(AwsBucket(args.bucket), args.prefix, args.version, args.out))
        elif args.command == "plan":
            uploads = plan(version=args.version, rc=args.rc == "true", path=args.path, directory=args.dir,
                           status_dir=args.status_dir, windows_dir=args.windows_dir, feed=args.feed,
                           site=args.site, prefix=args.prefix, work=args.out.parent / "records")
            args.out.write_text(json.dumps([asdict(u) for u in uploads], indent=2) + "\n", encoding="utf-8")
            for upload in uploads:
                print(f"{upload.phase}: {upload.key}")
        else:
            uploads = [Upload(**u) for u in json.loads(args.plan.read_text(encoding="utf-8"))]
            moved = publish(uploads, AwsBucket(args.bucket))
            pointer = next(u for u in uploads if u.mode == "pointer")
            version = _manifest(Path(pointer.file)).get("version")
            files = sum(u.phase == "versioned" for u in uploads)
            line = (f"Published brindle desktop {version}: {files} versioned files, then {pointer.key}\n" if moved
                    else f"Verified {files} versioned files for brindle desktop {version}. {pointer.key} was left as is.\n")
            print(line, end="")
            if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                with open(summary, "a", encoding="utf-8") as f:
                    f.write(line)
    except PublishError as e:
        print(f"::error::{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
