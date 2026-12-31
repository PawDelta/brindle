"""Org policy for brindle's local runtime, members' own model servers and hosted
API-key models: design/org-local-models.md.

The contract JSON owns the engine policy cases. Its website edits are examples
of changes made by the website."""
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from brindle.native import runtime
from brindle.pro import team_policy as tp

CONTRACT = json.loads((Path(__file__).resolve().parent.parent / "design" / "org-local-models.contract.json")
                      .read_text(encoding="utf-8"))


def org(policy: dict) -> tp.Access:
    def names(key):
        value = policy.get(key)
        return None if value is None else tuple(value)
    return tp.Access(org_id="org_1", allowed_providers=names("allowed_providers"),
                     allowed_models=names("allowed_models"), allowed_profiles=names("allowed_profiles"))


def rows(cases, id_of):
    return [pytest.param(*case, id=id_of(*case), marks=pytest.mark.variant(case[-1]["why"])) for case in cases]


@pytest.mark.parametrize("case", rows([(c,) for c in CONTRACT["classify"]], lambda c: f"{c['kind']}|{c['why']}"))
def test_contract_classify(case):
    assert tp.native_kind(case["api"], case["base_url"], case.get("managed_endpoint")) == case["kind"]


@pytest.mark.parametrize("policy,check", rows(
    [(p, c) for p in CONTRACT["policies"] for c in p["checks"]],
    lambda p, c: f"{p['name']}|{c['kind']}|{c['why']}"))
def test_contract(policy, check):
    allowed = org(policy).allows_native(check.get("profile"), check["kind"], check["model"], check.get("file_id"))
    assert allowed is check["allowed"]


@pytest.mark.parametrize("case", rows([(c,) for c in CONTRACT["older_engine"]["cases"]], lambda c: c["why"]))
def test_only_new_slugs_refuse_native_on_a_provider_only_check(case):
    # What an older engine does, and what every path that still asks refusal("native")
    # (without a kind) must keep doing: deny by default.
    assert org(case).allows("native") is case["native_allowed"]


# ── identifying the person's own GGUF ───────────────────────────────────────

