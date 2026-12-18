from brindle.detect import detect


def test_node_no_lockfile(tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")

    assert detect(tmp_path).setup == ["npm install --no-package-lock"]
