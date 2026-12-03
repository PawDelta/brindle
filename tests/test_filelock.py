import os

import pytest

from brindle import filelock


def test_two_holders_contend(tmp_path):
    path = tmp_path / "locks" / "x.lock"
    with filelock.locked(path):
        with pytest.raises(BlockingIOError), filelock.locked(path, blocking=False):
            pass
        with pytest.raises(BlockingIOError), filelock.locked(path, shared=True, blocking=False):
            pass
    with filelock.locked(path, shared=True), open(path, "a") as other:
        with filelock.held(other, shared=True, blocking=False):     # shared holders don't exclude each other
            pass
        with pytest.raises(BlockingIOError):
            filelock.acquire(other, blocking=False)
    with open(path, "a") as first, open(path, "a") as second:
        with filelock.held(first):
            pass
        filelock.acquire(second, blocking=False)                    # held lets go with the file still open


def test_a_bounded_wait_that_gave_up_keeps_no_lock(tmp_path):
    path = tmp_path / "x.lock"
    with filelock.locked(path) as holder:
        fd = os.open(path, os.O_RDWR)
        assert not filelock.acquire_within(fd, 0.01)
        filelock.release(holder)
        # The thread still waiting gets the lock now and must let it go, or this never returns.
        filelock.acquire(holder)
        filelock.release(holder)
        assert filelock.acquire_within(fd, 30)
        os.close(fd)
