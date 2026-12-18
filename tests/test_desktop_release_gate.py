"""A tagged desktop release's gate and its one publish.

scripts/desktop_release_gate.py: which pushed app-v* tags skip the release-gate
reviewer (only an automated release candidate: the RC App's bot pushed a
canonical rc tag of package.json's version, at a commit on main), and that a
bot-pushed tag failing any check fails closed instead of waiting or building.

scripts/desktop_publish.py: app-release.yml's desktop-publish job publishes
every platform or nothing: both Macs, both Windows installers and the Linux
AppImage and .deb, each the bytes its build tested, the versioned files first,
each read back from the bucket, then a final release's stable names, and the
feed last."""
import dataclasses
import hashlib
import importlib.util
import json
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load("desktop_release_gate")
dp = _load("desktop_publish")

SLUG = "brindle-desktop-rc"
BOT = f"{SLUG}[bot]"
SHA = "0123456789abcdef0123456789abcdef01234567"
RC_PUSH = gate.Push(
    event="push", ref_type="tag", ref_name="app-v0.7.0-rc.3", sha=SHA, sender_login=BOT, sender_type="Bot",
    actor=BOT, triggering_actor=BOT, created=True, forced=False, app_slug=SLUG, package_version="0.7.0-rc.3",
    tag_sha=SHA, on_main=True)


def test_the_rc_apps_canonical_release_candidate_on_main_skips_the_reviewer():
    auto, _ = gate.decide(RC_PUSH)
    assert auto is True


@pytest.mark.parametrize("change", [
    {"sender_login": "maintainer", "sender_type": "User", "actor": "maintainer", "triggering_actor": "maintainer"},
    # No App configured: even a [bot] sender waits for a reviewer.
    pytest.param({"app_slug": ""}, marks=pytest.mark.variant("an unset DESKTOP_RC_APP_SLUG must never match a bot")),
    {"app_slug": "Not A Slug"},
    # The original push is still valid when a person re-runs the bot's workflow.
    {"triggering_actor": "maintainer"},
])
def test_non_automated_attempts_wait_for_the_reviewer(change):
    auto, _ = gate.decide(dataclasses.replace(RC_PUSH, **change))
    assert auto is False


@pytest.mark.parametrize("change", [
    {"sender_type": "User"},
    {"actor": "maintainer"},
    pytest.param({"created": False}, marks=pytest.mark.variant("an existing tag pushed again is not one the bot just created")),
    pytest.param({"forced": True}, marks=pytest.mark.variant("a tag moved by a forced push is not the one the bot created")),
    # The bot can never publish a stable release without a reviewer.
    {"ref_name": "app-v0.7.0", "package_version": "0.7.0"},
    {"package_version": "0.7.0-rc.4"},
    {"tag_sha": "f" * 40},
    pytest.param({"on_main": False}, marks=pytest.mark.variant("a bot RC tag on a commit outside main must fail closed")),
    pytest.param({"on_main": False, "triggering_actor": "maintainer"}, marks=pytest.mark.variant(
        "a human re-run of an invalid bot push must still fail closed")),
])
def test_a_tag_the_rc_bot_pushed_that_fails_a_check_fails_closed(change):
    with pytest.raises(gate.GateError):
        gate.decide(dataclasses.replace(RC_PUSH, **change))


VERSION = "0.7.0"
SITE = "https://getbrindle.io/downloads/desktop"
PREFIX = "brindle/downloads/desktop"


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hand_over(tmp_path, version=VERSION, rc=False):
    """Every build's hand-over, as desktop-publish has it after its downloads and
    its Combine step: the version's files (the Windows installers staged beside
    the Macs), the Mac and Linux statuses, the Windows statuses, and latest.json."""
    path = f"rc/{version}" if rc else version
    files, status, windows = tmp_path / "desktop" / version, tmp_path / "handoff", tmp_path / "windows"
    for d in (files, status, windows):
        d.mkdir(parents=True)

    def build(names, status_file, **flags):
        for name in names:
            (files / name).write_text(f"signature of {name}" if name.endswith(".sig") else f"bytes of {name}")
        status_file.write_text(json.dumps({"version": version, **flags,
                                           "sha256": {name: _sha(files / name) for name in names}}))

    platforms = {}
    for arch in dp.MAC_ARCHES:
        bundle = f"brindle_{version}_{arch}.app.tar.gz"
        build([f"brindle_{version}_{arch}.dmg", bundle, f"{bundle}.sig"], status / f"macos-{arch}.status.json",
              plist_version=version, app_version=version, signed=True, notarized=True, updater=True)
        platforms[f"darwin-{arch}"] = {"signature": f"signature of {bundle}.sig", "url": f"{SITE}/{path}/{bundle}"}
    for arch, setup_arch in dp.WINDOWS_ARCHES.items():
        installer = f"brindle_{version}_{setup_arch}-setup.exe"
        build([installer, f"{installer}.sig"], windows / f"windows-{arch}.status.json", signed=True, updater=True)
        platforms[f"windows-{arch}"] = {"signature": f"signature of {installer}.sig", "url": f"{SITE}/{path}/{installer}"}
    build([f"brindle_{version}_amd64.AppImage", f"brindle_{version}_amd64.deb"], status / "linux.status.json")
    feed = files / "latest.json" if rc else tmp_path / "desktop" / "latest.json"
    feed.write_text(json.dumps({"version": version, "notes": "n", "pub_date": "d", "platforms": platforms}))
    return {"version": version, "rc": rc, "path": path, "directory": files, "status_dir": status,
            "windows_dir": windows, "feed": feed, "site": SITE, "prefix": PREFIX, "work": tmp_path / "records"}


