"""The cloud credential hook's executable on native Windows: put on the command line
with forward slashes (Windows takes C:/...), and refused when its ACL lets anyone else
change it or its folder, since every mode there reads 0o777.

Elsewhere the platform is forced to Windows and the ACL read is faked; on Windows the
backslashes are real.
"""

import os
import sys

import pytest

from brindle import cloud_credential as cc
from brindle import pidctl, private_file, spawn

ORG = "acme"
ME, SYSTEM, USERS = "S-1-5-21-1-2-3-1001", "S-1-5-18", "S-1-5-32-545"
FULL, MODIFY, READ_EXECUTE = 0x1F01FF, 0x1301BF, 0x1200A9


@pytest.mark.parametrize("how", ["others_read_and_run", "stranger_writes_file", "stranger_writes_folder",
                                 "acl_unreadable"])
def test_a_windows_hook_path_is_written_with_slashes_and_refused_where_others_may_change_it(
        how, tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    exe = folder / "python"
    exe.write_text("")
    exe.chmod(0o755)

    def read_acl(target):
        if how == "acl_unreadable":
            raise OSError(5, "Access is denied")
        writes = how == ("stranger_writes_file" if os.path.basename(target) == "python" else "stranger_writes_folder")
        return private_file.Acl(ME, ME, False, (
            private_file.Entry(ME, True, FULL), private_file.Entry(SYSTEM, True, FULL),
            private_file.Entry(USERS, True, MODIFY if writes else READ_EXECUTE)))

    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(private_file, "_windows_acl", read_acl)
    if how == "others_read_and_run":
        command = cc.hook_command("aws", ORG, python=f"{folder}\\python")
        assert command.startswith(f'"{folder.as_posix()}/python" -P -m brindle cloud-credential aws')
    else:     # a path refused for nothing but its ACL
        with pytest.raises(cc.CredentialError):
            cc.hook_command("aws", ORG, python=str(exe))


@pytest.mark.variant("on Windows, the real ACLs of the runner's own interpreter and its C:/... path run for real")
def test_the_running_interpreter_runs_from_the_hook_line_as_each_cloud_sdk_runs_it():
    """The hook line's program, as the SDKs run it: AWS's credential_process through
    the shell (Node's exec: cmd.exe /d /s /c on Windows), Google's executable split
    on spaces outside quotes and started without one."""
    program = cc.hook_command("aws", ORG, python=sys.executable).split('"')[1]
    probe = f'"{program}" -c "print(42)"'
    shell = ["cmd.exe", "/d", "/s", "/c", f'"{probe}"'] if sys.platform == "win32" else ["/bin/sh", "-c", probe]
    assert spawn.read(shell).stdout.strip() == "42"
    assert spawn.read([program, "-c", "print(42)"]).stdout.strip() == "42"
