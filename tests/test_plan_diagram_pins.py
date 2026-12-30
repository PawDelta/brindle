"""A comment on a diagram can point at part of it (brindle.plan_docs): a mermaid
node or edge, or a point in the drawing. The pin is read to the supervisor as
where in which figure, and is kept, marked, when the diagram changes."""

import json

import pytest

from brindle import plan_docs, plans, visual_offers
from brindle.service.errors import ServiceError
from test_plans import session  # noqa: F401 - fixture
from plan_drafts import waiting_draft

SECTIONS = [
    {"id": "summary", "title": "Summary", "markdown": "One page."},
    {"id": "arch", "title": "Architecture", "kind": "mermaid", "markdown": "graph LR; Auth-->Api; Api-->Db"},
    {"id": "flow", "title": "Flow", "kind": "mermaid", "markdown": "graph TD; Auth-->Api; Api-->Db"},
]


def _plan(db, boss):
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    return plans.propose(db, boss, "# Cloud workers\n\nOne page.", sections=SECTIONS, plan_id=waiting_draft(db))["id"]


def _anchors(db, pid):
    """The threads' anchors as the app reads them (plan_docs._where), and the plan."""
    p = plans.get(db, pid)
    cur = plan_docs.revision(db, pid)
    return [plan_docs._where(cur, json.loads(r["anchor"])) for r in
            db.conn.execute("SELECT anchor FROM plan_threads WHERE plan_id=? ORDER BY id", (pid,))], p


def test_a_node_pin_round_trips_and_reads_to_the_supervisor_as_where_it_is(db, session):
    boss, _ = session
    pid = _plan(db, boss)
    plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "flow", "node": "Auth"}, "Why not SSO?")
    plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "flow", "point": {"x": 12, "y": 3.5}}, "Too tight.")
    plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "arch"}, "Label the arrows.")

    [node, point, whole], p = _anchors(db, pid)
    assert (node["node"], node.get("point"), node["state"]) == ("Auth", None, "current")
    assert (point["point"], point.get("node"), "src" in point) == ({"x": 12.0, "y": 3.5}, None, False)
    assert not any(a.get("removed") or a.get("changed") for a in (node, point, whole))

    said, _record, _ids = plan_docs.pending(db, p)
    assert said[0].startswith('On "the diagram in Flow" on node `Auth` in Figure 2: Why not SSO?')
    assert said[1].startswith('On "the diagram in Flow" at a point in Figure 2: Too tight.')
    assert said[2].startswith('On "the diagram in Architecture": Label the arrows.')


@pytest.mark.variant("a removed node must stay pinned and be reported to the supervisor as gone")
def test_a_pin_whose_node_left_the_diagram_is_kept_and_marked_removed(db, session):
    boss, _ = session
    pid = _plan(db, boss)
    plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "arch", "node": "Auth"}, "Why not SSO?")
    plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "arch", "node": "Api"}, "Rate limit it.")
    plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "arch", "point": {"x": 1, "y": 2}}, "Here.")
    revised = [{**s, "markdown": "graph LR; Gateway-->Api; Api-->Db"} if s["id"] == "arch" else s for s in SECTIONS]
    plans.propose(db, boss, "# Cloud workers\n\nOne page.", plan_id=pid, base="r1", sections=revised)

    [auth, api, point], p = _anchors(db, pid)
    assert (auth["node"], auth.get("removed"), auth["state"]) == ("Auth", True, "current")
    assert not api.get("removed")
    assert (point.get("changed"), point.get("removed")) == (True, None)
    said = plan_docs.pending(db, p)[0]
    assert "on node `Auth` in Figure 1 (it is no longer in the diagram): Why not SSO?" in said[0]
    assert "(the drawing has changed since)" in said[2]


