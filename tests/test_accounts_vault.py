import asyncio
import json
import logging
import os
import stat
import sys
import threading
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from hermes_app import store
from hermes_app.accounts import prompts, routes as vault_routes, vault

KEY = "k" * 32
AUTH = {"Authorization": f"Bearer {KEY}"}
CID, CSECRET, PASSWORD = "user.1111", "client-secret-xyz", "master-pass-123"

# A stand-in for ``bw``: state lives in $BITWARDENCLI_APPDATA_DIR/data.json, every call is logged.
FAKE_BW = '''#!__PY__
import json, os, sys
args = [a for a in sys.argv[1:] if a != "--nointeraction"]
appdata = os.environ["BITWARDENCLI_APPDATA_DIR"]
os.makedirs(appdata, exist_ok=True)
path = os.path.join(appdata, "data.json")
data = json.load(open(path)) if os.path.exists(path) else {}
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bw.log"), "a") as log:
    log.write(json.dumps({"args": args, "dir": appdata}) + "\\n")
def save():
    json.dump(data, open(path, "w"))
def fail(msg):
    sys.stderr.write(msg + "\\n"); sys.exit(1)
cmd = args[0]
if cmd == "config":
    if data.get("login"): fail("Logout required before server config update.")
    data["server"] = args[2]; save()
elif cmd == "login":
    cid, secret = os.environ.get("BW_CLIENTID"), os.environ.get("BW_CLIENTSECRET")
    if cid == "bad": fail("Invalid API key: " + secret)
    data["login"] = True; save()
elif cmd == "logout":
    data.pop("login", None); save()
elif cmd == "unlock":
    if os.environ.get("HERMES_BW_MASTER") == "wrong": fail("Invalid master password.")
    if not data.get("login"): fail("You are not logged in.")
    print("TOKEN123", end="")
elif cmd == "status":
    print(json.dumps({"userEmail": "agent@example.com", "status": "locked"}))
elif cmd == "sync":
    if os.environ.get("BW_SESSION") != "TOKEN123": fail("Vault is locked.")
    print("Syncing complete.")
elif cmd == "list":
    if os.environ.get("BW_SESSION") != "TOKEN123": fail("Vault is locked.")
    print(json.dumps([{"id": "i1", "type": 1, "name": "Shop", "login": {"username": "me@example.com",
          "uris": [{"uri": "https://www.shop.example/login"}]}}]))
else:
    fail("unknown")
'''


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_APP_DATA_DIR", str(tmp_path / "app"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "bw"
    script.write_text(FAKE_BW.replace("__PY__", sys.executable))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("BITWARDENCLI_APPDATA_DIR", raising=False)
    from agent.vault_backends import unlock
    unlock.lock(vault.BACKEND)
    monkeypatch.setattr(vault, "_last_error", None)
    yield tmp_path
    unlock.lock(vault.BACKEND)
    prompts.set_emitter(None)


def bw_calls(tmp_path):
    path = tmp_path / "bin" / "bw.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def connect(password=PASSWORD, client_id=CID):
    vault.connect("", client_id, CSECRET, password)


def test_connect_ok(env, caplog):
    caplog.set_level(logging.DEBUG)
    connect()
    st = vault.status()
    assert st["bitwarden"]["status"] == "connected" and st["bitwarden"]["unlocked"] is True
    assert st["bitwarden"]["email"] == "agent@example.com"
    assert st["bitwarden"]["server"] == vault.DEFAULT_SERVER
    assert st["items"] == [{"label": "Shop", "site": "www.shop.example", "username": "me@example.com"}]
    assert os.environ["BITWARDENCLI_APPDATA_DIR"] == str(store.DATA_DIR / "vault" / "bw")
    blob = json.dumps(st) + caplog.text + json.dumps(bw_calls(env))
    for secret in (CSECRET, PASSWORD, "TOKEN123"):
        assert secret not in blob


def test_secret_file_modes(env):
    connect()
    d = store.DATA_DIR / "vault"
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE((d / "secret.json").stat().st_mode) == 0o600
    assert json.loads((d / "secret.json").read_text())["password"] == PASSWORD