class Bucket:
    """The downloads bucket, with S3's conditional writes: key -> (bytes, ETag), and the writes in order."""

    def __init__(self, corrupt=()):
        self.objects, self.order, self.corrupt, self.etags = {}, [], set(corrupt), 0

    def seed(self, key, data):
        self.etags += 1
        self.objects[key] = (data, f'"{self.etags}"')

    def _write(self, upload):
        data = Path(upload.file).read_bytes()
        self.seed(upload.key, data + b"!" if upload.key in self.corrupt else data)
        self.order.append(upload.key)

    def create(self, upload):
        if upload.key in self.objects:
            return False
        self._write(upload)
        return True

    def replace(self, upload, etag):
        if self.objects.get(upload.key, (None, None))[1] != etag:
            raise dp.PublishError(f"{upload.key} changed")
        self._write(upload)

    def read(self, key, dest):
        if key not in self.objects:
            return None
        dest.write_bytes(self.objects[key][0])
        return self.objects[key][1]

    def holds_any(self, prefix):
        return any(key.startswith(prefix) for key in self.objects)

    def public(self, url):
        """The site's route: what a customer downloads from url, the bucket's object behind it."""
        data = self.objects[PREFIX + url.removeprefix(SITE)][0]
        return hashlib.sha256(data).hexdigest(), len(data)


def publish(h, bucket):
    return dp.publish(dp.plan(**h), bucket, public=bucket.public)


def feed(version):
    return json.dumps({"version": version, "platforms": {}}).encode()


@pytest.mark.variant("the main path end to end: every platform's file, all seven stable names, the feed last")
def test_a_final_release_publishes_every_platform_then_its_stable_names_then_the_feed_last(tmp_path):
    bucket = Bucket()
    bucket.seed(f"{PREFIX}/latest.json", feed("0.6.20"))
    assert publish(hand_over(tmp_path), bucket) is True
    record, promoted = f"{PREFIX}/{VERSION}/release.json", f"{PREFIX}/{VERSION}/promoted.json"
    versioned = [key for key in bucket.order if key.startswith(f"{PREFIX}/{VERSION}/") and key not in (record, promoted)]
    stable = {
        "brindle_aarch64.dmg": "brindle_0.7.0_aarch64.dmg", "brindle_x86_64.dmg": "brindle_0.7.0_x86_64.dmg",
        "brindle.dmg": "brindle_0.7.0_aarch64.dmg", "brindle_amd64.AppImage": "brindle_0.7.0_amd64.AppImage",
        "brindle_amd64.deb": "brindle_0.7.0_amd64.deb", "brindle_x64-setup.exe": "brindle_0.7.0_x64-setup.exe",
        "brindle_arm64-setup.exe": "brindle_0.7.0_arm64-setup.exe",
    }
    assert {key.rsplit("/", 1)[1] for key in versioned} == {
        *(f"brindle_0.7.0_{arch}{ext}" for arch in ("aarch64", "x86_64") for ext in (".dmg", ".app.tar.gz", ".app.tar.gz.sig")),
        *(f"brindle_0.7.0_{arch}-setup.exe{sig}" for arch in ("x64", "arm64") for sig in ("", ".sig")),
        "brindle_0.7.0_amd64.AppImage", "brindle_0.7.0_amd64.deb"}
    recovery = [key for key in bucket.order if key.startswith(f"{PREFIX}/alias-recovery/")]
    assert bucket.order == [record, *versioned, *recovery, *(f"{PREFIX}/{name}" for name in stable),
                            f"{PREFIX}/latest.json", promoted]
    for name, source in stable.items():
        assert bucket.objects[f"{PREFIX}/{name}"][0] == bucket.objects[f"{PREFIX}/{VERSION}/{source}"][0]


