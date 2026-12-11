"""Opt-in file sharding balanced by measured time:
python -m pytest -p scripts.pytest_shard --test-shard=1/6 --test-shard-timings=scripts/ci_timings/linux.json

The shards are scripts/ci_shards.py's: whole test files, longest first onto the lightest shard, from
the timings file (a file it doesn't name counts as the median; without --test-shard-timings every
file weighs the same). The files dealt are every tests/**/test_*.py on disk and every file collected, so each
shard of a run deals the same files whatever -m or -k leaves of them.
"""

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location("ci_shards", Path(__file__).resolve().parent / "ci_shards.py")
ci_shards = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ci_shards)


def _shard(value):
    try:
        index, count = map(int, value.split("/"))
        if 1 <= index <= count:
            return index, count
    except ValueError:
        pass
    raise pytest.UsageError("--test-shard must be INDEX/COUNT with 1 <= INDEX <= COUNT")


def pytest_addoption(parser):
    parser.addoption("--test-shard", type=_shard, help="Run one INDEX/COUNT shard by test file")
    parser.addoption("--test-shard-timings", default=None,
                     help="per-file seconds (scripts/ci_timings/<system>.json) to balance the shards by")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    shard = config.getoption("test_shard")
    if shard is None:
        return
    index, count = shard
    timings = config.getoption("test_shard_timings")
    if timings and not Path(timings).is_file():
        raise pytest.UsageError(f"--test-shard-timings: no such file {timings}")
    seconds = ci_shards.read_timings(Path(timings)) if timings else {}
    root = Path(config.rootpath)
    owners = [item.path.relative_to(root).as_posix() for item in items]
    mine = set(ci_shards.share(set(owners) | set(ci_shards.test_files(root)), seconds, index, count))
    selected = [item for item, file in zip(items, owners) if file in mine]
    deselected = [item for item, file in zip(items, owners) if file not in mine]
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