@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_registered_gguf_is_named_by_its_digest_until_the_file_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(runtime, "_root", lambda: tmp_path / "runtime")
    directory = tmp_path / "weights"
    directory.mkdir()
    weights = directory / "mine.gguf"
    weights.write_bytes(b"GGUF one")
    folder = tmp_path / "models"
    folder.symlink_to(directory, target_is_directory=True)
    link = directory / "chosen.gguf"
    link.symlink_to(weights)
    assert runtime.model_file_id(weights) is None     # a policy check never hashes the whole file
    file_id = runtime.register_model_file(folder / link.name)
    assert file_id == "gguf-" + hashlib.sha256(b"GGUF one").hexdigest() == runtime.model_file_id(weights)
    assert runtime.model_file_id(folder / weights.name) == runtime.model_file_id(link) == file_id
    assert runtime.selection(runtime.CUSTOM_MODEL, {"local_runtime_model_path": str(link)}).file_id == file_id
    weights.write_bytes(b"GGUF, rewritten")           # another size: changed whatever the clock's granularity
    assert runtime.model_file_id(weights) is None

    with pytest.raises(ValueError):
        runtime.register_model_file(weights, lambda progress: weights.write_bytes(b"replacement"))
    assert runtime.model_file_id(weights) is None


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
@pytest.mark.parametrize("case", [
    pytest.param("forged", marks=pytest.mark.variant("a matching identity record can name different bytes")),
    pytest.param("identity-write-failed", marks=pytest.mark.variant(
        "a failed identity correction must revoke the cached approval before another launch")),
    pytest.param("shutdown-marker-write-failed", marks=pytest.mark.variant(
        "the verifier must stop the invalid server even if it cannot mark the server record first")),
    pytest.param("match", marks=pytest.mark.variant("correct bytes must pass the first and periodic checks")),
    pytest.param("catch-all", marks=pytest.mark.variant("the custom model grant takes precedence over a digest grant")),
    pytest.param("changed", marks=pytest.mark.variant("a changed fingerprint triggers a check before the deadline")),
    pytest.param("unreadable", marks=pytest.mark.variant("a missing file must lose its recorded identity")),
    pytest.param("replaced-server", marks=pytest.mark.variant("an old hash result cannot stop a newer launch")),
    pytest.param("tightened-client", marks=pytest.mark.variant("requests can reuse a server after a catch-all is removed")),
    pytest.param("tightened-reuse", marks=pytest.mark.variant("explicit setup can reuse a server after policy changes")),
    pytest.param("tightened-setup", marks=pytest.mark.variant("setup's already-serving path enrolls before any request")),
    pytest.param("tightened-setup-busy", marks=pytest.mark.variant("setup cannot succeed when enrollment is blocked")),
    pytest.param("tightened-setup-cancelled", marks=pytest.mark.variant("cancelling at launch leaves enrollment pending")),
    pytest.param("tightened-warmup", marks=pytest.mark.variant("policy can narrow while a new server loads")),
    pytest.param("busy-record", marks=pytest.mark.variant("a busy server lock must not discard a finished hash")),
    pytest.param("enrolled-busy", marks=pytest.mark.variant("an enrolled request can overlap a server record writer")),
    pytest.param("ownership-probe-error", marks=pytest.mark.variant("a failed enrollment ownership probe is a client error")),
])
def test_running_custom_model_digest_verification(case, tmp_path, monkeypatch):
    import io

    from brindle import agents, config, local_setup, procs, profiles
    from brindle.native import client, local_models, runner, serve

    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(runtime, "engine_path", lambda: tmp_path / "llama-server")
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    pid = 4242

    def start(*args, check, **kwargs):
        check()
        return SimpleNamespace(pid=pid)

    monkeypatch.setattr(serve.spawn, "start", start)
    monkeypatch.setattr(procs, "birth_of", lambda *args, **kwargs: "born")
    monkeypatch.setattr(procs, "alive", lambda pid: False)
    monkeypatch.setattr(serve, "_is_llama_server", lambda pid: True)
    stopped = []
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid) or True)

    model = runtime.CUSTOM_MODEL
    path = tmp_path / "mine.gguf"
    path.write_bytes(b"approved")
    config.set_user("local_runtime_model_path", str(path))
    granted = runtime.register_model_file(path)
    tightened = case.startswith("tightened-")
    allowed = (granted, model) if case == "catch-all" or tightened else (granted,)
    monkeypatch.setattr(tp, "access", lambda root: tp.Access(org_id="org_1", allowed_models=allowed))
    if case in ("forged", "identity-write-failed", "shutdown-marker-write-failed", "catch-all",
                "replaced-server") or tightened:
        path.write_bytes(b"different")
        record_path = runtime._root() / "custom-gguf.json"
        record = runtime._read_record(record_path)
        runtime._write_record(record_path, {**record, "fingerprint": runtime._fingerprint(path.stat())})
    host = serve.llama_base_url(model).removesuffix("/v1")
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: {host})
    server = serve.Server(host, models=[model])
    if case == "tightened-warmup":
        def finish_loading(*args, **kwargs):
            nonlocal allowed
            allowed = (granted,)
            return True

        monkeypatch.setattr(runtime, "ensure_engine", lambda *args, **kwargs: None)
        monkeypatch.setattr(serve, "wait_reachable", finish_loading)
        assert local_setup.setup_runtime(model=model)
    else:
        serve.start_llama(server, context_tokens=4096, parallel=1, repo_root=None)
    if (tightened and case != "tightened-warmup") or case in ("enrolled-busy", "ownership-probe-error"):
        setup = case.startswith("tightened-setup")
        if setup:
            def probe(*args):
                nonlocal allowed
                allowed = (granted,)
                return True, True

            monkeypatch.setattr(runner, "llama_status", probe)
        else:
            monkeypatch.setattr(runner, "llama_status", lambda *args: (True, True))
            allowed = (granted,)
        if case != "tightened-reuse" and not setup:
            profile = profiles.load_profile(f"dev.{model}")
            endpoint = runner.endpoint_for(profile)
            endpoint.file_id = agents._check_launch_model("", profile.provider, model, profile)
            monkeypatch.setattr(client, "_opener", lambda **kwargs: SimpleNamespace(
                open=lambda *args, **kwargs: io.BytesIO(b"{}")))
        if case == "tightened-client":
            # A server that predates verification still has its launch alias.
            records = serve._record_data(strict=True)
            del records[host]["digest_grant"]
            serve.private_file.write_text(serve.pids_path(), json.dumps(records))
            client.Client(endpoint)._post({})
        elif case == "tightened-reuse":
            assert serve.start_llama(server, context_tokens=4096, parallel=1, repo_root=None) is None
        elif setup:
            if case == "tightened-setup-busy":
                with serve.filelock.locked(serve._server_lock()):
                    result = local_setup.setup_runtime(model=model)
                assert not result and result.code == "launch"
            elif case == "tightened-setup-cancelled":
                class Cancelled(Exception):
                    pass

                def cancel(progress):
                    if progress.phase == "launch":
                        raise Cancelled

                with pytest.raises(Cancelled):
                    local_setup.setup_runtime(model=model, progress=cancel)
                assert not serve._record_data()[host]["digest_grant"]["required"]
            assert local_setup.setup_runtime(model=model)
        elif case == "enrolled-busy":
            with serve.filelock.locked(serve._server_lock()):
                assert client.Client(endpoint)._post({}) == {}
        else:
            from subprocess import SubprocessError

            def fail_probe(*args, **kwargs):
                raise SubprocessError

            with monkeypatch.context() as probe:
                # The earlier ownership check succeeded. The enrollment probe fails.
                probe.setattr(serve, "llama_owned", lambda base: True)
                probe.setattr(procs, "birth_of", fail_probe)
                with pytest.raises(client.ClientError):
                    client.Client(endpoint)._post({})
    if case == "unreadable":
        path.unlink()

    hashes = []
    hash_model_file = runtime.hash_model_file

    def observe_hash(weights):
        nonlocal pid
        result = hash_model_file(weights)
        hashes.append(weights)
        if case == "replaced-server":
            # End the old server and reuse the port while its digest result is pending.
            serve.pids_path().unlink()
            pid += 1
            serve.start_llama(server, context_tokens=4096, parallel=1, repo_root=None)
        return result

    monkeypatch.setattr(runtime, "hash_model_file", observe_hash)
    if case in ("identity-write-failed", "shutdown-marker-write-failed"):
        write_text = runtime.private_file.write_text

        def fail_identity_write(path, text):
            if path == record_path or (case == "shutdown-marker-write-failed" and path == serve.pids_path()):
                raise OSError("record could not be written")
            return write_text(path, text)

        monkeypatch.setattr(runtime.private_file, "write_text", fail_identity_write)
    now = 0.0
    watch = serve.ModelVerification(clock=lambda: now)
    if case == "busy-record":
        locked = serve.filelock.locked

        def busy(path, **kwargs):
            if path == serve._server_lock():
                raise BlockingIOError
            return locked(path, **kwargs)

        with monkeypatch.context() as contention:
            contention.setattr(serve.filelock, "locked", busy)
            with pytest.raises(BlockingIOError):
                watch.sweep()
    watch.sweep()
    if case == "changed":
        assert serve.started_servers() == {host: 4242}
        path.write_bytes(b"different")
        now += 5
        watch.sweep()
    if case == "match":
        assert serve.started_servers() == {host: 4242}
        now += 4 * 3600
        watch.sweep()
        assert hashes == [path, path]

    if case in ("identity-write-failed", "shutdown-marker-write-failed"):
        assert not serve.started_servers() and stopped == [4242]
        with pytest.raises(serve.LaunchDenied) as failure:
            serve.start_llama(server, context_tokens=4096, parallel=1, repo_root=None)
        assert failure.value.code == "policy"
    elif case in ("forged", "changed", "unreadable") or tightened:
        assert not serve.started_servers() and stopped == [4242]
        row = next(row for row in local_models.runtime_models() if row.name == model)
        assert row.refused
        expected = None if case == "unreadable" else "gguf-" + hashlib.sha256(b"different").hexdigest()
        assert row.file_id == expected
    else:
        assert not stopped and serve.started_servers() == {host: pid}
        if case == "catch-all":
            assert not hashes
        if case == "replaced-server":
            assert runtime.model_file_id(path) == granted
        if case == "busy-record":
            assert hashes == [path]


