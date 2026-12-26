"""The ``audit`` events plugin (``brindle.events`` group): a local,
tamper-evident log of every action brindle took (brindle Enterprise).

Only with a verified entitlement carrying the ``audit`` feature (checked
offline from the stored entitlement, never refreshed over the network, so a
merge never waits on it): without it ``emit`` drops the event on the spot and
writes nothing, not even the key.

Each :class:`brindle.events.Event` -- a delegation, a review verdict, an
escalation, a merge, a worktree removal, or a policy refusal -- becomes one
line of ``$BRINDLE_HOME/audit/<repo-key>.jsonl`` (0600, in a 0700 directory;
the repo key is the repo's basename plus a hash of its path). The log is
local, so the record carries the raw local names: agent id, branch, profile,
provider, model, actor, workspace and the outcome fields. A record is::

    {"seq": N, "ts": "<UTC ISO 8601>", "event": {...},
     "prev_hash": "<sha256 of the previous record's canonical JSON>",
     "hash": "<sha256 of this record's canonical body (seq, ts, event, prev_hash)>",
     "sig": "<Ed25519 signature over hash, hex>"}

Canonical JSON is ``json.dumps(..., sort_keys=True, separators=(",", ":"))``.
The first record anchors with ``prev_hash`` of 64 zeros. The signing key is
per install (``$BRINDLE_HOME/audit/signing.key``, 0600, created on first use);
``brindle audit pubkey`` prints its public half. A head file next to the log
remembers the last seq and hash, so removing records from the end is caught
too. Appends hold an exclusive ``flock``.

``verify`` recomputes the whole chain and checks every signature against
this install's key, reporting the first seq that's wrong: a record edited
in place (hash or signature), one removed, inserted or reordered (seq and
``prev_hash``), or a truncated tail (the head file). ``export`` writes the
records as JSONL or CSV, optionally from a point in time.

``prune`` (retention) drops the oldest records and puts one signed
``checkpoint`` line first in the log: ``{"kind": "checkpoint", "seq": <last
record dropped>, "through_hash": <its record hash>, "pruned": <total dropped>,
"ts", "hash", "sig"}``. ``verify`` starts the chain from it instead of from the
zero anchor, so a pruned log still verifies; the newest record is never pruned.

Like every events plugin, ``emit`` never raises into brindle.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from brindle import filelock, pidctl, private_file
from brindle.events import Event, EventsPlugin

log = logging.getLogger(__name__)

FEATURE = "audit"
ZERO_HASH = "0" * 64
KEY_FILE = "signing.key"
KEY_LOCK = "signing.key.lock"
EVENT_KEYS = ("kind", "agent", "branch", "profile", "provider", "model", "actor", "workspace",
              "repo_root", "at", "approved", "merged", "reason")
RECORD_KEYS = ("seq", "ts", "event", "prev_hash", "hash", "sig")
CHECKPOINT_KIND = "checkpoint"
CHECKPOINT_KEYS = ("kind", "seq", "ts", "through_hash", "pruned")
CSV_COLUMNS = ("seq", "ts", *EVENT_KEYS, "prev_hash", "hash", "sig")
TAIL_BYTES = 64 * 1024
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


class AuditError(Exception):
    """A problem with the audit files themselves (never with an event)."""


# -- canonical form -------------------------------------------------------------------------


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def body_hash(seq: int, ts: str, event: dict, prev_hash: str) -> str:
    return sha256(canonical({"seq": seq, "ts": ts, "event": event, "prev_hash": prev_hash}))


def record_hash(record: dict) -> str:
    """What the next record's ``prev_hash`` must be."""
    return sha256(canonical(record))


def _iso(t: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if t is None else t, tz=timezone.utc)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_time(text: str) -> datetime:
    """An ISO 8601 timestamp as an aware datetime (a naive one is local time)."""
    dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return dt.astimezone() if dt.tzinfo is None else dt


def event_record(ev: Event) -> dict:
    """The local event as it is written (always all of ``EVENT_KEYS``)."""
    try:
        at = float(ev.at)
    except (TypeError, ValueError):
        at = time.time()
    return {
        "kind": ev.kind, "agent": ev.agent_id, "branch": ev.branch, "profile": ev.profile,
        "provider": ev.provider, "model": ev.model, "actor": ev.actor,
        "workspace": ev.workspace_id, "repo_root": ev.repo_root, "at": at,
        "approved": ev.approved, "merged": ev.merged, "reason": ev.reason,
    }


