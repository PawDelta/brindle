"""Branch-review bug checklist and approval rules for tagged findings."""

from pathlib import PureWindowsPath
from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints

BUG_CHECKLIST = (
    "- For each changed rule or predicate, find every copy and caller outside the diff "
    "with `graphify affected` if a graph exists, or grep otherwise. Include SQL and check they agree.\n"
    "- Walk each new refusal, partial failure, duplicate trigger and path that retries. "
    "Say what happens on each.\n"
    "- Check the types, ranges, and empty or unknown values of every input to a new API or tool."
)


class ReviewFinding(BaseModel):
    kind: Literal["failure_path", "missed_copy", "unchecked_input"]
    path: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def approval_blocker(findings: list[ReviewFinding]) -> str | None:
    """Explain why the first tagged product-code finding blocks approval."""
    from brindle.pipeline import is_test_path

    for finding in findings:
        path = finding.path.replace("\\", "/")
        if PureWindowsPath(path).drive or not is_test_path(path):
            return f"Approval blocked by `{finding.kind}` in `{finding.path}`."
    return None
