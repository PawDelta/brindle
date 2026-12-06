"""A new database's schema is made in one transaction, not one commit (and disk sync)
per statement: seconds on Windows, at the start of every test and of a first run."""

import pytest

from brindle import db as brindle_db


@pytest.mark.variant("the schema's statements each committing alone (and syncing the disk) cover the same lines "
                     "as one transaction: seconds per new database on Windows, which stalled tests")
def test_a_new_database_is_made_in_one_transaction(tmp_path, monkeypatch):
    made = []

    class Watched(brindle_db._Connection):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.set_trace_callback(lambda sql: made.append(self.in_transaction) if sql.lstrip().startswith(
                "CREATE TABLE") else None)

    monkeypatch.setattr(brindle_db, "_Connection", Watched)
    brindle_db.DB(str(tmp_path / "fresh.db"))
    assert len(made) > 1 and all(made)
