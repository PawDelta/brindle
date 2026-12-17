from brindle import bus, inbox_team
from brindle.daemon import lifecycle
from brindle.pro import review_queue
from brindle.service import inbox


def test_review_ready_notice_reaches_inbox_without_a_queue_entry(db, monkeypatch):
    class Library:
        requests = []
        items = []
        notice = {
            "item_key": "review:ad_7",
            "kind": "review_requested",
            "created_at": 1797379200,
            "read": False,
            "doc_id": "ad_7",
            "title": "Cloud workers",
            "rev": 3,
            "sender": {"sub": "u_author", "name": "Sam"},
        }

        def call(self, method, path, body=None, token=None):
            if (method, path) == ("GET", "/me/analysis-docs/review-requests"):
                return 200, {"requests": self.requests}
            if (method, path) == ("GET", "/me/inbox"):
                return 200, {"items": [dict(item) for item in self.items]}
            if (method, path) == ("POST", "/me/inbox/read"):
                self.notice["read"] = True
                return 200, {"read": body["item_keys"]}
            raise AssertionError((method, path))

    library = Library()
    inbox_team.clear()
    review_queue.clear()
    monkeypatch.setattr(review_queue, "account", lambda client=None, store=None: (library, "u_reviewer", "token"))
    monkeypatch.setattr(inbox, "_my_sub", lambda: "u_reviewer")

    def cards():
        return [i for i in inbox.items(db, None) if i.kind == "review_requested"]

    try:
        lifecycle._poll_review_queue()
        assert cards() == []
        since = db.conn.execute("SELECT MAX(id) FROM events").fetchone()[0]

        library.items = [library.notice]
        lifecycle._poll_review_queue()
        [card] = cards()
        assert (card.doc, card.item_key, card.read, card.inbox_group) == ("ad_7", "review:ad_7", False, "needs_you")
        assert card.from_person.sub == "u_author"
        assert bus.tail(db, since, kinds=(inbox_team.CHANGED,))

        library.requests = [{"doc_id": "ad_7", "title": "Cloud workers", "rev": 3,
                             "author": "u_author", "waiting_since": 1797379200,
                             "since": 1797379200, "asked_at": None,
                             "reviewer": {"required": True}, "policies": []}]
        lifecycle._poll_review_queue()
        assert [i.item_key for i in cards()] == ["review:ad_7"]

        inbox_team.mark_read(db, ["review:ad_7"])
        assert [i.read for i in cards()] == [True]
        library.requests = []
        lifecycle._poll_review_queue()
        assert cards() == []
    finally:
        inbox_team.clear()
        review_queue.clear()
