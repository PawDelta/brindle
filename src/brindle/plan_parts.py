"""Parts of a shared plan: several people each build the parts (split workers) they took.

The Library holds who took each part (the ownership block's ``parts``, stored here with the plan's
share like the rest of the block). This machine builds only the parts its account holds: another
person's part is a read-only card, never assigned or started here. A finished part's commit goes to
a branch of the repository's own remote (``branch_of``), so the next builder can merge it before
starting a part that comes after it; no code goes to the Library.

Everything here applies only to a build that is split between people (``held`` not None). With no
``parts`` in the block, or one person holding a build nobody split, ``plan_ownership`` and
``plan_progress`` do what they always did.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from brindle import plan_ownership as po
from brindle.db import DB, Task
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

# plan_shares.review's own note beside the block: ``split``, the claim (build.at) known to be split,
# which the block alone can't always say; ``unclaimed``, that a split build's last claim is gone, so
# nothing of this copy is anyone's to build until parts are taken again; ``lost`` and ``gained``, parts
# that left or came to this account and that ``settle`` has yet to act on.
HERE = "parts_here"
MAX_PARTS = 200
_SHA = re.compile(r"[0-9a-f]{7,64}")
_tidied: set[tuple[str, str, str]] = set()     # (doc, part, commit) whose branch is known to be gone or moved


# -- reading the block ------------------------------------------------------------------------


def offered(block: Any) -> bool:
    """Whether the Library that answered ``block`` offers parts, with a revision to take them from."""
    return isinstance(block, dict) and isinstance(block.get("parts"), dict)


def items(block: Any) -> dict[str, dict]:
    rows = block["parts"].get("items") if offered(block) else None
    return {i["id"]: i for i in rows or [] if isinstance(i, dict) and isinstance(i.get("id"), str)}


def holder_id(item: dict) -> str | None:
    holder = item.get("holder")
    sub = holder.get("id") if isinstance(holder, dict) else None
    return sub if isinstance(sub, str) and sub else None


def held_ids(block: Any, account: str | None) -> set[str]:
    """The parts of the build in ``block`` that ``account`` holds; none without a build or an account."""
    if not account or not isinstance(block, dict) or not isinstance(block.get("build"), dict):
        return set()
    return {i for i, item in items(block).items() if holder_id(item) == account}


def _split(review: dict) -> bool:
    """Whether the build in ``review`` is shared out between people, as far as the block tells: a part
    is free or someone else's, the builder doesn't own the plan, or a part's code was handed on. One
    whose last part was put back stays split, every part free, though the claim is gone with it."""
    from brindle import plan_progress

    if not offered(review):
        return False
    claim, here = plan_progress.claim_of(review), review.get(HERE) or {}
    if claim is None:
        return bool(here.get("unclaimed"))
    if here.get("split") == claim:
        return True
    by = plan_progress.builder_of(review)
    return by != po._owner_id(review) or any(
        item.get("code") or (holder_id(item) != by and not (holder_id(item) is None and item.get("state") == "merged"))
        for item in items(review).values())


def held(review: dict, account: str | None) -> set[str] | None:
    """The parts ``account`` builds of a build split between people, or None when the build isn't split
    (or there never was one, or the Library has no parts): then every path is the whole plan's."""
    return held_ids(review, account) if _split(review) else None


def note(old: dict, new: dict, account: str | None) -> None:
    """Record in ``new``, the review about to replace ``old``, which parts left or came to ``account``
    (``HERE``), for ``settle``. A Library that stopped sending ``parts`` for the same build says nothing
    about who holds them, so nothing is lost by it."""
    from brindle import plan_progress

    here = dict(old.get(HERE) or {})
    claim = plan_progress.claim_of(new)
    if here.get("split") != claim:
        here.pop("split", None)
    was = _split(old)
    here["unclaimed"] = claim is None and (was or bool(here.get("unclaimed")))
    now_split = _split({**new, HERE: here})
    if now_split:
        here["split"] = claim
    if (was or now_split) and (offered(new) or claim is None):
        now = held_ids(new, account)        # a part already merged is nothing to stop or tell of
        before = {i for i in held_ids(old, account) if i in now or items(old)[i].get("state") != "merged"}
        here["lost"] = sorted((set(here.get("lost") or ()) | (before - now)) - now)
        here["gained"] = sorted((set(here.get("gained") or ()) | (now - before)) & now)
    here = {k: v for k, v in here.items() if v}
    if here:
        new[HERE] = here
    else:
        new.pop(HERE, None)


def moves(stored: dict, block: Any, account: str | None) -> bool:
    """Whether ``block`` has ``account`` holding other parts than ``stored``, the review kept here, does."""
    return bool(stored) and isinstance(block, dict) and (offered(stored) or offered(block)) and (
        held_ids(stored, account) != held_ids(block, account))


