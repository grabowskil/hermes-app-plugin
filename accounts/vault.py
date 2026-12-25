"""The agent's Bitwarden vault: connect, unattended unlock, sync, pause, path guard, prompt bridge.

Hermes' ``browser_vault`` tool does the filling. This module keeps the Hermes account's credentials
(API key and master password, 0600 in ``<data dir>/vault``) so the vault can be unlocked in process
on demand, also from cron. Secrets reach ``bw`` only through its environment, never argv, and never
appear in logs, errors or responses. A dedicated ``BITWARDENCLI_APPDATA_DIR`` keeps the CLI's state
away from the user's own.
"""
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .. import store
from . import prompts

log = logging.getLogger(__name__)

DEFAULT_SERVER = "https://vault.bitwarden.com"
SYNC_AFTER_S = 300
TIMEOUT_S = 60
BACKEND = "bitwarden"
_ENV_KEEP = ("PATH", "HOME", "TMPDIR", "TMP", "TEMP", "XDG_CONFIG_HOME", "LANG", "LC_ALL")
_EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_lock = threading.RLock()
_last_error: str | None = None


class VaultError(Exception):
    """A refusal or failure whose message is safe to show (secrets scrubbed)."""


# --- files ---------------------------------------------------------------------------------------


def _dir() -> Path:
    path = store.DATA_DIR / "vault"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _appdata() -> Path:
    return _dir() / "bw"


