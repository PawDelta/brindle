"""Dev only: lists the lines of the built Media demo that brindle.redact.mask would change (app/shots/media-demo-check.mjs
runs this as its redaction half).

    uv run python scripts/media_demo_mask.py /path/clickable-full.html

Exit 0 when no line changes; exit 1 otherwise. Lines are reported by number only, never printed.
"""

import sys
from pathlib import Path

from brindle.redact import mask


def masked_lines(path: Path) -> list[int]:
    lines = path.read_text(encoding="utf8").split("\n")
    return [n for n, line in enumerate(lines, 1) if mask(line) != line]


if __name__ == "__main__":
    changed = masked_lines(Path(sys.argv[1]))
    if changed:
        print(f"brindle.redact.mask would change {len(changed)} line(s): {', '.join(map(str, changed[:20]))}")
    sys.exit(1 if changed else 0)