def confirmed(db: DB, plan_id: str, block: dict, *, client=None, store=None) -> dict:
    """``block``, a sync's, or the design's block read again when it would move parts to or from this
    account: the sync's may have been read before a take or put-back that landed since, and parts carry
    no time to tell the two apart by (``plan_ownership.older``)."""
    share = _share(db, plan_id)
    if share is None or not moves(share[2], block, share[1]):
        return block
    now = po._read_design(share[0], client=client, store=store).get("ownership")
    return now if isinstance(now, dict) else block


def branch_of(doc_id: str, part_id: str) -> str:
    return f"brindle/parts/{doc_id}/{part_id}"


def _code(doc_id: str, item: dict) -> dict | None:
    """The part's code as the block shows it, or None. A branch or commit that isn't what a part's code
    can be is refused, never handed to git."""
    code = item.get("code")
    if not isinstance(code, dict):
        return None
    sha = code.get("sha")
    if code.get("branch") != branch_of(doc_id, item["id"]) or not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise ServiceError("upstream", f"The Library's code for part {item['id']} couldn't be read.", 502)
    return code


def _share(db: DB, plan_id: str) -> tuple[str, str, dict] | None:
    """``(document, account, review)`` of the plan's share, or None."""
    row = db.conn.execute("SELECT doc_id, owner, review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    return (row["doc_id"], row["owner"], po._loads(row["review"])) if row is not None and row["doc_id"] else None


def is_split(db: DB, plan_id: str) -> bool:
    share = _share(db, plan_id)
    return share is not None and _split(share[2])


def unclaimed(db: DB, plan_id: str) -> bool:
    """Whether the plan's split build lost its last claim: every part of it was put back."""
    from brindle import plan_progress

    share = _share(db, plan_id)
    return share is not None and _split(share[2]) and plan_progress.claim_of(share[2]) is None


def _name(item: dict) -> str:
    holder = item.get("holder")
    return (holder.get("name") if isinstance(holder, dict) else None) or "a teammate"


# -- the board, and what may be assigned or started here ----------------------------------------


def on_board(db: DB, plan_id: str, board: list[dict]) -> list[dict]:
    """``plans._board``'s cards of a split build: another person's part, or a free one, reads as the
    Library has it, with no task of this machine's; one held here names its holder."""
    share = _share(db, plan_id)
    mine = held(share[2], share[1]) if share else None
    if mine is None:
        return board
    parts, out = items(share[2]), []
    for w in board:
        item = parts.get(w["id"])
        if item is None:
            out.append(w)
        elif w["id"] in mine:
            done = item.get("state") == "merged" and not w.get("task_id")
            out.append({**w, **({"state": "merged"} if done else {}), "holder": item["holder"], "held": True})
        else:
            card = {k: v for k, v in w.items() if k not in ("task_id", "agent_id")}
            state = item.get("state")
            out.append({**card, "state": "queued" if state in (None, "free") else state, "test_state": "not run",
                        "holder": item.get("holder"), "held": False})
    return out


def refusal(db: DB, plan_id: str, part_id: str) -> str | None:
    """Why part ``part_id`` can't be worked on here: it isn't this account's. None when it may be."""
    share = _share(db, plan_id)
    mine = held(share[2], share[1]) if share else None
    item = items(share[2]).get(part_id) if share else None
    if mine is None or item is None or part_id in mine:
        return None
    if item.get("state") == "merged":
        return f"Part {part_id} is already merged."
    if holder_id(item):
        return f"Part {part_id} is {_name(item)}'s to build, not this session's."
    return f"Nobody has taken part {part_id}: the person takes it on the plan's card first."


def _linked(db: DB, task_id: str) -> tuple[str, str] | None:
    """The plan and part task ``task_id`` works on, by its assignment or its milestone."""
    row = db.conn.execute(
        "SELECT plan_id, worker_id FROM plan_tasks WHERE task_id=:t UNION ALL"
        " SELECT plan_id, worker_id FROM plan_milestone_tasks WHERE task_id=:t LIMIT 1", {"t": task_id}).fetchone()
    return (row["plan_id"], row["worker_id"]) if row else None


def waits(db: DB, task: Task) -> str | None:
    """What keeps ``task`` from starting: its part isn't this account's, or a part it comes after is
    someone else's and isn't merged with its code pushed yet. None when nothing of this does."""
    link = _linked(db, task.id)
    if link is None:
        return None
    if why := refusal(db, *link):
        return why
    _, account, review = _share(db, link[0]) or (None, None, {})
    mine, parts = held(review, account), items(review)
    if mine is None or link[1] not in parts:
        return None
    for i in parts[link[1]].get("after") or []:
        before = parts.get(i)
        if before is None or i in mine:
            continue
        if before.get("state") != "merged" or (before.get("code") is None and holder_id(before)):
            who = f" ({_name(before)})" if holder_id(before) else ", which nobody has taken"
            return f"Part {link[1]} comes after part {i}{who}: it starts once that is merged."
    return None


def before_start(db: DB, task: Task, ws, start: str | None) -> None:
    """The last step before ``task``'s worker is launched from ``ws``'s branch (or commit ``start``): its
    part is still this account's, and the code it builds on is in that branch. Each part it comes after,
    and its own unfinished code from an earlier holder, is fetched from the remote and merged. AgentError
    when that can't be done: the worker isn't started."""
    from brindle import git
    from brindle.agents import AgentError

    link = _linked(db, task.id)
    share = _share(db, link[0]) if link else None
    if share is None:
        return
    if why := refusal(db, *link):
        raise AgentError(why)
    doc_id, account, review = share
    parts = items(review)
    if held(review, account) is None or link[1] not in parts:
        return
    for i in [*(parts[link[1]].get("after") or []), link[1]]:
        try:
            code = _code(doc_id, parts[i]) if i in parts else None
            if code is None:
                continue
            sha, branch = code["sha"], code["branch"]
            if (i == link[1] and task.branch and git.branch_exists(ws.path, task.branch)
                    and git.is_ancestor(ws.path, sha, f"refs/heads/{task.branch}")):
                continue        # the worker goes on, on the branch that has it
            if not git.is_ancestor(ws.path, sha, "HEAD"):
                tip = git.fetch_remote_branch(ws.path, branch)
                if not git.is_ancestor(ws.path, sha, tip):
                    raise AgentError(f"part {i}'s commit {sha[:12]} isn't on its branch {branch}")
                git.merge_into(ws.repo_root, ws.path, sha, False, branch_label=branch)
            if start is not None and not git.is_ancestor(ws.path, sha, start):
                raise AgentError(f"part {i}'s code isn't in the commit this worker would start from")
        except (git.GitError, ServiceError) as e:
            raise AgentError(f"couldn't bring in part {i}'s code: {e}") from e


# -- the code on the remote -------------------------------------------------------------------


def _session_ws(db: DB, plan_id: str):
    row = db.conn.execute("SELECT a.workspace_id FROM plans p JOIN agents a ON a.id=p.root_id WHERE p.id=?",
                          (plan_id,)).fetchone()
    return db.get_workspace(row["workspace_id"]) if row else None


def _push(where: str, branch: str, sha: str, shown: dict | None) -> None:
    """Put commit ``sha`` on the part's ``branch``. While the block shows code for the part the branch
    is only ever moved forward; when it shows none, what is there is nobody's and is replaced, held to
    the tip just read."""
    from brindle import git

    if shown is not None:
        if shown["sha"] != sha:
            git.push(where, branch, sha, track=False)
        return
    tip = git.remote_tip(where, branch)
    if tip != sha:
        git.push(where, branch, sha, track=False, lease=tip)


def _merged_sha(db: DB, plan_id: str, part_id: str, ws) -> str:
    """The commit part ``part_id``'s work landed at on the session branch; the branch's head when no
    record names it (work an earlier builder merged, or done with no commit recorded): it holds it."""
    from brindle import git, plan_progress, plans

    p = plan_progress._built_plan(db, plans._row(db, plan_id))
    link = plans.card_task_link(db, plan_id, part_id)
    task = db.get_task(link["task_id"]) if link else None
    sha = None
    if task is not None and task.state == "merged":
        agent = db.get_agent(task.agent_id) if task.agent_id else None
        sha = (po._kept(db, plan_id).get(part_id) or {}).get("landed") or (
            db.merged_sha(agent.workspace_id) if agent else None)
    elif (done := plans.direct_completion_records(db, p).get(part_id)) is not None:
        sha = done["landed"]
    return sha or git.head(ws.path)


def _merged_code(db: DB, plan_id: str, doc_id: str, item: dict) -> dict | None:
    """``{branch, sha}`` of a part merged here, its commit pushed first; None when that push can't be
    made now, and the next pass tries it."""
    from brindle import git

    shown = _code(doc_id, item)
    if shown is not None and shown.get("merged"):
        return {"branch": shown["branch"], "sha": shown["sha"]}
    ws, branch = _session_ws(db, plan_id), branch_of(doc_id, item["id"])
    if ws is None:
        return None
    try:
        sha = _merged_sha(db, plan_id, item["id"], ws)
        _push(ws.path, branch, sha, shown)
        return {"branch": branch, "sha": sha}
    except git.GitError:
        log.warning("brindle: couldn't push part %s of plan %s; it is reported in review until it is", item["id"],
                    plan_id, exc_info=True)
        return None


# -- progress ---------------------------------------------------------------------------------


def body(db: DB, plan_id: str, claim: int, named: dict[str, dict] | None = None) -> dict:
    """The progress item of this account's own parts: a merged one with its code, one whose code can't
    be pushed yet still in review. ``named``: what to say of parts being given up, by id."""
    from brindle import plan_progress

    doc_id, account, review = _share(db, plan_id) or ("", None, {})
    mine, parts, workers = held_ids(review, account), items(review), []
    item = plan_progress.body(db, plan_id, claim)
    for w in item["workers"]:
        if w["id"] not in mine:
            continue
        if named and w["id"] in named:
            w = {"id": w["id"], **named[w["id"]]}
        elif w["state"] == "merged":
            code = _merged_code(db, plan_id, doc_id, parts[w["id"]])
            w = {**w, "code": code} if code else {**w, "state": "in review"}
        workers.append(w)
    return {**item, "workers": workers}


def publish(db: DB, plan_id: str, *, due: bool = False, giving_up: bool = False,
            named: dict[str, dict] | None = None, client=None, store=None, again: bool = True) -> bool | None:
    """Report this account's parts of a split build, and keep the block the Library answers with. True
    once it took the report, None with nothing to send (``due``: or nothing new). A 403 means a part
    is no longer this account's: the block is read again and, with parts still held, sent once more."""
    from brindle import plan_progress

    share = _share(db, plan_id)
    claim = plan_progress.claim_here(db, plan_id, share[2], giving_up) if share else None
    if share is None or claim is None or not held_ids(share[2], share[1]):
        return None
    item = body(db, plan_id, claim, named)
    if due:
        row, text = plan_progress._row(db, plan_id, claim), json.dumps(item, sort_keys=True)
        if row is not None and (row["sent"] == text or (row["owed"] == plan_progress.REFUSED and row["tried"] == text)):
            return None
    status, resp = plan_progress._put(db, plan_id, share[0], item, action=po.PARTS_PROGRESS, client=client,
                                      store=store)
    if plan_progress._forbidden(status, resp):
        got = after_refusal(db, plan_id, item, client=client, store=store) if again else None
        if got is None:
            plan_progress._record(db, plan_id, claim, item, sent=False, owed=plan_progress.FAILED if not again else None,
                                  error="403 forbidden", stopped=again)
        return bool(got)
    if status != 200:
        return False
    block = resp.get("ownership")
    if isinstance(block, dict):
        po.apply_ownership(db, plan_id, block)
    now = _share(db, plan_id) or share      # a part's merged code is final: the Library may have kept an earlier commit
    with db.tx() as c:
        c.executemany("INSERT INTO plan_task_work (plan_id, worker_id, pushed) VALUES (?,?,?)"
                      " ON CONFLICT(plan_id, worker_id) DO UPDATE SET pushed=excluded.pushed",
                      [(plan_id, w["id"], w["code"]["sha"]) for w in item["workers"]
                       if w.get("code") and w["code"] == _shown(now, w["id"]) != _shown(share, w["id"])])
    return True


def _shown(share: tuple[str, str, dict], part_id: str) -> dict | None:
    code = items(share[2]).get(part_id, {}).get("code")
    return {"branch": code.get("branch"), "sha": code.get("sha")} if isinstance(code, dict) else None


def after_refusal(db: DB, plan_id: str, item: dict, *, client=None, store=None) -> bool | None:
    """The Library refused a report 403: a part it names isn't this account's any more, or the build was
    split since. The block is read again and applied, the workers of parts no longer held are stopped,
    and the parts still held are reported on their own. None when the refusal stands: nothing of this
    claim is this account's (or the Library has no parts, and nothing is read)."""
    from brindle import plan_progress

    share = _share(db, plan_id)
    if share is None or not offered(share[2]):
        return None
    try:
        block = po._read_design(share[0], client=client, store=store).get("ownership")
        if not offered(block):
            return None
        mine = plan_progress.claim_of(block) == item["claim"] and held_ids(block, share[1])
        if mine:        # refused though this account holds parts: the build is split, whatever the block shows
            with db.tx() as c:
                review = po._loads(c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()[0])
                review[HERE] = {**(review.get(HERE) or {}), "split": item["claim"]}
                c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), plan_id))
        po.apply_ownership(db, plan_id, block)
        settle(db, plan_id, client=client, store=store)
    except Exception as e:  # noqa: BLE001 - offline: the next pass reports, and is refused, again
        log.info("brindle: couldn't read who holds plan %s's parts", plan_id, exc_info=True)
        plan_progress._record(db, plan_id, item["claim"], item, sent=False, owed=plan_progress.FAILED,
                              error=type(e).__name__)
        return False
    return bool(publish(db, plan_id, client=client, store=store, again=False)) if mine else None


