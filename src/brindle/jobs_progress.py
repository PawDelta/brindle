"""Incremental output progress parsing and owned-job duration and gap history."""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import hmac
import json
import math
import os
import platform
import re
import secrets
import shlex
import stat
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from brindle import safe_dir
from brindle.config import brindle_home
from brindle.db import OWNED_JOB_KEY_PREFIX, OWNED_JOB_KEY_VERSION, DB
from brindle.jobs import Job, JobHealth, JobLifecycle
from brindle.redact import REDACTED, mask

DEFAULT_PROGRESS_WINDOW_SECONDS = 90.0
DEFAULT_EXPECTED_DURATION_SECONDS = 1200.0
MIN_EXPECTED_DURATION_SECONDS = 60.0
HEADROOM_FACTOR = 1.25
HISTORY_SAMPLE_MIN = 5
HISTORY_SAMPLE_LIMIT = 20
HISTORY_RETENTION_DAYS = 90
MAX_LINE_FINGERPRINTS = 4096
_MAX_RECORD_CHARS = 16_384
_MAX_OVERRIDE_SECONDS = 7 * 86400
_HISTORY_RETENTION_SECONDS = HISTORY_RETENTION_DAYS * 86400

PARSER_KINDS: tuple[str, ...] = ("pytest", "js", "cargo", "install", "generic")

_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_RECORD_END = re.compile(r"[\r\n]")
_PERCENT = re.compile(r"\[\s*(\d{1,3})%\]\s*$")
_DOTS = re.compile(r"^[.FsxXEf]+$")
_JEST_SUITE = re.compile(r"^(?:PASS|FAIL)\s+(.+)$")
_VITEST_SUITE = re.compile(r"^[✓×]\s+(.+?)\s+\(\d+ tests?\b")
_JS_TEST = re.compile(r"^[✓×✕√]\s+(.+)$")
_JS_DURATION = re.compile(r"\s+\(\d+(?:\.\d+)?\s*m?s\)$|\s+\d+(?:\.\d+)?\s*m?s$")
_CARGO_BINARY = re.compile(r"^Running .+? \((.+)\)$")
_CARGO_TEST = re.compile(r"^test (\S+) \.\.\. (?:ok|FAILED|ignored)\b")
_INSTALL = re.compile(r"Progress: resolved (\d+), reused (\d+), downloaded (\d+), added (\d+)")
_INSTALL_COUNTERS = ("resolved", "reused", "downloaded", "added")
_MAX_INSTALL_COUNTER_DIGITS = 19
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
_PYTEST_VERBOSITY = re.compile(r"-(?:q+|v+)|--quiet|--verbose")
_PYTEST_PATH_OPTIONS = {
    "-c", "--config-file", "--rootdir", "--confcutdir", "--basetemp", "--ignore",
    "--junitxml", "--junit-xml", "--log-file",
}
_PYTEST_VALUE_OPTIONS = {
    "-k", "-m", "-n", "-o", "-p", "-r", "-W", "--assert", "--capture", "--code-highlight",
    "--color", "--deselect", "--doctest-glob", "--doctest-report", "--durations",
    "--durations-min", "--ignore-glob", "--import-mode", "--junit-prefix", "--last-failed-no-failures",
    "--lfnf", "--log-auto-indent", "--log-cli-date-format", "--log-cli-format", "--log-cli-level",
    "--log-date-format", "--log-disable", "--log-file-date-format", "--log-file-format",
    "--log-file-level", "--log-file-mode", "--log-format", "--log-level", "--max-warnings",
    "--maxfail", "--numprocesses", "--override-ini", "--pastebin", "--pdbcls", "--pythonwarnings",
    "--report-chars", "--show-capture", "--tb", "--verbosity",
}
_PYTEST_FLAGS = {
    "-V", "-h", "-l", "-s", "-x", "--cache-clear", "--co", "--collect-in-virtualenv",
    "--collect-only", "--continue-on-collection-errors", "--disable-plugin-autoload",
    "--disable-pytest-warnings", "--disable-warnings", "--doctest-continue-on-failure",
    "--doctest-ignore-import-errors", "--doctest-modules", "--exitfirst", "--failed-first", "--ff",
    "--fixtures", "--fixtures-per-test", "--force-short-summary", "--full-trace", "--funcargs",
    "--help", "--keep-duplicates", "--last-failed", "--lf", "--markers", "--new-first", "--nf",
    "--no-fold-skipped", "--no-header", "--no-showlocals", "--no-summary", "--noconftest",
    "--pdb", "--pyargs", "--runxfail", "--setup-only", "--setup-plan", "--setup-show", "--showlocals",
    "--stepwise", "--stepwise-reset", "--stepwise-skip", "--strict", "--strict-config",
    "--strict-markers", "--sw", "--sw-reset", "--sw-skip", "--trace", "--trace-config", "--version",
    "--xfail-tb",
}
_COMMAND_PATH_OPTIONS = {
    "cargo": {"--manifest-path", "--target-dir"},
    "jest": {"--config", "--rootDir"},
    "vitest": {"-c", "--config", "-r", "--root"},
    "npm": {"--cache", "--globalconfig", "--prefix", "--userconfig"},
    "pnpm": {"-C", "--dir"},
}
_INSTALL_COMMANDS = {"install", "i", "ci", "add"}
_COMMAND_VALUE_OPTIONS = {
    "cargo": {
        "-F", "-j", "-p", "--bin", "--color", "--example", "--features", "--jobs", "--package",
        "--profile", "--target", "--test",
    },
    "jest": {"--maxWorkers", "--testNamePattern"},
    "vitest": {"--reporter", "-t", "--testNamePattern"},
}
_COMMAND_FLAGS = {
    "cargo": {
        "-q", "-v", "-vv", "--all-features", "--all-targets", "--bins", "--doc", "--examples",
        "--frozen", "--lib", "--locked", "--no-default-features", "--no-fail-fast", "--no-run",
        "--offline", "--quiet", "--release", "--tests", "--verbose", "--workspace",
    },
    "jest": {"--ci", "--runInBand", "--watch", "--watchAll"},
    "vitest": {"--watch"},
    "npm": {"--ignore-scripts", "--no-audit", "--no-fund", "--offline"},
    "pnpm": {"--frozen-lockfile", "--ignore-scripts", "--offline"},
}
_SECRET_OPTION = re.compile(
    r"^--(?:[\w-]*(?:password|passwd|passphrase|secret|token|credential|(?:api|access|private)[-_]?key)"
    r"[\w-]*|pass|pwd|auth(?:orization)?|bearer)(?:=|$)", re.IGNORECASE,
)


