"""Follow the phone's time zone: config write, cron re-anchoring, route."""
import asyncio
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from hermes_app import routes, time_zone

KEY = "k" * 32
AUTH = {"Authorization": f"Bearer {KEY}"}


class Adapter:
    _api_key = KEY


@pytest.fixture
def home(monkeypatch, tmp_path):
    """Temp HERMES_HOME with Berlin configured and a private cron store; the live ~/.hermes is never reached."""
    import hermes_time
    from cron import jobs

    root = tmp_path / "home"
    root.mkdir()
    (root / "config.yaml").write_text("# my notes\ntimezone: Europe/Berlin  # home\nmodel: x\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_APP_DATA_DIR", str(tmp_path / "app"))
    monkeypatch.setenv("HERMES_TIMEZONE", "Europe/Berlin")  # restored after the test, whatever set_zone does
    hermes_time.reset_cache()
    with jobs.use_cron_store(root):
        yield root
    hermes_time.reset_cache()


def _put(body, adapter=None):
    async def main():
        app = web.Application()
        routes.wire(app, adapter or Adapter())
        async with TestClient(TestServer(app)) as client:
            r = await client.put("/app/v1/timezone", json=body, headers=AUTH)
            return r.status, await r.json()

    return asyncio.run(main())


def test_zone_change_moves_the_daily_job_and_keeps_the_one_shot(home):
    from cron import jobs

    daily = jobs.create_job(prompt="brief", schedule="0 7 * * *", name="daily")
    once = jobs.create_job(prompt="once", schedule="2099-01-01T10:00:00+00:00", name="once")
    once_at = jobs.get_job(once["id"])["next_run_at"]

    assert time_zone.set_zone("Australia/Perth") == {"timezone": "Australia/Perth", "changed": True, "jobs": 1}

    nxt = datetime.fromisoformat(jobs.get_job(daily["id"])["next_run_at"]).astimezone(ZoneInfo("Australia/Perth"))
    assert (nxt.hour, nxt.minute) == (7, 0)
    assert jobs.get_job(once["id"])["next_run_at"] == once_at
    config = (home / "config.yaml").read_text()
    assert "# my notes" in config and "timezone: Australia/Perth" in config and "model: x" in config
    assert os.environ["HERMES_TIMEZONE"] == "Australia/Perth"
    assert time_zone.current() == "Australia/Perth"


def test_same_zone_changes_nothing(home):
    before = (home / "config.yaml").read_text()
    assert time_zone.set_zone("Europe/Berlin") == {"timezone": "Europe/Berlin", "changed": False, "jobs": 0}
    assert (home / "config.yaml").read_text() == before
    assert time_zone.on_pre_llm_call(is_first_turn=False) is None  # nothing recorded


def test_same_clock_under_another_name_sends_no_note(home):
    assert time_zone.set_zone("Europe/Paris")["changed"] is True
    assert time_zone.on_pre_llm_call(is_first_turn=False) is None


def test_note_for_open_chats_only(home):
    time_zone.set_zone("Australia/Perth")
    assert "Australia/Perth" in time_zone.on_pre_llm_call(is_first_turn=False)["context"]
    assert time_zone.on_pre_llm_call(is_first_turn=True) is None


@pytest.mark.parametrize("name", ["Mars/Base", "", None, 7, "../etc", "Europe"])
def test_unknown_zone_is_a_bad_request(home, name):
    assert _put({"timezone": name}) == (400, {"error": "bad request"})
    assert "Berlin" in (home / "config.yaml").read_text()


def test_put_route_and_auth(home):
    assert _put({"timezone": "Australia/Perth"})[1]["changed"] is True

    async def main():
        app = web.Application()
        routes.wire(app, Adapter())
        async with TestClient(TestServer(app)) as client:
            return [(await client.get("/app/v1/timezone")).status,
                    (await client.put("/app/v1/timezone", json={"timezone": "UTC"})).status,
                    await (await client.get("/app/v1/timezone", headers=AUTH)).json()]

    assert asyncio.run(main()) == [401, 401, {"timezone": "Australia/Perth"}]
