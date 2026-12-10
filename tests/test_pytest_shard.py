import importlib.util
import json
import statistics
from collections import Counter
from pathlib import Path
from types import SimpleNamespace


spec = importlib.util.spec_from_file_location(
    "pytest_shard", Path(__file__).resolve().parent.parent / "scripts/pytest_shard.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)
ci_shards = plugin.ci_shards

# The committed timings hold each system's heaviest shard to this much over the mean shard, unless
# that shard is one test file alone, longer than the bound (a file is never split across shards).
BOUND = 1.10


def test_shards_by_measured_time_partition_files_whatever_the_checkout_and_collection_order(tmp_path):
    files = [f"tests/test_example_{i}.py" for i in range(40)]
    timings = tmp_path / "linux.json"     # one file outweighs all the rest: it gets a shard of its own
    seconds = {file: 1.0 for file in files[1:]} | {"tests/test_example_7.py": 500.0}   # test_example_0: untimed
    timings.write_text(json.dumps({"runs": [], "seconds": seconds}), encoding="utf-8")
    options = {"test_shard_timings": str(timings)}
    assignments = []
    for root in (tmp_path / "first", tmp_path / "second"):
        shards = []
        for index in (1, 2):
            items = [SimpleNamespace(path=root / file, nodeid=f"{file}::test_case[{case}]")
                     for file in files for case in range(2)]
            if root.name == "second":
                items.reverse()
            original = list(items)
            deselected = []
            options["test_shard"] = (index, 2)
            config = SimpleNamespace(
                rootpath=root, getoption=options.get,
                hook=SimpleNamespace(pytest_deselected=lambda items: deselected.extend(items)),
            )
            plugin.pytest_collection_modifyitems(config, items)
            assert Counter(item.nodeid for item in items + deselected) == Counter(
                item.nodeid for item in original)
            counts = Counter(item.path.relative_to(root).as_posix() for item in items)
            assert counts and all(count == 2 for count in counts.values())
            shards.append(set(counts))
        assert not shards[0] & shards[1]
        assert shards[0] | shards[1] == set(files)
        assert {"tests/test_example_7.py"} in shards
        assignments.append(shards)
    assert assignments[0] == assignments[1]


def test_shards_by_measured_time_deal_each_systems_suite_once_near_the_mean():
    for system, count in ci_shards.SHARDS.items():
        seconds = ci_shards.load(system)
        assert seconds, f"scripts/ci_timings/{system}.json has no timings"
        files = ci_shards.test_files() + ["tests/test_not_yet_timed.py"]     # a new file counts as the median
        shards = ci_shards.assign(files, seconds, count)

        dealt = [file for shard in shards for file in shard]
        assert len(shards) == count and all(shards), system
        assert sorted(dealt) == sorted(set(files)), system       # every file, none twice
        shares = ci_shards.loads(shards, seconds)
        heaviest = shards[shares.index(max(shares))]
        assert max(shares) <= BOUND * statistics.mean(shares) or len(heaviest) == 1, (system, shares)
