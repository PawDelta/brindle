import multiprocessing
from dataclasses import replace

import pytest

from brindle import filelock
from brindle.pr_review import Target, Verdict
from brindle.pr_review_cache import review


def _review_in_child(target, started, finish):
    def reviewer(target):
        started.set()
        assert finish.wait(5)
        return Verdict(False, "finding")

    assert not review(target, reviewer).approved


def test_overlapping_processes_share_findings_only_until_review_finishes(tmp_path, monkeypatch):
    target = Target(str(tmp_path), "a" * 40, "b" * 40)
    ctx = multiprocessing.get_context("spawn")
    started, finish = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_review_in_child, args=(target, started, finish))
    acquire = filelock.acquire

    def release_on_contention(file, *, shared=False, blocking=True):
        try:
            acquire(file, shared=shared, blocking=False)
        except BlockingIOError:
            finish.set()
            acquire(file, shared=shared, blocking=blocking)

    child.start()
    try:
        assert started.wait(5)
        monkeypatch.setattr(filelock, "acquire", release_on_contention)
        assert review(target, lambda _: pytest.fail("duplicate review")) == Verdict(False, "finding")
    finally:
        finish.set()
        child.join(5)
    assert child.exitcode == 0
    assert review(target, lambda _: Verdict(True, "reviewed again")).approved


def test_launch_failure_leaves_no_approval_or_live_review(tmp_path):
    target = Target(str(tmp_path), "a" * 40, "b" * 40)

    def unavailable(target):
        raise OSError

    with pytest.raises(OSError):
        review(target, unavailable)
    approved = Verdict(True, "approved")
    assert review(target, lambda _: approved) == approved
    assert review(target, lambda _: pytest.fail("lost approval")) == approved
    other = replace(target, repo_root=str(tmp_path / "other"))
    assert not review(other, lambda _: Verdict(False, "different repo")).approved