# -- parts that left or came ------------------------------------------------------------------


def _task_of(db: DB, plan_id: str, part_id: str) -> Task | None:
    from brindle import plans

    link = plans.card_task_link(db, plan_id, part_id)
    return db.get_task(link["task_id"]) if link else None


def _stop_worker(db: DB, plan_id: str, part_id: str, task: Task, left: list[str]) -> bool:
    """Stop the part's worker, its branch kept and its uncommitted edits committed there
    (``plan_ownership._stop``). False when that commit couldn't be made and the edits went to the trash."""
    po._keep(db, plan_id, part_id, branch=po._branch_of(db, task), handed_on=task.id)
    try:
        stopped = po._stop(db, task, left)
    except Exception:
        with db.tx() as c:      # not stopped, so not handed on: a later cancel of it must read as one
            c.execute("UPDATE plan_task_work SET handed_on=NULL WHERE plan_id=? AND worker_id=? AND handed_on=?",
                      (plan_id, part_id, task.id))
        raise
    return not (stopped and stopped[0] == po.TRASHED)


def _tell(db: DB, plan_id: str, text: str) -> None:
    from brindle import plans

    p, queued = plans._row(db, plan_id), None
    with db.tx() as c:
        if db.get_agent(p["root_id"]) is not None:
            queued = plans._queue_message(c, p["root_id"], text, plan_id=plan_id)
    po._told(db, p, queued)


