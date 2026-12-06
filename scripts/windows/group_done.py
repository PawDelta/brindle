"""Exit 0 when a group of fix-groups.json is recorded as done.

    python scripts/windows/group_done.py g18a

'done' in that file maps a group to the Windows run whose downloaded results
showed every file of the group passing whole; the supervisor writes it after
reading those results.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

GROUPS = Path(__file__).resolve().parent / "fix-groups.json"

if __name__ == "__main__":
    data = json.loads(GROUPS.read_text(encoding="utf-8"))
    run = data.get("done", {}).get(sys.argv[1])
    print(f"{sys.argv[1]}: {'run ' + str(run) if run else 'open'}")
    sys.exit(0 if run else 1)