@pytest.mark.variant("a newly added key pick must not silently become a member's own server")
def test_key_provider_routes_obey_hosted_grants(repo, monkeypatch):
    from brindle import profiles, worker_models
    from brindle.native import runner

    hosted = org({"allowed_providers": [tp.HOSTED_API]})
    local = org({"allowed_providers": [tp.OWN_SERVER]})
    picks = [pick for pick in worker_models.CATALOG if pick.how == worker_models.KEY]
    assert picks
    for pick in picks:
        monkeypatch.setenv(pick.key_env, "test-key")
        worker_models.ensure_profile(pick)
        profile = profiles.launch_profile(profiles.load_sources(pick.profile, str(repo)), str(repo))
        endpoint = runner.endpoint_for(profile)
        kind = tp.native_kind(endpoint.api, endpoint.base_url)
        assert (
            hosted.allows_native(pick.profile, kind, endpoint.model),
            local.allows_native(pick.profile, kind, endpoint.model),
        ) == (True, False), pick.id


@pytest.mark.variant("a frozen hosted route must not inherit an own-server grant from its current profile name")
def test_own_server_admission_and_frozen_route(monkeypatch):
    from brindle import policy, profiles
    from brindle.config import RepoConfig
    from brindle.service.routing import RoutingPolicy

    p = tp.OrgPolicy("org_1", 1, allowed_providers=(tp.OWN_SERVER,))
    monkeypatch.setattr(tp.ProPolicy, "policy", lambda self: p)
    monkeypatch.setattr(policy, "plugin", lambda cfg, root: tp.ProPolicy(root))
    name = "dev.qwen3-coder"
    assert policy.assign_decision(RepoConfig(), "", name, "task", "assign").allowed
    profile = profiles.load_profile(name)
    gate = RoutingPolicy.load("")
    assert gate.policy_refusal(profile, profile.provider, profile.model) is None
    profile.base_url = "https://openrouter.ai/api/v1"
    assert gate.policy_refusal(profile, profile.provider, profile.model)
    assert not tp.Access().allows_native(None, "unknown", profile.model)


