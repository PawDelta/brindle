"""The trash's retention (brindle.trash.retain): which entries go and which are kept."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest


def _entry(trash, ident: str, removed_at: float, size: int) -> Path:
    folder = trash.directory() / ident
    (folder / "tree").mkdir(parents=True)
    (folder / "entry.json").write_text(json.dumps({"id": ident, "repo_root": "/gone", "path": f"/gone/{ident}",
                                                   "branch": None, "sha": None, "removed_at": removed_at,
                                                   "size": size}))
    return folder


@pytest.mark.variant("the same lines, with a kept entry alone over the cap: on base every other entry went")
def test_a_kept_entry_no_longer_counts_toward_the_size_cap(brindle_home, monkeypatch):
    # PR 655's review: an entry kept (Windows refused its rename: something holds it) still counted
    # toward the cap, so the entries after it all went, down to one trashed moments ago.
    from brindle import procs, trash

    monkeypatch.setattr(trash, "_unpin", lambda *a: None)
    monkeypatch.setattr(procs, "cwds", lambda *a, **k: {})     # no process in any entry: the rename decides
    held = _entry(trash, "held", 1000.0, 100)
    _entry(trash, "older", 1001.0, 30)
    _entry(trash, "newer", 1002.0, 30)
    rename = os.rename

    def refused(src, dst):
        if Path(src) == held:
            raise PermissionError(errno.EACCES, "Access is denied", str(src))
        return rename(src, dst)

    monkeypatch.setattr(trash.os, "rename", refused)
    # Without the held one the other two (60) are over the cap (50): the older goes, the newer stays.
    assert trash.retain(now=1003.0, cap=50) == ["older"]
    assert [e["id"] for e in trash.entries()] == ["held", "newer"]
