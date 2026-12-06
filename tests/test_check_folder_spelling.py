import importlib.util
from pathlib import Path
from textwrap import dedent

spec = importlib.util.spec_from_file_location(
    "check_folder_spelling", Path(__file__).resolve().parent.parent / "scripts/check_folder_spelling.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

# One module: the bare folder compares (lines 3 and 5) and what must not count.
SOURCE = """
    def f(c, root, same, row):
        c.execute("SELECT * FROM tasks WHERE repo_root=? AND id=?", (root, 1))
        c.execute(f"UPDATE jobs SET cwd=?, repo_root = ? WHERE {same('repo_root')}", (root, root, root))
        c.execute(f"DELETE FROM pool_entries WHERE p.path == ? AND x={1}", (root,))
        c.execute("SELECT * FROM t WHERE repo_root_key=? AND my_path=?", (root, root))
        c.execute("DELETE FROM pool_entries WHERE path=?", (row["path"],))  # spelling-ok: as stored
"""


def test_a_bare_folder_compare_fails_until_listed_with_a_reason(tmp_path, capsys):
    module = tmp_path / "src" / "brindle" / "m.py"
    module.parent.mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    module.write_text(dedent(SOURCE))
    root = ["--root", str(tmp_path)]
    assert check.main(root) == 1
    out = capsys.readouterr().out
    assert "NEW src/brindle/m.py:repo_root: 1 compare(s) at line 3" in out
    assert "NEW src/brindle/m.py:path: 1 compare(s) at line 5" in out
    known = tmp_path / check.KNOWN
    known.write_text("src/brindle/m.py:path  # the row's own value\nsrc/brindle/m.py:repo_root\n")
    assert check.main(root) == 1                       # listed, but with no reason
    assert "NO REASON src/brindle/m.py:repo_root" in capsys.readouterr().out
    known.write_text("src/brindle/m.py:path  # the row's own value\nsrc/brindle/m.py:repo_root  # one source\n")
    assert check.main(root) == 0
