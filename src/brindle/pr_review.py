"""Shared contract for advisory PR reviews from the CLI and supervisor."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    """Identity of the review. Both revisions are full commit IDs in repo_root."""

    repo_root: str
    base_sha: str
    head_sha: str


@dataclass(frozen=True)
class Verdict:
    approved: bool
    summary: str


def resolve_target(path: str, number: int | None = None, base: str | None = None) -> Target:
    """Pin the checkout or numbered PR without switching branches. An explicit base wins."""
    raise NotImplementedError("PR target resolution")


def run_reviewer(target: Target) -> Verdict:
    """Run the configured read-only agent on the pinned diff with the packaged pr_review.md.

    Fails closed: a launch failure or an incomplete or invalid review raises
    ``pr_review_runner.Incomplete`` (a RuntimeError with secrets masked),
    never a verdict."""
    from brindle import pr_review_runner

    return pr_review_runner.run(target)


def review(target: Target) -> Verdict:
    """Share in-flight work and reuse approvals only for this repository and commit pair.

    Delegate new work to run_reviewer. Findings and launch failures are advisory
    at submission time and must never count as approvals.
    """
    raise NotImplementedError("PR review dispatch")
