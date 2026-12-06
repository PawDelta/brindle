#!/usr/bin/env python3
"""Fail on a new file or folder that src/brindle makes private by its mode alone, or
a temporary one ``tempfile`` makes, unless it goes through private_file.

Windows has no file modes: ``os.open(path, flags, 0o600)`` or ``os.chmod(path,
0o600)`` there leave a file with whatever its folder's ACL gives, so a second
local user may read or replace it. (CPython's ``mkdir(mode=0o700)`` sets an ACL
of the owner's on Windows only from 3.12.4, and only for a folder it makes; brindle
supports older ones, so a folder of a secret's goes through ``make_dir``, not that.) A file that holds a secret (a token, a key, a session
credential, a license, the audit chain, permissions or grants) goes through
src/brindle/private_file.py instead: ``create``, ``create_temp``, ``write_text``,
``restrict_file``, ``make_dir``, or safe_dir's ``create_private``, which use it.
This reads the source with ``ast`` and imports none of it.

Run ``uv run python scripts/check_private_files.py``. Flagged, in src/brindle
outside private_file.py, a call of one of CALLS (``os.open``, ``Path.mkdir``,
``os.chmod``, ``folder.open``, ...) given

* a private mode the source spells out: an int (``0o600``, ``0o700``) or
  ``stat.S_I*`` names joined by ``|``, that gives the owner something and group
  and others nothing; or
* for ``chmod``, ``fchmod`` and ``lchmod``, a mode the source doesn't spell out
  (``os.chmod(tmp, mode)``), which may be one.

A use is fine when it says why a mode is enough there (it holds no secret, or it
never runs on Windows) on a line of the call::

    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)  # mode-ok: an empty lock file

The reason is required.

Two kinds of use are flagged whatever their line says, and pass only when routed
through private_file or listed in the known file below with a reason:

* a folder made private by its mode (``mkdir``, ``makedirs``), which on Windows
  is private only if the interpreter makes it so (CPython 3.12.4+); and
* any temporary file or folder ``tempfile`` makes (``mkstemp``, ``mkdtemp``,
  ``NamedTemporaryFile``, ``TemporaryFile``, ``SpooledTemporaryFile``,
  ``TemporaryDirectory``), which on Windows takes its folder's ACL, or the
  interpreter's (``private_file.create_temp`` and ``make_temp_dir`` make them
  this user's alone).

Their reason may not lean on the interpreter: one naming Python, CPython, the
interpreter or a version fails (``mkdir(mode=0o700)`` is private on one Windows
Python and not on another, and brindle supports both).

scripts/private_files_known.txt lists the uses there were when each rule was
added, one ``path:call`` line per use, with what the audit found after ``#``. A
use that isn't listed fails, and so does a line that no longer matches a use, so
the list only shrinks: delete the line when you change its use. ``--write-known``
writes the file again, keeping each listed reason.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
import io
import operator
from pathlib import Path
import re
import stat
import tokenize
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
KNOWN = "scripts/private_files_known.txt"
SCANNED = "src/brindle"
EXEMPT = frozenset({"src/brindle/private_file.py"})     # where a mode and an ACL are made together

CALLS = frozenset("open open_no_link mkdir makedirs mkfifo mknod chmod fchmod lchmod".split())
CHMODS = frozenset({"chmod", "fchmod", "lchmod"})
FOLDERS = frozenset({"mkdir", "makedirs"})
TEMPS = frozenset("mkstemp mkdtemp NamedTemporaryFile TemporaryFile SpooledTemporaryFile TemporaryDirectory".split())
LISTED_ONLY = FOLDERS | TEMPS       # a mode-ok marker doesn't pass these: routed, or listed with a reason
MARKER = re.compile(r"#\s*mode-ok:\s*\S")
INTERPRETER = re.compile(r"python|interpreter|\b\d+\.\d+(\.\d+)?\b", re.IGNORECASE)
_JOIN = {ast.BitOr: operator.or_, ast.BitAnd: operator.and_, ast.Add: operator.add}


class Use(NamedTuple):
    path: str
    line: int
    call: str

    @property
    def key(self) -> str:
        return f"{self.path}:{self.call}"


def mode_value(node: ast.AST) -> int | None:
    """The int ``node`` spells out, or None where the source doesn't say."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "stat":
        value = getattr(stat, node.attr, None) if node.attr.startswith("S_I") else None
        return value if isinstance(value, int) else None
    if isinstance(node, ast.BinOp) and type(node.op) in _JOIN:
        left, right = mode_value(node.left), mode_value(node.right)
        return None if left is None or right is None else _JOIN[type(node.op)](left, right)
    return None


