"""The app follows the phone's time zone: ``timezone`` in Hermes' ``config.yaml`` is the one source.

``set_zone`` writes it (comments survive), updates ``HERMES_TIMEZONE`` (the gateway bridges the config to
it at start only, and ``hermes_time`` prefers it) and the clock cache of the running process, and
re-anchors the recurring cron jobs: ``next_run_at`` is an absolute instant, so without it a 7:00 job
would keep firing at 7:00 of the old zone. One-shot and interval jobs keep their instant. A change of
the clock is noted in ``<data dir>/timezone.json``; ``on_pre_llm_call`` then tells open chats, whose cached system
prompt still names the old zone, about the new one.
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import store

log = logging.getLogger(__name__)

_lock = threading.Lock()


def current() -> str:
    import hermes_time

    return hermes_time.get_timezone_name()


def _record_path():
    return store._data_dir() / "timezone.json"


def _valid(name) -> bool:
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        return False
    try:
        ZoneInfo(name)
    except (ValueError, KeyError, OSError):  # unknown key, malformed key, directory or file that is no zone
        return False
    return True


def _reanchor() -> int:
    """Recompute ``next_run_at`` of upcoming recurring cron jobs in the new zone."""
    from cron import jobs as cron_jobs

    count, now = 0, datetime.now(timezone.utc)
    for job in cron_jobs.list_jobs():
        try:
            schedule = job.get("schedule") or {}
            if schedule.get("kind") != "cron" or job.get("state") == "paused":
                continue
            due = datetime.fromisoformat(job["next_run_at"])
            if due.tzinfo is None:
                due = due.astimezone()
            if due <= now:
                continue  # already due: the scheduler's own catch-up decides
            cron_jobs.update_job(job["id"], {"schedule": schedule})
            count += 1
        except Exception:
            log.exception("hermes_app: cron job %s not re-anchored", job.get("id"))
    return count


def set_zone(name) -> dict:
    """Make ``name`` Hermes' time zone. ``ValueError`` for anything but a known IANA name."""
    if not _valid(name):
        raise ValueError("unknown time zone")
    with _lock:
        import hermes_time
        from hermes_constants import get_config_path
        from utils import atomic_roundtrip_yaml_update

        if name == current():
            return {"timezone": name, "changed": False, "jobs": 0}
        old_offset = hermes_time.now().utcoffset()
        atomic_roundtrip_yaml_update(get_config_path(), "timezone", name)
        os.environ["HERMES_TIMEZONE"] = name
        hermes_time.reset_cache()
        try:
            jobs = _reanchor()
        except Exception:
            log.exception("hermes_app: cron jobs not re-anchored")
            jobs = 0
        # The first report often only names the server's own zone: open chats need no note then.
        if hermes_time.now().utcoffset() != old_offset:
            path = _record_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"timezone": name, "changed_at": time.time()}))
        return {"timezone": name, "changed": True, "jobs": jobs}


def on_pre_llm_call(**kwargs) -> dict | None:
    """After a change, later turns of an open chat get one line naming the new zone. Never raises."""
    try:
        if kwargs.get("is_first_turn") or not _record_path().exists():
            return None
        zone = current() or json.loads(_record_path().read_text())["timezone"]
        return {"context": f"[The user's time zone is now {zone}. It replaces the zone named earlier in this conversation.]"}
    except Exception:
        log.exception("hermes_app: time zone note failed")
        return None
