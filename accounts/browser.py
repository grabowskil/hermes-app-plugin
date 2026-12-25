"""One persistent Chrome for the agent, with its own profile so logins survive between tasks.

Started on demand (visible window, no focus steal) with CDP on loopback. ``on_pre_tool_call`` starts it
before a ``browser_*`` tool and points Hermes at it through ``BROWSER_CDP_URL``; it also copies the
text-first page helpers into the exec workspace. The profile keeps the real keychain (no mock keychain),
so the stored sessions stay encrypted. Off unless ``HERMES_APP_ACCOUNTS`` is set.
"""
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from .. import host_browser, store

log = logging.getLogger(__name__)

DEFAULT_PORT = 9333
START_TIMEOUT = 20
HELPERS = Path(__file__).parent / "helpers" / "agent_helpers.py"
MARKER = "# hermes_app agent_helpers v"
_TASK_ID_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")  # same as Hermes's workspace dir naming
_CHECK_EVERY = 5.0

_lock = threading.Lock()
_checked_at = 0.0


def enabled() -> bool:
    return os.environ.get("HERMES_APP_ACCOUNTS", "").strip().lower() in ("1", "true", "yes")


def port() -> int:
    try:
        return int(os.environ.get("HERMES_APP_BROWSER_PORT") or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT


def cdp_url() -> str:
    return f"http://127.0.0.1:{port()}"


def profile_dir() -> Path:
    return store._data_dir() / "browser-profile"


def launch_args(profile=None) -> list:
    """Chrome arguments: own profile, CDP on loopback, real keychain, no first-run or default-browser prompts."""
    return [f"--user-data-dir={profile or profile_dir()}", f"--remote-debugging-port={port()}",
            "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
            "--disable-save-password-bubble", "--disable-session-crashed-bubble",
            # The window stays behind others: keep its timers and rendering running.
            "--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding", "about:blank"]


def _prefs(profile: Path) -> None:
    """Switch off the password manager and autofill in a profile that is not running."""
    path = profile / "Default" / "Preferences"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        data["credentials_enable_service"] = False
        data.setdefault("profile", {})["password_manager_enabled"] = False
        data.setdefault("autofill", {}).update(profile_enabled=False, credit_card_enabled=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
    except (OSError, ValueError, AttributeError):
        pass


def _clean_locks(profile: Path) -> None:
    """Remove a stale singleton lock, only when no process uses the profile."""
    if host_browser._pids(str(profile)):
        return
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            (profile / name).unlink()
        except OSError:
            pass


def _listeners(p: int) -> list:
    try:
        out = subprocess.run(["lsof", "-nP", f"-iTCP:{p}", "-sTCP:LISTEN", "-t"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(x) for x in out.split() if x.isdigit()]


def _command(pid: int) -> str:
    try:
        return subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True,
                              text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _answers(p: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{p}/json/version", timeout=1.5) as r:
            return "webSocketDebuggerUrl" in json.load(r)
    except (OSError, ValueError):
        return False


def _owned() -> bool:
    """True when the debug port answers and the process listening on it runs with our profile."""
    p = port()
    if not _answers(p):
        return False
    needle = f"--user-data-dir={profile_dir()}"
    return any(needle in _command(pid) for pid in _listeners(p))


def running() -> bool:
    return _owned()


def _launch() -> None:
    target = host_browser._resolve()
    if target is None:
        raise RuntimeError("no browser")
    kind, path = target
    args = launch_args()
    if sys.platform == "darwin" and kind == "app":
        subprocess.run(["/usr/bin/open", "-g", "-n", "-a", path, "--args", *args], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15)
    elif kind == "bin":
        subprocess.Popen([path, *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    else:
        raise RuntimeError("no browser")


def _paused() -> bool:
    from . import vault  # lazy: vault asks this module for its state
    return vault.is_paused()


def stop() -> None:
    """Quit the browser (its profile and logins stay on disk). Used when the user pauses account access."""
    with _lock:
        pid = host_browser._main_pid(str(profile_dir()))
        if pid:
            host_browser._signal([pid], signal.SIGTERM)


def ensure() -> bool:
    """Start the browser if needed and wait until its CDP port is ours. Never raises; False on failure or while paused."""
    global _checked_at
    with _lock:
        if _paused():
            return False
        try:
            if time.monotonic() - _checked_at < _CHECK_EVERY and _owned():
                return True
            if _owned():
                _checked_at = time.monotonic()
                return True
            if _answers(port()):
                log.warning("hermes_app: port %s is used by another program; not using it", port())
                return False
            profile = profile_dir()
            profile.mkdir(parents=True, exist_ok=True)
            os.chmod(profile, 0o700)
            _clean_locks(profile)
            if not host_browser._pids(str(profile)):
                _prefs(profile)
            if not host_browser._pids(str(profile)):
                _launch()
            end = time.monotonic() + START_TIMEOUT
            while time.monotonic() < end:
                if _owned():
                    _checked_at = time.monotonic()
                    return True
                time.sleep(0.25)
            log.warning("hermes_app: the agent browser did not come up")
        except Exception:
            log.exception("hermes_app: starting the agent browser failed")
        _checked_at = 0.0
        return False


def _configured_elsewhere() -> bool:
    """True when the operator set another BROWSER_CDP_URL or browser.cdp_url."""
    env = os.environ.get("BROWSER_CDP_URL", "").strip()
    if env and env != cdp_url():
        return True
    try:
        from hermes_cli.config import load_config
        return bool(str((load_config().get("browser") or {}).get("cdp_url") or "").strip())
    except Exception:
        return False


def _workspace(task_id) -> Path | None:
    """The exec workspace of a task, as ``browser_use_cli._workspace_dir`` names it."""
    raw = os.environ.get("BH_AGENT_WORKSPACE")
    if raw:
        return Path(raw)
    try:
        from hermes_constants import get_hermes_home
        home = Path(get_hermes_home())
    except Exception:
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    safe = _TASK_ID_UNSAFE.sub("_", str(task_id or "default"))[:80] or "default"
    return home / "cache" / "browser-use" / "workspace" / safe


def _version(text: str) -> int | None:
    first = text.split("\n", 1)[0].strip()
    if first.startswith(MARKER) and first[len(MARKER):].isdigit():
        return int(first[len(MARKER):])
    return None


def install_helpers(task_id=None) -> bool:
    """Copy the page helpers into the exec workspace when missing or an older copy of ours. Never touches the agent's own file."""
    try:
        ws = _workspace(task_id)
        if ws is None:
            return False
        src = HELPERS.read_text(encoding="utf-8")
        dest = ws / "agent_helpers.py"
        if dest.exists():
            have, ours = _version(dest.read_text(encoding="utf-8", errors="replace")), _version(src)
            if have is None or ours is None or have >= ours:
                return False
        ws.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        shutil.copyfile(HELPERS, tmp)
        os.replace(tmp, dest)
        return True
    except OSError:
        return False


def on_pre_tool_call(**kwargs):
    """Before a ``browser_*`` tool: start our browser, point Hermes at it, install the helpers. Never raises."""
    try:
        name = kwargs.get("tool_name")
        if not enabled() or not isinstance(name, str) or not name.startswith("browser_"):
            return None
        if ensure():
            if not _configured_elsewhere():
                os.environ["BROWSER_CDP_URL"] = cdp_url()
        elif os.environ.get("BROWSER_CDP_URL") == cdp_url():
            del os.environ["BROWSER_CDP_URL"]  # fall back to Hermes's own browser
        install_helpers(kwargs.get("task_id"))
    except Exception:
        log.exception("hermes_app: browser hook failed")
    return None