def _on_branches(db: DB, plan_id: str, part_ids: list[str]) -> str:
    kept = po._kept(db, plan_id)
    return ", ".join(f"{i} ({(kept.get(i) or {}).get('branch') or 'no branch'})" for i in part_ids)


def settle(db: DB, plan_id: str, *, client=None, store=None) -> None:
    """Act on the parts ``note`` recorded as gone or come. A worker of a part this account no longer
    holds is stopped, once the Library, read again just before, still says so; its queued task is
    cancelled. The session's supervisor is told, of parts that came too. What fails stays recorded, and
    the next sync does it."""
    from brindle import plans, tasks

    share = _share(db, plan_id)
    here = share[2].get(HERE) if share else None
    if not here or not (here.get("lost") or here.get("gained")):
        return

    def live() -> dict[str, Task]:
        lost = ((_share(db, plan_id) or ("", "", {}))[2].get(HERE) or {}).get("lost") or []
        found = {i: _task_of(db, plan_id, i) for i in lost}
        return {i: t for i, t in found.items()
                if t is not None and (t.state in tasks.QUEUED or plans._task_state(db, t) in po.RUNNING)}

    stopped: list[str] = []
    if live():
        block = po._read_design(share[0], client=client, store=store).get("ownership")
        if not isinstance(block, dict) or "owner" not in block:
            raise ServiceError("upstream", "The Library's answer couldn't be read.", 502)
        po.apply_ownership(db, plan_id, block)
        for i, task in live().items():
            if task.state in tasks.QUEUED:
                tasks._cancel(db, task.id, f"part {i} of plan {plan_id} is no longer yours to build")
            else:
                _stop_worker(db, plan_id, i, task, [])
                stopped.append(i)
    with db.tx() as c:
        row = c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
        review = po._loads(row["review"])
        here = review.pop(HERE, None) or {}
        lost, gained = here.pop("lost", []), here.pop("gained", [])
        if here:
            review[HERE] = here
        c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), plan_id))
    said = []
    if lost:
        said.append(f"These parts of plan {plan_id} are no longer yours to build: {', '.join(lost)}. Don't assign them.")
        if stopped:
            said.append(f"Their workers were stopped; what they did is on their branches: "
                        f"{_on_branches(db, plan_id, stopped)}.")
    if gained:
        said.append(f"These parts of plan {plan_id} are yours to build now: {', '.join(gained)}. Assign each as a "
                    f"linked task, plan_worker=\"{plan_id}:<part id>\", and leave the other parts to their holders.")
    if said:
        _tell(db, plan_id, " ".join(said))


