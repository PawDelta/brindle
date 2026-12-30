"""The planning draft a test's proposal fills: propose_plan needs its id while one waits."""
from brindle import plans


def waiting_draft(db, root_id=None):
    """The one draft waiting (in session ``root_id``), or None when there is none to name."""
    rows = db.conn.execute("SELECT id FROM plans WHERE state=? AND root_id=COALESCE(?,root_id)",
                           (plans.WRITING, root_id)).fetchall()
    return rows[0]["id"] if len(rows) == 1 else None
