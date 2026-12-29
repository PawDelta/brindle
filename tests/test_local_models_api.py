"""brindle.native.local_models: what the desktop app's local model routes call."""

import hashlib
import io
import json
import os
import sys
import urllib.error
from types import SimpleNamespace

import pytest

from brindle import airgap, cascade, config, local_setup, model_availability, profiles, worker_models
from brindle.native import client, local_models, manage, runner, runtime, serve
from brindle.pro import team_policy
from brindle.service.errors import ServiceError

SERVER = "http://127.0.0.1:8080"


def refused(call, *args, **kw) -> str:
    with pytest.raises(ServiceError) as caught:
        call(*args, **kw)
    return caught.value.code


@pytest.fixture
def machine(monkeypatch):
    """A Mac the preferred model fits, with no setup or removal under way."""
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_models, "_job", None)
    monkeypatch.setattr(local_models, "_removal", None)


@pytest.fixture
def asked(monkeypatch):
    """Discovery against fake servers: Ollama, and one at any other port but LM Studio's."""
    requests = []

    def get(url, headers, timeout):
        requests.append((url, headers))
        if ":1234/" in url:
            raise OSError("connection refused")
        if url.endswith("/api/tags"):
            return {"models": [{"name": "qwen3-coder:30b"}]}
        return {"data": [{"id": "b"}, {"id": "a"}]}

    monkeypatch.setattr(local_models, "_CHECKER", model_availability.ModelAvailabilityChecker(
        discover=lambda request, wait: model_availability._native_catalog(request, wait, get=get), ttl=0))
    return requests


# -- a server the person runs ------------------------------------------------------


def test_finds_servers_and_sends_no_key(asked, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    found = {server.name: server for server in local_models.find_servers()}
    assert found["Ollama"].models == ("qwen3-coder:30b",) and found["llama.cpp"].models == ("a", "b")
    assert found["LM Studio"].models == () and found["LM Studio"].problem
    assert local_models.check_server("localhost:9000/").base_url == "http://localhost:9000/v1"
    assert len(asked) == 4 and "secret" not in str(asked)


@pytest.mark.parametrize("url, code", [
    ("http://me:secret@127.0.0.1:8080", "invalid_url"),
    ("http://192.168.1.5:8080", "insecure_server"),
    ("https://models.example.com", "confirm_server"),
    ("http://localhost:11535", "managed_server"),
])
def test_refuses_a_server_before_asking_it(asked, url, code):
    for call in (local_models.check_server, lambda u: local_models.try_tool_call(u, "a"),
                 lambda u: local_models.save_model(u, "a", ["light"])):
        assert refused(call, url) == code
    assert not asked and not local_models.saved_models()


def test_another_machine_needs_a_yes_and_no_air_gap(asked, monkeypatch):
    url = "https://models.example.com"
    assert local_models.check_server(url, confirmed=True).models == ("a", "b")

    def guard(*args):
        raise airgap.AirGapError("air-gapped")

    monkeypatch.setattr(airgap, "guard", guard)
    assert refused(local_models.check_server, url, confirmed=True) == "airgap"
    assert len(asked) == 1


def _reply(**message):
    return json.dumps({"choices": [{"message": {"role": "assistant", **message}, "finish_reason": "stop"}]}).encode()


def _call(arguments):
    return _reply(tool_calls=[{"id": "1", "function": {"name": "add_numbers", "arguments": json.dumps(arguments)}}])


@pytest.mark.parametrize("answer, code", [
    (_call({"a": 2, "b": "3"}), ""),
    pytest.param(_reply(content="5"), "no_tool_call",
                 marks=pytest.mark.variant("a model that answers in text must not pass as able to do tasks")),
    (401, "key_required"),
    (500, "failed"),
    (b"[]", "failed"),
], ids=["call", "text", "key", "error", "not a model server"])
def test_tool_call(monkeypatch, answer, code):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setattr(client.Client, "_ollama_kind", lambda self: False)
    sent = []

    def open_url(request, **kw):
        sent.append(request)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "no", {}, io.BytesIO(b"private detail"))
        return io.BytesIO(answer)

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    result = local_models.try_tool_call(SERVER, "a")
    assert (result.ok, result.code) == (not code, code)
    request, = sent
    assert not request.has_header("Authorization") and "private" not in result.reason