@pytest.mark.parametrize("anchor", [
    {"node": "Auth", "point": {"x": 1, "y": 1}},                    # never both
    {"node": "has space"},
    pytest.param({"point": {"x": 1}}, marks=pytest.mark.variant("a point missing a coordinate")),
    pytest.param({"point": {"x": 1, "y": float("inf")}}, marks=pytest.mark.variant("non-finite coordinates")),
    pytest.param({"point": {"x": True, "y": 1}}, marks=pytest.mark.variant("a bool is not a coordinate")),
    pytest.param({"point": {"x": 10 ** 400, "y": 1}}, id="oversized-integer",
                 marks=pytest.mark.variant("an integer outside the range of float")),
])
def test_a_malformed_diagram_pin_is_refused(db, session, anchor):
    boss, _ = session
    pid = _plan(db, boss)
    with pytest.raises(ServiceError) as refused:
        plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "arch", **anchor}, "?")
    assert refused.value.code == "invalid"


@pytest.mark.parametrize("source, there, gone", [
    pytest.param("---\ntitle: Pets\n---\nclassDiagram\n  Animal <|-- Dog", "id_Animal_Dog_1", "id_Animal_Cat_1",
                 marks=pytest.mark.variant("a class edge, under front matter")),
    # mermaid names an ER entity entity-NAME-N, in its own id and in an edge's
    pytest.param("erDiagram\n  CUSTOMER ||--o{ ORDER_LINE : has", "id_entity-CUSTOMER-0_entity-ORDER_LINE-1_0",
                 "id_entity-CUSTOMER-0_entity-INVOICE-1_0", marks=pytest.mark.variant("an ER edge")),
    pytest.param("erDiagram\n  CUSTOMER ||--o{ LINE-ITEM : has", "entity-LINE-ITEM-1", "entity-INVOICE-1",
                 marks=pytest.mark.variant("an ER entity")),
    pytest.param("%%{init: {}}%%\nstateDiagram-v2\n  [*] --> Idle\n  Idle --> Busy", "edge1", "edge2",
                 marks=pytest.mark.variant("a state edge, after a directive")),
    pytest.param("stateDiagram\n  [*] --> Idle\n  note right of Idle: waits", "edge1", "edge9",
                 marks=pytest.mark.variant("a note advances mermaid's edge counter")),
    pytest.param("stateDiagram-v2\n  [*] --> Idle", "root_start", "root_end",
                 marks=pytest.mark.variant("a state diagram's start node")),
    pytest.param("stateDiagram-v2\n  Idle --> [*]", "root_end", "root_start",
                 marks=pytest.mark.variant("an end without a start")),
    pytest.param("stateDiagram-v2\n  state Active {\n    [*] --> Busy\n  }", "Active_start", "Other_start",
                 marks=pytest.mark.variant("a start inside a composite state")),
])
def test_ids_mermaid_makes_up_are_there_until_what_they_name_goes(source, there, gone):
    assert plan_docs._has_node(source, there)
    assert not plan_docs._has_node(source, gone)


@pytest.mark.parametrize("revised, node, named", [
    pytest.param("mindmap\n  Root\n    Phase 1", "1", (), id="mindmap-inherited-id",
                 marks=pytest.mark.variant("a surviving mindmap node inherits the deleted node's ordinal")),
    pytest.param('classDiagram\n  class Animal\n  note for Animal "Second note mentions note0"', "note0",
                 ("class note0", "class `note0`", "Animal <|-- note0", "note0 --|> Animal",
                  "note0~T~ --> Animal", "Animal --> note0~T~", "note0~T~ : +member()",
                  "Container~T~ --> note0", "note0 ~T~ --> Animal", "Container ~T~ --> note0",
                  "Animal --> note0 ~T;U~", "note0 ~T;U~ : +member()"),
                 id="class-inherited-id",
                 marks=pytest.mark.variant("a surviving class note inherits the deleted note's ordinal")),
])
def test_an_old_pin_does_not_follow_an_ordinal_reassigned_after_deletion(revised, node, named):
    assert plan_docs._pin_where({"node": node}, revised, "mermaid") == {"removed": True}
    for statement in named:
        assert plan_docs._pin_where({"node": node}, f"classDiagram\n  {statement}", "mermaid") == {}, statement


def test_a_pin_on_a_node_the_diagram_does_not_have_is_stale(db, session):
    boss, _ = session
    pid = _plan(db, boss)
    with pytest.raises(ServiceError) as refused:
        plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "arch", "node": "Nope"}, "?")
    assert refused.value.code == "stale"