@pytest.mark.parametrize("version,rc", [
    pytest.param("0.7.0-beta.1", False, id="beta", marks=pytest.mark.variant(
        "a beta must write nothing even when the stable channel has no feed or rollback floor")),
    pytest.param("0.7.0+build.1", False, marks=pytest.mark.variant(
        "semver precedence discards metadata but stable aliases require a plain version")),
    pytest.param("0.7.0-rc.3", False, marks=pytest.mark.variant(
        "a valid release candidate must never move stable aliases")),
    pytest.param(VERSION, True, marks=pytest.mark.variant(
        "a final release must not advance the RC feed")),
    pytest.param("0.7.0-beta.1", True, marks=pytest.mark.variant(
        "the RC channel must reject other prereleases")),
])
def test_reject_nonstable_or_wrong_channel_before_any_write(tmp_path, version, rc):
    bucket = Bucket()
    uploads = dp.plan(**hand_over(tmp_path, version, rc))
    with pytest.raises(dp.PublishError):
        dp.publish(uploads, bucket, public=bucket.public)
    assert bucket.order == []


@pytest.mark.parametrize("version", [
    pytest.param("0.7.0-beta.1", marks=pytest.mark.variant(
        "replacing the beta feed with a final feed must not expose beta installers under stable aliases")),
    pytest.param(VERSION, marks=pytest.mark.variant(
        "the release directory still matches, so only the digest detects the replacement")),
])
def test_reject_nonstable_plan_with_replaced_feed(tmp_path, version):
    bucket = Bucket()
    h = hand_over(tmp_path, version)
    uploads = dp.plan(**h)
    h["feed"].write_bytes(feed(VERSION))
    with pytest.raises(dp.PublishError):
        dp.publish(uploads, bucket, public=bucket.public)
    assert bucket.order == []


def test_reject_nonstable_saved_plan_with_null_pointer_digest(tmp_path):
    bucket = Bucket()
    saved = [dataclasses.asdict(u) for u in dp.plan(**hand_over(tmp_path))]
    next(u for u in saved if u["mode"] == "pointer")["sha256"] = None
    with pytest.raises(dp.PublishError):
        dp.publish([dp.Upload(**u) for u in saved], bucket, public=bucket.public)
    assert bucket.order == []


@pytest.mark.parametrize("channel", [
    pytest.param("rc", marks=pytest.mark.variant("stable aliases cannot accompany the canonical RC pointer")),
    pytest.param("beta", marks=pytest.mark.variant("an unknown subdirectory must not pass a latest.json suffix check")),
])
def test_reject_nonstable_feed_destination_in_saved_alias_plan(tmp_path, channel):
    bucket = Bucket()
    uploads = dp.plan(**hand_over(tmp_path))
    saved = [dataclasses.replace(u, key=f"{PREFIX}/{channel}/latest.json") if u.mode == "pointer" else u
             for u in uploads]
    with pytest.raises(dp.PublishError):
        dp.publish(saved, bucket, public=bucket.public)
    assert bucket.order == []


@pytest.mark.variant("a release candidate that moves the rc channel must still write no stable key")
def test_a_release_candidate_writes_its_own_feed_then_the_rc_channel_and_nothing_stable(tmp_path):
    bucket = Bucket()
    publish(hand_over(tmp_path, version="0.7.0-rc.3", rc=True), bucket)
    assert all(key.startswith(f"{PREFIX}/rc/") for key in bucket.order)
    assert bucket.order[-3:] == [f"{PREFIX}/rc/0.7.0-rc.3/latest.json", f"{PREFIX}/rc/latest.json",
                                 f"{PREFIX}/rc/0.7.0-rc.3/promoted.json"]


@pytest.mark.parametrize("version,rc,pointer,published", [
    pytest.param(VERSION, False, "latest.json", "0.8.0",
                 marks=pytest.mark.variant("the stable channel: its seven stable names must stay on the newer release too")),
    # rc.10 is newer than rc.9: compared as numbers, not text.
    ("0.7.0-rc.9", True, "rc/latest.json", "0.7.0-rc.10"),
])
def test_an_older_release_publishing_after_a_newer_one_leaves_the_channel_on_the_newer(
        tmp_path, version, rc, pointer, published):
    bucket = Bucket()
    bucket.seed(f"{PREFIX}/{pointer}", feed(published))
    newer = bucket.objects[f"{PREFIX}/{pointer}"]
    assert publish(hand_over(tmp_path, version=version, rc=rc), bucket) is False
    assert bucket.objects[f"{PREFIX}/{pointer}"] == newer
    path = f"rc/{version}" if rc else version
    assert bucket.order and all(key.startswith(f"{PREFIX}/{path}/") for key in bucket.order)
    # Never live, so never a rollback target.
    assert f"{PREFIX}/{path}/promoted.json" not in bucket.objects