def test_connect_refused_keeps_previous(env):
    connect()
    with pytest.raises(vault.VaultError) as err:
        connect(client_id="bad")
    assert CSECRET not in str(err.value)
    with pytest.raises(vault.VaultError) as err:
        connect(password="wrong")
    assert PASSWORD not in str(err.value)
    assert vault.status()["bitwarden"]["status"] == "connected"
    assert json.loads((store.DATA_DIR / "vault" / "secret.json").read_text())["password"] == PASSWORD
    assert not [p for p in (store.DATA_DIR / "vault").iterdir() if p.name.startswith("bw-new")]


def test_connect_refused_first_time(env):
    with pytest.raises(vault.VaultError):
        connect(client_id="bad")
    assert vault.status()["bitwarden"]["status"] == "not_connected"
    assert not (store.DATA_DIR / "vault" / "secret.json").exists()


@pytest.mark.parametrize("server", ["http://vault.example", "ftp://x", "https://", "vault.example", "https://u:p@x.example", 5])
def test_bad_server(env, server):
    with pytest.raises(ValueError):
        vault.connect(server, CID, CSECRET, PASSWORD)


def test_custom_server_passed(env):
    vault.connect("https://bw.example.org", CID, CSECRET, PASSWORD)
    assert vault.status()["bitwarden"]["server"] == "https://bw.example.org"
    assert any(c["args"][:3] == ["config", "server", "https://bw.example.org"] for c in bw_calls(env))


def test_unlock_on_demand_and_sync(env):
    connect()
    from agent.vault_backends import unlock
    unlock.lock(vault.BACKEND)
    vault._save_state(last_sync=time.time() - 1000)
    before = len([c for c in bw_calls(env) if c["args"][0] == "sync"])
    assert vault.ensure_unlocked() is True
    assert unlock.is_unlocked(vault.BACKEND)
    assert len([c for c in bw_calls(env) if c["args"][0] == "sync"]) == before + 1
    assert vault.ensure_unlocked() is True  # fresh: no second sync
    assert len([c for c in bw_calls(env) if c["args"][0] == "sync"]) == before + 1


def test_unlock_failure_reported_without_secret(env):
    connect()
    from agent.vault_backends import unlock
    unlock.lock(vault.BACKEND)
    secret = json.loads((store.DATA_DIR / "vault" / "secret.json").read_text())
    secret["password"] = "wrong"
    (store.DATA_DIR / "vault" / "secret.json").write_text(json.dumps(secret))
    st = vault.status()
    assert st["bitwarden"]["status"] == "error" and st["items"] == []
    assert "wrong" not in (st["bitwarden"]["detail"] or "").replace("Invalid master password", "")


def test_pause_blocks_and_locks(env):
    connect()
    vault.set_paused(True)
    from agent.vault_backends import unlock
    assert not unlock.is_unlocked(vault.BACKEND)
    out = vault.on_pre_tool_call(tool_name="browser_vault", args={"action": "list"})
    assert out["action"] == "block"
    out = vault.on_pre_tool_call(tool_name="tool_call", args={"name": "browser_vault", "arguments": {}})
    assert out["action"] == "block"
    assert vault.status()["paused"] is True and vault.status()["items"] == []
    vault.set_paused(False)
    assert vault.on_pre_tool_call(tool_name="browser_vault", args={"action": "list"}) is None
    assert unlock.is_unlocked(vault.BACKEND)


def test_disconnect(env):
    connect()
    vault.disconnect()
    assert vault.status()["bitwarden"]["status"] == "not_connected"
    assert not (store.DATA_DIR / "vault" / "secret.json").exists()
    assert not (store.DATA_DIR / "vault" / "bw").exists()


def test_missing_cli(env, monkeypatch):
    monkeypatch.setattr(vault, "_bw", lambda: None)
    assert vault.status()["bitwarden"]["status"] == "missing_cli"
    with pytest.raises(vault.VaultError):
        connect()


def guard(tool, **args):
    return vault.on_pre_tool_call(tool_name=tool, args=args)