def test_catalog_azure_admission_uses_the_resolved_host(repo, monkeypatch):
    from brindle import policy
    from brindle.config import RepoConfig
    from brindle.native import catalog

    folder = repo / ".brindle/agents"
    folder.mkdir(parents=True, exist_ok=True)
    name = "my-azure"
    (folder / f"{name}.md").write_text("---\nprovider: native\nmodel: azure/gpt-4o\n---\n")
    monkeypatch.setenv("AZURE_RESOURCE_NAME", "my-resource")
    monkeypatch.setenv("AZURE_API_KEY", "test-key")
    monkeypatch.setattr(catalog, "refresh_async", lambda: None)
    monkeypatch.setattr(catalog, "load", lambda: {"azure": {"models": {"gpt-4o": {}}}})
    p = tp.OrgPolicy("org_1", 1, allowed_providers=(tp.OWN_SERVER,))
    monkeypatch.setattr(tp.ProPolicy, "policy", lambda self: p)
    monkeypatch.setattr(policy, "plugin", lambda cfg, root: tp.ProPolicy(root))

    local = policy.assign_decision(RepoConfig(), str(repo), name, "task", "assign")
    p = tp.OrgPolicy("org_1", 2, allowed_providers=(tp.HOSTED_API,))
    hosted = policy.assign_decision(RepoConfig(), str(repo), name, "task", "assign")
    assert (local.allowed, hosted.allowed) == (False, True)


@pytest.mark.parametrize("base_url,expected", [
    pytest.param("https://openrouter%2Eai/api/v1", "unknown", id="encoded-host",
                 marks=pytest.mark.variant("an encoded dot hides a known hosted domain from the policy")),
    pytest.param("https://192.168.1.20%2F.openai.azure.com", "unknown", id="encoded-slash",
                 marks=pytest.mark.variant("an encoded slash can leave a misleading hosted suffix")),
    pytest.param("https://openrouter。ai/api/v1", "unknown", id="idna-host",
                 marks=pytest.mark.variant("IDNA maps Unicode label separators to ASCII dots")),
    pytest.param("http://[fe80::1%25en0]:8080/v1", tp.OWN_SERVER, id="ipv6-zone",
                 marks=pytest.mark.variant("a scoped IPv6 literal still qualifies as an own server")),
])
def test_native_endpoint_host_admission(base_url, expected):
    kind = tp.native_kind("openai", base_url)
    access = org({"allowed_providers": [tp.OWN_SERVER]})
    assert (kind, access.allows_native("test-profile", kind, "test-model")) == (
        expected, expected == tp.OWN_SERVER)


