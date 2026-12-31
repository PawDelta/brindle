"""The app's local model routes: thin calls into brindle.native.local_models.

The guard keeps agents out, as on any person's route. Only the person's own
settings choose a server, model file or flag (local_models reads no repo
config for them); ``repo`` is taken to judge the org's policy there and to say
what that repo overrides.

The tool-call test and the removal plan can outlast a request, so they answer
202 with a job id (``job.done`` carries the result, ``job.failed`` the
refusal code). A setup, download or identify answers with its ``LocalSetupJobDTO`` and
publishes ``local_models.job`` events (payload ``job``) as it goes."""

from __future__ import annotations

import dataclasses
from typing import Any

from starlette.routing import Route

from brindle import bus, disk, git
from brindle.daemon.routes_actions import _endpoint, _get, start_job
from brindle.db import DB
from brindle.native import local_models
from brindle.pro import team_policy
from brindle.service import dto
from brindle.service.errors import ServiceError


def _out(model: type, value: Any) -> dict[str, Any]:
    return model.model_validate(dataclasses.asdict(value)).to_json()


def _each(model: type, values: list) -> list[dict[str, Any]]:
    return [_out(model, value) for value in values]


def _repo(given: dict) -> str | None:
    repo = _get(given, "repo")
    return git.main_repo_root(repo) if repo else None


def _text(body: dict, key: str) -> str:
    return _get(body, key, required=True)


def _confirmed(body: dict) -> bool:
    return _get(body, "confirmed", bool, default=False)


def _publish(job: local_models.SetupJob) -> None:
    db = DB()       # the job's own thread
    try:
        bus.publish(db, "local_models.job", job=_out(dto.LocalSetupJobDTO, job))
    finally:
        db.conn.close()


# -- servers the person runs -------------------------------------------------------


def find_servers(db: DB, params: dict, body: dict) -> Any:
    return {"servers": _each(dto.LocalServerDTO, local_models.find_servers(_repo(params)))}


def check_server(db: DB, params: dict, body: dict) -> Any:
    return _out(dto.LocalServerDTO, local_models.check_server(
        _text(body, "url"), confirmed=_confirmed(body), repo_root=_repo(body)))


def tool_test(db: DB, params: dict, body: dict) -> Any:
    url, model, confirmed = _text(body, "url"), _text(body, "model"), _confirmed(body)
    root = _repo(body)
    return start_job("local_models.tool_test", lambda db, job: _out(
        dto.LocalToolTestDTO, local_models.try_tool_call(url, model, confirmed=confirmed, repo_root=root)))


def saved_servers(db: DB, params: dict, body: dict) -> Any:
    access = team_policy.access(_repo(params))
    return {"servers": _each(dto.LocalServerDTO, [
        local_models.offered_server(server, access) for server in local_models.saved_servers()])}


def save_server(db: DB, params: dict, body: dict) -> Any:
    return _out(dto.LocalServerDTO, local_models.save_server(
        _text(body, "url"), confirmed=_confirmed(body), repo_root=_repo(body)))


def forget_server(db: DB, params: dict, body: dict) -> Any:
    local_models.forget_server(_text(body, "base_url"))
    return {"removed": True}


# -- saved models ------------------------------------------------------------------


def saved_models(db: DB, params: dict, body: dict) -> Any:
    return {"models": _each(dto.LocalSavedModelDTO, local_models.saved_models(_repo(params)))}


def save_model(db: DB, params: dict, body: dict) -> Any:
    sizes = _get(body, "sizes", list, required=True)
    if not all(isinstance(size, str) for size in sizes):
        raise ServiceError("invalid", "sizes has the wrong type")
    expected = _get(body, "expected", list)     # entries of GET /saved, as the window had them
    if expected is not None:
        expected = [local_models.SavedModel(**dto.LocalSavedModelDTO.model_validate(each).model_dump())
                    for each in expected]
    return _out(dto.LocalSavedModelDTO, local_models.save_model(
        _text(body, "url"), _text(body, "model"), sizes, repo_root=_repo(body), confirmed=_confirmed(body),
        context_tokens=_get(body, "context_tokens", int), expected=expected))


def forget_model(db: DB, params: dict, body: dict) -> Any:
    expected = _get(body, "expected", dict)     # its entry of GET /saved, as the window had it
    if expected is not None:
        expected = local_models.SavedModel(**dto.LocalSavedModelDTO.model_validate(expected).model_dump())
    local_models.forget_model(params["profile"], _repo(params), repos=disk._repos(db, None), expected=expected)
    return {"removed": True}


# -- brindle's own runtime ---------------------------------------------------------


