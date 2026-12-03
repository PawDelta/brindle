import os
import signal
import subprocess

from brindle import pidctl, spawn


def test_ending_a_tree_ends_its_leader():
    leader = spawn.start(["cat"], stdin=subprocess.PIPE, start_new_session=True)
    try:
        assert pidctl.exists(leader.pid)
        pidctl.terminate_tree(leader.pid)
        assert leader.wait(30) == -signal.SIGTERM
        assert not pidctl.exists(leader.pid)     # reaped: nothing has the pid
        assert pidctl.exists(os.getpid())
    finally:
        leader.kill()
        leader.stdin.close()