def test_managed_model_and_endpoint_are_judged_together(monkeypatch):
    from brindle import profiles, worker_models
    from brindle.pro import managed_models

    pick = worker_models.find("local-qwen3-coder")
    profile = profiles.load_profile(pick.profile)
    managed = managed_models.Managed("org_1", tp.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1", model_ids=("company-model",)), False)
    monkeypatch.setattr(managed_models, "current", lambda root: managed)
    access = tp.Access(org_id="org_1", allowed_providers=(tp.HOSTED_API,), allowed_models=("company-model",),
                       managed=managed)
    assert tp.profile_kind(profile, "") == tp.HOSTED_API
    profile.base_url = None     # let managed routing supply both fields
    assert access.allows_native_profile(profile, profile.model)


def test_size_fallback_skips_a_disallowed_local_server(monkeypatch):
    from brindle import profiles, worker_models
    from brindle.native import runner

    access = tp.Access(org_id="org_1", allowed_providers=("claude", tp.LOCAL_RUNTIME))
    monkeypatch.setattr(tp, "access", lambda root: access)
    monkeypatch.setattr(runner, "served", lambda profile: False)
    monkeypatch.setattr(worker_models, "_ready", lambda *args: True)
    pick = worker_models.find("local-qwen3-coder")
    profile = profiles.load_profile(runtime.DEVELOPER_PROFILE)
    profile.fallback = [pick.profile, "dev.claude-haiku"]
    assert not worker_models.ready(pick, [])
    assert profiles.local_fallback(profile) == "dev.claude-haiku"


@pytest.mark.variant("preview must judge the personal profile against its frozen managed snapshot, not the repo's")
def test_personal_routing_admits_the_managed_user_model(db, repo, monkeypatch):
    from brindle import autopilot, config, policy
    from brindle.pro import managed_models
    from brindle.service.routing import RoutingPolicy

    name = "my-server"
    for folder, model in [(config.user_profiles_dir(), "personal"), (repo / ".brindle/agents", "company-model")]:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.md").write_text(f"---\nprovider: native\nmodel: {model}\n---\n")
    managed = managed_models.Managed("org_1", tp.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1", model_ids=("replacement", "company-model")), False)
    org = tp.OrgPolicy("org_1", 1, allowed_providers=(tp.HOSTED_API,), allowed_models=("replacement",))
    monkeypatch.setattr(tp.ProPolicy, "policy", lambda self: org)
    monkeypatch.setattr(policy, "plugin", lambda cfg, root: tp.ProPolicy(root))
    monkeypatch.setattr(managed_models, "current", lambda root: managed)
    gate = RoutingPolicy.load(str(repo), user_library=True)
    monkeypatch.setattr(managed_models, "current", lambda root: None)  # preview keeps its route
    cfg = config.RepoConfig(routing={"light": [name]}, routing_locked={"light": True})
    picked, _, _ = autopilot._route_by_weight(
        db, cfg, str(repo), "light", None, None, preview=True, user_library=True,
        policy={"model_fields": gate._fields, "managed": gate.managed, "availability": lambda name: None})
    assert picked == name


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_reused_server_cannot_switch_away_from_the_admitted_file(tmp_path, monkeypatch):
    from brindle import agents, config, profiles
    from brindle.native import client, local_models, runner

    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(runtime, "_root", lambda: tmp_path / "runtime")
    path = tmp_path / "mine.gguf"
    path.write_bytes(b"GGUF one")
    config.set_user("local_runtime_model_path", str(path))
    access = tp.Access(org_id="org_1", allowed_providers=(tp.LOCAL_RUNTIME,),
                       allowed_models=(runtime.register_model_file(path),))
    monkeypatch.setattr(tp, "access", lambda root: access)
    custom, = local_models.runtime_models()
    assert custom.name == runtime.CUSTOM_MODEL and not custom.refused
    profile = profiles.load_profile(f"dev.{runtime.CUSTOM_MODEL}")
    endpoint = runner.endpoint_for(profile)
    endpoint.file_id = agents._check_launch_model("", profile.provider, profile.model, profile)
    path.write_bytes(b"GGUF replacement")
    monkeypatch.setattr(runner, "llama_status", lambda *a: pytest.fail("probed a different model"))
    with pytest.raises(client.ClientError):
        client.Client(endpoint).complete(None, [], [])
    with pytest.raises(agents.AgentError):
        agents._check_launch_model("", profile.provider, profile.model, profile)
