"""Configuring native workers: profile fields and env lines, the built-in
local profiles, and what `brindle doctor` says about their endpoints."""

import io
import urllib.error

from brindle import doctor


def test_doctor_checks_each_native_endpoint_once(repo, monkeypatch):
    model_list = "http://127.0.0.1:8000/v1/models"
    requested = []

    def open_models(request, **kwargs):
        requested.append(request.full_url)
        if request.full_url == model_list:
            return io.BytesIO(b'{"data":[{"id":"tiny"}]}')
        raise urllib.error.URLError("refused")

    monkeypatch.setattr("urllib.request.urlopen", open_models)
    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True)
    common = "provider: native\nbase_url: http://127.0.0.1:8000/v1\nmodel: tiny\n"
    (d / "one.md").write_text(f"---\nname: one\n{common}---\nhi\n")
    (d / "two.md").write_text(f"---\nname: two\n{common}---\nhi\n")
    (d / "bare.md").write_text("---\nname: bare\nprovider: native\n---\nhi\n")
    checks = {c.name: c for c in doctor.native_checks(str(repo))}
    assert requested.count(model_list) == 1
    assert checks["model tiny"].level == doctor.OK and "one, two" in checks["model tiny"].detail
    assert checks["profile bare"].level == doctor.FAIL and "no base_url" in checks["profile bare"].detail
    local = checks["model qwen3-coder:30b"]
    assert local.level == doctor.WARN and "ollama pull qwen3-coder:30b" in local.detail
    assert "dev.qwen3-coder" in local.detail and "review.qwen3-coder" in local.detail
    # And they're part of the full report.
    monkeypatch.setattr("brindle.updates.notice", lambda **kw: "update-data")
    monkeypatch.setattr(doctor, "_tool", lambda *a, **k: doctor.Check(doctor.OK, a[0], "stub"))
    report = doctor.checks(str(repo))
    assert any(c.detail == "update-data" and c.level == doctor.OK for c in report)
    names = [c.name for c in report]
    assert "model tiny" in names and "profile bare" in names