# -- the person's put back and offer ------------------------------------------------------------


def checked(parts: Any) -> list[str]:
    if (not isinstance(parts, list) or not 0 < len(parts) <= MAX_PARTS
            or not all(isinstance(i, str) and i for i in parts)):
        raise ServiceError(po.INVALID_REQUEST, "Say which parts.", 422, fields=["parts"])
    return list(dict.fromkeys(parts))


def _refuse(block: Any, parts: list[str], account: str, offering: bool) -> list[str]:
    """Refuse what the Library would, from the block just read, before anything is stopped. Returns the
    named parts ``account`` holds."""
    if not offered(block):
        raise ServiceError(po.PARTS_OFF, "This plan can't be split into parts.", 409)
    known, mine = items(block), held_ids(block, account)
    if missing := [i for i in parts if i not in known]:
        raise ServiceError(po.INVALID_WORKER, f"This plan has no part {missing[0]}.", 422)
    for i in parts:
        item = known[i]
        if item.get("state") == "merged":
            raise ServiceError(po.PART_MERGED, f"Part {i} is already merged.", 409, part=i)
        if i in mine or (holder_id(item) is None and not offering):
            continue        # putting back a free part changes nothing: the Library answers it as a repeat
        if not offering and (item.get("can") or {}).get("put_back"):
            continue
        if not offering and item.get("state") in po.RUNNING:
            raise ServiceError(po.TASK_RUNNING, f"{_name(item)} is working on part {i}.", 409)
        raise ServiceError(po.FORBIDDEN, f"Part {i} isn't yours.", 403)
    return [i for i in parts if i in mine]