@pytest.mark.parametrize("tool,args", [
    ("terminal", {"command": "bw list items"}),
    ("terminal", {"command": "cd /tmp && /opt/homebrew/bin/bw get password x"}),
    ("terminal", {"command": "echo $BW_SESSION"}),
    ("terminal", {"command": "ls ~/.hermes/vault"}),
    ("terminal", {"command": "FOO=1 bw status | cat"}),
    ("execute_code", {"code": "import subprocess; subprocess.run(['bw', 'status'])"}),
    ("read_file", {"path": "STORE/vault/secret.json"}),
    ("search_files", {"path": "STORE/browser-profile", "pattern": "x"}),
    ("browser_exec", {"code": "open('STORE/vault/secret.json')"}),
    ("write_file", {"path": "STORE/vault/x", "content": "y"}),
    ("tool_call", {"name": "terminal", "arguments": {"command": "bw sync"}}),
])
def test_guard_blocks(env, tool, args):
    text = json.dumps(args).replace("STORE", str(store.DATA_DIR))
    out = guard(tool, **json.loads(text))
    assert out and out["action"] == "block"


@pytest.mark.parametrize("tool,args", [
    ("terminal", {"command": "ls -la && echo bwana"}),
    ("terminal", {"command": "git log --grep=bwx"}),
    ("read_file", {"path": "/tmp/notes.txt"}),
    ("execute_code", {"code": "print('hello bw-tree')"}),
    ("terminal", {"command": "cat sub.txt"}),
    ("web_search", {"query": "bw vault"}),
    ("browser_navigate", {"url": "https://bw.example.com"}),
])
def test_guard_allows(env, tool, args):
    assert guard(tool, **args) is None


def test_hook_never_raises(env, monkeypatch):
    monkeypatch.setattr(vault, "is_paused", lambda: 1 / 0)
    assert vault.on_pre_tool_call(tool_name="browser_vault", args={}) is None
    assert vault.on_pre_tool_call(tool_name=None) is None


# --- prompts ---------------------------------------------------------------------------------


def _ask_in_thread(kind="code", timeout=5):
    out = {}
    t = threading.Thread(target=lambda: out.update(r=prompts.ask(kind, "www.shop.example", "s1", timeout)))
    t.start()
    for _ in range(100):
        cur = prompts.current("s1")
        if cur:
            return t, out, cur
        time.sleep(0.01)
    raise AssertionError("no prompt")


def test_prompt_answer(env):
    seen = []
    prompts.set_emitter(seen.append)
    t, out, cur = _ask_in_thread()
    assert cur["kind"] == "code" and cur["site"] == "www.shop.example" and cur["expires_at"] > time.time()
    assert seen == [{"id": cur["id"], "kind": "code", "site": "www.shop.example", "session_id": "s1"}]
    assert prompts.current("other") is None
    assert prompts.answer(cur["id"], {"code": "123456"}) is True
    t.join(2)
    assert out["r"] == {"code": "123456"}
    assert prompts.current("s1") is None
    assert prompts.answer(cur["id"], {"code": "1"}) is False


def test_prompt_login_and_bad_body(env):
    t, out, cur = _ask_in_thread("login")
    with pytest.raises(ValueError):
        prompts.answer(cur["id"], {"code": "1"})
    assert prompts.answer(cur["id"], {"identifier": "me", "password": "pw"})
    t.join(2)
    assert out["r"] == {"identifier": "me", "password": "pw"}


def test_prompt_cancel_and_timeout(env):
    t, out, cur = _ask_in_thread()
    assert prompts.answer(cur["id"], {"cancel": True})
    t.join(2)
    assert out["r"] is None
    start = time.time()
    assert prompts.ask("code", "x", "s2", timeout=0.2) is None
    assert time.time() - start < 2 and prompts.current("s2") is None


def test_prompt_interrupt(env, monkeypatch):
    import tools.interrupt as interrupt
    monkeypatch.setattr(interrupt, "is_interrupted", lambda: True)
    assert prompts.ask("code", "x", "s3", timeout=30) is None


# --- prompt bridge ---------------------------------------------------------------------------


def test_bridge(env, monkeypatch):
    from agent.vault_backends import unlock
    for name in ("can_prompt_here", "get_code_prompt_callback", "get_save_login_prompt_callback"):
        monkeypatch.setattr(unlock, name, getattr(unlock, name))
    monkeypatch.delattr(unlock, "_hermes_app_bridge", raising=False)
    monkeypatch.setattr(vault, "_app_run", lambda: False)
    assert vault.install_prompt_bridge() and vault.install_prompt_bridge()
    assert unlock.can_prompt_here() is False and unlock.get_code_prompt_callback() is None
    monkeypatch.setattr(vault, "_app_run", lambda: True)
    assert unlock.can_prompt_here() is True
    assert unlock.get_unlock_prompt_callback() is None  # unlock is never asked in the app
    cb = unlock.get_code_prompt_callback()
    t = threading.Thread(target=lambda: seen.append(cb("https://www.shop.example", "sms")))
    seen = []
    t.start()
    for _ in range(100):
        if prompts._pending:
            break
        time.sleep(0.01)
    pid = next(iter(prompts._pending))
    assert prompts._pending[pid].site == "www.shop.example"
    prompts.answer(pid, {"code": "424242"})
    t.join(2)
    assert seen == ["424242"]
    unlock.set_code_prompt_callback(lambda s, h: "own")
    assert unlock.get_code_prompt_callback()("a", "b") == "own"
    unlock.set_code_prompt_callback(None)


