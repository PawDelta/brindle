import os
import threading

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


@pytest.mark.variant("a lock that arrives after the caller gave up is kept")
def test_a_bounded_wait_that_gave_up_keeps_no_lock(tmp_path):
    path = tmp_path / "x.lock"
    with filelock.locked(path) as holder:
        fd = os.open(path, os.O_RDWR)
        before = set(threading.enumerate())
        assert not filelock.acquire_within(fd, 0.01)
        waiting = set(threading.enumerate()) - before
        filelock.release(holder)
        # The thread still waiting gets the lock now. Once it has ended, a lock
        # it kept is still fd's, and this raises.
        for thread in waiting:
            thread.join(30)
        filelock.acquire(holder, blocking=False)
        os.close(fd)