@pytest.mark.parametrize("recover", [
    "readback",
    pytest.param("publish", marks=pytest.mark.variant(
        "a newer publish must repair the previous promotion before overwriting the only feed that proves it")),
    pytest.param("same-version", marks=pytest.mark.variant(
        "a stable rerun must recover the missing marker without touching the public feed or aliases")),
    pytest.param("rollback", marks=pytest.mark.variant(
        "rollback must repair the live version from its ETag snapshot while leaving the staged target unmarked")),
])
def test_recover_promotion(tmp_path, recover):
    pointer = f"{PREFIX}/latest.json"
    promoted = f"{PREFIX}/{VERSION}/promoted.json"

    class Interrupted(Bucket):
        failing = True

        def read(self, key, dest):
            if recover == "readback" and self.failing and key == pointer and key in self.objects:
                self.failing = False
                raise dp.PublishError(key)
            return super().read(key, dest)

        def create(self, upload):
            if self.failing and upload.key == promoted:
                raise dp.PublishError(promoted)
            return super().create(upload)

    bucket = Interrupted()
    with pytest.raises(dp.PublishError):
        publish(hand_over(tmp_path), bucket)
    live = bucket.objects[pointer]
    assert json.loads(live[0])["version"] == VERSION
    if recover != "readback":
        assert promoted not in bucket.objects
        bucket.failing = False
        if recover == "publish":
            bucket.order.clear()
            assert publish(hand_over(tmp_path / "next", "0.7.1"), bucket)
            assert bucket.order.index(promoted) < bucket.order.index(pointer)
        elif recover == "same-version":
            before = dict(bucket.objects)
            bucket.order.clear()
            assert not publish(hand_over(tmp_path / "same"), bucket)
            assert bucket.order == [promoted]
            assert {key: bucket.objects[key] for key in before} == before
        else:
            assert not publish(hand_over(tmp_path / "older", "0.6.9"), bucket)
            out = tmp_path / "rollback"
            dp.rollback_markers(bucket, PREFIX, "0.6.9", out)
            assert promoted in bucket.objects
            assert f"{PREFIX}/0.6.9/promoted.json" not in bucket.objects
            assert not (out / "promoted.json").exists()
            assert (out / "current.json").read_bytes() == live[0]
            assert (out / "current.etag").read_text() == live[1]
    assert bucket.objects[promoted][0] == (tmp_path / "records" / "promoted.json").read_bytes()


@pytest.mark.variant("A normal stable feed must reject beta artifacts even without an active rollback floor")
def test_stable_version_rejects_beta_before_any_write(tmp_path, monkeypatch):
    bucket = Bucket()
    assert publish(hand_over(tmp_path / "original", "0.10.0"), bucket)
    before = dict(bucket.objects)
    bucket.order.clear()
    uploads = dp.plan(**hand_over(tmp_path / "beta", "0.11.0-beta.1", rc=False))
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([asdict(u) for u in uploads]), encoding="utf-8")
    monkeypatch.setattr(dp, "AwsBucket", lambda name: bucket)
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert dp.main(["publish", "--plan", str(plan), "--bucket", "test"]) != 0
    assert not summary.exists()
    assert not bucket.order
    assert bucket.objects == before


def test_rollback_floor_only_allows_a_newer_stable_release(tmp_path):
    bucket = Bucket()
    key = f"{PREFIX}/latest.json"
    assert publish(hand_over(tmp_path / "original", "0.10.0"), bucket)
    bucket.seed(key, json.dumps({"version": "0.6.19", "rollback": True, "rollback_floor": "0.10.0"}).encode())
    before = dict(bucket.objects)
    assert publish(hand_over(tmp_path / "late"), bucket) is False
    assert publish(hand_over(tmp_path / "rerun", "0.10.0"), bucket) is False
    bucket.order.clear()
    with pytest.raises(dp.PublishError):
        publish(hand_over(tmp_path / "beta", "0.11.0-beta.1", rc=False), bucket)
    assert not bucket.order
    assert {k: bucket.objects[k] for k in before} == before
    assert publish(hand_over(tmp_path / "next", "0.10.1"), bucket) is True
    assert json.loads(bucket.objects[key][0])["version"] == "0.10.1"


