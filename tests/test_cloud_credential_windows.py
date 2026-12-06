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
ME, SYSTEM, USERS, OWNER_RIGHTS = "S-1-5-21-1-2-3-1001", "S-1-5-18", "S-1-5-32-545", "S-1-3-4"
STRANGER = "S-1-5-21-1-2-3-1002"
FULL, MODIFY, READ_EXECUTE = 0x1F01FF, 0x1301BF, 0x1200A9


@pytest.mark.parametrize("how", [
    pytest.param("others_read_and_run", marks=pytest.mark.variant(
        "accepted: Users read/run only, an extensionless backslash path written C:/... with its .exe")),
    pytest.param("stranger_writes_file", marks=pytest.mark.variant(
        "a check of the folder alone would let a stranger swap the file itself")),
    pytest.param("stranger_writes_folder", marks=pytest.mark.variant(
        "a check of the file alone would let a stranger replace it from its folder")),
    "stranger_owns_file", "acl_unreadable", "not_a_program",
    pytest.param("brindle_exe", marks=pytest.mark.variant(
        "the brindle command by its Windows console script, not python -m (failed on the commit before)")),
])
def test_a_windows_hook_path_is_written_with_slashes_and_refused_where_others_may_change_it(
        how, tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    exe = folder / {"not_a_program": "python.txt", "brindle_exe": "Brindle.EXE"}.get(how, "python.exe")
    exe.write_text("")
    exe.chmod(0o755)

    def read_acl(target):
        if how == "acl_unreadable":
            raise OSError(5, "Access is denied")
        file = os.path.basename(target) == exe.name
        writes = how == ("stranger_writes_file" if file else "stranger_writes_folder")
        owner = STRANGER if how == "stranger_owns_file" and file else ME     # it may grant itself anything
        return private_file.Acl(owner, ME, False, (
            private_file.Entry(ME, True, FULL), private_file.Entry(SYSTEM, True, FULL),
            private_file.Entry(OWNER_RIGHTS, True, FULL),     # as %TEMP% grants it
            private_file.Entry(USERS, True, MODIFY if writes else READ_EXECUTE)))

    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(private_file, "_windows_acl", read_acl)
    if how == "others_read_and_run":     # named as Windows names it: no extension, backslashes
        command = cc.hook_command("aws", ORG, python=f"{folder}\\python")
        assert command.startswith(f'"{folder.as_posix()}/python.exe" -P -m brindle cloud-credential aws')
    elif how == "brindle_exe":     # the brindle command itself, as its Windows console script runs
        command = cc.hook_command("aws", ORG, argv0=str(exe))
        assert command.startswith(f'"{exe.as_posix()}" cloud-credential aws')
    else:     # a path refused for nothing but its ACL, or for being no program
        with pytest.raises(cc.CredentialError):
            cc.hook_command("aws", ORG, python=str(exe))


@pytest.mark.variant("on Windows, a real ACL (the user's temp folder's) and a C:/... path run for real")
def test_a_hook_executable_of_the_users_own_is_accepted_and_its_slashed_path_runs(tmp_path):
    """Accepted under the user's own folder's real ACL; and the hook line's way of
    writing a path runs as the SDKs run it: AWS's credential_process through the shell
    (Node's exec: cmd.exe /d /s /c on Windows), Google's executable split on spaces
    outside quotes and started without one."""
    exe = tmp_path / "python.exe"
    exe.write_text("")
    exe.chmod(0o755)
    assert cc.hook_command("aws", ORG, python=str(exe)).startswith(f'"{exe.as_posix()}" ')
    program = sys.executable.replace("\\", "/")
    if sys.platform == "win32":     # the real brindle command, named as its console script is
        named = os.path.join(os.path.dirname(program), "brindle")
        assert cc._windows_program(named, "brindle").lower() == f"{named}.exe".lower()
    probe = f'"{program}" -c "print(42)"'
    if sys.platform == "win32":
        # The line as cmd.exe reads it: a batch line goes through the parser /s /c
        # does (an argv here would reach cmd with its quotes escaped, as Node's don't).
        line = tmp_path / "probe.cmd"
        line.write_text(f"@{probe}\n")
        shell = ["cmd.exe", "/d", "/c", str(line)]
    else:
        shell = ["/bin/sh", "-c", probe]
    assert spawn.read(shell).stdout.strip() == "42"
    assert spawn.read([program, "-c", "print(42)"]).stdout.strip() == "42"
