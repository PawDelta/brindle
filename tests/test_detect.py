import pytest

from brindle.detect import detect


@pytest.mark.parametrize(
    ("lockfile", "install"),
    [
        pytest.param(None, "npm install --no-package-lock", id="no_lockfile"),
        pytest.param("npm-shrinkwrap.json", "npm ci", id="shrinkwrap",
                     marks=pytest.mark.variant("a shrinkwrap is a lockfile: npm ci, not a lockfile-free install")),
    ],
)
def test_node_setup(tmp_path, lockfile, install):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    if lockfile:
        (tmp_path / lockfile).write_text("{}", encoding="utf-8")

    assert detect(tmp_path).setup == [install]
