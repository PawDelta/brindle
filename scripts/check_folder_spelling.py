#!/usr/bin/env python3
"""Fail on new SQL in src/brindle that compares a folder column with a bare ``= ?``.

On Windows one folder has several spellings (``C:/x`` from git, ``C:\\x`` from
Python, ``c:\\x``, ``C:\\RUNNER~1``). brindle keeps a folder in one spelling
when it writes it (``paths.native``), but rows written before, or by a caller
that didn't, keep theirs, so ``WHERE repo_root=?`` with a folder spelled another
way silently finds nothing. A compare goes through ``paths.sql_same(column)``
with ``paths.sql_arg(folder)`` as its value (db.py names them ``_same_path`` and
``_path_arg``): by ``paths.key`` on both sides on Windows, the same text compare
as before elsewhere. This reads the source with ``ast`` and imports none of it.

Run ``uv run python scripts/check_folder_spelling.py``. Flagged, in any string
in src/brindle (f-strings included), a FOLDERS column (``repo_root``, ``path``,
``cwd``, ...; ``t.repo_root`` too) compared with ``= ?`` or ``== ?``. An
``UPDATE``'s ``SET`` list is a write, not a compare, and is skipped.

A compare is fine when it says why its two sides share one spelling (the value
was read from the same column, or the column holds a file whose spelling one
source always gives) on a line of the call or string::

    c.execute("DELETE FROM pool_entries WHERE path=?", (row["path"],))  # spelling-ok: the row's own value

The reason is required.

scripts/folder_spelling_known.txt lists the compares there were when this check
was added, one ``path:column`` line per compare, with what the audit found after
``#``. A compare that isn't listed fails, and so does a line that no longer
matches one, so the list only shrinks: delete the line when you fix its
compare. ``--write-known`` writes the file again, keeping each listed reason.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
import io
from pathlib import Path
import re
import tokenize
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
KNOWN = "scripts/folder_spelling_known.txt"
SCANNED = "src/brindle"

# Columns of brindle's tables that hold a folder (or a file found by its path).
FOLDERS = ("repo_root", "path", "cwd", "repo", "config_home", "worktree")
COMPARE = re.compile(r"(?<![\w.])(?:\w+\.)?(" + "|".join(FOLDERS) + r")\s*==?\s*\?")
# An UPDATE's SET list, up to its WHERE (or the string's end): assignments, not compares.
SET_LIST = re.compile(r"\bSET\b.*?(?=\bWHERE\b|$)", re.IGNORECASE | re.DOTALL)
MARKER = re.compile(r"#\s*spelling-ok:\s*\S")


class Use(NamedTuple):
    path: str
    line: int
    column: str

    @property
    def key(self) -> str:
        return f"{self.path}:{self.column}"


def text_of(node: ast.AST) -> str | None:
    """The text of a string literal; an f-string's with ``{}`` for each value."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return None


def compares(sql: str) -> list[str]:
    """The folder columns ``sql`` compares with a bare ``= ?``."""
    return [m.group(1) for m in COMPARE.finditer(SET_LIST.sub(" ", sql))]


def scan(source: str, path: str = "<source>") -> list[Use]:
    """The bare folder compares in one module's source that carry no reason."""
    marked = {token.start[0] for token in tokenize.generate_tokens(io.StringIO(source).readline)
              if token.type == tokenize.COMMENT and MARKER.search(token.string)}
    tree = ast.parse(source, filename=path)
    call_of: dict[ast.AST, ast.Call] = {}
    for node in ast.walk(tree):                        # outer calls first: inner ones overwrite
        if isinstance(node, ast.Call):
            for child in ast.walk(node):
                call_of[child] = node
    # An f-string's pieces are read with their f-string, not on their own.
    pieces = {v for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    uses = []
    for node in ast.walk(tree):
        sql = None if node in pieces else text_of(node)
        if not sql or not (columns := compares(sql)):
            continue
        span = call_of.get(node, node)
        lines = range(min(span.lineno, node.lineno), max(span.end_lineno or 0, node.end_lineno or 0) + 1)
        if not marked.intersection(lines):
            uses.extend(Use(path, node.lineno, column) for column in columns)
    return sorted(uses)


def find(root: Path) -> list[Use]:
    uses = []
    for path in sorted((root / SCANNED).rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        uses.extend(scan(path.read_text(encoding="utf-8-sig"), rel))
    return uses


def read_known(text: str) -> tuple[Counter[str], dict[str, list[str]]]:
    """The listed compares, and the reasons given for each ``path:column``, one a line, in order."""
    known: Counter[str] = Counter()
    reasons: dict[str, list[str]] = {}
    for line in text.splitlines():
        key, _, reason = line.partition("#")
        if key := key.strip():
            known[key] += 1
            reasons.setdefault(key, []).append(reason.strip())
    return known, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--write-known", action="store_true", help=f"write {KNOWN} from the compares there are now")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        uses = find(root)
    except (SyntaxError, UnicodeDecodeError, tokenize.TokenError) as error:
        print(f"folder spelling: can't read the source: {error}")
        return 1
    known_path = root / KNOWN
    known, reasons = read_known(known_path.read_text(encoding="utf-8") if known_path.exists() else "")
    if args.write_known:
        lines = []
        for key in sorted(u.key for u in uses):
            reason = reasons[key].pop(0) if reasons.get(key) else ""
            lines.append(f"{key}  # {reason}" if reason else key)
        known_path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8", newline="\n")
        print(f"{len(uses)} bare folder compare(s) written to {KNOWN}")
        return 0
    found = Counter(u.key for u in uses)
    new, stale = found - known, known - found
    unexplained = sorted(key for key, given in reasons.items() for reason in given if not reason)
    for key in sorted(new):
        where = ", ".join(str(u.line) for u in uses if u.key == key)
        print(f"NEW {key}: {found[key]} compare(s) at line {where}; {known[key]} known")
    for key in sorted(stale.elements()):
        print(f"STALE {key}: no longer matches a compare; delete one such line from {KNOWN}")
    for key in unexplained:
        print(f"NO REASON {key}: say after '#' in {KNOWN} why its compare is safe")
    if new:
        print("\nA folder has several spellings on Windows. Compare a folder column with "
              "paths.sql_same(column) and paths.sql_arg(folder) (db.py: _same_path, _path_arg).\n"
              "Where both sides always share one spelling, say why on the line: "
              "'# spelling-ok: <reason>'.")
    print(f"{len(uses)} bare folder compare(s); {sum(new.values())} new, {sum(stale.values())} stale")
    return int(bool(new or stale or unexplained))


if __name__ == "__main__":
    raise SystemExit(main())