# -- files ------------------------------------------------------------------------------------


def audit_dir(home: Path | None = None) -> Path:
    """``$BRINDLE_HOME/audit``, created 0700 (and tightened to it)."""
    if home is None:
        from brindle.config import brindle_home

        home = brindle_home()
    d = home / "audit"
    if pidctl.WINDOWS:      # no modes there: an ACL of this user's alone (brindle.private_file)
        private_file.make_dir(d)     # FileExistsError for something else in its place
        try:
            private_file.check_dir(d)
        except private_file.NotPrivate as e:
            raise AuditError(f"refusing to use {d}: {e}") from None
        return d
    private_file.make_dir(d)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode):
        raise AuditError(f"{d} is not a directory")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)
    return d


def repo_key(repo_root: str) -> str:
    """``<basename>-<16 hex of sha256(path)>``: readable, and unique per path."""
    path = os.path.abspath(repo_root)
    base = _SAFE.sub("_", os.path.basename(path.rstrip("/")) or "repo").strip("_")[:40] or "repo"
    return f"{base}-{sha256(path)[:16]}"


def log_path(repo_root: str, home: Path | None = None) -> Path:
    return audit_dir(home) / f"{repo_key(repo_root)}.jsonl"


def _head_path(path: Path) -> Path:
    return path.with_suffix(".head")


def _lock_path(path: Path) -> Path:
    return path.with_suffix(".lock")