def private(value: int | None) -> bool:
    return value is not None and 0 < value <= 0o7777 and bool(value & 0o700) and not value & 0o077


def call_name(func: ast.AST) -> str:
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def scan(source: str, path: str = "<source>") -> list[Use]:
    """The mode-based private writes in one module's source that carry no reason, and
    every temporary file or folder ``tempfile`` makes there."""
    marked = {token.start[0] for token in tokenize.generate_tokens(io.StringIO(source).readline)
              if token.type == tokenize.COMMENT and MARKER.search(token.string)}
    uses = []
    for node in ast.walk(ast.parse(source, filename=path)):
        if not isinstance(node, ast.Call) or (name := call_name(node.func)) not in CALLS | TEMPS:
            continue
        modes = [*node.args, *(k.value for k in node.keywords if k.arg == "mode")]
        flagged = name in TEMPS or any(private(mode_value(m)) for m in modes)
        if not flagged and name in CHMODS and modes:
            flagged = mode_value(modes[-1]) is None
        lines = range(node.lineno, (node.end_lineno or node.lineno) + 1)
        if flagged and (name in LISTED_ONLY or not marked.intersection(lines)):
            uses.append(Use(path, node.lineno, name))
    return sorted(uses)


def find(root: Path) -> list[Use]:
    uses = []
    for path in sorted((root / SCANNED).rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel not in EXEMPT:
            uses.extend(scan(path.read_text(encoding="utf-8-sig"), rel))
    return uses


def read_known(text: str) -> tuple[Counter[str], dict[str, str]]:
    """The listed uses, and the reason given for each ``path:call``."""
    known: Counter[str] = Counter()
    reasons: dict[str, str] = {}
    for line in text.splitlines():
        key, _, reason = line.partition("#")
        if key := key.strip():
            known[key] += 1
            reasons.setdefault(key, reason.strip())
    return known, reasons


def unreasoned(text: str) -> list[tuple[str, str]]:
    """The known file's lines for a folder or temporary file (LISTED_ONLY) whose reason is
    missing or leans on the interpreter, each with what is wrong with it."""
    found = []
    for line in text.splitlines():
        key, _, reason = line.partition("#")
        key, reason = key.strip(), reason.strip()
        if key.rpartition(":")[2] not in LISTED_ONLY:
            continue
        if not reason:
            found.append((key, "no reason given"))
        elif INTERPRETER.search(reason):
            found.append((key, f"its reason leans on the interpreter: {reason!r}"))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--write-known", action="store_true", help=f"write {KNOWN} from the uses there are now")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        uses = find(root)
    except (SyntaxError, UnicodeDecodeError, tokenize.TokenError) as error:
        print(f"private files: can't read the source: {error}")
        return 1
    known_path = root / KNOWN
    known_text = known_path.read_text(encoding="utf-8") if known_path.exists() else ""
    known, reasons = read_known(known_text)
    if args.write_known:
        lines = [f"{key}  # {reasons[key]}" if reasons.get(key) else key for key in sorted(u.key for u in uses)]
        known_path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8", newline="\n")
        print(f"{len(uses)} mode-based private write(s) written to {KNOWN}")
        return 0
    found = Counter(u.key for u in uses)
    new, stale = found - known, known - found
    for key in sorted(new):
        where = ", ".join(str(u.line) for u in uses if u.key == key)
        print(f"NEW {key}: {found[key]} use(s) at line {where}; {known[key]} known")
    for key in sorted(stale.elements()):
        print(f"STALE {key}: no longer matches a use; delete one such line from {KNOWN}")
    bad = unreasoned(known_text)
    for key, why in bad:
        print(f"REASON {key}: {why}; say what it holds and why that needs no ACL of its own")
    if new:
        print("\nA mode makes nothing private on Windows. A file holding a secret goes through "
              "brindle.private_file (create, create_temp, write_text, restrict_file, make_dir, "
              "make_temp_dir).\n"
              "Where a mode is enough, say why on the call's line: '# mode-ok: <reason>' "
              "(it holds no secret, or it never runs on Windows).\n"
              "A folder made by its mode, or a tempfile file or folder, takes no such marker: route it "
              "through private_file.")
    print(f"{len(uses)} mode-based private write(s) and temporary file(s); {sum(new.values())} new, "
          f"{sum(stale.values())} stale, {len(bad)} without a fitting reason")
    return int(bool(new or stale or bad))


if __name__ == "__main__":
    raise SystemExit(main())
