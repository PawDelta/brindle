from brindle import new_tests

BASE = "import pytest\nCASES = [1, 2]\n@pytest.mark.parametrize('n', CASES)\ndef test_old(n): pass\n"
HEAD = ("import pytest\nCASES = [1, 2, (3, 'edge'), 1]\n"
        "@pytest.mark.parametrize('n', CASES)\ndef test_old(n): pass\n"
        "@pytest.mark.parametrize('m', [7, 8])\ndef test_added_worth_committing(m): pass\n"
        "@pytest.mark.parametrize('k', make())\ndef test_computed(k): pass\n")


def test_review_section_skips_added_test_symlink(repo):
    outside = repo.parent / "sentinel.py"
    outside.write_text("def test_outside_sentinel(): pass\n")
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_link.py").symlink_to(outside)
    (tests / "test_regular.py").write_text("def test_inside(): pass\n")
    new_tests.git.out(["add", "tests"], repo)
    new_tests.git.out(["commit", "-m", "Add tests"], repo)

    brief = new_tests.review_section(repo, "HEAD^")
    assert "test_inside" in brief
    assert "test_outside_sentinel" not in brief


def test_reviewer_brief_lists_every_new_test_and_row_worth_committing(tmp_path, monkeypatch):
    diff = ":100644 100644 old new M\0tests/test_a.py\0"
    blobs = {"old": BASE, "new": HEAD}
    monkeypatch.setattr(new_tests.git, "out", lambda args, cwd: diff if args[0] == "diff" else blobs[args[-1]])
    brief = new_tests.review_section(tmp_path, "main")
    for line in ["tests/test_a.py::test_added_worth_committing\n",
                 "test_added_worth_committing new row: 7\n", "test_added_worth_committing new row: 8\n",
                 "test_old new row: (3, 'edge')\n",
                 "test_computed parametrize table `make()` is not a literal"]:
        assert f"- tests/test_a.py::{line.split('::')[-1]}" in brief or line in brief
    assert brief.count("test_old new row: 1\n") == 1      # the duplicate of an old row is a new row
    assert "test_old new row: 2" not in brief and "blocker" in brief
    # an unchanged decorator over a computed table that gained a row still needs the reviewer's eye
    computed = "import pytest\nCASES = list(range(%d))\n@pytest.mark.parametrize('n', CASES)\ndef test_c(n): pass\n"
    blobs.update(old=computed % 2, new=computed % 3)
    assert "CASES = list(range(3))` is not a literal" in new_tests.review_section(tmp_path, "main")
    diff = ""
    assert new_tests.added_tests(tmp_path, "main") == []
    # a renamed file whose table was trimmed (its survivors edited): nothing in it is new
    table = "import pytest\n@pytest.mark.parametrize('n', %s)\ndef test_t(n): pass\n"
    diff = ":100644 100644 old new R090\0tests/test_old.py\0tests/test_a.py\0"
    blobs.update(old=table % "[1, 2, 3]", new=table % "[4, 5]")
    assert new_tests.added_tests(tmp_path, "main") == []
    blobs["old"] = table % "[1]"     # grown by one: one new row
    assert new_tests.added_tests(tmp_path, "main") == ["tests/test_a.py::test_t new row: 5"]
