import importlib.util
from pathlib import Path
from textwrap import dedent

spec = importlib.util.spec_from_file_location(
    "check_private_files", Path(__file__).resolve().parent.parent / "scripts/check_private_files.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

# One module: what must be flagged, in line order, and what must not.
SOURCE = """
    import os, stat, tempfile
    from pathlib import Path

    def f(path, mode, folder):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        Path(path).mkdir(mode=0o700, parents=True)
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        os.chmod(path, mode)
        folder.open(path, os.O_RDWR | os.O_CREAT,
                    0o600)
        os.chmod(path, 0o755)
        os.open(path, os.O_RDONLY)
        open(path, "w", 1)
        os.mkdir(path, 0o755)
        os.open(path, os.O_CREAT, 0o600)  # mode-ok: an empty lock file
        os.open(path, os.O_CREAT, 0o600)  # mode-ok:
        tempfile.mkstemp(dir=folder)
        Path(path).mkdir(mode=0o700)  # mode-ok: a folder takes no marker
"""


def test_a_mode_made_private_write_is_flagged_unless_it_says_why():
    assert [(use.line, use.call) for use in check.scan(dedent(SOURCE))] == [
        (6, "open"), (7, "mkdir"), (8, "chmod"), (9, "chmod"), (10, "open"), (17, "open"),
        (18, "mkstemp"), (19, "mkdir")]


def test_a_listed_folder_or_temporary_file_needs_a_reason_that_is_not_the_interpreter(tmp_path, capsys):
    module = tmp_path / "src" / "brindle" / "m.py"
    module.parent.mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    module.write_text("import tempfile\ntempfile.mkdtemp()\n")
    root = ["--root", str(tmp_path)]
    (tmp_path / check.KNOWN).write_text("src/brindle/m.py:mkdtemp  # CPython makes it the owner's\n")
    assert check.main(root) == 1
    assert "REASON src/brindle/m.py:mkdtemp" in capsys.readouterr().out
    (tmp_path / check.KNOWN).write_text("src/brindle/m.py:mkdtemp  # an empty scratch folder\n")
    assert check.main(root) == 0


def test_a_new_use_fails_against_the_known_list(tmp_path, capsys):
    module = tmp_path / "src" / "brindle" / "m.py"
    module.parent.mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "src" / "brindle" / "private_file.py").write_text("import os\nos.chmod('x', 0o600)\n")
    module.write_text("import os\nos.chmod('x', 0o600)\n")
    root = ["--root", str(tmp_path)]
    assert check.main(root) == 1                       # no known file: everything is new
    (tmp_path / check.KNOWN).write_text("src/brindle/m.py:chmod  # a lock\n")
    assert check.main(root) == 0
    capsys.readouterr()
    module.write_text("import os\nos.chmod('x', 0o600)\nos.open('y', 0, 0o600)\n")
    assert check.main(root) == 1
    assert "NEW src/brindle/m.py:open" in capsys.readouterr().out
    module.write_text("import os\nos.open('y', 0, 0o600)  # mode-ok: empty\n")
    assert check.main(root) == 1
    assert "STALE src/brindle/m.py:chmod" in capsys.readouterr().out
    module.write_text("import os\nos.chmod('x', 0o600)\n")
    assert check.main([*root, "--write-known"]) == 0
    assert (tmp_path / check.KNOWN).read_text() == "src/brindle/m.py:chmod  # a lock\n"