def _write(name: str, data: dict) -> None:
    """Atomic JSON write with mode 0600."""
    path = _dir() / name
    tmp = path.with_name(f".{name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _read(name: str) -> dict:
    try:
        data = json.loads((_dir() / name).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _state() -> dict:
    return _read("state.json")


def _save_state(**changes) -> None:
    _write("state.json", {**_state(), **changes})


def _connected() -> bool:
    return bool(_read("secret.json").get("password"))


def _apply_env() -> None:
    """Hermes' own bw backend passes this variable through, so both sides share one CLI state."""
    os.environ["BITWARDENCLI_APPDATA_DIR"] = str(_appdata())


# --- the bw CLI ----------------------------------------------------------------------------------


def _bw() -> str | None:
    return shutil.which("bw", path=os.pathsep.join([os.environ.get("PATH", ""), *_EXTRA_PATH]))


def _scrub(text: str, hidden=()) -> str:
    text = _ANSI.sub("", text or "")
    for value in hidden:
        if value:
            text = text.replace(value, "***")
    return " ".join(text.split())[:200]


def _run(args, appdata: Path, extra_env=None, hidden=()) -> subprocess.CompletedProcess:
    """Run bw with a minimal environment; the secrets in ``extra_env`` never touch argv."""
    binary = _bw()
    if not binary:
        raise VaultError("Bitwarden CLI (bw) not found")
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    env["PATH"] = os.pathsep.join([env.get("PATH", ""), *_EXTRA_PATH])
    env["NO_COLOR"] = "1"
    env["BITWARDENCLI_APPDATA_DIR"] = str(appdata)
    env.update(extra_env or {})
    try:
        return subprocess.run([binary, *args, "--nointeraction"], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise VaultError("bw timed out") from None
    except OSError:
        raise VaultError("bw could not be started") from None


def _step(args, appdata, extra_env=None, hidden=(), what="bw failed") -> str:
    proc = _run(args, appdata, extra_env, hidden)
    if proc.returncode != 0:
        raise VaultError(f"{what}: {_scrub(proc.stderr, hidden) or 'no details'}")
    return proc.stdout or ""


# --- connect, disconnect, sync, pause ------------------------------------------------------------


def _check_server(server) -> str:
    server = DEFAULT_SERVER if server in (None, "") else server
    if not isinstance(server, str) or len(server) > 200:
        raise ValueError("bad server")
    parts = urlsplit(server)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("server must be an https URL")
    return server.rstrip("/")


def _field(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ValueError(f"bad {name}")
    return value


def connect(server, client_id, client_secret, password) -> None:
    """Log in with the Hermes account's API key, verify the master password, sync, then store.

    Everything runs in a staging CLI state; it replaces the live one only on success, so a refused
    connect leaves an earlier connection untouched. Raises ValueError (bad input) or VaultError.
    """
    server = _check_server(server)
    client_id, client_secret, password = _field(client_id, "client_id"), _field(client_secret, "client_secret"), _field(password, "password")
    hidden = (client_id, client_secret, password)
    with _lock:
        stage = _dir() / f"bw-new-{secrets.token_hex(4)}"
        stage.mkdir(mode=0o700)
        try:
            _step(["config", "server", server], stage, what="server refused")
            _step(["login", "--apikey"], stage, {"BW_CLIENTID": client_id, "BW_CLIENTSECRET": client_secret},
                  hidden, "login refused")
            token = _step(["unlock", "--raw", "--passwordenv", "HERMES_BW_MASTER"], stage,
                          {"HERMES_BW_MASTER": password}, hidden, "unlock refused").strip()
            if not token:
                raise VaultError("unlock refused: no session")
            _step(["sync"], stage, {"BW_SESSION": token}, hidden + (token,), "sync failed")
            email = ""
            with contextlib.suppress(Exception):
                email = str(json.loads(_step(["status"], stage, {"BW_SESSION": token}, (token,))).get("userEmail") or "")
            _disconnect_locked(forget_secret=False)
            old = _appdata()
            if old.exists():
                shutil.rmtree(old, ignore_errors=True)
            os.replace(stage, old)
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        _write("secret.json", {"server": server, "client_id": client_id, "client_secret": client_secret,
                               "password": password})
        _save_state(server=server, email=email[:200], last_sync=time.time())
        _apply_env()
        _forget_error(None)
        _hermes_lock()
    ensure_unlocked()


def _hermes_lock() -> None:
    with contextlib.suppress(Exception):
        from agent.vault_backends import unlock
        unlock.lock(BACKEND)


def _forget_error(value) -> None:
    global _last_error
    _last_error = value


def _disconnect_locked(forget_secret: bool) -> None:
    _hermes_lock()
    if _bw() and _appdata().exists():
        with contextlib.suppress(Exception):
            _run(["logout"], _appdata())
    if forget_secret:
        shutil.rmtree(_appdata(), ignore_errors=True)
        (_dir() / "secret.json").unlink(missing_ok=True)
        _write("state.json", {"paused": bool(_state().get("paused"))})


def disconnect() -> None:
    """Log out, delete the stored secret and the CLI state."""
    with _lock:
        _disconnect_locked(forget_secret=True)
        _forget_error(None)


def set_paused(paused: bool) -> None:
    """Pausing locks the vault, blocks every ``browser_vault`` call and quits the signed-in browser until resumed."""
    with _lock:
        _save_state(paused=bool(paused))
        if paused:
            _hermes_lock()
            from . import browser
            browser.stop()


def is_paused() -> bool:
    return bool(_state().get("paused"))


def _backend():
    from agent.vault_backends.bitwarden import BitwardenLoginBackend
    return BitwardenLoginBackend({"binary_path": _bw() or ""})


def _unlocked() -> bool:
    try:
        from agent.vault_backends import unlock
        return unlock.is_unlocked(BACKEND)
    except Exception:
        return False


def _sync_now() -> None:
    from agent.vault_backends import unlock
    token = unlock.get_session_token(BACKEND)
    if not token:
        raise VaultError("locked")
    _step(["sync"], _appdata(), {"BW_SESSION": token}, (token,), "sync failed")
    _save_state(last_sync=time.time())


def ensure_unlocked(force_sync: bool = False) -> bool:
    """Unlock in process through Hermes' own backend when connected and not paused; sync when stale."""
    with _lock:
        if not _connected() or is_paused():
            return False
        _apply_env()
        secret = _read("secret.json")
        try:
            if not _unlocked():
                _backend().unlock(secret.get("password", ""))
            if force_sync or time.time() - float(_state().get("last_sync") or 0) > SYNC_AFTER_S:
                _sync_now()
            _forget_error(None)
            return True
        except Exception as exc:
            _forget_error(_scrub(str(exc), (secret.get("password", ""), secret.get("client_secret", ""))) or "unlock failed")
            log.warning("hermes_app: vault unlock failed")
            return False


def sync() -> None:
    ensure_unlocked(force_sync=True)


# --- status --------------------------------------------------------------------------------------


def _host(origin: str) -> str:
    return urlsplit(origin).hostname or origin


def _items() -> list[dict]:
    try:
        metas = _backend().list_items()
    except Exception:
        return []
    return [{"label": m.label, "site": _host(m.origin), "username": m.identifier or ""} for m in metas]


def _browser() -> dict:
    from . import browser
    return {"enabled": browser.enabled(), "running": browser.running()}


def status() -> dict:
    """The ``GET /vault`` body. Runs bw: call from an executor."""
    with _lock:
        state = _state()
        paused = bool(state.get("paused"))
        connected = _connected()
        ok = connected and ensure_unlocked()
        if not _bw() and not connected:
            kind = "missing_cli"
        elif not connected:
            kind = "not_connected"
        elif ok or paused:
            kind = "connected"
        else:
            kind = "error"
        bitwarden = {"status": kind, "server": state.get("server") if connected else None,
                     "email": state.get("email") if connected else None,
                     "unlocked": bool(ok and _unlocked()),
                     "last_sync": state.get("last_sync") if connected else None,
                     "detail": _last_error if kind == "error" else ("Bitwarden CLI (bw) not found" if kind == "missing_cli" else None)}
        return {"paused": paused, "browser": _browser(), "bitwarden": bitwarden,
                "items": _items() if bitwarden["unlocked"] else []}


# --- pre_tool_call: browser_vault gate and path guard --------------------------------------------

_PAUSED_MSG = "The vault is paused by the user. Do not try to log in; tell the user."
_NOT_CONNECTED_MSG = ("Bitwarden is not connected on this host. Tell the user to connect it in the app under "
                      "Settings, Accounts. Do not call unlock again.")
_GUARD_MSG = "Blocked: the vault, its CLI and the account browser profile are not available to the agent."
_GUARDED = {"terminal", "execute_code", "browser_exec", "read_file", "search_files", "write_file", "patch",
            "process", "edit_file", "apply_patch", "str_replace", "delete_file", "move_file", "copy_file"}
_BW_WORD = re.compile(r"(?:^|[;&|(`\n]|\$\(|\b(?:sudo|env|exec|command|xargs|nohup|time)\s)\s*(?:\w+=\S*\s+)*(?:\S*/)?bw(?=\s|$|[;&|)`])"
                      r"|[\"']bw[\"']")
_MARKERS = ("BW_SESSION", "BITWARDENCLI_APPDATA_DIR", "BW_CLIENTSECRET", "hermes_app/vault",
            "hermes_app/browser-profile", ".hermes/vault")


def _strings(value, depth=0):
    if isinstance(value, str):
        yield value
    elif depth < 6 and isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k, depth + 1)
            yield from _strings(v, depth + 1)
    elif depth < 6 and isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v, depth + 1)


def _needles() -> tuple[str, ...]:
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    base = store.DATA_DIR
    return tuple(str(p) for p in (base / "vault", base / "browser-profile", home / "vault")) + _MARKERS


def _hits_guard(args) -> bool:
    needles = _needles()
    for text in _strings(args):
        if any(n in text for n in needles) or _BW_WORD.search(text):
            return True
    return False


def _tool_names(tool_name, args) -> set[str]:
    """The tool plus, for the deferred ``tool_call`` bridge, the tools it wraps."""
    names = {tool_name}
    if tool_name == "tool_call" and isinstance(args, dict):
        entries = [args] + [e for e in (args.get("calls") or []) if isinstance(e, dict)]
        for entry in entries:
            for key in ("name", "tool", "tool_name"):
                if isinstance(entry.get(key), str):
                    names.add(entry[key])
    return names


def on_pre_tool_call(**kwargs):
    """Block ``browser_vault`` while paused, unlock it otherwise, and keep the agent off the vault files."""
    try:
        tool_name, args = kwargs.get("tool_name"), kwargs.get("args") or {}
        if not isinstance(tool_name, str):
            return None
        names = _tool_names(tool_name, args)
        if "browser_vault" in names:
            if is_paused():
                return {"action": "block", "message": _PAUSED_MSG}
            if not ensure_unlocked() and isinstance(args, dict) and args.get("action") == "unlock":
                return {"action": "block", "message": _last_error or _NOT_CONNECTED_MSG}
            return None
        if names & _GUARDED or tool_name == "tool_call":
            if _hits_guard(args):
                return {"action": "block", "message": _GUARD_MSG}
        return None
    except Exception:
        log.exception("hermes_app: vault hook failed")
        return None


# --- prompt bridge: codes and logins asked in the app --------------------------------------------


def _app_run() -> bool:
    """A live app run: platform api_server, not cron or -q, with a gateway notify callback."""
    try:
        from tools import approval as approval_mod, approval_context as ctx
        if ctx._get_session_platform() != "api_server":
            return False
        if ctx._is_cron_approval_context() or ctx._is_single_query_approval_context():
            return False
        return approval_mod._gateway_notify_cb(ctx.get_current_session_key()) is not None
    except Exception:
        return False


def _session_id() -> str:
    with contextlib.suppress(Exception):
        from tools import approval_context as ctx
        return ctx._approval_session_id.get() or ctx.get_current_session_key()
    return ""


def _code_prompt(site, hint=""):
    body = prompts.ask("code", _host(str(site)), _session_id())
    return body["code"] if body else ""


def _login_prompt(origin, label=""):
    body = prompts.ask("login", _host(str(origin)), _session_id())
    return {"identifier": body["identifier"], "password": body["password"]} if body else None


def install_prompt_bridge() -> bool:
    """Let Hermes' code and login prompts reach the app in live app runs. Idempotent; False when Hermes differs."""
    try:
        from agent.vault_backends import unlock
    except Exception:
        log.warning("hermes_app: vault prompt bridge not installed (module missing)")
        return False
    names = ("can_prompt_here", "get_code_prompt_callback", "get_save_login_prompt_callback")
    if any(not callable(getattr(unlock, n, None)) for n in names):
        log.warning("hermes_app: vault prompt bridge not installed (Hermes changed)")
        return False
    if getattr(unlock, "_hermes_app_bridge", False):
        return True
    can, code, save = (getattr(unlock, n) for n in names)
    unlock.can_prompt_here = lambda: bool(can()) or _app_run()
    unlock.get_code_prompt_callback = lambda: code() or (_code_prompt if _app_run() else None)
    unlock.get_save_login_prompt_callback = lambda: save() or (_login_prompt if _app_run() else None)
    unlock._hermes_app_bridge = True
    return True