def _leave(db: DB, doc_id: str, parts: list[str], block: dict, account: str, *, stop_workers: bool,
           stopped: dict[str, bool], client=None, store=None) -> str | None:
    """Get this account's named ``parts`` ready for someone else: each running worker stopped, its
    branch pushed as the part's code, and the parts reported queued with it. Returns the local plan, or
    None when this machine doesn't build them (then the Library alone decides). ``stopped`` collects the
    workers stopped, and whether all they did is on their branch, for ``_go_on`` should a later step fail."""
    from brindle import git, plan_progress, plans

    plan_id = po._local(db, doc_id)
    if plan_id is None or po._share_owner(db, plan_id) != account:
        return None
    if plan_progress.claim_here(db, plan_id, block) is None or not parts:
        return plan_id
    if db.conn.execute("SELECT 1 FROM plan_releases WHERE plan_id=?", (plan_id,)).fetchone():
        raise po._release_running()

    def running() -> dict[str, Task]:
        found = {i: _task_of(db, plan_id, i) for i in parts}
        return {i: t for i, t in found.items() if t is not None and plans._task_state(db, t) in po.RUNNING}

    now = running()
    if now and not stop_workers:
        raise po._still_running()
    ws, known, codes, left = _session_ws(db, plan_id), items(block), {}, []
    if ws is None:
        raise ServiceError(po.UNPUSHED, "The session's checkout is gone, so its work can't be pushed.", 409,
                           workers=parts)
    try:
        if now:
            git.remote_tip(ws.path, branch_of(doc_id, next(iter(now))))     # no remote to push to: nothing is stopped
        for i, task in now.items():
            stopped[i] = _stop_worker(db, plan_id, i, task, left)
            if not stopped[i]:
                raise ServiceError(po.UNPUSHED, f"Part {i}'s uncommitted edits couldn't be committed; they are in "
                                   "the trash.", 409, workers=[i])
        if running():
            raise po._still_running()
        kept = po._kept(db, plan_id)
        for i in parts:
            task = _task_of(db, plan_id, i)
            branch = po._branch_of(db, task, (kept.get(i) or {}).get("branch")) if task else None
            if not branch or not git.branch_exists(ws.path, branch):
                continue        # never started: there is nothing of it here
            tip = git.out(["rev-parse", "--verify", f"refs/heads/{branch}"], ws.path)
            if not git.is_ancestor(ws.path, tip, f"refs/heads/{ws.branch}"):
                _push(ws.path, branch_of(doc_id, i), tip, _code(doc_id, known[i]))
                codes[i] = {"branch": branch_of(doc_id, i), "sha": tip}
    except git.GitError as e:
        raise ServiceError(po.UNPUSHED, f"The part's work couldn't be pushed: {e}", 409, workers=parts) from e
    po.apply_ownership(db, plan_id, block)      # the report goes out under the claim just read
    named = {i: {"state": "queued", **({"code": codes[i]} if i in codes else {})} for i in parts}
    if not publish(db, plan_id, named=named, client=client, store=store):
        raise ServiceError(po.PROGRESS_UNSENT, "brindle couldn't tell the Library that the parts are stopped, so they "
                           "are still yours. Try again in a moment.", 503)
    return plan_id


