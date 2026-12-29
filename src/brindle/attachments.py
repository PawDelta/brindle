"""Bounded, credential-safe copies of files dropped onto an agent's pane."""

from __future__ import annotations

import base64
import binascii
import contextlib
import fnmatch
import os
import posixpath
import re
import secrets
import stat
import unicodedata
from pathlib import Path
from typing import Callable

from brindle import chat_storage, git, permissions, providers, safe_dir
from brindle.service.errors import ServiceError

MAX_BYTES = 10 * 1024 * 1024
MAX_START_BYTES = 50 * 1024 * 1024     # every file of one session start together (the app's composer says it too)
MAX_START_FILES = 20                    # and how many: each is a file written and a path in the CLI's command line
SYSTEM_ALIASES = {Path(f"/{name}"): Path(f"/private/{name}") for name in ("tmp", "var", "etc")}


def has_reference(text: str) -> bool:
    """Whether the text refers to an attachment whose contents are missing."""
    return re.search(r"""\.brindle[/\\]+attachments[/\\]+|(?<![\w@])@[\w./\\~"'-]|\[Image #\d+\]""",
                     text, re.I) is not None


# Windows locations for the same CLI credentials and the profile's OS vaults.
_WINDOWS_CREDENTIAL_STORES = (
    "AppData/Roaming/gh", "AppData/Roaming/GitHub CLI", "AppData/Roaming/gcloud",
    "AppData/Roaming/gnupg", "AppData/Roaming/npm/npmrc", "AppData/Roaming/npm/etc/npmrc",
    "AppData/Roaming/Docker", "AppData/Local/Docker", ".gcm", ".codex/auth.json",
    "AppData/Local/Microsoft/Credentials", "AppData/Roaming/Microsoft/Credentials",
    "AppData/Local/Microsoft/Vault", "AppData/Roaming/Microsoft/Vault",
    "AppData/Roaming/Microsoft/Protect",
)