def test_bridge_missing_attribute(env, monkeypatch, caplog):
    from agent.vault_backends import unlock
    monkeypatch.delattr(unlock, "get_code_prompt_callback")
    monkeypatch.delattr(unlock, "_hermes_app_bridge", raising=False)
    original = unlock.can_prompt_here
    assert vault.install_prompt_bridge() is False
    assert unlock.can_prompt_here is original


# --- routes ----------------------------------------------------------------------------------


def run(go):
    async def main():
        app = web.Application()

        def authed(handler):
            async def inner(request):
                if request.headers.get("Authorization") != AUTH["Authorization"]:
                    return web.json_response({"error": "no"}, status=401)
                return await handler(request)
            return inner

        vault_routes.wire(app, authed, "/app/v1")
        async with TestClient(TestServer(app)) as client:
            await go(client)

    asyncio.run(main())


def test_routes_flow(env, caplog):
    caplog.set_level(logging.DEBUG)

    async def go(client):
        assert (await client.get("/app/v1/vault")).status == 401
        r = await client.get("/app/v1/vault", headers=AUTH)
        assert r.status == 200 and (await r.json())["bitwarden"]["status"] == "not_connected"
        body = {"server": "", "client_id": CID, "client_secret": CSECRET, "password": PASSWORD}
        r = await client.put("/app/v1/vault/bitwarden", json=body, headers=AUTH)
        text = await r.text()
        assert r.status == 200 and json.loads(text)["bitwarden"]["status"] == "connected"
        assert CSECRET not in text and PASSWORD not in text and PASSWORD not in caplog.text
        assert (await client.post("/app/v1/vault/sync", headers=AUTH)).status == 200
        r = await client.put("/app/v1/vault/paused", json={"paused": True}, headers=AUTH)
        assert (await r.json())["paused"] is True
        r = await client.put("/app/v1/vault/paused", json={"paused": "yes"}, headers=AUTH)
        assert r.status == 400
        r = await client.delete("/app/v1/vault/bitwarden", headers=AUTH)
        assert (await r.json())["bitwarden"]["status"] == "not_connected"

    run(go)


def test_routes_bad_connect(env):
    good = {"client_id": CID, "client_secret": CSECRET, "password": PASSWORD}

    async def go(client):
        r = await client.put("/app/v1/vault/bitwarden", json={**good, "client_id": "bad"}, headers=AUTH)
        assert r.status == 400
        text = await r.text()
        assert CSECRET not in text and "error" in json.loads(text)
        r = await client.put("/app/v1/vault/bitwarden", json={**good, "server": "http://x"}, headers=AUTH)
        assert r.status == 400
        assert (await client.put("/app/v1/vault/bitwarden", data=b"nope", headers=AUTH)).status == 400
        r = await client.put("/app/v1/vault/bitwarden", json={"client_id": 1, "client_secret": "x" * 600,
                             "password": ""}, headers=AUTH)
        assert r.status == 400

    run(go)


def test_routes_prompt(env):
    async def go(client):
        r = await client.post("/app/v1/vault/prompts/nope", json={"cancel": True}, headers=AUTH)
        assert r.status == 404
        t, out, cur = await asyncio.get_running_loop().run_in_executor(None, _ask_in_thread)
        r = await client.post(f"/app/v1/vault/prompts/{cur['id']}", json={"code": ""}, headers=AUTH)
        assert r.status == 400
        r = await client.post(f"/app/v1/vault/prompts/{cur['id']}", json={"code": "987654"}, headers=AUTH)
        assert r.status == 200 and await r.json() == {"ok": True}
        t.join(2)
        assert out["r"] == {"code": "987654"}

    run(go)
