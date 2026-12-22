"""A composed agent (a role layer on another role's model) works in the role
it is composed on, not its model's: a developer agent routed to a review
model still builds, so its branch is reviewed and merged, and a reviewer
agent on a developer model still only reports."""
import pytest

from git_lines import sh
from brindle import agents, pipeline, workspaces
from test_merge_order import add


@pytest.mark.variant("regression: on base a developer agent on a review model counted as a reviewer; "
                     "the auditor row guards an agent naming its own role while extending reviewer")
@pytest.mark.parametrize("agent, model, reviewer", [
    ("developer", "review.gpt", False),
    # backend-auditor names its own role but extends reviewer: composition builds it as one.
    ("backend-auditor", "dev.gpt", True),
])
def test_composed_agent_works_in_its_composed_role(db, repo, agent, model, reviewer):
    ws = workspaces.create(db, str(repo), "feat").workspace
    add(db, ws, "w1", "assign", model)
    db.update_agent("w1", agent=agent)
    sh("git commit --allow-empty -qm work", ws.path)   # work to review, so only the role decides
    worker = db.get_agent("w1")
    assert pipeline._report_only(worker, ws) is reviewer
    assert (agents.short_lived_tools(worker, ws) == agents.REVIEWER_TOOLS) is reviewer