def request_limit() -> int:
    # Base64 plus the JSON envelope and a bounded filename/path.
    return 4 * ((MAX_BYTES + 2) // 3) + 4096


def start_limit() -> int:
    # A session start: its files in base64, and room for its first message and the rest of the JSON.
    return 4 * ((MAX_START_BYTES + 2) // 3) + 2 * 1024 * 1024


def safe_name(name: str) -> str:
    # Keep extensions, strip traversal, control characters and CLI metacharacters.
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name.replace("\\", "/").split("/")[-1])
    return name.strip("._")[:160] or "attachment"


def _too_large(name: str, size: int) -> ServiceError:
    return ServiceError(
        "too_large", f"{name} is {size:,} bytes; the attachment limit is {MAX_BYTES:,} bytes.", 413,
    )


def decode_clipboard(name: str, encoded: str) -> bytes:
    """Validate a byte attachment before creating any destination files."""
    name = safe_name(name)
    if len(encoded) > 4 * ((MAX_BYTES + 2) // 3):
        size = len(encoded) // 4 * 3 - min(2, len(encoded) - len(encoded.rstrip("=")))
        raise _too_large(name, size)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ServiceError("invalid", f"{name} could not be attached because its data is not valid base64.") from None
    if len(data) > MAX_BYTES:
        raise _too_large(name, len(data))
    return data


def _system_path(path: Path) -> Path:
    """Rewrite only a known root alias whose link names the expected system directory."""
    for alias, target in SYSTEM_ALIASES.items():
        if path.is_relative_to(alias):
            try:
                if stat.S_ISLNK(alias.lstat().st_mode) and alias.parent / alias.readlink() == target:
                    return target / path.relative_to(alias)
            except OSError:
                pass  # The descriptor walk will report an absent or unreadable source.
    return path


def _path_key(path: str | Path) -> str:
    # Fail closed for case and Unicode aliases even on case-sensitive volumes.
    # This changes comparisons only; the source walk still refuses symlinks.
    # Slashes only: on Windows every prefix test below is written with "/".
    return unicodedata.normalize("NFD", str(path)).replace(os.sep, "/").casefold()


def _denied(path: Path, worktree: Path) -> bool:
    if chat_storage.protected(path):
        return True
    key = _path_key(path)
    if any(fnmatch.fnmatchcase(key, _path_key(os.path.expanduser(rule.match)))
           for rule in permissions.CREDENTIAL_DENIES if rule.kind == "read"):
        return True
    denied = [*providers._codex_denied_reads(), *permissions.credential_paths()]
    # WSL drive mounts need not be /mnt: recognize the Users/<profile> suffix
    # at any mount root, including native/extended aliases from other clients.
    # Normalize only the comparison; the source still gets the no-symlink walk.
    windows_key = _path_key(posixpath.normpath(str(path).replace("\\", "/")))
    windows_key = "/".join(part.rstrip(" .") for part in windows_key.split("/"))
    if profiles := list(re.finditer(r"(?:^|/)users/[^/]+(?=/|$)", windows_key)):
        stores = [*permissions._CREDENTIAL_DIRS, *permissions._CREDENTIAL_FILES,
                  *_WINDOWS_CREDENTIAL_STORES]
        home = _path_key(Path.home()) + "/"
        for name in denied:
            expanded = _path_key(os.path.expanduser(name))
            if expanded.startswith(home):
                stores.append(expanded[len(home):])
        for profile in profiles:
            relative = windows_key[profile.end():].lstrip("/")
            if any(relative == (store := _path_key(name)) or relative.startswith(store + "/")
                   for name in stores):
                return True
    # Include the credential-path checker's home-relative stores too, including
    # another account's home, so its fallback cannot miss an aliased spelling.
    homes = {str(Path.home())}
    if other := re.match(permissions._OTHER_HOME.pattern, str(path), re.IGNORECASE):
        homes.add(other.group())
    denied.extend(str(Path(home) / store) for home in homes
                  for store in (*permissions._CREDENTIAL_DIRS, *permissions._CREDENTIAL_FILES))
    for name in denied:
        root = _path_key(Path(name).expanduser().resolve())
        if key == root or key.startswith(root + "/"):
            return True
    request = permissions.Request("attachments", "read", "Read", worktree=str(worktree))
    part = permissions.ShellPart([], "", str(worktree))
    return permissions._credential_file(request, part, str(path))


def _open_file(path: Path) -> int:
    """Walk one folder at a time from the anchor: neither a parent nor the file may be a link."""
    parent = safe_dir.open_root(path.anchor)
    try:
        for component in path.parts[1:-1]:
            child = parent.child(component)
            parent.close()
            parent = child
        return parent.open(path.name, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    finally:
        parent.close()


def _read_file(path: Path, name: str) -> bytes:
    try:
        fd = _open_file(path)
        try:
            meta = os.fstat(fd)
            if stat.S_ISDIR(meta.st_mode):
                raise ServiceError("directory", f"{name} is a folder; zip it before attaching it.")
            if not stat.S_ISREG(meta.st_mode):
                raise ServiceError("not_regular", f"{name} is not a regular file and cannot be attached.")
            if meta.st_nlink != 1:
                raise ServiceError("hardlink", f"{name} is a hard-linked file and cannot be attached.")
            if meta.st_size > MAX_BYTES:
                raise _too_large(name, meta.st_size)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise _too_large(name, max(len(data), os.fstat(fd).st_size))
            return data
        finally:
            os.close(fd)
    except safe_dir.LinkError:
        raise ServiceError(
            "symlink", f"{name} is a link or is inside a linked folder and cannot be attached.",
        ) from None
    except FileNotFoundError:
        raise ServiceError(
            "missing", f"{name} could not be found; it may have been moved or deleted.",
        ) from None
    except PermissionError:
        if os.path.isdir(path):     # Windows refuses to open a folder, where elsewhere fstat tells it is one
            raise ServiceError("directory", f"{name} is a folder; zip it before attaching it.") from None
        raise ServiceError(
            "unreadable", f"{name} cannot be read because the operating system denied access.",
        ) from None
    except NotADirectoryError:
        raise ServiceError(
            "not_directory", f"{name} cannot be read because a parent is not a folder.",
        ) from None


def attach(worktree: str, provider: providers.Provider, body: dict,
           authorize: Callable[[], None] | None = None) -> dict:
    """Copy one local file or clipboard payload and return the CLI's paste text."""
    if not provider.accepts_files:
        raise ServiceError("unsupported", "this agent's provider does not accept file attachments")
    local = set(body) == {"path"} and isinstance(body["path"], str) and bool(body["path"])
    clipboard = (set(body) == {"name", "data_base64"}
                 and isinstance(body["name"], str) and isinstance(body["data_base64"], str))
    if not local and not clipboard:
        raise ServiceError("invalid", "give path or name and data_base64")
    name = safe_name(body["path"] if local else body["name"])
    root = Path(worktree).resolve()
    try:
        with contextlib.ExitStack() as stack:
            if local:
                source = Path(os.path.abspath(os.path.expanduser(body["path"])))
                rewritten = _system_path(source)
                if _denied(source, root) or _denied(rewritten, root):
                    raise ServiceError("forbidden", f"{name} is protected and cannot be attached.", 403)
                data = _read_file(rewritten, name)
            else:
                data = decode_clipboard(name, body["data_base64"])
            if len(data) > MAX_BYTES:
                raise _too_large(name, len(data))
            destination = root / ".brindle" / "attachments"
            directory = stack.enter_context(safe_dir.open_root(root))
            for component in (".brindle", "attachments"):
                if authorize is not None:
                    authorize()
                try:
                    directory.mkdir(component, 0o700)
                except FileExistsError:
                    pass
                directory = stack.enter_context(directory.child(component))
            if authorize is not None:
                authorize()
            git.exclude(root, destination)
            final = f"{secrets.token_hex(16)}-{name}"
            temporary = f".upload-{secrets.token_hex(16)}"
            if authorize is not None:
                authorize()
            fd = directory.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                if authorize is not None:
                    authorize()
                directory.place(temporary, final)     # fails if final exists: never overwrites
            finally:
                with contextlib.suppress(FileNotFoundError):     # moved there on Windows
                    directory.unlink(temporary)
            path = str(destination / final)
            return {"paths": [path], "text": provider.format_attachment(path)}
    except (OSError, ValueError, git.GitError):
        # OS errors may contain paths; never expose source contents or internal details.
        raise ServiceError("invalid", f"{name} could not be copied; use a readable regular file.") from None