# -- saving it ---------------------------------------------------------------------


def _order(repo, size):
    return cascade.workers(config.load_repo_config(repo), str(repo), size, availability=lambda name: None).order


def test_save_routes_the_chosen_sizes_and_undo_restores(repo):
    before = {"heavy": {"always": "dev.claude-opus"}}
    config.set_user("routing_rules", before)
    usual = _order(repo, "light")
    saved = local_models.save_model(SERVER, "qwen/coder:7b", ["light", "medium"], repo_root=str(repo))
    profile = profiles.load_profile(saved.profile, str(repo))
    assert (profile.provider, profile.model, profile.base_url) == ("native", "qwen/coder:7b", f"{SERVER}/v1")
    assert not profile.api_key_env and _order(repo, "light")[0] == _order(repo, "medium")[0] == saved.profile
    # Another model takes a size over; saving again with fewer sizes lets go of the rest.
    other = local_models.save_model(SERVER, "other", ["medium"])
    again = local_models.save_model(SERVER, "qwen/coder:7b", ["light"])
    assert {m.profile: m.sizes for m in local_models.saved_models()} == {
        saved.profile: ("light",), other.profile: ("medium",)} and again.sizes == ("light",)
    for name in (saved.profile, other.profile):
        local_models.forget_model(name, str(repo))
    assert config.user_settings()["routing_rules"] == before and not local_models.saved_models()
    assert _order(repo, "light") == usual


@pytest.mark.parametrize("key, value", [
    ("routing_rules", {"light": {"always": "developer"}}),
    pytest.param("routing_light", runtime.PICK_ID, marks=pytest.mark.variant(
        "the managed runtime's pick would still read as on while its tasks went elsewhere")),
    pytest.param("routing", {"Light": ["developer"]}, marks=pytest.mark.variant(
        "the tier-list key, with a capitalised size, must count as routed too")),
])
def test_save_refuses_a_size_the_person_already_routed(repo, key, value):
    config.set_user(key, value)
    before, usual = config.user_settings(), _order(repo, "light")
    assert refused(local_models.save_model, SERVER, "a", ["light"]) == "already_routed"
    assert not local_models.saved_models()      # the profile made for it is gone again
    assert config.user_settings() == before and _order(repo, "light") == usual
    assert local_models.save_model(SERVER, "a", ["medium"]).sizes == ("medium",)


def test_undo_leaves_the_persons_own_choices_alone(repo, monkeypatch):
    name = local_models.save_model(SERVER, "a", ["medium"]).profile
    config.set_user("agent_models", {"qa": {"heavy": [name]}})
    assert refused(local_models.forget_model, name, str(repo)) == "still_routed"
    config.set_user("agent_models", {})
    rules = {"medium": {"always": name}}
    path = config.user_profiles_dir() / f"{name}.md"

    def unlogged(*args):
        raise OSError("governance log unavailable")

    with monkeypatch.context() as broken:       # refused last of all: the routing comes back
        broken.setattr("brindle.agents._record_change", unlogged)
        assert refused(local_models.forget_model, name, str(repo)) == "conflict"
    assert config.user_settings()["routing_rules"] == rules and path.exists()
    child = path.with_name("mine.md")
    child.write_text(f"---\nname: mine\nextends: {name}\n---\n", encoding="utf-8")
    assert refused(local_models.forget_model, name, str(repo)) == "extended"
    child.unlink()
    edited = path.read_text(encoding="utf-8") + "My own instructions\n"
    path.write_text(edited, encoding="utf-8")
    assert refused(local_models.forget_model, name, str(repo)) == "not_saved_here"
    assert refused(local_models.save_model, SERVER, "a", ["light"]) == "profile_exists"
    assert path.read_text(encoding="utf-8") == edited and config.user_settings()["routing_rules"] == rules