def test_rollback_floor_unknown_blocks_promotion(tmp_path):
    bucket = Bucket()
    key = f"{PREFIX}/latest.json"
    bucket.seed(key, json.dumps({"version": "0.6.19", "rollback": True}).encode())
    plan = hand_over(tmp_path)
    with pytest.raises(dp.PublishError):
        publish(plan, bucket)
    assert all(k.startswith(f"{PREFIX}/{VERSION}/") for k in bucket.order)
    # An operator restores the verified floor and the original builds can publish.
    bucket.seed(key, json.dumps({"version": "0.6.19", "rollback": True, "rollback_floor": "0.6.20"}).encode())
    assert publish(plan, bucket) is True


@pytest.mark.parametrize("rc", [
    True,
    pytest.param(False, marks=pytest.mark.variant("a completed stable release must keep its feed and alias ETags")),
], ids=["rc", "stable"])
def test_a_rerun_on_the_same_builds_rewrites_no_versioned_file(tmp_path, rc):
    h = hand_over(tmp_path, version="0.7.0-rc.3" if rc else VERSION, rc=rc)
    bucket = Bucket()
    publish(h, bucket)
    first = dict(bucket.objects)
    # The re-run's Combine writes the manifest anew: another pub_date, the same files and signatures.
    manifest = json.loads(h["feed"].read_text())
    h["feed"].write_text(json.dumps({**manifest, "pub_date": "later"}))
    bucket.order.clear()
    moved = publish(h, bucket)
    if rc:
        pointer = f"{PREFIX}/rc/latest.json"
        assert moved is True
        assert bucket.order == [pointer]
        assert {k: v for k, v in bucket.objects.items() if k != pointer} == \
            {k: v for k, v in first.items() if k != pointer}
    else:
        assert not bucket.order
        assert bucket.objects == first
        assert moved is False


def test_a_rebuilt_release_never_replaces_a_published_versions_files(tmp_path):
    h = hand_over(tmp_path)
    bucket = Bucket()
    publish(h, bucket)
    published = dict(bucket.objects)
    # A full re-run rebuilt and re-signed the installer: other bytes, tested as such.
    installer = h["directory"] / f"brindle_{VERSION}_x64-setup.exe"
    installer.write_text("rebuilt")
    status = h["windows_dir"] / "windows-x86_64.status.json"
    status.write_text(json.dumps({**json.loads(status.read_text()), "sha256": {
        installer.name: _sha(installer), f"{installer.name}.sig": _sha(h["directory"] / f"{installer.name}.sig")}}))
    with pytest.raises(dp.PublishError):
        publish(h, bucket)
    assert bucket.objects == published


def test_a_feed_another_publish_moved_meanwhile_is_not_overwritten(tmp_path):
    other = feed("0.7.1")

    class Racing(Bucket):
        def replace(self, upload, etag):
            super().replace(upload, etag)
            self.seed(f"{PREFIX}/latest.json", other)

    bucket = Racing()
    with pytest.raises(dp.PublishError):
        publish(hand_over(tmp_path), bucket)
    assert bucket.objects[f"{PREFIX}/latest.json"][0] == other


STABLE_NAMES = {
    "brindle_aarch64.dmg": "aarch64.dmg", "brindle_x86_64.dmg": "x86_64.dmg", "brindle.dmg": "aarch64.dmg",
    "brindle_amd64.AppImage": "amd64.AppImage", "brindle_amd64.deb": "amd64.deb",
    "brindle_x64-setup.exe": "x64-setup.exe", "brindle_arm64-setup.exe": "arm64-setup.exe",
}


