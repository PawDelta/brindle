"""Resolve immutable review revisions in the caller's checkout."""
from __future__ import annotations

import re

from . import git, workspaces
from .pr_review import Target


def _commit(root: str, ref: str) -> str:
    return git.out(["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], root)


def _oid(info: dict, key: str, number: int) -> str:
    oid = info.get(key)
    if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid):
        raise workspaces.WorkspaceError(f"Missing or invalid {key} for PR #{number}")
    return oid


def resolve_target(path: str, number: int | None = None, base: str | None = None) -> Target:
    """Pin the checkout or numbered PR without switching branches. An explicit base wins."""
    root = git.toplevel(path)
    if number is None:
        if base is None:
            base = git.pr_base_ref(root, git.default_branch(root))
        return Target(root, _commit(root, base), _commit(root, "HEAD"))

    info = workspaces.gh_pr_view(root, number)
    head = _oid(info, "headRefOid", number)
    base_sha = _oid(info, "baseRefOid", number) if base is None else _commit(root, base)
    pinned = [base_sha, head] if base is None else [head]

    # Branches and refs/pull/N/head can advance after gh answered. Fetch only
    # the reported objects and leave the checkout and shared FETCH_HEAD alone.
    missing = [oid for oid in pinned if not git.ok(["cat-file", "-e", oid], root)]
    if missing and not git.background_fetch(
        root, ["--no-tags", "--no-write-fetch-head", "origin", *missing], raise_on_refusal=True
    ):
        raise git.GitError(f"Could not fetch pinned commits for PR #{number}")
    for oid in pinned:
        if _commit(root, oid) != oid:
            raise git.GitError(f"Expected a commit for PR #{number} at {oid}")
    return Target(root, base_sha, head)