@pytest.mark.variant("a race: the settings file is replaced while undo works out its change to it")
def test_undo_keeps_a_rule_saved_meanwhile(repo, monkeypatch):
    name = local_models.save_model(SERVER, "a", ["light", "medium"]).profile
    edited = {"light": {"always": name}, "medium": {"always": "developer"}}
    update_user, edits = config.update_user, [edited]

    def raced(key, change):
        def then_edited(now):
            value = change(now)
            if edits:       # a writer that went ahead without the lock: brindle works its change out again
                config.user_config_path().write_text(json.dumps({"routing_rules": edits.pop()}), encoding="utf-8")
            return value

        return update_user(key, then_edited)

    monkeypatch.setattr(config, "update_user", raced)
    local_models.forget_model(name, str(repo))
    assert not edits and config.user_settings()["routing_rules"] == {"medium": {"always": "developer"}}


@pytest.mark.variant("a later change to the profile's template must not make saved ones count as edited")
def test_a_model_saved_by_an_older_brindle_can_still_be_undone(repo, monkeypatch):
    with monkeypatch.context() as older:
        older.setattr(local_models, "_DESCRIPTION", "What an older version wrote")
        name = local_models.save_model(SERVER, "a", ["light"]).profile
    assert [m.profile for m in local_models.saved_models()] == [name]
    local_models.forget_model(name, str(repo))
    assert not local_models.saved_models()


@pytest.mark.parametrize("model, policy, code", [
    ("a\nprovider: claude", team_policy.Access(), "invalid_model"),
    ("a", team_policy.Access(org_id="org", allowed_providers=["claude"]), "policy"),
])
def test_save_refuses_an_unsafe_name_and_the_orgs_policy(repo, monkeypatch, model, policy, code):
    monkeypatch.setattr(team_policy, "access", lambda root: policy)
    assert refused(local_models.save_model, SERVER, model, ["light"], repo_root=str(repo)) == code
    assert not local_models.saved_models() and "routing_rules" not in config.user_settings()


# -- brindle's own runtime ---------------------------------------------------------


def test_setup_runs_once_in_the_background_and_reports_bytes(repo, machine, monkeypatch):
    config.set_repo(repo, "local_runtime_model_path", str(repo / "theirs.gguf"))
    config.set_repo(repo, "local_runtime_extra", {"host": 1})
    offer = local_models.runtime_status(str(repo)).offer
    assert offer.model == runtime.PREFERRED_MODEL and not offer.custom and offer.size
    monkeypatch.setattr("brindle.native.runner.llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)

    def engine(say, progress):
        progress(runtime.Progress("download", "engine", 5, 10))
        raise OSError("disk full")

    monkeypatch.setattr(runtime, "ensure_engine", engine)
    queued, seen = [], []

    def start(offer_id=offer.id):
        return local_models.start_setup(str(repo), offer_id, on_change=seen.append, background=queued.append)

    assert refused(start, "another selection") == "changed"
    job = start()
    assert start() is job and len(queued) == 1
    assert refused(local_models.plan_removal) == "busy"
    queued.pop()()
    assert [(j.phase, j.file, j.received, j.total) for j in seen[:2]] == [
        ("prepare", None, 0, None), ("download", "engine", 5, 10)]
    ended = local_models.setup_job()
    assert (ended.id, ended.state, ended.code) == (job.id, "failed", "engine") and ended == seen[-1]

    # Try again: a new job. The person edits their settings before it gets to run.
    assert start().id != job.id
    config.set_user("local_runtime_extra", {"threads": 3})
    queued.pop()()
    assert local_models.setup_job().code == "changed"
    monkeypatch.setattr(local_setup, "setup_runtime", lambda root, **kw: local_setup._ready("m"))
    start(local_models.runtime_status(str(repo)).offer.id)
    queued.pop()()
    assert local_models.setup_job().state == "done" and "routing_light" not in config.user_settings()


def _small(monkeypatch):
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 4)


def _policy(monkeypatch):
    monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access(error="can't read the policy"))