@pytest.mark.parametrize("failure_at", [
    "write",
    pytest.param("backup-read", marks=pytest.mark.variant("a backup GET fails after finding an already moved alias")),
])
def test_stable_recovery_after_runner_loss_and_second_failure(tmp_path, failure_at):
    class Interrupted(Bucket):
        moved = 0

        def read(self, key, dest):
            if (failure_at == "backup-read" and self.moved == 3
                    and "/alias-recovery/" in key and key.endswith("/brindle_amd64.AppImage")):
                raise dp.PublishError("recovery copy unavailable")
            return super().read(key, dest)

        def replace(self, upload, etag):
            if upload.phase == "alias" and Path(upload.file).name.startswith(f"brindle_{VERSION}_"):
                self.moved += 1
                if self.moved == 4:
                    raise dp.PublishError("first alias failed on rerun")
                super().replace(upload, etag)
                if self.moved == 3:
                    raise KeyboardInterrupt
                return
            super().replace(upload, etag)

    bucket = Interrupted()
    absent = ("brindle_aarch64.dmg", "brindle.dmg")
    for name in STABLE_NAMES:
        if name not in absent:
            bucket.seed(f"{PREFIX}/{name}", f"previous {name}".encode())
    bucket.seed(f"{PREFIX}/latest.json", feed("0.6.20"))
    original = {key: data for key, (data, _) in bucket.objects.items()}
    handoff = hand_over(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        publish(handoff, bucket)
    installed = {f"{PREFIX}/{name}": bucket.objects[f"{PREFIX}/{name}"] for name in absent}
    manifest = json.loads(handoff["feed"].read_text())
    handoff["feed"].write_text(json.dumps({**manifest, "pub_date": "later"}))
    with pytest.raises(dp.PublishError) as failure:
        publish(handoff, bucket)
    assert {key: bucket.objects[key][0] for key in original} == original
    for key, first_write in installed.items():
        assert bucket.objects[key] == first_write
        assert key in str(failure.value)


@pytest.mark.variant("A rollback after a successful feed PUT must leave installers on the promoted release")
def test_stable_recovery_respects_rollback_after_ambiguous_feed_write(tmp_path):
    class RolledBack(Bucket):
        def replace(self, upload, etag):
            super().replace(upload, etag)
            if upload.mode == "pointer":
                self.seed(upload.key, json.dumps({"version": "0.6.20", "rollback": True,
                                                  "rollback_floor": VERSION}).encode())
                raise dp.PublishError("readback interrupted")

    bucket = RolledBack()
    bucket.seed(f"{PREFIX}/latest.json", feed("0.6.20"))
    bucket.seed(f"{PREFIX}/brindle.dmg", b"previous")
    with pytest.raises(dp.PublishError):
        publish(hand_over(tmp_path), bucket)
    assert bucket.objects[f"{PREFIX}/brindle.dmg"][0] == bucket.objects[
        f"{PREFIX}/{VERSION}/brindle_{VERSION}_aarch64.dmg"][0]


@pytest.mark.parametrize("rolled_back_to,local_io", [
    pytest.param("0.6.19", False, marks=pytest.mark.variant(
        "names on 0.6.20 under a feed on 0.6.19: restoring from the feed's release, not the saved bytes, fails it")),
    pytest.param(VERSION, False, marks=pytest.mark.variant(
        "an unchanged feed already naming this version must not suppress restoration after a partial installer write")),
    pytest.param(VERSION, True, id="local_io", marks=pytest.mark.variant(
        "a missing second installer fails during hashing before the bucket sees the second write")),
])
def test_a_failed_stable_name_write_puts_the_names_already_moved_back_to_what_they_held(
        tmp_path, rolled_back_to, local_io):
    # 0.6.20 was released and rolled back: the feed names an older release, the stable names still hold
    # 0.6.20's bytes (rollback leaves them), each its own, and no versioned file of either is in this bucket.
    class Failing(Bucket):
        moved = 0

        def replace(self, upload, etag):
            if upload.phase == "alias" and Path(upload.file).name.startswith(f"brindle_{VERSION}_"):
                self.moved += 1
                if self.moved == 2 and not local_io:
                    raise dp.PublishError(f"could not upload {upload.key}")
            super().replace(upload, etag)
            if local_io and self.moved == 1 and Path(upload.file).parent == h["directory"]:
                (h["directory"] / f"brindle_{VERSION}_x86_64.dmg").unlink()

    h = hand_over(tmp_path)
    bucket = Failing()
    for name in STABLE_NAMES:
        bucket.seed(f"{PREFIX}/{name}", f"0.6.20's {name}".encode())
    current = {"version": rolled_back_to, "platforms": {}}
    if rolled_back_to != VERSION:
        current.update(rollback=True, rollback_floor="0.6.20")
    bucket.seed(f"{PREFIX}/latest.json", json.dumps(current).encode())
    before = dict(bucket.objects)
    with pytest.raises(dp.PublishError):
        publish(h, bucket)
    assert {key: value[0] for key, value in bucket.objects.items() if key in before} == \
        {key: value[0] for key, value in before.items()}
    # The first name moved and was put back; the second never moved: the rest were never tried.
    assert [key for key in bucket.order if key in before] == [f"{PREFIX}/brindle_aarch64.dmg"] * 2


def test_local_io_missing_feed_and_one_lost_backup_still_restores_other_aliases(tmp_path):
    h = hand_over(tmp_path)
    first = f"{PREFIX}/brindle_aarch64.dmg"
    pointer = f"{PREFIX}/latest.json"

    class Interrupted(Bucket):
        def read(self, key, dest):
            etag = super().read(key, dest)
            if key == first and key not in self.order:
                self.backup = dest
            return etag

        def replace(self, upload, etag):
            super().replace(upload, etag)
            if upload.key == first:
                h["feed"].unlink()
                self.backup.unlink()

    bucket = Interrupted()
    bucket.seed(pointer, feed("0.6.20"))
    for name in STABLE_NAMES:
        bucket.seed(f"{PREFIX}/{name}", name.encode())
    before = dict(bucket.objects)
    with pytest.raises(dp.PublishError):
        publish(h, bucket)
    assert bucket.objects[pointer] == before[pointer]
    assert bucket.objects[first][0] != before[first][0]
    for key in before.keys() - {first, pointer}:
        assert bucket.order.count(key) == 2
        assert bucket.objects[key][0] == before[key][0]


def test_a_version_published_before_this_writer_is_never_written_into_and_stays_a_rollback_target(tmp_path):
    bucket = Bucket()
    bucket.seed(f"{PREFIX}/latest.json", feed("0.6.20"))
    # 0.7.0 as an earlier workflow published it: its files, no release records.
    bucket.seed(f"{PREFIX}/{VERSION}/brindle_{VERSION}_aarch64.app.tar.gz", b"an earlier build")
    before = dict(bucket.objects)
    with pytest.raises(dp.PublishError):
        publish(hand_over(tmp_path), bucket)
    assert bucket.objects == before and bucket.order == []
    out = tmp_path / "rollback"
    dp.rollback_markers(bucket, PREFIX, VERSION, out)
    assert not (out / "release.json").exists() and not (out / "promoted.json").exists()


def test_a_versioned_file_not_hosted_as_uploaded_stops_the_publish_and_rollback_sees_it_never_went_live(tmp_path):
    # S3 hands back other bytes for the x64 installer: the publish stops there, after the Mac uploads.
    bad = f"{PREFIX}/{VERSION}/brindle_{VERSION}_x64-setup.exe"
    bucket = Bucket(corrupt={bad})
    with pytest.raises(dp.PublishError):
        publish(hand_over(tmp_path), bucket)
    assert bucket.order[-1] == bad
    assert all(key.startswith(f"{PREFIX}/{VERSION}/") for key in bucket.order)
    assert f"{PREFIX}/{VERSION}/brindle_{VERSION}_aarch64.app.tar.gz" in bucket.objects
    # release.json is in the bucket, promoted.json never was: rollback reads them there.
    out = tmp_path / "rollback"
    out.mkdir()
    # Whatever the public fetch left (a 403 or cached 404 for release.json, or a stray promoted.json) is replaced.
    (out / "promoted.json").write_text(json.dumps({"version": VERSION, "record": "promoted.json"}))
    dp.rollback_markers(bucket, PREFIX, VERSION, out)
    assert sorted(p.name for p in out.iterdir()) == ["release.json"]


def test_rollback_record_schema_rejects_a_different_writer(tmp_path):
    bucket = Bucket()
    release = dp._record(VERSION, dp.RELEASE_RECORD)
    promoted = dp._record(VERSION, dp.PROMOTED_RECORD)
    promoted["writer"] = "another-publisher"
    bucket.seed(f"{PREFIX}/{VERSION}/release.json", json.dumps(release).encode())
    bucket.seed(f"{PREFIX}/{VERSION}/promoted.json", json.dumps(promoted).encode())
    with pytest.raises(dp.PublishError):
        dp.rollback_markers(bucket, PREFIX, VERSION, tmp_path / "rollback")


def test_rollback_refuses_a_promoted_record_without_its_release_record(tmp_path):
    bucket = Bucket()
    promoted = dp._record(VERSION, dp.PROMOTED_RECORD)
    bucket.seed(f"{PREFIX}/{VERSION}/promoted.json", json.dumps(promoted).encode())
    with pytest.raises(dp.PublishError):
        dp.rollback_markers(bucket, PREFIX, VERSION, tmp_path / "rollback")


def test_a_versioned_file_the_public_route_does_not_serve_as_tested_stops_before_the_stable_names_and_the_feed(tmp_path):
    bucket = Bucket()
    bucket.seed(f"{PREFIX}/latest.json", feed("0.6.20"))
    # S3 holds every file as tested, but the site's route to one serves something else (or nothing).
    broken = f"{SITE}/{VERSION}/brindle_{VERSION}_arm64-setup.exe"

    def public(url):
        return ("", 0) if url == broken else bucket.public(url)

    with pytest.raises(dp.PublishError):
        dp.publish(dp.plan(**hand_over(tmp_path)), bucket, public=public)
    assert bucket.objects[f"{PREFIX}/latest.json"][0] == feed("0.6.20")
    assert all(key.startswith(f"{PREFIX}/{VERSION}/") for key in bucket.order)
    assert f"{PREFIX}/{VERSION}/promoted.json" not in bucket.objects


def test_a_role_that_cannot_read_the_bucket_back_writes_nothing(tmp_path):
    class WriteOnly(Bucket):
        def read(self, key, dest):
            raise dp.PublishError(f"could not read {key}: access denied")

    bucket = WriteOnly()
    with pytest.raises(dp.PublishError):
        publish(hand_over(tmp_path), bucket)
    assert bucket.order == []


DENIED = "An error occurred (AccessDenied) when calling the GetObject operation: Access Denied"
FEED_KEY = f"{PREFIX}/rc/latest.json"


@pytest.mark.parametrize("listing,missing", [
    # A feed not yet there, under a ListBucket scoped to the desktop prefix: S3 says 403, the listing says absent.
    pytest.param((0, "", ""), True, marks=pytest.mark.variant("the CLI may print nothing for an empty listing")),
    pytest.param((0, json.dumps({"Contents": [{"Key": f"{FEED_KEY}.bak"}]}), ""), True,
                 marks=pytest.mark.variant("a longer key under the same prefix is not the feed")),
    # The feed is there but unreadable: never "missing", which would let the publish write over it.
    ((0, json.dumps({"Contents": [{"Key": FEED_KEY}]}), ""), False),
    ((254, "", "An error occurred (AccessDenied) when calling the ListObjectsV2 operation"), False),
])
def test_a_denied_read_is_missing_only_when_listing_the_exact_key_shows_none(tmp_path, monkeypatch, listing, missing):
    import subprocess

    def s3api(self, *args):
        if args[0] == "get-object":
            return subprocess.CompletedProcess(args, 254, "", DENIED)
        return subprocess.CompletedProcess(args, *listing)

    monkeypatch.setattr(dp.AwsBucket, "_s3api", s3api)
    bucket = dp.AwsBucket("b")
    if missing:
        assert bucket.read(FEED_KEY, tmp_path / "feed") is None
    else:
        with pytest.raises(dp.PublishError):
            bucket.read(FEED_KEY, tmp_path / "feed")


@pytest.mark.parametrize("arch,field", [
    pytest.param("aarch64", "plist_version", marks=pytest.mark.variant(
        "the ARM plist can be stale even when the executable reports the release version")),
    pytest.param("x86_64", "app_version", marks=pytest.mark.variant(
        "the Intel executable can report an older version even when its plist matches")),
])
def test_reject_embedded_mac_version_mismatch(tmp_path, arch, field):
    h = hand_over(tmp_path)
    status = h["status_dir"] / f"macos-{arch}.status.json"
    status.write_text(json.dumps({**json.loads(status.read_text()), field: "0.6.20"}))
    with pytest.raises(dp.PublishError):
        dp.plan(**h)


def _drop_arm64_windows(h):
    (h["windows_dir"] / "windows-aarch64.status.json").unlink()


def _tamper_x64_installer(h):
    (h["directory"] / f"brindle_{VERSION}_x64-setup.exe").write_text("not what the windows job tested")


def _drop_deb(h):
    (h["directory"] / f"brindle_{VERSION}_amd64.deb").unlink()


def _mac_only_feed(h):
    manifest = json.loads(h["feed"].read_text())
    manifest["platforms"] = {k: v for k, v in manifest["platforms"].items() if k.startswith("darwin-")}
    h["feed"].write_text(json.dumps(manifest))


def _arm64_entry_names_the_x64_installer(h):
    manifest = json.loads(h["feed"].read_text())
    manifest["platforms"]["windows-aarch64"] = manifest["platforms"]["windows-x86_64"]
    h["feed"].write_text(json.dumps(manifest))


@pytest.mark.parametrize("break_it", [
    _arm64_entry_names_the_x64_installer,
    # The regression: an ARM64 Windows build that failed must stop the whole release, not drop out alone.
    _drop_arm64_windows,
    _tamper_x64_installer,
    _drop_deb,
    _mac_only_feed,
])
def test_a_release_missing_any_platform_or_not_as_tested_publishes_nothing(tmp_path, break_it):
    h = hand_over(tmp_path)
    break_it(h)
    with pytest.raises(dp.PublishError):
        dp.plan(**h)
