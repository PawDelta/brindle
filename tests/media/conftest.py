import pytest

from brindle import debuglog


@pytest.fixture(autouse=True)
def media_staff(monkeypatch):
    def set_staff(answer):
        monkeypatch.setattr(debuglog, "staff", lambda refresh=False: answer)
        monkeypatch.setattr(debuglog, "cached_staff", lambda: answer)

    set_staff(True)
    return set_staff
