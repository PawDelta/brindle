import os
import select
import signal
import subprocess

from brindle import pidctl, spawn


def test_ending_a_tree_ends_the_leader_and_its_child():
    # The child reads the leader's stdin and holds its stdout open until it ends.
    leader = spawn.start(["sh", "-c", "exec 3<&0; cat <&3 & echo started; wait"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    try:
        assert leader.stdout.readline() == b"started\n"
        assert pidctl.exists(leader.pid)
        pidctl.terminate_tree(leader.pid)
        assert leader.wait(30) == -signal.SIGTERM
        assert not pidctl.exists(leader.pid)     # reaped: nothing has the pid
        assert pidctl.exists(os.getpid())
        assert select.select([leader.stdout], [], [], 10)[0], "the child outlived its leader"
        assert leader.stdout.read() == b""
    finally:
        leader.kill()
        leader.stdin.close()     # ends a child that is left
        leader.stdout.close()