@pytest.mark.parametrize("change, code", [
    pytest.param(_small, "no_model", marks=pytest.mark.variant(
        "nothing fits, so there is no automatic choice either; cleanup must still work")),
    (_policy, "policy"),
    (lambda monkeypatch: config.set_user("local_runtime", False), "disabled"),
    pytest.param(lambda monkeypatch: config.set_user("local_runtime_extra", {"host": 1}), "settings",
                 marks=pytest.mark.variant("a flag edited in by hand must stop setup and routing, not only a save")),
])
def test_refusals_come_before_setup_and_routing_and_leave_cleanup(repo, machine, monkeypatch, change, code):
    offer = local_models.runtime_status(str(repo)).offer
    config.set_user("routing_light", runtime.PICK_ID)
    config.set_repo(repo, "routing", {"light": ["developer"]})
    change(monkeypatch)
    status = local_models.runtime_status(str(repo))
    assert status.offer is None and status.refusal[0] == code
    assert status.routing["light"] == local_models.SizeRouting(True, False, True) and status.size == 0
    assert refused(local_models.start_setup, str(repo), offer.id, background=pytest.fail) == code
    if code != "settings":      # a server's flags don't matter to a download
        assert refused(local_models.start_download, str(repo), runtime.PREFERRED_MODEL, background=pytest.fail) == code
    assert refused(local_models.turn_on_routing, str(repo), offer.id) == code
    local_models.turn_off_routing()
    assert not local_models.runtime_status(str(repo)).routing["light"].routed