def runtime_status(db: DB, params: dict, body: dict) -> Any:
    status = local_models.runtime_status(_repo(params), _get(params, "model") or None)
    refusal = status.refusal and dict(zip(("code", "reason"), status.refusal))
    return _out(dto.LocalRuntimeStatusDTO, dataclasses.replace(status, refusal=refusal))


def runtime_models(db: DB, params: dict, body: dict) -> Any:
    return {"models": _each(dto.LocalRuntimeModelDTO, local_models.runtime_models(db, _repo(params)))}


def runtime_settings(db: DB, params: dict, body: dict) -> Any:
    # Validate the selected repo parameter when supplied. This read returns
    # personal values; runtime_status reports project overrides separately.
    _get(params, "repo")
    return _out(dto.LocalRuntimeSettingsDTO, local_models.runtime_settings())


def save_runtime_settings(db: DB, params: dict, body: dict) -> Any:
    changes = _get(body, "changes", dict, required=True)
    return _out(dto.LocalRuntimeSettingsDTO, local_models.save_runtime_settings(changes, _get(body, "expected", dict)))


def stop_model(db: DB, params: dict, body: dict) -> Any:
    return {"stopped": local_models.stop_model(db, params["model"])}


def setup_job(db: DB, params: dict, body: dict) -> Any:
    job = local_models.setup_job()
    return {"job": job and _out(dto.LocalSetupJobDTO, job)}


def start_setup(db: DB, params: dict, body: dict) -> Any:
    return _out(dto.LocalSetupJobDTO, local_models.start_setup(
        _repo(body), _text(body, "offer_id"), model=_get(body, "model"), on_change=_publish))


def start_download(db: DB, params: dict, body: dict) -> Any:
    return _out(dto.LocalSetupJobDTO, local_models.start_download(
        _repo(body), _text(body, "model"), on_change=_publish))


def start_identify(db: DB, params: dict, body: dict) -> Any:
    return _out(dto.LocalSetupJobDTO, local_models.start_identify(on_change=_publish))


def cancel_job(db: DB, params: dict, body: dict) -> Any:
    return _out(dto.LocalSetupJobDTO, local_models.cancel_job(params["id"]))


def turn_on_routing(db: DB, params: dict, body: dict) -> Any:
    seen = {"expected": _get(body, "expected")} if "expected" in body else {}   # null: it was nobody's
    local_models.turn_on_routing(_repo(body), _text(body, "offer_id"), model=_get(body, "model"),
                                 size=_get(body, "size", default="light"), **seen)
    return {"saved": True}


def turn_off_routing(db: DB, params: dict, body: dict) -> Any:
    local_models.turn_off_routing(_get(body, "size", default="light"), model=_get(body, "model"))
    return {"saved": True}


def plan_removal(db: DB, params: dict, body: dict) -> Any:
    model = _get(body, "model")
    return start_job("local_models.removal_plan", lambda db, job: _out(
        dto.LocalRemovalPlanDTO, local_models.plan_removal(model)))


def remove_downloads(db: DB, params: dict, body: dict) -> Any:
    local_models.remove_downloads(_text(body, "plan_id"))
    return {"removed": True}


_BASE = "/v1/local-models"


def _route(method: str, path: str, fn) -> Route:
    return Route(_BASE + path, _endpoint(fn), methods=[method])


ROUTES = [
    _route("GET", "/servers", find_servers),
    _route("POST", "/servers/check", check_server),
    _route("POST", "/servers/tool-test", tool_test),
    _route("GET", "/saved-servers", saved_servers),
    _route("POST", "/saved-servers", save_server),
    _route("DELETE", "/saved-servers", forget_server),
    _route("GET", "/saved", saved_models),
    _route("POST", "/saved", save_model),
    _route("DELETE", "/saved/{profile}", forget_model),
    _route("GET", "/runtime", runtime_status),
    _route("GET", "/runtime/models", runtime_models),
    _route("POST", "/runtime/models/{model}/stop", stop_model),
    _route("GET", "/runtime/settings", runtime_settings),
    _route("PUT", "/runtime/settings", save_runtime_settings),
    _route("GET", "/runtime/job", setup_job),
    _route("POST", "/runtime/job/{id}/cancel", cancel_job),
    _route("POST", "/runtime/setup", start_setup),
    _route("POST", "/runtime/download", start_download),
    _route("POST", "/runtime/identify", start_identify),
    _route("PUT", "/runtime/routing", turn_on_routing),
    _route("DELETE", "/runtime/routing", turn_off_routing),
    _route("POST", "/runtime/removal-plan", plan_removal),
    _route("POST", "/runtime/remove", remove_downloads),
]