def _normalize_line(raw: str) -> str:
    return " ".join(_CONTROLS.sub("", _ANSI.sub("", raw)).split())


def _fingerprint(value: str) -> str:
    return hashlib.blake2s(value.encode(), digest_size=16).hexdigest()


@dataclass(frozen=True)
class ProgressUpdate:
    """Result of scanning new output bytes for an active job."""

    advanced: bool
    last_progress_at: float | None
    max_progress_gap_seconds: float
    health: str
    reasons: tuple[str, ...]
    cursor: int
    truncated: bool = False


@dataclass(frozen=True)
class DurationEstimate:
    """Expected duration and progress window derived from overrides, owned history, or fallback settings."""

    expected_duration_seconds: float
    progress_window_seconds: float
    source: str
    sample_count: int
    command_key: str
    command_display: str


class ProgressParser:
    """Incremental command-specific output parser with bounded generic fallback."""

    def __init__(
        self,
        kind: str = "generic",
        *,
        started_at: float = 0.0,
        last_progress_at: float | None = None,
        max_fingerprints: int = MAX_LINE_FINGERPRINTS,
    ) -> None:
        self.kind = kind
        self.started_at = started_at
        self.last_progress_at = last_progress_at
        self.max_fingerprints = max_fingerprints
        self.max_progress_gap_seconds = 0.0
        self._partial = ""
        self._discard_line = False
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._seen: set[str] = set()
        self._structured: set[str] = set()
        self._high_water: dict[str, int] = {}
        self._scope = ""

    def _advances(self, marker: str, value: int) -> bool:
        if value <= self._high_water.get(marker, 0):
            return False
        self._high_water[marker] = value
        return True

    @staticmethod
    def _distinct(value: str, seen: set[str], limit: int) -> bool:
        if not value or len(seen) >= limit:
            return False
        fingerprint = _fingerprint(value)
        if fingerprint in seen:
            return False
        seen.add(fingerprint)
        return True

    def _structured_result(self, marker: str, scope: str, name: str) -> bool:
        # Generic output cannot exhaust the space reserved for test results.
        return self._distinct(f"{marker}\0{scope}\0{name}", self._structured, MAX_LINE_FINGERPRINTS)

    def _record(self, line: str) -> bool:
        if self.kind == "pytest":
            percent = _PERCENT.search(line)
            if percent and int(percent[1]) <= 100:
                dots = line[:percent.start()].rstrip()
                advanced = bool(_DOTS.fullmatch(dots)) and self._advances("dots", len(dots))
                return self._advances("percent", int(percent[1])) or advanced
            if _DOTS.fullmatch(line):
                return self._advances("dots", len(line))
        if self.kind == "js":
            if suite := _JEST_SUITE.fullmatch(line):
                name = _JS_DURATION.sub("", suite[1])
                self._scope = _fingerprint(name)
                return self._structured_result("suite", "", name)
            if suite := _VITEST_SUITE.match(line):
                return self._structured_result("suite", "", suite[1])
            if test := _JS_TEST.fullmatch(line):
                name = _JS_DURATION.sub("", test[1])
                scope = "" if " > " in name else self._scope
                return self._structured_result("test", scope, name)
        if self.kind == "cargo":
            if binary := _CARGO_BINARY.fullmatch(line):
                self._scope = _fingerprint(binary[1])
                return self._structured_result("binary", "", binary[1])
            if test := _CARGO_TEST.match(line):
                return self._structured_result("test", self._scope, test[1])
        if self.kind == "install" and (install := _INSTALL.search(line)):
            values = install.groups()
            if any(len(value) > _MAX_INSTALL_COUNTER_DIGITS for value in values):
                return False
            advanced = False
            for name, value in zip(_INSTALL_COUNTERS, values):
                advanced |= self._advances(name, int(value))
            return advanced
        return self._distinct(line, self._seen, self.max_fingerprints)

    def feed(self, chunk: str | bytes, now: float, *, final: bool = False) -> bool:
        """Feed an incremental output chunk at timestamp ``now`` and return True if progress advanced."""
        data = chunk.encode() if isinstance(chunk, str) else chunk
        decoded = self._decoder.decode(data, final=final)
        complete = _RECORD_END.split(self._partial + decoded)
        self._partial = "" if final else complete.pop()
        advanced = False
        for raw in complete:
            if not self._discard_line and len(raw) <= _MAX_RECORD_CHARS:
                advanced |= self._record(_normalize_line(raw))
            self._discard_line = False
        if self._discard_line or len(self._partial) > _MAX_RECORD_CHARS:
            self._partial = ""
            self._discard_line = True
        elif self.kind == "pytest":
            partial = _normalize_line(self._partial)
            if _DOTS.fullmatch(partial):
                advanced |= self._advances("dots", len(partial))
        if advanced:
            previous = self.started_at if self.last_progress_at is None else self.last_progress_at
            now = max(now, previous)
            self.max_progress_gap_seconds = max(self.max_progress_gap_seconds, now - previous)
            self.last_progress_at = now
        return advanced

    def evaluate_health(
        self,
        now: float,
        *,
        started_at: float | None = None,
        progress_window_seconds: float = DEFAULT_PROGRESS_WINDOW_SECONDS,
        expected_duration_seconds: float = DEFAULT_EXPECTED_DURATION_SECONDS,
    ) -> tuple[str, tuple[str, ...]]:
        """Return ``(health_state, breach_reasons)`` for the job at timestamp ``now``."""
        start = self.started_at if started_at is None else started_at
        last = start if self.last_progress_at is None else self.last_progress_at
        stale = now - last >= progress_window_seconds
        overdue = now - start >= expected_duration_seconds
        if stale and overdue:
            return JobHealth.STALE_AND_OVERDUE.value, ("stale", "overdue")
        if overdue:
            return JobHealth.OVERDUE.value, ("overdue",)
        if stale:
            return JobHealth.STALE.value, ("stale",)
        return (JobHealth.STARTING if self.last_progress_at is None else JobHealth.HEALTHY).value, ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize incremental parser state for persistence in ``jobs.parser_state``."""
        return {
            "kind": self.kind,
            "started_at": self.started_at,
            "last_progress_at": self.last_progress_at,
            "max_progress_gap_seconds": self.max_progress_gap_seconds,
            "max_fingerprints": self.max_fingerprints,
            "partial": self._partial,
            "discard_line": self._discard_line,
            "decoder_pending": self._decoder.getstate()[0].hex(),
            "seen": sorted(self._seen),
            "structured": sorted(self._structured),
            "high_water": self._high_water.copy(),
            "scope": self._scope,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProgressParser:
        """Restore a ``ProgressParser`` from serialized ``jobs.parser_state`` data."""
        parser = cls(
            data.get("kind", "generic"),
            started_at=data.get("started_at", 0.0),
            last_progress_at=data.get("last_progress_at"),
            max_fingerprints=data.get("max_fingerprints", MAX_LINE_FINGERPRINTS),
        )
        parser.max_progress_gap_seconds = data.get("max_progress_gap_seconds", 0.0)
        parser._partial = data.get("partial", "")
        parser._discard_line = data.get("discard_line", False)
        parser._decoder.setstate((bytes.fromhex(data.get("decoder_pending", "")), 0))
        parser._seen = set(data.get("seen", ()))
        parser._structured = set(data.get("structured", ()))
        parser._high_water = dict(data.get("high_water", {}))
        parser._scope = data.get("scope", "")
        return parser


def _command_offset(argv: Sequence[str]) -> int:
    offset = 0
    while offset < len(argv):
        executable = os.path.basename(argv[offset])
        subcommand = argv[offset + 1] if offset + 1 < len(argv) else ""
        if executable in {"uv", "poetry", "pipenv"} and subcommand == "run":
            offset += 2
        elif executable in {"npm", "pnpm"} and subcommand == "exec":
            offset += 2
        elif executable == "npx":
            offset += 1
        else:
            break
        while offset < len(argv) and argv[offset] in {"--", "-y", "--yes"}:
            offset += 1
    return offset


def select_parser_kind(argv: Sequence[str]) -> str:
    """Select the command-specific progress parser from the executable and its arguments."""
    tokens = list(argv[_command_offset(argv):])
    if not tokens:
        return "generic"
    executable = os.path.basename(tokens[0])
    if executable in {"pytest", "py.test"} or (_PYTHON.fullmatch(executable) and tokens[1:3] == ["-m", "pytest"]):
        return "pytest"
    if executable in {"jest", "vitest"}:
        return "js"
    if executable == "cargo" and tokens[1:2] == ["test"]:
        return "cargo"
    if executable in {"npm", "pnpm"} and len(tokens) > 1 and tokens[1] in _INSTALL_COMMANDS:
        return "install"
    return "generic"


def _local_history_secret() -> bytes:
    home = brindle_home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    name, flags = "job-history.key", os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    # Opened without following a link swapped in for the key (see safe_dir).
    with safe_dir.open_root(home) as folder:
        try:
            fd = folder.open(name, flags)
        except FileNotFoundError:
            temporary = f".job-history-{secrets.token_hex(8)}"
            out = folder.create_private(temporary)     # 0600; on Windows an ACL for this user alone
            try:
                with os.fdopen(out, "wb") as key_file:
                    key_file.write(secrets.token_bytes(32))
                    key_file.flush()
                    os.fsync(key_file.fileno())
                with contextlib.suppress(FileExistsError):     # another process made it first
                    folder.place(temporary, name)
            finally:
                with contextlib.suppress(FileNotFoundError):     # moved there on Windows
                    folder.unlink(temporary)
            fd = folder.open(name, flags)
    with os.fdopen(fd, "rb") as key_file:
        info = os.fstat(key_file.fileno())
        # Windows has no owner id or mode bits here: the profile folder's ACL guards the key.
        private = not hasattr(os, "getuid") or (info.st_uid == os.getuid() and not info.st_mode & 0o077)
        if not stat.S_ISREG(info.st_mode) or not private:
            raise ValueError("Invalid job history key permissions")
        key = key_file.read(33)
    if len(key) != 32:
        raise ValueError("Invalid job history key length")
    return key


def _relative_path(arg: str, root: Path, cwd: Path, *, node_id: bool = False, pyargs: bool = False) -> str:
    path, selector, node = arg.partition("::") if node_id else (arg, "", "")
    if pyargs and "/" not in path and path not in {".", ".."}:
        return arg
    if path:
        resolved = (cwd / path).resolve()
        if resolved.is_relative_to(root):
            relative = os.path.relpath(resolved, cwd)
            # Keep checkout-root paths distinct from import names under --pyargs.
            if relative.startswith("-") or (pyargs and "/" not in relative):
                relative = "./" + relative
            return relative + selector + node
    return arg


def _canonical_args(args: Sequence[str], root: Path, cwd: Path, command: str) -> list[str]:
    pytest_args = command == "pytest"
    options_end = args.index("--") if "--" in args else len(args)
    pyargs = pytest_args and "--pyargs" in args[:options_end]
    path_options = _PYTEST_PATH_OPTIONS if pytest_args else _COMMAND_PATH_OPTIONS[command]
    value_options = _PYTEST_VALUE_OPTIONS if pytest_args else _COMMAND_VALUE_OPTIONS.get(command, ())
    flags = _PYTEST_FLAGS if pytest_args else _COMMAND_FLAGS.get(command, ())
    canonical = []
    remaining = deque(args)
    while remaining:
        arg = remaining.popleft()
        if arg == "--":
            canonical.append(arg)
            canonical.extend(
                _relative_path(value, root, cwd, node_id=True, pyargs=pyargs) if pytest_args else value
                for value in remaining
            )
            break
        if pytest_args and _PYTEST_VERBOSITY.fullmatch(arg):
            continue
        if not arg.startswith("-"):
            canonical.append(_relative_path(arg, root, cwd, node_id=True, pyargs=pyargs) if pytest_args else arg)
            continue
        option, equals, value = arg.partition("=")
        if option in flags:
            canonical.append(arg)
            continue
        optional_value = pytest_args and option in {"--cache-show", "--debug"}
        path_value = option in path_options or (pytest_args and option == "--debug")
        if not (optional_value or path_value or option in value_options):
            # Unknown options can take opaque or multiple values.
            canonical.append(arg)
            canonical.extend(remaining)
            break
        if not equals:
            canonical.append(arg)
            if not remaining or (optional_value and remaining[0].startswith("-")):
                continue
            value = remaining.popleft()
        if path_value and not (command == "jest" and option == "--config" and value.lstrip().startswith("{")):
            value = _relative_path(value, root, cwd)
        canonical.append(option + equals + value if equals else value)
    return canonical


def _canonical_argv(argv: Sequence[str], root: Path, cwd: Path, group: str | None) -> list[str]:
    offset = _command_offset(argv)
    if offset == len(argv):
        return list(argv)
    executable = os.path.basename(argv[offset])
    args = argv[offset + 1:]
    direct = executable in {"pytest", "py.test"}
    module = _PYTHON.fullmatch(executable) and tuple(args[:2]) == ("-m", "pytest")
    if not (direct or module):
        if executable not in _COMMAND_PATH_OPTIONS:
            return list(argv)
        if executable == "cargo" and (not args or args[0] != "test"):
            return list(argv)
        if executable in {"npm", "pnpm"} and (not args or args[0] not in _INSTALL_COMMANDS):
            return list(argv)
        return list(argv[:offset + 1]) + _canonical_args(args, root, cwd, executable)
    args_start = offset + (1 if direct else 3)
    prefix = list(argv[:offset]) + ["pytest"] if group else list(argv[:args_start])
    return prefix + _canonical_args(argv[args_start:], root, cwd, "pytest")


def _command_display(argv: Sequence[str]) -> str:
    display = []
    redact_next = False
    for arg in argv:
        if _SECRET_OPTION.match(arg):
            option, equals, _ = arg.partition("=")
            display.append(option + equals + (REDACTED if equals else ""))
            redact_next = not equals
        elif redact_next:
            display.append(REDACTED)
            redact_next = False
        else:
            display.append(mask(_CONTROLS.sub("", arg)))
    return mask(shlex.join(display))[:500]


def build_owned_command_key(
    repo_root: str,
    argv: Sequence[str],
    *,
    relative_cwd: str = "",
    worktree_root: str | None = None,
    platform_tag: str | None = None,
    toolchain_group: str | None = None,
    env_settings: Mapping[str, str] | None = None,
    secret_key: bytes | None = None,
) -> tuple[str, str]:
    """Key by repository identity, normalizing command paths against the owning checkout."""
    repo = Path(repo_root).resolve()
    root = repo if worktree_root is None else Path(worktree_root).resolve()
    cwd = (root / relative_cwd).resolve()
    key_material = json.dumps(
        [
            OWNED_JOB_KEY_VERSION, str(repo), os.path.relpath(cwd, root),
            platform_tag or f"{platform.system()}-{platform.machine()}",
            toolchain_group, sorted((env_settings or {}).items()),
            _canonical_argv(argv, root, cwd, toolchain_group),
        ],
        separators=(",", ":"),
    ).encode()
    key = _local_history_secret() if secret_key is None else secret_key
    digest = hmac.new(key, key_material, hashlib.sha256).hexdigest()
    return OWNED_JOB_KEY_PREFIX + digest, _command_display(argv)


def _p90(values: list[float]) -> float:
    return sorted(values)[math.ceil(len(values) * 0.9) - 1]


def _bounded_override(value: float | None) -> float | None:
    if value is None:
        return None
    if not math.isfinite(value) or not 0 < value <= _MAX_OVERRIDE_SECONDS:
        raise ValueError("Job timing override must be positive and at most seven days")
    return value


def estimate_job_timing(
    db: DB,
    repo_root: str,
    command_key: str,
    *,
    command_display: str = "",
    expected_duration_override: float | None = None,
    progress_window_override: float | None = None,
    wait_budget_minutes: float | None = None,
    now: float | None = None,
) -> DurationEstimate:
    """Compute expected duration and progress window from overrides, the last 20 owned runs, or fallback budget."""
    now = time.time() if now is None else now
    samples = db.list_owned_command_runs(
        repo_root, command_key, since=now - _HISTORY_RETENTION_SECONDS,
        limit=HISTORY_SAMPLE_LIMIT,
    )
    expected = DEFAULT_EXPECTED_DURATION_SECONDS
    if wait_budget_minutes is not None and math.isfinite(wait_budget_minutes) and wait_budget_minutes > 0:
        expected = wait_budget_minutes * 60
    source = "wait_budget"
    if len(samples) >= HISTORY_SAMPLE_MIN:
        expected = max(MIN_EXPECTED_DURATION_SECONDS, _p90([sample.duration_seconds for sample in samples]) * HEADROOM_FACTOR)
        source = "history"
    gaps = [sample.max_progress_gap_seconds for sample in samples if sample.max_progress_gap_seconds is not None]
    window = DEFAULT_PROGRESS_WINDOW_SECONDS
    if len(gaps) >= HISTORY_SAMPLE_MIN:
        window = max(window, _p90(gaps) * HEADROOM_FACTOR)
    duration_override = _bounded_override(expected_duration_override)
    window_override = _bounded_override(progress_window_override)
    return DurationEstimate(
        expected if duration_override is None else duration_override,
        window if window_override is None else window_override,
        "override" if duration_override is not None or window_override is not None else source,
        len(samples), command_key, command_display,
    )


def record_owned_job_history(
    db: DB,
    job: Job,
    *,
    now: float | None = None,
) -> bool:
    """Record a completed successful owned job's duration and max progress gap, and age out samples older than 90 days."""
    if (
        job.source != "owned" or job.lifecycle != JobLifecycle.SUCCEEDED.value
        or job.exit_code != 0 or job.term_signal is not None or job.log_truncated
        or job.started_at is None or job.finished_at is None
        or not job.command_key.startswith(OWNED_JOB_KEY_PREFIX)
        or job.max_progress_gap_seconds is None
    ):
        return False
    now = time.time() if now is None else now
    before = now - _HISTORY_RETENTION_SECONDS
    duration = job.finished_at - job.started_at
    if not math.isfinite(duration) or duration < 0 or job.finished_at < before:
        return False
    gap = job.max_progress_gap_seconds
    if job.last_progress_at is not None:
        gap = max(gap, job.finished_at - job.last_progress_at)
    elif not gap:
        gap = duration
    gap = min(duration, gap)
    return db.record_owned_command_run(job, duration, gap, before=before)


__all__ = [
    "DEFAULT_EXPECTED_DURATION_SECONDS",
    "DEFAULT_PROGRESS_WINDOW_SECONDS",
    "DurationEstimate",
    "HEADROOM_FACTOR",
    "HISTORY_RETENTION_DAYS",
    "HISTORY_SAMPLE_LIMIT",
    "HISTORY_SAMPLE_MIN",
    "MAX_LINE_FINGERPRINTS",
    "MIN_EXPECTED_DURATION_SECONDS",
    "OWNED_JOB_KEY_PREFIX",
    "OWNED_JOB_KEY_VERSION",
    "PARSER_KINDS",
    "ProgressParser",
    "ProgressUpdate",
    "build_owned_command_key",
    "estimate_job_timing",
    "record_owned_job_history",
    "select_parser_kind",
]