def _open_private(path: Path, flags: int) -> int:
    """``path`` opened with ``flags``: a regular file of this user's alone (0600; on Windows,
    its ACL), never a link. One that isn't private, and can't be made so, is refused."""
    if pidctl.WINDOWS:
        return _open_private_windows(path, flags)
    fd = private_file.open_no_link(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AuditError(f"{path.name} is not a regular file")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise AuditError(f"{path.name} is not owned by the current user")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_private_windows(path: Path, flags: int) -> int:
    """``_open_private`` where modes say nothing: a new file is made with an ACL of this
    user's alone from its first moment, and every file opened is refused unless its ACL
    names nobody else (it is never widened or narrowed here: a stranger in it was put
    there by someone)."""
    if flags & os.O_CREAT:
        try:
            os.close(private_file.create(path))
        except FileExistsError:
            if flags & os.O_EXCL:
                raise
        flags &= ~(os.O_CREAT | os.O_EXCL)
    fd = private_file.open_no_link(path, flags)     # OSError (ELOOP) for a link, as on POSIX
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AuditError(f"{path.name} is not a regular file")
        private_file.check_file(fd)
    except private_file.NotPrivate as e:
        os.close(fd)
        raise AuditError(f"refusing to use {path.name}: {e}") from None
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def _locked(path: Path):
    fd = _open_private(_lock_path(path), os.O_RDWR | os.O_CREAT)
    try:
        filelock.acquire(fd)
        try:
            yield
        finally:
            filelock.release(fd)
    finally:
        os.close(fd)


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = _open_private(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


# -- the signing key ----------------------------------------------------------------------------


def key_path(home: Path | None = None) -> Path:
    return audit_dir(home) / KEY_FILE


def signing_key(home: Path | None = None, create: bool = True) -> Ed25519PrivateKey | None:
    """This install's key (32 raw bytes, hex, in a 0600 file), created on
    first use unless ``create`` is False (then None when there is none).
    A key file that was never written (``_unwritten_key``) counts as none,
    and is replaced when creating."""
    path = key_path(home)
    if not create:
        return None if _unwritten_key(path) else _read_key(path)
    fd = _open_private(path.with_name(KEY_LOCK), os.O_RDWR | os.O_CREAT)
    try:
        filelock.acquire(fd)     # one creator, reader or replacer at a time
        if _unwritten_key(path):
            os.unlink(path)
        key = _read_key(path)
        if key is not None:
            return key
        fresh = Ed25519PrivateKey.generate()
        key_fd = _open_private(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(key_fd, "w", encoding="ascii") as fh:
            fh.write(fresh.private_bytes_raw().hex() + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return fresh
    finally:
        os.close(fd)     # lets the lock go


def _unwritten_key(path: Path) -> bool:
    """A key file of 0 bytes beside no audit record: what a brindle that died, or gave
    up, between making the file and writing the key left (one that couldn't make it
    private on Windows, which has no os.fchmod). Nothing was signed with it. A link, a
    key with anything in it, or an empty one beside records is never this."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size:
        return False
    return not any(log.stat().st_size for log in path.parent.glob("*.jsonl"))


def _read_key(path: Path) -> Ed25519PrivateKey | None:
    try:
        fd = _open_private(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r", encoding="ascii", errors="replace") as fh:
        raw = fh.read(256).strip()
    try:
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw))
    except ValueError:
        raise AuditError(f"{path} does not hold an Ed25519 key") from None


def public_key(home: Path | None = None, create: bool = True) -> Ed25519PublicKey | None:
    key = signing_key(home, create)
    return key.public_key() if key else None


def public_key_hex(home: Path | None = None, create: bool = True) -> str | None:
    pub = public_key(home, create)
    return pub.public_bytes_raw().hex() if pub else None


def sign(key: Ed25519PrivateKey, digest: str) -> str:
    return key.sign(digest.encode("ascii")).hex()


def signature_ok(pub: Ed25519PublicKey, digest: str, sig: str) -> bool:
    try:
        pub.verify(bytes.fromhex(sig), digest.encode("ascii"))
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


# -- reading --------------------------------------------------------------------------------------


def _parse(line: bytes) -> dict | None:
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _last_record(path: Path) -> dict | None:
    """The last complete record of ``path`` (None for no or an empty log)."""
    try:
        fd = _open_private(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        start = max(0, size - TAIL_BYTES)
        fh.seek(start)
        chunk = fh.read()
        if start and b"\n" not in chunk[:-1]:      # one line longer than the tail: read it all
            fh.seek(0)
            chunk = fh.read()
        elif start:
            chunk = chunk[chunk.index(b"\n") + 1:]
    lines = [ln for ln in chunk.split(b"\n") if ln.strip()]
    if not lines:
        return None
    rec = _parse(lines[-1])
    if rec is None or not isinstance(rec.get("seq"), int):
        raise AuditError("the last audit record is unreadable; run `brindle audit verify`")
    return rec


def read_lines(path: Path) -> list[bytes]:
    """The log's lines, in order (an empty list without a log)."""
    try:
        fd = _open_private(path, os.O_RDONLY)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read()
    return [ln for ln in raw.split(b"\n") if ln.strip()]


def read_records(path: Path) -> list[dict]:
    """Every readable record of the log, unverified."""
    return [r for r in (_parse(ln) for ln in read_lines(path)) if r is not None]


def _read_head(path: Path) -> dict | None:
    try:
        fd = _open_private(_head_path(path), os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as fh:
        head = _parse(fh.read(4096))
    return head if head and isinstance(head.get("seq"), int) else None


# -- appending --------------------------------------------------------------------------------


def append(repo_root: str, event: dict, *, home: Path | None = None,
           key: Ed25519PrivateKey | None = None, ts: str | None = None) -> dict:
    """Append ``event`` to the repo's chain and return the record written."""
    path = log_path(repo_root, home)
    key = key or signing_key(home)
    with _locked(path):
        last = _last_record(path)
        seq = last["seq"] + 1 if last else 1
        prev = record_hash(last) if last else ZERO_HASH
        ts = ts or _iso()
        digest = body_hash(seq, ts, event, prev)
        rec = {"seq": seq, "ts": ts, "event": event, "prev_hash": prev, "hash": digest,
               "sig": sign(key, digest)}
        line = (canonical(rec) + "\n").encode("utf-8")
        fd = _open_private(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        _write_atomic(_head_path(path), (canonical({"seq": seq, "hash": record_hash(rec)}) + "\n").encode())
    return rec


# -- retention -----------------------------------------------------------------------------------


def checkpoint_hash(cp: dict) -> str:
    return sha256(canonical({k: cp.get(k) for k in CHECKPOINT_KEYS}))


def _checkpoint_problem(cp: dict, pub: Ed25519PublicKey) -> str:
    """Why the log's checkpoint line can't be trusted ("" when it can)."""
    if any(k not in cp for k in (*CHECKPOINT_KEYS, "hash", "sig")) or not isinstance(cp["seq"], int) \
            or not isinstance(cp["through_hash"], str) or cp["seq"] < 1:
        return "the retention checkpoint is unreadable or missing fields"
    if checkpoint_hash(cp) != cp["hash"]:
        return "the retention checkpoint was altered (hash mismatch)"
    if not isinstance(cp["sig"], str) or not signature_ok(pub, cp["hash"], cp["sig"]):
        return "the retention checkpoint's signature is invalid"
    return ""


def prune(repo_root: str | None = None, *, retention_days: float, max_seq: int | None = None,
          path: Path | None = None, home: Path | None = None, now: float | None = None) -> int:
    """Drop the oldest records, those more than ``retention_days`` old (and,
    with ``max_seq``, no later than that seq), but never the newest one, and
    replace them with one signed checkpoint line at the top of the log: the
    seq of the last record dropped and its hash, which the first record kept
    must chain to. The chain stays verifiable (a checkpoint can't be forged
    or edited without the signing key). A log that doesn't verify is left
    alone. Returns how many records were dropped."""
    if retention_days <= 0:
        raise AuditError("retention_days must be positive")
    if path is None:
        if repo_root is None:
            raise AuditError("prune needs a repo or a path")
        path = log_path(repo_root, home)
    cutoff = (time.time() if now is None else now) - retention_days * 86400
    with _locked(path):
        report = verify(path=path, home=home)
        if not report.ok:
            raise AuditError(f"not pruning a log that doesn't verify: {report.describe()}")
        lines = read_lines(path)
        old = _parse(lines[0]) if lines else None
        had_cp = bool(old and old.get("kind") == CHECKPOINT_KIND)
        body = lines[1:] if had_cp else lines
        records = [_parse(ln) for ln in body]
        k = 0
        while k < len(records) - 1:                       # the newest record always stays
            rec = records[k]
            if (max_seq is not None and rec["seq"] > max_seq) \
                    or parse_time(rec["ts"]).timestamp() >= cutoff:
                break
            k += 1
        if k == 0:
            return 0
        key = signing_key(home)
        through = records[k - 1]
        cp = {"kind": CHECKPOINT_KIND, "seq": through["seq"], "ts": _iso(), "through_hash": record_hash(through),
              "pruned": (old["pruned"] if had_cp else 0) + k}
        cp["hash"] = checkpoint_hash(cp)
        cp["sig"] = sign(key, cp["hash"])
        data = b"".join(ln + b"\n" for ln in [canonical(cp).encode("utf-8"), *body[k:]])
        _write_atomic(path, data)
    return k


# -- verifying ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Report:
    path: Path
    records: int
    broken_seq: int | None = None
    reason: str = ""
    pruned_through: int = 0

    @property
    def ok(self) -> bool:
        return self.broken_seq is None

    @property
    def exists(self) -> bool:
        return self.records > 0 or self.path.exists()

    def describe(self) -> str:
        if not self.exists:
            return f"no audit log at {self.path}"
        if self.ok:
            kept = (f", seq 1-{self.pruned_through} pruned (signed checkpoint)"
                    if self.pruned_through else "")
            return (f"{self.path}: {self.records} record(s), chain intact, every signature "
                    f"valid{kept}")
        return f"{self.path}: BROKEN at seq {self.broken_seq}: {self.reason}"


def verify(repo_root: str | None = None, *, path: Path | None = None, home: Path | None = None,
           pub: Ed25519PublicKey | None = None) -> Report:
    """Recompute the chain of the repo's log (or ``path``) and check every
    signature against this install's key (or ``pub``)."""
    if path is None:
        if repo_root is None:
            raise AuditError("verify needs a repo or a path")
        path = log_path(repo_root, home)
    if pub is None:
        pub = public_key(home, create=False)
    return _verify_lines(path, read_lines(path), pub)


def verified_records(repo_root: str) -> list[dict]:
    """Authorize consumers to use only events from the exact snapshot checked."""
    path = log_path(repo_root)
    with _locked(path):
        lines = read_lines(path)
        report = _verify_lines(path, lines, public_key(create=False))
        if not report.ok:
            raise AuditError(report.describe())
        return [json.loads(line) for line in lines]


def _verify_lines(path: Path, lines: list[bytes], pub: Ed25519PublicKey | None) -> Report:
    if lines and pub is None:
        return Report(path, 0, 1, "no signing key in this install, so nothing can be verified")
    prev = ZERO_HASH
    base = 0                                   # seq of the last pruned record (0: none pruned)
    if lines:
        cp = _parse(lines[0])
        if cp is not None and cp.get("kind") == CHECKPOINT_KIND:
            bad = _checkpoint_problem(cp, pub)
            if bad:
                return Report(path, 0, 1, bad)
            prev, base = cp["through_hash"], cp["seq"]
            lines = lines[1:]
    count = base                               # seq of the last record that checked out
    for i, line in enumerate(lines):
        expected = base + i + 1
        rec = _parse(line)
        if rec is None or any(k not in rec for k in RECORD_KEYS) or not isinstance(rec["event"], dict):
            return Report(path, count - base, expected, "record is unreadable or missing fields")
        if rec["seq"] != expected:
            return Report(path, count - base, expected,
                          f"found seq {rec['seq']!r} where {expected} was expected "
                          "(a record was removed, inserted or reordered)")
        if rec["prev_hash"] != prev:
            return Report(path, count - base, expected,
                          "prev_hash does not match the previous record (the chain is broken)")
        if body_hash(rec["seq"], rec["ts"], rec["event"], rec["prev_hash"]) != rec["hash"]:
            return Report(path, count - base, expected, "record was altered (hash mismatch)")
        if not isinstance(rec["sig"], str) or not signature_ok(pub, rec["hash"], rec["sig"]):
            return Report(path, count - base, expected, "signature is invalid")
        prev = record_hash(rec)
        count = expected
    head = _read_head(path)
    if head and head["seq"] > count:
        return Report(path, count - base, count + 1,
                      f"records after seq {count} are missing (the log was truncated; "
                      f"the last one written was seq {head['seq']})")
    if head and head["seq"] == count and count and head.get("hash") != prev:
        return Report(path, count - base, count, "the last record does not match the recorded head")
    return Report(path, count - base, pruned_through=base)


# -- exporting -----------------------------------------------------------------------------------


def export(repo_root: str | None = None, *, since: datetime | None = None, fmt: str = "jsonl",
           path: Path | None = None, home: Path | None = None) -> str:
    """The repo's records (from ``since`` on) as ``jsonl`` or ``csv`` text."""
    if fmt not in ("jsonl", "csv"):
        raise AuditError(f"unknown export format {fmt!r} (jsonl or csv)")
    if path is None:
        if repo_root is None:
            raise AuditError("export needs a repo or a path")
        path = log_path(repo_root, home)
    records = read_records(path)
    if since is not None:
        if since.tzinfo is None:
            since = since.astimezone()
        kept = []
        for r in records:
            try:
                if parse_time(str(r.get("ts"))) >= since:
                    kept.append(r)
            except ValueError:
                continue
        records = kept
    if fmt == "jsonl":
        return "".join(canonical(r) + "\n" for r in records)
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for r in records:
        ev = r.get("event") if isinstance(r.get("event"), dict) else {}
        row = [r.get("seq"), r.get("ts")] + [ev.get(k) for k in EVENT_KEYS] \
            + [r.get("prev_hash"), r.get("hash"), r.get("sig")]
        w.writerow(["" if v is None else v for v in row])
    return out.getvalue()


# -- the plugin ------------------------------------------------------------------------------------


class AuditChain(EventsPlugin):
    """Append every event to the repo's chain, when entitled."""

    def __init__(self, repo_root: str, *, home: Path | None = None, entitled=None) -> None:
        self.repo_root = repo_root
        self.home = home
        self._entitled = entitled
        self.dropped = 0

    def entitled(self) -> bool:
        """Whether the stored entitlement includes ``audit``: an offline
        check only (no token refresh, like the Team feed), so recording an
        event never waits on the network. Fails closed."""
        if self._entitled is not None:
            return bool(self._entitled())
        from brindle.pro import license

        try:
            return FEATURE in license.current(refresh=False).features
        except Exception:  # noqa: BLE001 - not logged in, expired, unreadable: no audit
            return False

    def emit(self, event: Event) -> None:
        from brindle import events

        if event.kind == events.ROUTE_HEALTH:
            return                      # a count for the Team feed, not something that happened here
        try:
            if not self.entitled():
                return
            append(event.repo_root or self.repo_root, event_record(event), home=self.home)
        except Exception:  # noqa: BLE001 - never fail the operation being reported
            self.dropped += 1
            log.warning("brindle: couldn't append to the audit chain", exc_info=True)


def make(repo_root: str) -> AuditChain:
    return AuditChain(repo_root)


__all__ = ["CHECKPOINT_KIND", "CSV_COLUMNS", "EVENT_KEYS", "FEATURE", "RECORD_KEYS", "ZERO_HASH",
           "AuditChain", "AuditError", "Report", "append", "audit_dir", "canonical", "event_record",
           "export", "key_path", "log_path", "make", "parse_time", "prune", "public_key",
           "public_key_hex", "read_records", "repo_key", "signing_key", "verify"]
