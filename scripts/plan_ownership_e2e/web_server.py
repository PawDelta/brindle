"""The local Library: pawdelta-web's real app, on DynamoDB Local or a file snapshot.

Runs inside an interpreter that has pawdelta-web's requirements (run.py starts
it with ``uv run --no-project --with-requirements``), never in brindle's. It is
the harness's own launcher; pawdelta-web is only imported, never changed.

What it does, in order:

1. Blocks every AWS call (dummy credentials, no metadata service), as
   pawdelta-web's ``scripts/live_local.sh`` does.
2. Configures the runtime: the store is pawdelta-web's ``DynamoStore`` on a
   DynamoDB Local endpoint (``--dynamo-endpoint``; the tables are made here
   from the specs in pawdelta-web's ``infra/setup.sh``), else the file-snapshot
   ``MemoryStore`` that live_local.sh uses (``--snapshot``). Keys are local
   (a fresh signing key each run), blobs go to a folder, the doc reader is the
   heuristic one (no Anthropic call).
3. Taps ``mail.send``: every message the server tries to send is appended to
   ``mail.jsonl`` (recipients, subject, whether it went, and where to), then the
   real function runs. The harness normally sets ``BRINDLE_SMTP_HOST``/``PORT``
   to the run's Mailpit, so the real function sends plain SMTP there; with
   ``run.py --real-smtp`` it passes the Workspace credentials instead. With
   neither the real function sends nothing and returns False, which is recorded too.
4. Serves the app with uvicorn on 127.0.0.1, then creates the five test people
   the way production does once Cognito has verified an address
   (``service.ensure_user``), checks the plus-address against the sign-up
   form's own validator, has the author make the team org and invite the
   others through the real routes (POST /orgs, /orgs/{id}/invites,
   /invites/accept), and writes ``seed.json``.

Stays up until SIGTERM.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import secrets
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

# 1. no AWS, before anything imports boto3
os.environ.update({
    "AWS_ACCESS_KEY_ID": "local", "AWS_SECRET_ACCESS_KEY": "local", "AWS_SESSION_TOKEN": "local",
    "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1", "AWS_EC2_METADATA_DISABLED": "true",
})
os.environ.pop("AWS_PROFILE", None)

LOCAL = "127.0.0.1"
TABLE_LINE = re.compile(r'^\s*"(BRINDLE_TABLE_[A-Z_]+)\|([^|"]*)\|([^|"]*)\|([^|"]*)\|([^|"]*)\|([^|"]*)"')


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--web", required=True, help="the pawdelta-web checkout")
    p.add_argument("--out", required=True, help="where seed.json, mail.jsonl, keys and blobs go")
    p.add_argument("--port", type=int, required=True,
                   help="the public port, which the issuer names (the harness's front door listens on it)")
    p.add_argument("--listen-port", type=int, default=None,
                   help="the port the server itself listens on, behind the front door (default: --port)")
    p.add_argument("--people", required=True, help="JSON list of {name, email, role}")
    p.add_argument("--dynamo-endpoint", help="DynamoDB Local URL; else --snapshot")
    p.add_argument("--snapshot", action="store_true", help="the file-snapshot MemoryStore (not the real database)")
    p.add_argument("--ownership", choices=("on", "off"), default="on",
                   help="off: a server from before plan ownership (its actions turned off, as config has them unset)")
    p.add_argument("--prefix", default="pe2e", help="table name prefix on DynamoDB Local")
    p.add_argument("--check-consistency", action="store_true",
                   help="don't serve: run pawdelta-web's scripts/check_plan_ownership.py over the store a Library "
                        "started with the same --out, --dynamo-endpoint and --prefix made, print {checked, problems}")
    return p.parse_args()


def table_names(specs, prefix: str) -> dict[str, str]:
    return {env: f"{prefix}-{suffix}" for env, suffix, *_ in specs}


def table_specs(web: pathlib.Path) -> list[tuple[str, str, str, str, str, str]]:
    """The DynamoDB table specs production is made from (infra/setup.sh's TABLES)."""
    specs = [m.groups() for line in (web / "infra" / "setup.sh").read_text().splitlines()
             if (m := TABLE_LINE.match(line))]
    if not specs:
        raise SystemExit("no table specs found in infra/setup.sh")
    return specs


def make_tables(resource, specs, prefix: str) -> dict[str, str]:
    """Create every table in DynamoDB Local with production's keys and indexes
    (no KMS, PITR or deletion protection: DynamoDB Local has none). Returns
    {env var: table name}."""
    client = resource.meta.client
    names = {}
    for env, suffix, pk, sk, gsi, ttl in specs:
        name = f"{prefix}-{suffix}"
        names[env] = name
        attrs = {pk: "S"}
        keys = [{"AttributeName": pk, "KeyType": "HASH"}]
        if sk:
            attrs[sk] = "S"
            keys.append({"AttributeName": sk, "KeyType": "RANGE"})
        indexes = []
        for g in filter(None, gsi.split(",")):
            gname, gkeys = g.split(":", 1)
            gpk, _, gsk = gkeys.partition("+")
            attrs.setdefault(gpk, "S")
            schema = [{"AttributeName": gpk, "KeyType": "HASH"}]
            if gsk:
                attrs.setdefault(gsk, "S")
                schema.append({"AttributeName": gsk, "KeyType": "RANGE"})
            indexes.append({"IndexName": gname, "KeySchema": schema, "Projection": {"ProjectionType": "ALL"}})
        kw = {"TableName": name, "KeySchema": keys, "BillingMode": "PAY_PER_REQUEST",
              "AttributeDefinitions": [{"AttributeName": a, "AttributeType": t} for a, t in attrs.items()]}
        if indexes:
            kw["GlobalSecondaryIndexes"] = indexes
        client.create_table(**kw)
        client.get_waiter("table_exists").wait(TableName=name)
        if ttl:
            client.update_time_to_live(TableName=name, TimeToLiveSpecification={"Enabled": True, "AttributeName": ttl})
    return names


def main() -> None:
    args = parse_args()
    web, out = pathlib.Path(args.web).resolve(), pathlib.Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(web))
    server_url = f"http://{LOCAL}:{args.port}"
    api_base = f"{server_url}/api/brindle/v1"
    os.environ.update({
        "BRINDLE_PUBLIC_BASE_URL": "https://brindle.local",
        "BRINDLE_ISSUER": api_base,
        "BRINDLE_PRO_PRICE_ID": "price_local_pro",
        "BRINDLE_TEAM_PRICE_ID": "price_local_team",
        "BRINDLE_ENTERPRISE_PRICE_ID": "price_local_ent",
        "BRINDLE_STRIPE_WEBHOOK_SECRET": "whsec_local",
        "BRINDLE_STRIPE_SECRET_KEY": "sk_local",
        # Behind the harness's front door (--listen-port apart from --port) the server trusts its one hop, as it
        # trusts the load balancer in production: the door names each machine's own address in X-Forwarded-For,
        # so the per-IP limits count machines, not the one loopback address they all share here.
        "BRINDLE_TRUSTED_PROXY_HOPS": "1" if args.listen_port not in (None, args.port) else "0",
    })
    if args.ownership == "on":
        os.environ["BRINDLE_PLAN_OWNERSHIP"] = "on"   # the ownership actions (config.plan_ownership_enabled), off unless set
    else:
        os.environ.pop("BRINDLE_PLAN_OWNERSHIP", None)

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from backend import main as app_main
    from backend.pro_api import mail, own_sign_in, runtime, service
    from backend.pro_api.analysis_reader import HeuristicReader
    from backend.pro_api.blob_store import BlobMissing
    from backend.pro_api.keywrap import LocalKeyWrapper
    from backend.pro_api.learning_crypto import LearningCipher, LocalDataKeys
    from backend.pro_api.signing import Keyring, LocalSigner

    class DirBlobStore:
        """blob_store.BlobStore on a folder, as live_local.sh's LocalDirBlobStore."""

        def __init__(self, root: pathlib.Path) -> None:
            self.root = root
            root.mkdir(parents=True, exist_ok=True)
            self.pending: set[str] = set()
            self._lock = threading.Lock()

        def _path(self, key: str) -> pathlib.Path:
            path = self.root / key.lstrip("/").replace("..", "__")
            path.parent.mkdir(parents=True, exist_ok=True)
            return path

        def put(self, key: str, data: bytes) -> None:
            with self._lock:
                self._path(key).write_bytes(bytes(data))
                self.pending.add(key)

        def keep(self, key: str) -> None:
            with self._lock:
                if not self._path(key).is_file():
                    raise BlobMissing(key)
                self.pending.discard(key)

        def get(self, key: str) -> bytes:
            with self._lock:
                p = self._path(key)
                if not p.is_file():
                    raise BlobMissing(key)
                return p.read_bytes()

    # 2. the store
    if args.dynamo_endpoint:
        import boto3

        from backend.pro_api.dynamo_store import OPTIONAL_TABLE_ENV, TABLE_ENV, DynamoStore

        resource = boto3.resource("dynamodb", endpoint_url=args.dynamo_endpoint, region_name="us-east-1")
        specs = table_specs(web)
        names = table_names(specs, args.prefix) if args.check_consistency else make_tables(resource, specs, args.prefix)
        tables = {name: names[env] for name, env in {**TABLE_ENV, **OPTIONAL_TABLE_ENV}.items() if env in names}
        missing = sorted(set(TABLE_ENV) - set(tables))
        if missing:
            raise SystemExit(f"infra/setup.sh has no spec for required tables {missing}")
        store = DynamoStore(tables, resource=resource)
        store_kind = "dynamodb-local"
    elif args.snapshot:
        sys.path.insert(0, str(web / "scripts"))
        from live_local_store import local_store

        store = local_store(out / "store.json")
        store_kind = "memory-snapshot"
    else:
        raise SystemExit("pass --dynamo-endpoint or --snapshot")

    if args.check_consistency:
        sys.path.insert(0, str(web / "scripts"))
        import check_plan_ownership

        checked, found = check_plan_ownership.problems(store)
        print(json.dumps({"checked": checked, "problems": found}), flush=True)
        return

    signer = LocalSigner(Ed25519PrivateKey.generate())
    rt = runtime.configure(
        store=store,
        keyring=Keyring([signer]),
        key_wrapper=LocalKeyWrapper(secrets.token_bytes(32)),
        learning_cipher=LearningCipher(LocalDataKeys(secrets.token_bytes(32))),
        analysis_reader=HeuristicReader(),
        alb_key_fetcher=lambda region, kid: (_ for _ in ()).throw(LookupError(kid)),
    )
    rt.blob_store = DirBlobStore(out / "blobs")

    # 3. the mail tap
    real_send = mail.send
    mail_log = out / "mail.jsonl"
    mail_lock = threading.Lock()

    smtp = ("mailpit" if os.environ.get("BRINDLE_SMTP_HOST")
            else "workspace" if os.environ.get("BRINDLE_SMTP_PASSWORD") else None)

    def tapped_send(rt_, to, subject, text, html=None, headers=None):
        sent = real_send(rt_, to, subject, text, html=html, headers=headers)
        with mail_lock, open(mail_log, "a") as f:
            f.write(json.dumps({"at": time.time(), "to": list(to), "subject": subject, "sent": bool(sent),
                                "smtp": smtp, "smtp_configured": smtp is not None}) + "\n")
        return sent

    mail.send = tapped_send

    # 4. serve, then seed through the routes
    import uvicorn

    listen = args.listen_port or args.port
    inner_base = f"http://{LOCAL}:{listen}/api/brindle/v1"     # seeding talks to the server itself
    server = uvicorn.Server(uvicorn.Config(app_main.app, host=LOCAL, port=listen, log_level="warning",
                                           proxy_headers=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    end = time.monotonic() + 60
    while not server.started:
        if time.monotonic() > end or not thread.is_alive():
            raise SystemExit("uvicorn did not start")
        threading.Event().wait(0.1)

    def call(method: str, path: str, token: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(inner_base + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise SystemExit(f"seeding: {method} {path} -> {e.code} {e.read()[:400]!r}") from None

    people = json.loads(args.people)
    now = rt.now()
    month = now + 30 * 86400
    seeded, plus = {}, {}
    for person in people:
        email = person["email"]
        plus[person["name"]] = {"email": email, "sign_up_form_accepts": bool(own_sign_in.clean_email(email))}
        user = service.ensure_user(rt, {"sub": f"pe2e-{person['name']}", "email": email}, LOCAL)
        rt.store.put_subscription(user["org_id"], {"status": "active", "plan": "pro", "seats": 1,
                                                   "current_period_end": month, "created": now})
        rt.store.put_user_analysis_settings(user["sub"], {"store": "on", "share": "on", "assist": "on"}, now)
        tokens = service.issue_tokens(rt, user["sub"], user["org_id"])   # handed to the installation's daemon
        # A second sign-in of its own (a separate token family) for the driver's direct calls, as the web
        # account page has its own session: refreshing the daemon's family from here would present a
        # rotated refresh token twice, which the server treats as theft and revokes.
        web = service.issue_tokens(rt, user["sub"], user["org_id"])
        seeded[person["name"]] = {**person, "sub": user["sub"], "public_id": user.get("public_id"),
                                  "personal_org": user["org_id"], **tokens,
                                  "web": {"access_token": web["access_token"], "refresh_token": web["refresh_token"]}}

    author = next(p for p in people if p["role"] == "owner")["name"]
    org = call("POST", "/orgs", seeded[author]["access_token"], {"name": "Plan ownership e2e team"})
    team = org["org_id"]
    rt.store.put_subscription(team, {"status": "active", "plan": "team", "seats": 10,
                                     "current_period_end": month, "created": now})
    for person in people:
        if person["name"] == author:
            continue
        invite = call("POST", f"/orgs/{team}/invites", seeded[author]["access_token"],
                      {"email": person["email"], "role": person["role"]})
        plus[person["name"]]["invite_email_sent"] = invite.get("email_sent")
        call("POST", "/invites/accept", seeded[person["name"]]["access_token"], {"invite_code": invite["invite_code"]})
        plus[person["name"]]["invite_accepted"] = True
        stored = (rt.store.get_user(seeded[person["name"]]["sub"]) or {}).get("email")
        plus[person["name"]]["stored_email"] = stored
    for person in people:
        s = seeded[person["name"]]
        role = person["role"]
        s["entitlement"] = service.sign_entitlement(rt, s["sub"], team, role, LOCAL)["entitlement"]
        # Signed in to the team org, as a member who picked it signs in: the server files what the caller
        # does under the token's org where the access names none (an author on their own plan, say).
        tokens = service.issue_tokens(rt, s["sub"], team)
        web = service.issue_tokens(rt, s["sub"], team)
        # A third sign-in, for a second machine of the same person (an older brindle, say): two daemons on
        # one family would present one rotated refresh token twice, which revokes it.
        spare = service.issue_tokens(rt, s["sub"], team)
        s.update(access_token=tokens["access_token"], refresh_token=tokens["refresh_token"],
                 web={"access_token": web["access_token"], "refresh_token": web["refresh_token"]},
                 spare={"access_token": spare["access_token"], "refresh_token": spare["refresh_token"]})

    raw_pub = signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    seed = {"server_url": server_url, "base_url": api_base, "store": store_kind, "org_id": team,
            "kid": signer.kid, "public_key_hex": raw_pub.hex(), "plus_address": plus, "accounts": seeded,
            "mail_log": str(mail_log), "pid": os.getpid()}
    tmp = out / "seed.json.part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(seed, f, indent=2)
    tmp.replace(out / "seed.json")
    print(f"local Library up at {api_base} on {store_kind}; team org {team}", flush=True)

    def answer_sign_ins() -> None:
        """A person signing in again, as one does after an admin's deactivation ended every sign-in of
        theirs for the team: the harness writes ``sign-in-<tag>.json`` ({"sub"}), and the answer
        ``signed-in-<tag>.json`` (owner-only) holds three fresh token families for the team org, as the
        seed issues them: the daemon's, the driver's own (``web``) and a spare."""
        for req in sorted(out.glob("sign-in-*.json")):
            try:
                sub = json.loads(req.read_text())["sub"]
                answer = {kind: {k: t[k] for k in ("access_token", "refresh_token")}
                          for kind, t in ((kind, service.issue_tokens(rt, sub, team))
                                          for kind in ("daemon", "web", "spare"))}
            except Exception as e:  # noqa: BLE001 - the harness reads the error from the answer
                answer = {"error": f"{type(e).__name__}: {e}"}
            done = out / req.name.replace("sign-in-", "signed-in-", 1)
            part = done.with_suffix(".part")
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(answer, f)
            part.replace(done)
            req.unlink(missing_ok=True)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set() and thread.is_alive():
        answer_sign_ins()
        stop.wait(1.0)
    server.should_exit = True
    thread.join(30)


if __name__ == "__main__":
    main()
