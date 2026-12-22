import asyncio
import json
import os
import struct
import sys
import time

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from hermes_app import routes
from hermes_app.display import routes as display_routes, runner

KEY = "k" * 32
AUTH = {"Authorization": f"Bearer {KEY}"}

LIST = {
    "permissions": {"screen": True, "input": True},
    "locked": False,
    "displays": [{"id": "display:1", "title": "Display 1", "width": 1680, "height": 1050}],
    "apps": [{"id": "app:com.apple.Safari", "name": "Safari",
              "windows": [{"id": "window:123", "title": "Start Page", "width": 1200, "height": 800}]}],
}

# A stand-in for the Swift helper: ``list`` prints the targets; ``stream`` sends one state record and
# one frame, logs its pid and arguments, then echoes every stdin line back as an S record until EOF.
FAKE = '''#!__PY__
import json, os, struct, sys
args = sys.argv[1:]
if args[:1] == ["list"]:
    sys.stdout.write(__LIST__)
    sys.stdout.flush()
    sys.exit(0)
target = args[args.index("--target") + 1]
size = args[args.index("--max") + 1]
with open(os.environ["FAKE_DISPLAY_LOG"], "a") as f:
    f.write(f"{os.getpid()} {target} {size}\\n")


def rec(kind, payload):
    sys.stdout.buffer.write(kind + struct.pack(">I", len(payload)) + payload)
    sys.stdout.buffer.flush()


rec(b"S", json.dumps({"type": "state", "target": target, "title": "Safari", "width": 1200,
                      "height": 800, "input": True, "locked": False}).encode())
rec(b"J", b"\\xff\\xd8fake-frame\\xff\\xd9")
for line in sys.stdin:
    rec(b"S", line.strip().encode())
sys.exit(0)
'''


class FakeAdapter:
    _api_key = KEY


@pytest.fixture
def helper(monkeypatch, tmp_path):
    """Route the plugin at the fake helper and switch the feature on. Returns the run log path."""
    script = tmp_path / "hermes-display"
    script.write_text(FAKE.replace("__PY__", sys.executable).replace("__LIST__", repr(json.dumps(LIST))))
    script.chmod(0o700)
    log = tmp_path / "runs.log"
    monkeypatch.setenv("FAKE_DISPLAY_LOG", str(log))

    async def ensure_built():
        return script

    monkeypatch.setattr(runner, "ensure_built", ensure_built)
    monkeypatch.setattr(runner, "enabled", lambda: True)
    monkeypatch.setattr(routes.voice, "features", lambda: [])
    display_routes._current = None
    return log


def _run(fn):
    async def main():
        app = web.Application()
        routes.wire(app, FakeAdapter())
        async with TestClient(TestServer(app)) as client:
            return await fn(client)

    return asyncio.run(main())


def _runs(log):
    if not log.exists():
        return []
    return [line.split() for line in log.read_text().splitlines()]


async def _gone(pid, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        await asyncio.sleep(0.05)
    return False


def test_disabled_is_404_and_not_advertised(monkeypatch):
    monkeypatch.delenv("HERMES_APP_DISPLAY", raising=False)

    async def go(c):
        t = await c.get("/app/v1/display/targets", headers=AUTH)
        s = await c.get("/app/v1/display/stream?target=display:1", headers=AUTH)
        cap = await c.get("/app/v1/capabilities", headers=AUTH)
        return t.status, await t.json(), s.status, await s.json(), "display" in (await cap.json())["features"]

    assert _run(go) == (404, {"error": "display disabled"}, 404, {"error": "display disabled"}, False)


def test_requires_key(helper):
    async def go(c):
        t = await c.get("/app/v1/display/targets")
        s = await c.get("/app/v1/display/stream?target=display:1")
        return t.status, s.status

    assert _run(go) == (401, 401)


def test_targets_happy_path(helper):
    async def go(c):
        r = await c.get("/app/v1/display/targets", headers=AUTH)
        return r.status, await r.json()

    assert _run(go) == (200, LIST)


def test_targets_helper_failure_is_503(helper, monkeypatch):
    async def broken():
        raise runner.DisplayError("boom")

    monkeypatch.setattr(runner, "ensure_built", broken)

    async def go(c):
        r = await c.get("/app/v1/display/targets", headers=AUTH)
        return r.status, await r.json()

    assert _run(go) == (503, {"error": "boom"})


def test_capabilities_advertise_display(helper, monkeypatch):
    monkeypatch.setattr(runner, "available", lambda: True)

    async def go(c):
        r = await c.get("/app/v1/capabilities", headers=AUTH)
        return (await r.json())["features"]

    assert "display" in _run(go)


def test_bad_target_and_max_are_400(helper):
    async def go(c):
        out = []
        for query in ("target=display:1;rm", "target=window:x", "target=", "target=display:1&max=big"):
            r = await c.get(f"/app/v1/display/stream?{query}", headers=AUTH)
            out.append(r.status)
        return out

    assert _run(go) == [400, 400, 400, 400]


def test_stream_relays_state_frame_and_echo(helper):
    async def go(c):
        async with c.ws_connect("/app/v1/display/stream?target=window:123", headers=AUTH) as ws:
            state = json.loads(await ws.receive_str())
            frame = await ws.receive_bytes()
            await ws.send_str("not json")
            await ws.send_str("[1, 2]")
            await ws.send_str(json.dumps({"t": "text", "s": "hello"}))
            echo = json.loads(await ws.receive_str())
            await ws.close()
        return state, frame, echo

    state, frame, echo = _run(go)
    assert state["type"] == "state" and state["target"] == "window:123"
    assert frame == b"\xff\xd8fake-frame\xff\xd9"
    assert echo == {"t": "text", "s": "hello"}


def test_max_is_clamped(helper):
    async def go(c):
        for query in ("max=10", "max=99999", ""):
            async with c.ws_connect(f"/app/v1/display/stream?target=display:1&{query}", headers=AUTH) as ws:
                await ws.receive_str()
                await ws.close()

    _run(go)
    assert [size for _, _, size in _runs(helper)] == ["640", "3840", "1920"]


def test_disconnect_ends_helper(helper):
    async def go(c):
        async with c.ws_connect("/app/v1/display/stream?target=display:1", headers=AUTH) as ws:
            await ws.receive_str()
            pid = _runs(helper)[-1][0]
            await ws.close()
            return await _gone(pid)

    assert _run(go) is True


def test_second_viewer_replaces_first(helper):
    async def go(c):
        a = await c.ws_connect("/app/v1/display/stream?target=display:1", headers=AUTH)
        await a.receive_str()
        await a.receive_bytes()
        pid_a = _runs(helper)[-1][0]
        async with c.ws_connect("/app/v1/display/stream?target=display:1", headers=AUTH) as b:
            msg = json.loads((await a.receive()).data)
            closed = (await a.receive()).type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
            gone_a = await _gone(pid_a)
            state_b = json.loads(await b.receive_str())
        await a.close()
        return msg, closed, gone_a, state_b

    msg, closed, gone_a, state_b = _run(go)
    assert msg == {"type": "error", "message": "Opened on another device"}
    assert closed and gone_a
    assert state_b["type"] == "state"
