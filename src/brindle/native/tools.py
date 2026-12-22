"""The native worker's tools. Named as Claude Code names them, so a
profile's ``allowed_tools`` reads the same for either provider.

Every file tool is confined to the worker's directory (its worktree): a
path that resolves outside it is refused, and so is one outside the
profile's write or read scope (brindle Pro guardrails). Bash runs there too, with a
timeout and a cap on captured output, and its exit code is reported so the
model doesn't have to guess.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from brindle import pidctl, spawn
from brindle.native.client import ToolSpec
from brindle.native.lsp import LSP

MAX_OUTPUT = 30_000       # characters of any tool result kept for the model
MAX_MATCHES = 200
MAX_FILES = 500
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".brindle", "dist", "build"}


@dataclass
class ToolResult:
    content: str
    is_error: bool = False


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    run: Callable[[dict], ToolResult]
    # Whether the model is offered the tool right now (None: always), asked before each request: a tool
    # that comes and goes with state outside the run, as the Team chat verbs do (chat_tools).
    shown: Callable[[], bool] | None = None

    def spec(self) -> ToolSpec:
        return ToolSpec(self.name, self.description, self.parameters)


@dataclass
class Toolbox:
    tools: dict[str, Tool] = field(default_factory=dict)
    max_output: int = MAX_OUTPUT

    def add(self, *tools: Tool) -> "Toolbox":
        for t in tools:
            self.tools[t.name] = t
        return self

    def specs(self) -> list[ToolSpec]:
        return [t.spec() for t in self.tools.values() if t.shown is None or t.shown()]

    def call(self, name: str, args: dict) -> ToolResult:
        tool = self.tools.get(name)
        if tool is not None and tool.shown is not None and not tool.shown():
            tool = None
        if tool is None:
            return ToolResult(f"unknown tool {name!r}; available: {', '.join(self.tools)}", True)
        try:
            result = tool.run(args)
        except Exception as e:  # a tool bug must not end the worker
            return ToolResult(f"{name} failed: {type(e).__name__}: {e}", True)
        result.content = clip(result.content, self.max_output)
        return result


def clip(text: str, limit: int) -> str:
    """``text`` cut to about ``limit`` characters, keeping the start and the
    end (the error is usually at the end, the context at the start)."""
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    dropped = len(text) - head - tail
    return f"{text[:head]}\n\n[... {dropped} characters cut ...]\n\n{text[-tail:]}"


# -- the core tools -----------------------------------------------------------

def core_tools(cwd: str, bash_timeout: float = 300.0, write_scope: list[str] | None = None,
               read_scope: list[str] | None = None, lsp: LSP | None = None) -> list[Tool]:
    """The file and shell tools, confined to ``cwd``. ``write_scope`` and
    ``read_scope`` (a profile's guardrails, brindle Pro; see
    brindle.guardrails) narrow the file tools further: Write and Edit refuse
    a path outside the write scope, Read refuses one outside the read scope,
    and Glob and Grep leave such files out. Bash is not confined by either."""
    from brindle import chat_storage, guardrails

    root = Path(cwd).resolve()
    # Files the model has looked at (Read, or Edit, which reads to match).
    # Write replaces a file whole, so on an existing file it's only allowed
    # once the model has seen what it's replacing: a model that has lost the
    # thread otherwise "creates" a file that was already there and wipes it.
    seen: set[Path] = set()

    def resolve(raw: str) -> Path:
        p = (root / raw).resolve() if not os.path.isabs(raw) else Path(raw).resolve()
        if p != root and root not in p.parents:
            raise PermissionError(f"{raw} is outside the working directory {root}")
        return p

    def rel(p: Path) -> str:
        return "" if p == root else p.relative_to(root).as_posix()

    def readable(p: Path) -> bool:
        # Judged by where the file really is: Glob and Grep walk the tree
        # without resolving, and a symlink in scope must not let Grep read
        # the file outside it that the link points at.
        if chat_storage.protected(p):
            return False
        if not read_scope:
            return True
        real = p.resolve()
        if real != root and root not in real.parents:
            return False
        return guardrails.in_scope(rel(real), read_scope)

    def writable(raw: str) -> Path:
        path = resolve(raw)
        if chat_storage.protected(path):
            raise PermissionError("Team chat storage is protected")
        if write_scope and not guardrails.in_scope(rel(path), write_scope):
            raise PermissionError(f"{raw} is outside your write scope ({', '.join(write_scope)})")
        return path

    def language_result(path: Path, operation: str = "diagnostics") -> str:
        if lsp is None or not readable(path):
            return ""
        # A successful write stays successful even if a server fails.
        try:
            result = lsp.run(operation, {"path": str(path)}, implicit=True)
            return f"\n{result}" if result else ""
        except Exception as e:
            return f"\nLSP unavailable: {type(e).__name__}."

    def read(args: dict) -> ToolResult:
        path = resolve(str(args.get("path") or ""))
        if not readable(path):
            raise PermissionError(f"{args.get('path')} is outside your read scope ({', '.join(read_scope or [])})")
        if not path.is_file():
            return ToolResult(f"no such file: {args.get('path')}", True)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            return ToolResult(f"{args.get('path')} isn't a text file", True)
        seen.add(path)
        offset = max(int(args.get("offset") or 1), 1)
        limit = int(args.get("limit") or 2000)
        chunk = lines[offset - 1:offset - 1 + limit]
        if not chunk and lines:
            return ToolResult(f"offset {offset} is past the end ({len(lines)} lines)", True)
        body = "\n".join(f"{i:6d}\t{line}" for i, line in enumerate(chunk, offset))
        if offset - 1 + limit < len(lines):
            body += f"\n[{len(lines) - (offset - 1 + limit)} more lines; read with offset={offset + limit}]"
        return ToolResult((body or "(empty file)") + language_result(path, "open"))

    def write(args: dict) -> ToolResult:
        path = writable(str(args.get("path") or ""))
        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult("content must be a string", True)
        existed = path.exists()
        if existed and path not in seen:
            return ToolResult(f"{args.get('path')} already exists and you haven't read it. Read it "
                              "first, then Write to replace it whole, or use Edit to change part of it.", True)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        seen.add(path)
        return ToolResult(f"{'updated' if existed else 'created'} {args.get('path')} ({len(content.splitlines())} lines)"
                          + language_result(path))

    def edit(args: dict) -> ToolResult:
        path = writable(str(args.get("path") or ""))
        old = args.get("old_string")
        new = args.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            return ToolResult("old_string and new_string must be strings", True)
        if not old:
            return ToolResult("old_string is empty; use Write to create a file", True)
        if not path.is_file():
            return ToolResult(f"no such file: {args.get('path')}", True)
        text = path.read_text(encoding="utf-8")
        seen.add(path)
        count = text.count(old)
        if count == 0:
            hint = _near_miss(text, old)
            return ToolResult("old_string was not found in the file. It must match exactly, including "
                              "whitespace and indentation." + (f" Closest line: {hint!r}" if hint else ""), True)
        if count > 1 and not args.get("replace_all"):
            return ToolResult(f"old_string appears {count} times; include more surrounding lines to make "
                              "it unique, or pass replace_all=true", True)
        if old == new:
            return ToolResult("old_string and new_string are the same", True)
        path.write_text(text.replace(old, new), encoding="utf-8")
        # Where the (first) replacement starts: the app numbers the edit's diff from it.
        line = text.count("\n", 0, text.index(old)) + 1
        return ToolResult(f"edited {args.get('path')}: {count} replacement{'s' if count > 1 else ''} "
                          f"from line {line}" + language_result(path))

    def glob_(args: dict) -> ToolResult:
        pattern = str(args.get("pattern") or "**/*")
        base = resolve(str(args.get("path") or "."))
        found = []
        for p in sorted(base.glob(pattern)):
            if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
                continue
            if p.is_file() and readable(p):
                found.append(p.relative_to(root).as_posix())    # src/a.py on Windows too, as Read takes it
            if len(found) >= MAX_FILES:
                found.append(f"[stopped at {MAX_FILES} files; narrow the pattern]")
                break
        return ToolResult("\n".join(found) or "no files match")

    def grep(args: dict) -> ToolResult:
        try:
            rx = re.compile(str(args.get("pattern") or ""), re.I if args.get("ignore_case") else 0)
        except re.error as e:
            return ToolResult(f"bad regex: {e}", True)
        base = resolve(str(args.get("path") or "."))
        name_glob = args.get("glob")
        files = [base] if base.is_file() else sorted(
            p for p in base.rglob(name_glob or "*")
            if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(root).parts))
        files = [f for f in files if readable(f)]
        hits: list[str] = []
        for f in files:
            try:
                for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{f.relative_to(root).as_posix()}:{i}:{line.strip()[:300]}")
                        if len(hits) >= MAX_MATCHES:
                            hits.append(f"[stopped at {MAX_MATCHES} matches; narrow the search]")
                            return ToolResult("\n".join(hits))
            except (UnicodeDecodeError, OSError):
                continue
        return ToolResult("\n".join(hits) or "no matches")

    def bash(args: dict) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return ToolResult("command is empty", True)
        timeout = min(float(args.get("timeout") or bash_timeout), bash_timeout)
        try:
            proc = subprocess.run(command, shell=True, cwd=str(root), stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, errors="replace", timeout=timeout,
                                  env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "PAGER": "cat", "GIT_PAGER": "cat"})
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            return ToolResult(f"{out}\n[timed out after {int(timeout)}s]", True)
        out = proc.stdout.rstrip("\n")
        if proc.stderr.strip():
            out += ("\n" if out else "") + proc.stderr.rstrip("\n")
        if proc.returncode != 0:
            return ToolResult(f"{out}\n[exit code {proc.returncode}]".lstrip("\n"), True)
        return ToolResult(out or "(no output)")

    return [
        Tool("Read", "Read a text file with line numbers. Long files are paged: use offset and limit.",
             {"type": "object", "properties": {
                 "path": {"type": "string", "description": "Path relative to the working directory"},
                 "offset": {"type": "integer", "description": "First line to read (1-based)"},
                 "limit": {"type": "integer", "description": "How many lines (default 2000)"}},
              "required": ["path"]}, read),
        Tool("Write", "Create or overwrite a file with the given content.",
             {"type": "object", "properties": {
                 "path": {"type": "string"}, "content": {"type": "string"}},
              "required": ["path", "content"]}, write),
        Tool("Edit", "Replace an exact string in a file. old_string must match exactly once (including "
             "whitespace); include surrounding lines to make it unique, or set replace_all.",
             {"type": "object", "properties": {
                 "path": {"type": "string"}, "old_string": {"type": "string"},
                 "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
              "required": ["path", "old_string", "new_string"]}, edit),
        Tool("Glob", "List files matching a glob pattern, e.g. src/**/*.py.",
             {"type": "object", "properties": {
                 "pattern": {"type": "string"}, "path": {"type": "string", "description": "Directory to search (default .)"}},
              "required": ["pattern"]}, glob_),
        Tool("Grep", "Search file contents with a regular expression. Returns path:line:text.",
             {"type": "object", "properties": {
                 "pattern": {"type": "string"}, "path": {"type": "string", "description": "File or directory (default .)"},
                 "glob": {"type": "string", "description": "Only files matching this name pattern, e.g. *.py"},
                 "ignore_case": {"type": "boolean"}},
              "required": ["pattern"]}, grep),
        Tool("Bash", "Run a shell command in the working directory and return its output and exit code. "
             "Commands can't read stdin." + (f" The shell is cmd.exe (native Windows), not a POSIX shell: "
                                            f"{spawn.CMD_RULES}. Checks run the same way."
                                            if pidctl.WINDOWS else ""),
             {"type": "object", "properties": {
                 "command": {"type": "string"},
                 "timeout": {"type": "number", "description": "Seconds (default and cap: the worker's limit)"}},
              "required": ["command"]}, bash),
    ] + (lsp_tools(lsp) if lsp else [])


def lsp_tools(lsp: LSP) -> list[Tool]:
    tools = []
    for name, operation in (("Diagnostics", "diagnostics"), ("Definition", "definition"),
                            ("References", "references")):
        properties = {"path": {"type": "string"}}
        required = ["path"]
        if operation != "diagnostics":
            properties.update({
                "line": {"type": "integer", "description": "1-based line", "minimum": 1},
                "column": {"type": "integer", "description": "1-based character column", "minimum": 1},
            })
            required += ["line", "column"]
        tools.append(Tool(name, f"Language-server {operation} for a file in the working directory.",
                          {"type": "object", "properties": properties, "required": required},
                          lambda args, op=operation: ToolResult(lsp.run(op, args))))
    return tools


# -- Team chat (card s2; docs/design/team-chat/spec.md, 5.10) ------------------


def chat_tools(root_id: str) -> list[Tool]:
    """The seven Team chat verbs (brindle.chat_verbs) for session lead ``root_id``, added to its Toolbox
    beside core_tools. Each is offered only while chat_verbs.verbs offers it (the session offered: chat on,
    not private, its repository linked to a channel the person is in; or a work request's lead, its
    request's verbs only), asked again before every request; the daemon checks each call too."""
    from brindle import chat_verbs

    def shown(verb: str) -> Callable[[], bool]:
        def check() -> bool:
            from brindle.db import DB

            db = DB()
            try:
                return verb in chat_verbs.verbs(db, root_id)
            except Exception:  # noqa: BLE001 - what can't be told is "not offered"
                return False
            finally:
                db.conn.close()
        return check

    def runner(verb: str) -> Callable[[dict], ToolResult]:
        def run(args: dict) -> ToolResult:
            from brindle.service.errors import ServiceError

            try:
                return ToolResult(getattr(chat_verbs, verb)({**args, chat_verbs.CALLER: root_id}))
            except (chat_verbs.VerbError, ServiceError) as e:
                return ToolResult(str(e), True)
        return run

    return [Tool(verb, chat_verbs.DESCRIPTIONS[verb], chat_verbs.schema(verb), runner(verb), shown(verb))
            for verb in chat_verbs.VERBS]


def _near_miss(text: str, old: str) -> str | None:
    """The line in ``text`` most like the first line of ``old``, to show the
    model what it probably meant (whitespace mismatches are the usual cause)."""
    first = old.strip().splitlines()[0].strip() if old.strip() else ""
    if not first:
        return None
    for line in text.splitlines():
        if line.strip() == first:
            return line
    return None