def test_unreadable_settings_are_unknown_not_off(repo, machine):
    name = local_models.save_model(SERVER, "saved", []).profile
    config.set_repo(repo, "routing", {"light": ["developer"]})
    for path in (config.user_config_path(), config.scope_paths(repo)["local"]):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{", encoding="utf-8")
    status = local_models.runtime_status(str(repo))
    # The shared file alone settles that the repo routes Light itself.
    assert status.routing["light"] == local_models.SizeRouting(None, None, True)
    assert status.refusal[0] == "settings" and status.overrides is None
    assert {m.assigned for m in local_models.runtime_models()} == {None}
    assert refused(local_models.save_runtime_settings, {"parallel": 2}) == "settings"
    assert refused(local_models.save_model, SERVER, "a", ["light"]) == "settings"
    assert refused(local_models.turn_off_routing) == "settings"
    assert refused(local_models.forget_model, name, str(repo)) == "settings"
    assert [path.stem for path in config.user_profiles_dir().glob("*.md")] == [name]


def test_routing_is_saved_only_for_what_was_confirmed(repo, machine, monkeypatch):
    offer = local_models.runtime_status(str(repo)).offer
    monkeypatch.setattr(worker_models, "ready", lambda m, signed_in: False)
    assert refused(local_models.turn_on_routing, str(repo), offer.id) == "not_ready"

    def edited_meanwhile(m, signed_in):
        config.set_user("local_runtime_extra", {"threads": 3})
        return True

    monkeypatch.setattr(worker_models, "ready", edited_meanwhile)
    assert refused(local_models.turn_on_routing, str(repo), offer.id) == "changed"
    assert "routing_light" not in config.user_settings()
    offer = local_models.runtime_status(str(repo)).offer
    monkeypatch.setattr(worker_models, "ready", lambda m, signed_in: True)
    local_models.turn_on_routing(str(repo), offer.id)
    assert config.load_repo_config(repo).routing["light"] == [runtime.DEVELOPER_PROFILE]
    # The person's own Light choice is neither replaced nor cleared.
    config.set_user("routing_light", "claude-haiku")
    assert refused(local_models.turn_on_routing, str(repo), offer.id) == "already_routed"
    local_models.turn_off_routing()
    assert config.user_settings()["routing_light"] == "claude-haiku"


def test_a_chosen_model_is_downloaded_set_up_and_routed(repo, machine, monkeypatch):
    root, small, queued, started = str(repo), runtime.SMALL_MODEL, [], []
    fetched = []
    monkeypatch.setattr(runtime, "ensure_model", lambda model, say, progress: fetched.append(model))

    def download(model=small):
        return local_models.start_download(root, model, background=queued.append)

    job = download()
    assert download() is job and (job.kind, job.model) == ("download", small)
    offer = local_models.runtime_status(root, small).offer
    assert offer.model == small != local_models.runtime_status(root).offer.model
    assert refused(download, "qwen4-35b") == "busy"
    assert refused(local_models.start_setup, root, offer.id, model=small, background=queued.append) == "busy"
    queued.pop()()
    assert local_models.setup_job().state == "done" and fetched == [small]

    monkeypatch.setattr("brindle.native.runner.llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "ensure_engine", lambda say, progress: None)
    monkeypatch.setattr(serve, "start_llama", lambda server, **kw: started.extend(server.models))
    monkeypatch.setattr(serve, "wait_reachable", lambda *args, **kw: True)
    local_models.start_setup(root, offer.id, model=small, background=queued.append)
    queued.pop()()
    assert local_models.setup_job().state == "done" and started == [small]

    monkeypatch.setattr(worker_models, "ready", lambda m, signed_in: True)
    config.set_user("routing_light", runtime.PICK_ID)
    assert refused(local_models.turn_on_routing, root, offer.id, model=small, size="medium") == "size_not_offered"
    local_models.turn_on_routing(root, offer.id, model=small)
    assert {m.name for m in local_models.runtime_models() if m.assigned} == {small}
    large = runtime.LARGE_MODEL
    large_offer = local_models.runtime_status(root, large).offer
    local_models.turn_on_routing(root, large_offer.id, model=large, size="medium")
    routing = config.load_repo_config(repo).routing
    assert (routing["light"], routing["medium"]) == ([f"dev.{small}"], [f"dev.{large}"])
    assert {f"dev.{small}", f"dev.{large}"} <= runtime.active_profiles(root)
    local_models.turn_off_routing("medium")
    assert {m.name for m in local_models.runtime_models() if m.assigned} == {small}
    assert f"dev.{large}" not in config.load_repo_config(repo).routing["medium"]
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 16)
    assert {m.name for m in local_models.runtime_models() if m.fits} == {small}
    assert refused(download, runtime.PREFERRED_MODEL) == "no_model"
    assert refused(download, "../elsewhere") == refused(local_models.plan_removal, "../elsewhere") == "unknown_model"


def test_runtime_settings_are_the_persons_own_and_saved_together(repo, machine):
    weights = repo / "mine.gguf"
    weights.write_bytes(b"weights")
    good = {"model_path": str(weights), "context_tokens": 8192, "parallel": 2, "extra": {"threads": 3}}
    saved = local_models.save_runtime_settings(good)
    assert {field: getattr(saved, field) for field in good} == good and saved.problem is None
    assert sys.platform == "win32" or not runtime._root().stat().st_mode & 0o077    # made before any install
    custom = local_models.runtime_status(str(repo)).offer
    assert custom.custom and custom.model == runtime.CUSTOM_MODEL
    assert {m.name for m in local_models.runtime_models()} == {*runtime.MODELS, custom.model}
    assert not local_models.runtime_status(str(repo), runtime.SMALL_MODEL).offer.custom
    assert refused(local_models.start_download, str(repo), custom.model) == "unknown_model"
    config.set_repo(repo, "local_runtime", True)
    custom_review = f"review.{custom.model}"
    assert custom_review in runtime.active_profiles(str(repo))
    config.set_user("routing_light", runtime.PICK_ID)
    config.set_repo(repo, "review_profile", custom_review)
    assert custom_review in runtime.active_profiles(str(repo))
    review = runner.endpoint_for(profiles.load_profile(custom_review, str(repo)))
    assert (review.model, review.base_url) == (custom.model, serve.llama_base_url(custom.model))
    before = config.user_settings()
    for bad in ({"extra": {"host": 1}}, {"lora_path": str(repo / "missing.gguf")}, {"parallel": True}):
        assert refused(local_models.save_runtime_settings, {"context_tokens": 4096, **bad}) == "invalid_settings"
    assert refused(local_models.save_runtime_settings, {"api-key-file": "x"}) == "invalid"
    assert config.user_settings() == before
    # A repo sets sizes for servers started from it, and status says so; its files and flags count for nothing.
    config.set_repo(repo, "local_runtime_context_tokens", 1000)
    config.set_repo(repo, "local_runtime_extra", {"threads": 9})
    config.set_local(repo, "local_runtime_context_tokens", 2000)
    assert local_models.runtime_status(str(repo)).overrides == {"context_tokens": 2000}
    assert local_models.runtime_settings() == saved
    weights.unlink()
    assert local_models.runtime_settings().problem
    assert local_models.save_runtime_settings({"model_path": None}).problem is None


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_one_model_is_deleted_while_a_server_runs_on_another(machine, monkeypatch):
    paths = {}
    for name in ("used", "spare"):
        payload = name.encode()
        shard = runtime.ModelFile(f"{name}.gguf", hashlib.sha256(payload).hexdigest(), len(payload))
        paths[name] = runtime.ModelSpec(name, "test/model", "revision", (shard,), 1)
    monkeypatch.setattr(runtime, "MODELS", dict(paths))
    for name, spec in paths.items():
        paths[name] = path = runtime._model_dir(spec) / spec.files[0].name
        path.parent.mkdir(parents=True)
        path.write_bytes(name.encode())
    serve._save_started({serve.llama_base_url().removesuffix("/v1"): (os.getpid(), "born")})
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    monkeypatch.setattr("brindle.check_share.process_memory", lambda: {os.getpid(): (1, 1, 5000)})
    command = f"/x/llama-server --port 11535 --model {paths['used']} --alias used"
    monkeypatch.setattr(serve, "_command_line", lambda pid: command)
    assert local_models.runtime_status().memory == 5000
    assert {m.name: (m.installed, m.on_disk, m.in_use) for m in local_models.runtime_models()} == {
        "used": (True, 4, True), "spare": (True, 5, False)}
    assert refused(local_models.plan_removal, "used") == refused(local_models.plan_removal) == "running"
    plan = local_models.plan_removal("spare")
    seen, command = command, ""     # what the server runs on can no longer be told
    assert refused(local_models.remove_downloads, plan.id) == "running"
    assert {m.in_use for m in local_models.runtime_models()} == {None}
    command = seen
    local_models.remove_downloads(local_models.plan_removal("spare").id)
    assert paths["used"].exists() and not paths["spare"].exists()


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_removal_deletes_only_the_confirmed_files(machine, monkeypatch):
    payload = b"pinned model"
    shard = runtime.ModelFile("model.gguf", hashlib.sha256(payload).hexdigest(), len(payload))
    spec = runtime.ModelSpec("test-model", "test/model", "revision", (shard,), 1)
    monkeypatch.setattr(runtime, "MODELS", {spec.name: spec})
    path = runtime._model_dir(spec) / shard.name
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    monkeypatch.setattr(runtime, "supported", lambda: False)    # cleanup needs no offer
    status = local_models.runtime_status()
    assert status.removable and status.refusal[0] == "unsupported"

    plan = local_models.plan_removal()
    assert (plan.size, plan.files) == (len(payload), 1)
    path.with_name(f"{path.name}.{shard.sha256}.part").write_bytes(b"a download that started since")
    assert refused(local_models.remove_downloads, plan.id) == "changed" and path.exists()

    # Choosing the file as their own once removal has checked for that: one of the two gives way.
    removable, saves = manage._removable, []

    def chosen_after_the_check(files):
        found = removable(files)
        saves.append(refused(local_models.save_runtime_settings, {"model_path": str(path)}))
        return found

    plan = local_models.plan_removal()
    with monkeypatch.context() as racing:
        racing.setattr(manage, "_removable", chosen_after_the_check)
        local_models.remove_downloads(plan.id)
    assert saves == ["busy"] and not path.exists() and local_models.runtime_settings().model_path is None

    path.write_bytes(payload)
    old, plan = local_models.plan_removal(), local_models.plan_removal()
    assert refused(local_models.remove_downloads, old.id) == "changed"
    host = serve.llama_base_url().removesuffix("/v1")
    serve._save_started({host: (os.getpid(), "born")})
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    assert refused(local_models.remove_downloads, plan.id) == "running" and path.exists()
    serve._save_started({})
    local_models.remove_downloads(local_models.plan_removal().id)
    assert not path.exists() and not local_models.runtime_status().removable
