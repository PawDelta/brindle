"""Reading the command lines Claude Code's PowerShell tool sends (Windows).

brindle.permissions reads POSIX shell. ``read`` turns a PowerShell command
made only of plain commands, literal arguments, pipes of text and redirections
into shell text it can judge, twice: ``mapped``, with each cmdlet brindle knows
as the program that does the same (Get-Content is ``cat``), which the presets
and the credential checks understand; and ``verbatim``, with cmdlets under
their own full names, for a rule written about one.

Everything else is None, which permissions.decide denies: a variable, a
subexpression, a script block, a type, a comment, a command that runs text as
code, an argument another program would split again, a wildcard that could
reach a dotfile, or a pipe that hands file objects on (``Get-ChildItem |
Remove-Item`` removes what the first only lists). Nothing here guesses.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

GUIDANCE = ("brindle can't check this PowerShell. Use plain commands with literal arguments: no variables, $(...), "
            "{ } blocks or wildcards over folders, and nothing that runs text as code. Name the files, give each "
            "step its own call, use the file tools, or curl.exe for the web; then try again.")


@dataclass
class Reading:
    mapped: str
    verbatim: str


@dataclass
class _Stage:
    """One command of a pipeline."""
    words: list[list[str]] = field(default_factory=list)      # each argument: its comma-separated parts
    redirects: list[tuple[str, str]] = field(default_factory=list)     # (shell operator, target path)
    called: bool = False       # started with the call operator, &
    string: bool = False       # its first word is a quoted string, which PowerShell prints unless & calls it
    after: str = ""            # the separator that follows


class _Unread(ValueError):
    pass


class _Quoted(str):
    """An argument written in quotes: never a parameter, whatever it starts with."""


_SPACE = " \t"
_ENDS = _SPACE + "\r\n;|&><"     # a carriage return alone ends a command too
# Characters PowerShell also reads as quotes, dashes and spaces.
_LOOKALIKES = re.compile(r"[‘-‟–-―\x00\x0b\x0c\x85\xa0 -     　]")
_KEYWORDS = frozenset("begin break catch class configuration continue data define do dynamicparam else elseif end "
                      "enum exit filter finally for foreach from function hidden if in param process return static "
                      "switch throw trap try until using var while workflow".split())


def _stages(text: str) -> list[_Stage]:
    if _LOOKALIKES.search(text):
        raise _Unread("a character PowerShell may read as a quote or a dash")
    out, stage, i = [], _Stage(), 0
    target: str | None = None       # a redirection waiting for its file

    def end(separator: str) -> None:
        nonlocal stage
        if target is not None:
            raise _Unread("a redirection to nothing")
        if not stage.words:
            if stage.called or stage.redirects or separator not in (";", "") or (out and out[-1].after not in (";", "")):
                raise _Unread("an empty command")
            return
        stage.after = separator
        out.append(stage)
        stage = _Stage()

    while i < len(text):
        c = text[i]
        if c in _SPACE:
            i += 1
        elif c in "\r\n;":
            end(";")
            i += 1
        elif c in "|&":
            double = text[i:i + 2] == c * 2
            if c == "&" and not double:
                if stage.words or stage.called:
                    raise _Unread("a background job")
                stage.called = True
            else:
                end(c * 2 if double else c)
            i += 2 if double else 1
        elif found := re.compile(r"([1-6*]?)>(>?)(&1)?").match(text, i):
            stream, append, merge = found.groups()
            if target is not None or not stage.words:
                raise _Unread("a redirection")
            i = found.end()
            if merge:
                if append or stream in ("", "1"):
                    raise _Unread("a redirection")
                stage.redirects.append((f"{'2' if stream == '*' else stream}>&1", ""))
                continue
            target = ("" if stream in ("", "*", "1") else stream) + ">" + append
            # Only as the whole word: $null\x and $null-x name files.
            if null := re.compile(r"[ \t]*\$null(?=[ \t\r\n;|&]|\Z)", re.I).match(text, i):
                stage.redirects.append((target + "/dev/null", ""))
                target, i = None, null.end()
        else:
            began = i
            parts, i = _word(text, i)
            if target is not None:
                if len(parts) != 1:
                    raise _Unread("a redirection to several files")
                stage.redirects.append((target, parts[0]))
                target = None
            else:
                stage.string = stage.string or not stage.words and text[began] in "'\""
                stage.words.append(parts)
    end("")
    if not out or out[-1].after in ("|", "||", "&&"):
        raise _Unread("an empty command")
    return out


def _word(text: str, i: int) -> tuple[list[str], int]:
    """The argument at ``i``: its comma-separated parts, and where it ends."""
    parts: list[str] = []
    while True:
        value, start = "", i
        quoted = text[i:i + 1] in ("'", '"')
        while i < len(text) and text[i] not in _ENDS + ",":
            c = text[i]
            if c in "'\"":
                piece, i = _quoted(text, i)
                value += piece
                if quoted and i < len(text) and text[i] not in _ENDS + ",":
                    raise _Unread("a quoted argument with more after it")     # PowerShell makes two of it
                continue
            if c in "$`(){}" or i == start and c in "@#":
                raise _Unread(f"{c} outside single quotes")
            value += c
            i += 1
        if i == start:
            raise _Unread("an empty argument")
        parts.append(_Quoted(value) if quoted else value)
        if text[i:i + 1] != ",":
            return parts, i
        i += 1


def _quoted(text: str, i: int) -> tuple[str, int]:
    """The string literal at ``i`` and where it ends; its own quote doubled is one."""
    quote, value = text[i], ""
    i += 1
    while i < len(text):
        c = text[i]
        if c == quote:
            if text[i + 1:i + 2] != quote:
                return value, i + 1
            i += 1
        elif quote == '"' and c in "$`":
            raise _Unread(f"{c} in double quotes")
        value += c
        i += 1
    raise _Unread("a quote that never ends")


# -- cmdlets ----------------------------------------------------------------------------------
#
# Each cmdlet brindle reads: its parameters ("path": names files; "flag": takes no
# value; "value"), and those its positional arguments go to. A parameter may be
# written as any prefix only it has. One not listed makes the command unread.

_COMMON = {"ErrorAction": "value", "ea": "value", "WarningAction": "value", "Verbose": "flag"}
_FILTERS = {"Filter": "value", "Include": "value", "Exclude": "value", "Force": "flag"}
_PATHS = {"Path": "path", "LiteralPath": "path"}


@dataclass(frozen=True)
class _Cmdlet:
    name: str
    does: str                       # the shell command that does the same, to which the paths are added
    parameters: dict[str, str]
    positional: tuple[str, ...] = ("Path",)
    flags: dict[str, str] = field(default_factory=dict)     # parameters that are options there too


_FORMAT = {"Property": "value", "AutoSize": "flag", "Wrap": "flag", "First": "value", "Last": "value",
           "Skip": "value", "Unique": "flag", "ExpandProperty": "value", "Descending": "flag", "Line": "flag",
           "Word": "flag", "Character": "flag", "Sum": "flag", "Width": "value", "Stream": "flag"}
_CONTENT = {**_PATHS, "Value": "value", "Encoding": "value", "NoNewline": "flag", "Force": "flag"}
_MOVES = {**_PATHS, "Destination": "path", **_FILTERS}

_CMDLETS = [
    _Cmdlet("Get-Content", "cat", {**_PATHS, "Raw": "flag", "TotalCount": "value", "Head": "value", "First": "value",
                                   "Tail": "value", "Last": "value", "Encoding": "value", "ReadCount": "value",
                                   **_FILTERS}),
    _Cmdlet("Get-ChildItem", "ls", {**_PATHS, **_FILTERS, "Recurse": "flag", "Depth": "value", "Name": "flag",
                                    "File": "flag", "Directory": "flag", "Hidden": "flag"},
            ("Path", "Filter"), {"Recurse": "-R", "Force": "-a"}),
    _Cmdlet("Get-Item", "ls -d", {**_PATHS, **_FILTERS}),
    _Cmdlet("Test-Path", "test -e", {**_PATHS, "PathType": "value"}),
    _Cmdlet("Resolve-Path", "ls -d", {**_PATHS, "Relative": "flag"}),
    _Cmdlet("Get-FileHash", "sha256sum", {**_PATHS, "Algorithm": "value"}),
    _Cmdlet("Select-String", "grep", {"Pattern": "pattern", **_PATHS, "SimpleMatch": "flag", "CaseSensitive": "flag",
                                      "Quiet": "flag", "List": "flag", "Context": "value", "AllMatches": "flag",
                                      "NotMatch": "flag", "Raw": "flag", "Encoding": "value", "Include": "value",
                                      "Exclude": "value"}, ("Pattern", "Path")),
    _Cmdlet("Get-Location", "pwd", {}, ()),
    _Cmdlet("Set-Location", "cd", {**_PATHS}),
    _Cmdlet("Write-Output", "echo", {"InputObject": "text", "NoEnumerate": "flag"}, ("InputObject",)),
    _Cmdlet("Write-Host", "echo", {"Object": "text", "NoNewline": "flag", "ForegroundColor": "value"}, ("Object",)),
    *(_Cmdlet(name, "cat", _FORMAT, ("Property",)) for name in (
        "Select-Object", "Sort-Object", "Measure-Object", "Format-Table", "Format-List", "Out-String", "Out-Host",
        "Out-Null")),
    _Cmdlet("Remove-Item", "rm", {**_PATHS, **_FILTERS, "Recurse": "flag"}, ("Path",),
            {"Recurse": "-r", "Force": "-f"}),
    _Cmdlet("Copy-Item", "cp", {**_MOVES, "Recurse": "flag", "Container": "flag"}, ("Path", "Destination"),
            {"Recurse": "-r"}),
    _Cmdlet("Move-Item", "mv", _MOVES, ("Path", "Destination")),
    _Cmdlet("Set-Content", "cat >", _CONTENT, ("Path", "Value")),
    _Cmdlet("Add-Content", "cat >>", _CONTENT, ("Path", "Value")),
    _Cmdlet("Out-File", "cat >", {"FilePath": "path", "LiteralPath": "path", "Append": "flag", "Encoding": "value",
                                  "Width": "value", "Force": "flag", "NoNewline": "flag"}, ("FilePath", "Encoding")),
]
_BY_NAME = {c.name.lower(): c for c in _CMDLETS}
_ALIASES = {
    "gc": "get-content", "cat": "get-content", "type": "get-content", "gci": "get-childitem",
    "ls": "get-childitem", "dir": "get-childitem", "gi": "get-item", "rvpa": "resolve-path",
    "sls": "select-string", "gl": "get-location", "pwd": "get-location", "cd": "set-location",
    "chdir": "set-location", "sl": "set-location", "echo": "write-output", "write": "write-output",
    "select": "select-object", "sort": "sort-object", "measure": "measure-object", "ft": "format-table",
    "fl": "format-list", "oh": "out-host", "ri": "remove-item", "rm": "remove-item", "rmdir": "remove-item",
    "rd": "remove-item", "del": "remove-item", "erase": "remove-item", "cp": "copy-item", "copy": "copy-item",
    "cpi": "copy-item", "mv": "move-item", "move": "move-item", "mi": "move-item", "ac": "add-content",
}
# What runs text, a file or an earlier command as code, or redefines what a later name means.
_RUNS_CODE = frozenset((
    "invoke-expression iex invoke-command icm invoke-item ii invoke-history ihy r start-process saps start "
    "start-job sajb start-threadjob foreach-object % new-alias nal set-alias sal import-alias ipal new-item ni set-item si "
    "copy-itemproperty new-psdrive ndr mount import-module ipmo add-type new-object set-variable sv set new-variable "
    "nv new-service set-service sc enter-pssession etsn new-pssession nsn register-scheduledtask "
    "register-objectevent register-engineevent invoke-wmimethod iwmi invoke-cimmethod icim rename-item rni ren "
    "where-object where ? tee-object tee push-location pushd pop-location popd invoke-command cmd powershell "
    "powershell_ise pwsh wsl wscript cscript mshta forfiles schtasks rundll32 regsvr32 conhost").split())
# Writers and fetchers no rule about a file or a web address would see under these names.
_UNSEEN = frozenset((
    "invoke-webrequest iwr invoke-restmethod irm start-bitstransfer clear-content clc clear-item cli "
    "set-itemproperty sp clear-itemproperty clp remove-itemproperty rp move-itemproperty mp rename-itemproperty rnp "
    "new-itemproperty export-csv epcsv export-clixml export-alias epal export-modulemember export-pssession epsn "
    "expand-archive compress-archive start-transcript set-acl set-authenticodesignature send-mailmessage "
    "new-webserviceproxy save-module save-script save-help install-module install-script install-package").split())
# Windows' own programs that share a POSIX reader's name and write files or print their contents.
_OTHERWISE = frozenset({"sort", "find", "expand"})
# Aliases of Invoke-WebRequest in Windows PowerShell 5.1: only with .exe are they the programs.
_ALIASED_AWAY = frozenset({"curl", "wget"})
# Cmdlets whose output is text, or objects nothing after them opens as a file.
_TEXT = frozenset({"cat", "grep", "echo"})
# What may follow a pipe: these never open what they are given.
_AFTER_PIPE = frozenset({"select-object", "sort-object", "measure-object", "format-table", "format-list",
                         "out-string", "out-host", "out-null", "select-string", "set-content", "add-content",
                         "out-file"})
# Programs that are an .exe, so their arguments never pass through cmd.exe, as a .cmd's do.
_EXES = frozenset({"git", "rg", "python", "python3", "py", "uv", "node", "gh", "docker", "cargo", "go", "brindle",
                   "pytest", "ruff", "findstr"})
_WILD = re.compile(r"[*?\[\]]")
_PLAIN_WILD = re.compile(r"(?:[\w][\w.-]*/)*\*\.(?!env$)[A-Za-z0-9]+", re.I)


def _path(text: str, *, moved: bool = False) -> str:
    """``text``, which a cmdlet takes as a path, as a shell word. A wildcard
    matches dotfiles in PowerShell and not in a shell, so only ``*.ext`` in a
    named folder below the working directory is read."""
    path = text.replace("\\", "/")
    if re.match(r"[^/]{2,}:", path) or "::" in path or path.startswith("//") or re.search(r"~\d", path):
        raise _Unread("a drive or a name only Windows resolves")     # env:, \\host\c$, SSH~1
    if _WILD.search(path):
        if moved or not _PLAIN_WILD.fullmatch(path.removeprefix("./")):
            raise _Unread("a wildcard")
        return shlex.quote(path[:path.index("*")]) * bool(path.index("*")) + path[path.index("*"):]
    return _literal(path)


def _literal(text: str) -> str:
    """``text`` as one shell word; a leading ``~`` still means the home."""
    if re.match(r"~(?=[/\\]|$)", text):
        rest = text[1:].replace("\\", "/")
        return "~/" + shlex.quote(rest.strip("/")) if rest.strip("/") else "~"
    return shlex.quote(text)


def _parameter(cmdlet: _Cmdlet, name: str) -> tuple[str, str]:
    known = {**cmdlet.parameters, **_COMMON}
    found = [p for p in known if p.lower() == name.lower()] or [p for p in known if p.lower().startswith(name.lower())]
    if len(found) != 1:
        raise _Unread(f"-{name}")
    return found[0], known[found[0]]


def _cmdlet(cmdlet: _Cmdlet, words: list[list[str]], *, moved: bool) -> tuple[str, str]:
    """(mapped, verbatim) of one cmdlet call."""
    given: dict[str, list[str]] = {}
    options: list[str] = []
    positional = list(cmdlet.positional)
    verbatim = [cmdlet.name]
    i = 0
    while i < len(words):
        parts = words[i]
        i += 1
        found = re.fullmatch(r"-([A-Za-z]+)(?::(.*))?", parts[0], re.S)
        if parts[0].startswith("-") and (not found or len(parts) > 1 or isinstance(parts[0], _Quoted)):
            # "--", '-Encoding' and -Path:a,b bind otherwise than they look: the next argument may be a path.
            raise _Unread("an argument that looks like a parameter")
        if found:
            name, kind = _parameter(cmdlet, found[1])
            verbatim.append("-" + name)
            if kind == "flag":
                if found[2] is not None:
                    raise _Unread(f"-{name}: with a value")
                options += [cmdlet.flags[name]] if name in cmdlet.flags else []
                continue
            if found[2]:
                parts = [found[2]]
            elif i < len(words):
                parts = words[i]
                i += 1
            else:
                raise _Unread(f"-{name} without a value")
        elif not positional:
            raise _Unread("an argument too many")
        else:     # the last one takes the rest of what Write-Output and Format-Table are given
            name = positional[0] if cmdlet.parameters[positional[0]] == "text" else positional.pop(0)
        if name == "ExpandProperty" and any("env" in p.lower() or "startinfo" in p.lower() or _WILD.search(p)
                                            for p in parts):
            raise _Unread("a property that holds the environment")
        given.setdefault(name, []).extend(parts)
        verbatim += [_literal(p) for p in parts]
    kinds = cmdlet.parameters
    paths = [_path(p, moved=moved) for name in given if kinds.get(name) == "path" and name != "Destination"
             for p in given[name]]
    paths += [_path(p, moved=moved) for p in given.get("Destination", [])]
    if cmdlet.does.endswith(">") and len(paths) != 1:
        raise _Unread("a write to no file, or several")
    words_out = [cmdlet.does, *dict.fromkeys(options)]
    for name in given:
        if kinds.get(name) == "pattern":
            words_out += [f"-e {shlex.quote(p)}" for p in given[name]]
        elif kinds.get(name) == "text":
            words_out += [shlex.quote(p) for p in given[name]]
    return " ".join([*words_out, *paths]), " ".join(verbatim)


def _program(words: list[list[str]], *, moved: bool) -> tuple[str, str]:
    """(mapped, verbatim) of a program, a script or a cmdlet not in the table."""
    if any(len(parts) != 1 for parts in words):
        raise _Unread("a comma, which PowerShell splits the argument at")
    name, args = words[0][0].replace("\\", "/"), [parts[0] for parts in words[1:]]
    if name.lower() in _ALIASED_AWAY:
        raise _Unread(f"{name} is Invoke-WebRequest in Windows PowerShell: write {name}.exe")
    name = re.sub(r"\.(?:exe|com|cmd|bat)$", "", name, flags=re.I)
    base = name.rsplit("/", 1)[-1].lower()
    if base in _RUNS_CODE or base in _OTHERWISE or base in _UNSEEN:
        raise _Unread(f"{base} runs code, writes or fetches unseen, or isn't the program of that name elsewhere")
    if "/" in name and re.fullmatch(r"[a-z]+-[a-z]+", base):     # Microsoft.PowerShell.Management\Get-Content
        raise _Unread("a command named by its module")
    if any(re.match(r"-[A-Za-z][^.:]*[.:]", a) and not isinstance(a, _Quoted) for a in args):
        raise _Unread("an option Windows PowerShell splits in two")
    if re.fullmatch(r"[a-z]+-[a-z]+", name, re.I) and base not in ("docker-compose", "pre-commit"):     # Verb-Noun
        shown = [_path(a, moved=moved) if _WILD.search(a) or re.match(r"[^/\\]{2,}:(?!//)|[\\/]{2}", a)
                 else _literal(a) for a in args]
        return (" ".join([name, *shown]),) * 2
    # Windows PowerShell drops an empty argument and passes these on bare, so the program splits elsewhere.
    if any(not a or '"' in a or re.search(r"\s.*\\$", a, re.S) for a in args):
        raise _Unread("an argument the program gets differently")
    if base not in _EXES and any(re.search(r"[&|<>^%\r\n]", a) for a in args):
        raise _Unread("a character cmd.exe would act on")
    if "--%" in args:
        raise _Unread("--%")
    name = name if "/" in name else base
    return (" ".join([_literal(name), *map(_literal, args)]),) * 2


def read(command: str | None) -> Reading | None:
    """``command`` as the shell text that does the same (see above), or None
    when brindle can't tell what it runs."""
    if not command or not command.strip():
        return None
    mapped, verbatim, piped, moved = "", "", "", False
    try:
        for stage in _stages(command):
            first = stage.words[0]
            name = first[0].lower()
            if (len(first) != 1 or name in _KEYWORDS or name == "."
                    or not re.match(r"[A-Za-z_~]|\.{0,2}[\\/]", name)):
                raise _Unread("not a command")
            if stage.string and not stage.called:
                raise _Unread("a string, not a command")
            cmdlet = _BY_NAME.get(_ALIASES.get(name, name))
            if cmdlet is not None:
                canonical = cmdlet.name.lower()
                if piped and canonical not in _AFTER_PIPE:
                    raise _Unread("a pipe into a command that opens what it is given")
                if piped == "objects" and canonical == "select-string":
                    raise _Unread("a search of files another command lists")
                did = _cmdlet(cmdlet, stage.words[1:], moved=moved)
                moved = moved or cmdlet.does == "cd"
                text = cmdlet.does in _TEXT and piped != "objects"
            else:
                if piped and re.fullmatch(r"[a-z]+-[a-z]+", name):
                    raise _Unread("a pipe into a command that opens what it is given")
                did = _program(stage.words, moved=moved)
                text = not re.fullmatch(r"[a-z]+-[a-z]+", name)
            tail = "".join(f" {op}{_path(target, moved=moved) if target else ''}" for op, target in stage.redirects)
            join = f" {stage.after} " if stage.after else ""
            mapped += did[0] + tail + join
            verbatim += did[1] + tail + join
            piped = ("text" if text else "objects") if stage.after == "|" else ""
    except _Unread:
        return None
    return Reading(mapped.rstrip(" ;"), verbatim.rstrip(" ;"))
