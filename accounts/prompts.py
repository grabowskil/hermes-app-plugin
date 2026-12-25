"""Pending in-app prompts (a code, a login) that block an agent thread until the user answers.

Memory only. Answers are handed to the waiting thread once and dropped here; values are never
logged. ``current`` returns the contract's activity ``prompt`` shape and never any value.
"""
import logging
import threading
import time
import uuid

log = logging.getLogger(__name__)

KINDS = ("code", "login")
MAX_VALUE = 1024
_POLL_S = 0.5

_lock = threading.Lock()
_pending: dict[str, "_Prompt"] = {}
_emitter = None


class _Prompt:
    def __init__(self, kind: str, site: str, session_id: str, timeout: float):
        self.id = uuid.uuid4().hex
        self.kind = kind
        self.site = site
        self.session_id = session_id
        self.expires_at = time.time() + timeout
        self.event = threading.Event()
        self.body: dict | None = None


def set_emitter(fn) -> None:
    """``fn({"id","kind","site","session_id"})`` runs once per new prompt (plugin event)."""
    global _emitter
    _emitter = fn


def _interrupted() -> bool:
    try:
        from tools.interrupt import is_interrupted
        return bool(is_interrupted())
    except Exception:
        return False


def ask(kind: str, site: str, session_id: str, timeout: float = 300) -> dict | None:
    """Block until answered; the answer dict, or None when cancelled, timed out or interrupted."""
    if kind not in KINDS:
        raise ValueError("bad prompt kind")
    prompt = _Prompt(kind, str(site)[:255], str(session_id or ""), timeout)
    with _lock:
        _pending[prompt.id] = prompt
    try:
        if _emitter is not None:
            try:
                _emitter({"id": prompt.id, "kind": kind, "site": prompt.site, "session_id": prompt.session_id})
            except Exception:
                log.warning("hermes_app: prompt emitter failed", exc_info=True)
        deadline = time.monotonic() + timeout
        while not prompt.event.is_set():
            left = deadline - time.monotonic()
            if left <= 0 or _interrupted():
                return None
            prompt.event.wait(min(_POLL_S, left))
        with _lock:
            body, prompt.body = prompt.body, None
        if not body or body.get("cancel"):
            return None
        return body
    finally:
        with _lock:
            _pending.pop(prompt.id, None)
            prompt.body = None


def _check(kind: str, body) -> dict:
    """The accepted shape for a prompt kind; ValueError otherwise (the message never holds a value)."""
    if not isinstance(body, dict):
        raise ValueError("bad body")
    if body.get("cancel") is True:
        return {"cancel": True}
    fields = ("code",) if kind == "code" else ("identifier", "password")
    out = {}
    for name in fields:
        value = body.get(name)
        if not isinstance(value, str) or not value or len(value) > MAX_VALUE:
            raise ValueError(f"bad {name}")
        out[name] = value
    return out


def answer(prompt_id: str, body) -> bool:
    """Hand an answer to the waiting thread. False when the prompt is gone; ValueError on a bad body."""
    with _lock:
        prompt = _pending.get(prompt_id)
        if prompt is None or prompt.event.is_set():
            return False
        prompt.body = _check(prompt.kind, body)
    prompt.event.set()
    return True


def current(session_id: str) -> dict | None:
    """The oldest open prompt of a session in the activity ``prompt`` shape, else None."""
    with _lock:
        for prompt in _pending.values():
            if prompt.session_id == session_id and not prompt.event.is_set():
                return {"id": prompt.id, "kind": prompt.kind, "site": prompt.site, "expires_at": prompt.expires_at}
    return None