def _go_on(db: DB, doc_id: str, what: str, stopped: dict[str, bool], e: Exception, *, client=None, store=None) -> None:
    """A put-back or offer that didn't go through leaves this machine as it was: each worker stopped for
    it is started again, by a new task with the same brief, on the branch that has all it did. Only once
    the Library, read again, says the part is still this account's (a request that failed may have
    landed). One whose edits went to the trash is left to the supervisor, who is told of them all."""
    plan_id = po._local(db, doc_id)
    if plan_id is None or not stopped:
        return
    said = f"Plan {plan_id}'s parts weren't {what} ({getattr(e, 'code', type(e).__name__)})."
    try:
        account, block = _read(doc_id, client=client, store=store)
        if not offered(block):
            raise ServiceError("upstream", "The Library's answer couldn't be read.", 502)
        po.apply_ownership(db, plan_id, block)
    except Exception:  # noqa: BLE001 - offline: whose they are now isn't known, so nothing is started
        log.info("brindle: couldn't read plan %s after its parts weren't %s", plan_id, what, exc_info=True)
        _tell(db, plan_id, f"{said} brindle couldn't check whether they are still yours. These workers were stopped for it; "
              f"what they did is on their branches: {_on_branches(db, plan_id, list(stopped))}. Once the plan's card "
              "shows the parts as yours, restart them with assign.")
        return
    mine = held_ids(block, account)
    again, left = [], []
    for i in [i for i in stopped if i in mine]:
        try:
            if stopped[i]:
                again.append(f"{i} (task {_again(db, plan_id, i)})")
                continue
        except Exception:  # noqa: BLE001 - the supervisor is told, and can assign it
            log.warning("brindle: couldn't start part %s of plan %s again", i, plan_id, exc_info=True)
        left.append(i)
    if again:
        said += f" They are still yours, and their workers, stopped for it, go on where they were: {', '.join(again)}."
    if left:
        said += (f" These workers were stopped for it and are not running: {_on_branches(db, plan_id, left)}. What they "
                 "committed is on their branches; uncommitted edits that couldn't be committed are in the trash. Restart "
                 "them with assign.")
    if again or left:
        _tell(db, plan_id, said)
    settle_now(db, plan_id, client=client, store=store)


def _again(db: DB, plan_id: str, part_id: str) -> str:
    """Queue the part's stopped task again, on its worker's branch, and start it as any queued task
    (``waits`` and ``before_start`` hold for it too). Returns the new task's id."""
    from brindle import tasks

    old = _task_of(db, plan_id, part_id)
    branch = po._branch_of(db, old, (po._kept(db, plan_id).get(part_id) or {}).get("branch")) if old else None
    caller = db.get_agent(old.caller_id) if old and old.caller_id else None
    ws = db.get_workspace(old.caller_ws_id) if old else None
    if not branch or caller is None or ws is None:
        raise ServiceError("not_found", f"part {part_id}'s task or session is gone", 404)
    note = f"(Continue the work on branch `{branch}`: what was done is committed there, in your checkout.)"
    new = tasks.enqueue(
        db, caller, ws, old.profile, old.task_text if note in old.task_text else f"{old.task_text}\n\n{note}", old.mode,
        isolate=True, branch=branch, done_when=old.done_when, files=tasks._loads(old.files), depends_on=[],
        plan_first=None if old.plan_first is None else bool(old.plan_first), weight=old.weight,
        milestone=db.task_milestone(old.id), agent=tasks.task_agent(db, old.id), unanswered=True, explicit_plan_worker=True)
    with db.tx() as c:
        c.execute("INSERT INTO plan_tasks (plan_id, worker_id, task_id) VALUES (?,?,?)"
                  " ON CONFLICT(plan_id, worker_id) DO UPDATE SET task_id=excluded.task_id", (plan_id, part_id, new.id))
        c.execute("UPDATE plan_task_work SET handed_on=NULL WHERE plan_id=? AND worker_id=? AND handed_on=?",
                  (plan_id, part_id, old.id))
    tasks.answered(db, [new.id], {new.id})
    return new.id


def _read(doc_id: str, *, client=None, store=None) -> tuple[str, Any]:
    account = po._signed_in_first(client, store)
    if not account:
        raise po._signed_out()
    return account, po._read_design(doc_id, client=client, store=store).get("ownership")


def put_back(db: DB, doc_id: str, parts: Any, *, stop_workers: bool = False, client=None, store=None) -> dict:
    """The person's Put back: their named parts are free again (or, for the plan's owner, someone's part
    that isn't running). A running worker refuses it unless ``stop_workers``. Refused, nothing here
    changes: the parts stay this account's and their workers go on (``_go_on``)."""
    parts, stopped = checked(parts), {}
    with po._building(db, doc_id):
        account, block = _read(doc_id, client=client, store=store)
        mine = _refuse(block, parts, account, False)
        try:
            plan_id = _leave(db, doc_id, mine, block, account, stop_workers=stop_workers, stopped=stopped,
                             client=client, store=store)
            block = po._server(po.PARTS_PUT_BACK, doc_id, {"parts": parts}, client=client, store=store)
        except Exception as e:
            _go_on(db, doc_id, "put back", stopped, e, client=client, store=store)
            raise
        if plan_id is not None:
            po.apply_ownership(db, plan_id, block)
            settle_now(db, plan_id, client=client, store=store)
    return po._reply(block, plan_id)


def offer(db: DB, doc_id: str, parts: Any, send: Any, *, client=None, store=None) -> dict:
    """The person's Offer of parts they hold to a teammate, whose Accept moves them on the Library.
    Their workers are stopped and their code pushed first. ``send(doc_id, parts, title)`` sends the chat
    request; whether it can be sent was checked by the caller (``routes_chat.part_offer``)."""
    parts, stopped = checked(parts), {}
    with po._building(db, doc_id):
        account, block = _read(doc_id, client=client, store=store)
        _refuse(block, parts, account, True)
        try:
            plan_id = _leave(db, doc_id, parts, block, account, stop_workers=True, stopped=stopped, client=client,
                             store=store)
            titles = [items(block)[i].get("title") or i for i in parts]
            send(doc_id, parts, ("Take this part: " if len(parts) == 1 else "Take these parts: ") + ", ".join(titles))
        except Exception as e:
            _go_on(db, doc_id, "offered", stopped, e, client=client, store=store)
            raise
        if stopped:
            _tell(db, plan_id, f"The person offered parts of plan {plan_id} to a teammate: {', '.join(parts)}. Their "
                  f"workers were stopped and their work pushed. Don't assign them again unless the person asks.")
        try:
            block = _read(doc_id, client=client, store=store)[1]
        except ServiceError:        # the offer went out: the card reads the plan again
            log.info("brindle: couldn't read plan %s after its offer", doc_id, exc_info=True)
    return po._reply(block, plan_id)


def settle_now(db: DB, plan_id: str, *, client=None, store=None) -> None:
    """``settle`` after a write the Library already took: a failure here never fails it."""
    try:
        settle(db, plan_id, client=client, store=store)
    except Exception:  # noqa: BLE001 - it stays recorded: the next sync does it
        log.info("brindle: couldn't settle plan %s's parts now", plan_id, exc_info=True)


# -- part branches nobody needs -----------------------------------------------------------------


def tidy_now(db: DB, plan_id: str, *, client=None, store=None) -> None:
    """``tidy``, at a sync, which it never fails."""
    try:
        tidy(db, plan_id, client=client, store=store)
    except Exception:  # noqa: BLE001 - a branch left is harmless: the next sync looks again
        log.info("brindle: couldn't tidy plan %s's part branches now", plan_id, exc_info=True)


def tidy(db: DB, plan_id: str, *, client=None, store=None) -> None:
    """Delete the part branches this machine pushed that nobody needs any more: the build shipped with
    the commit in the branch it shipped to, or the block no longer shows it as the part's code. The
    plan's owner also deletes, once shipped, a part branch still at exactly the commit the block shows.
    Only a branch still at that commit goes; the block, and the branch the build shipped to, are read
    again just before."""
    from brindle import git

    share, ws = _share(db, plan_id), _session_ws(db, plan_id)
    if share is None or ws is None or not offered(share[2]):
        return
    doc_id, account, _ = share
    into = ws.base_branch or git.default_branch(ws.repo_root)

    def spare(review: dict) -> list[tuple[str, str]]:
        pushed = {(r["worker_id"], r["pushed"]) for r in db.conn.execute(
            "SELECT worker_id, pushed FROM plan_task_work WHERE plan_id=? AND pushed IS NOT NULL", (plan_id,))}
        parts = items(review)
        shipped = (review.get("build") or {}).get("state") == "shipped"
        if shipped and po._owner_id(review) == account:
            pushed |= {(i, code["sha"]) for i, item in parts.items() if (code := _code(doc_id, item))}
        return [(i, sha) for i, sha in sorted(pushed) if (doc_id, i, sha) not in _tidied and (
            not (parts.get(i) or {}).get("code")
            or (shipped and po._git_says(git.is_ancestor, ws.path, sha, f"refs/remotes/origin/{into}")))]

    if not spare(share[2]):
        return
    block = po._read_design(doc_id, client=client, store=store).get("ownership")
    if not offered(block):
        return
    if (block.get("build") or {}).get("state") == "shipped":
        git.fetch_remote_branch(ws.path, into)      # it may have been rewritten since the last fetch
    for i, sha in spare(block):
        branch = branch_of(doc_id, i)
        if git.remote_tip(ws.path, branch) == sha:
            git.delete_remote_branch(ws.path, branch, sha)
        _tidied.add((doc_id, i, sha))
        with db.tx() as c:
            c.execute("UPDATE plan_task_work SET pushed=NULL WHERE plan_id=? AND worker_id=? AND pushed=?",
                      (plan_id, i, sha))
