"""``app_confirm``: the user approves money and irreversible actions in the app, plus a tripwire.

The tool asks through Hermes's elicitation consent (an approval card in the app). An approval stores a
single-use grant for the session (10 minutes). ``on_pre_tool_call`` blocks ``browser_exec`` code that
acts on an order, payment or bid unless a grant exists, and consumes it. It stops a model that slips,
not a hijacked one.
"""
import json
import logging
import re
import threading
import time

from . import browser

log = logging.getLogger(__name__)

TOOL = "app_confirm"
GRANT_TTL = 600
WINDOW = 300  # characters between a checkout phrase and the action on it

SCHEMA = {
    "name": TOOL,
    "description": (
        "Ask the user to approve an action in the app. Required before placing an order, paying, bidding, "
        "cancelling, sending a message as the user or changing account data. State the exact total in "
        "amount. One approval covers one action. When it is declined, do not retry and do not look for "
        "another way. Returns {\"approved\": true|false}."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": "What the user approves, as a verb phrase the card shows: \"Place order\", \"Cancel order\". Never just \"confirm\"."},
            "site": {"type": "string", "description": "Host of the site, e.g. www.shop.example."},
            "amount": {"type": "string", "description": "Exact total with currency, e.g. \"23,99 EUR\"."},
            "details": {"type": "string", "description": "Item, address or other facts the user should check."},
        },
        "required": ["action", "site"],
    },
}

_lock = threading.Lock()
_grants: dict = {}  # session id -> expiry (monotonic)


def _grant(session_id: str) -> None:
    with _lock:
        _grants[session_id or ""] = time.monotonic() + GRANT_TTL


def _consume(session_id: str) -> bool:
    with _lock:
        expiry = _grants.pop(session_id or "", 0)
    return expiry > time.monotonic()


def _one_line(value, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _host(site: str) -> str:
    """The host of a URL; anything else as it is."""
    return re.sub(r"^https?://", "", site, flags=re.I).split("/", 1)[0][:120]


def handle(args: dict, session_id: str = "", **_) -> str:
    """Tool handler: asks the user and returns ``{"approved": bool}``. Declines on any failure."""
    args = args or {}
    action, site = _one_line(args.get("action"), 80), _host(_one_line(args.get("site"), 200))
    if not action or not site:
        return json.dumps({"approved": False, "error": "action and site are required"})
    amount = _one_line(args.get("amount"), 40)
    message = f"{action} on {site}" + (f": {amount}" if amount else "")
    description = _one_line(args.get("details"), 400) or "Hermes asks for your approval."
    try:
        from tools.approval_prompt import request_elicitation_consent
        approved = request_elicitation_consent(message, description) == "accept"
    except Exception:
        log.exception("hermes_app: confirmation failed")
        approved = False
    if approved:
        _grant(session_id)
    return json.dumps({"approved": approved})


# Phrases of a buy, pay or bid button or endpoint (English, German).
_PHRASE = re.compile(
    r"place[ _-]?(your[ _-]?)?order|submit[ _-]?order|confirm[ _-]?(and[ _-]?pay|order|purchase|payment)|"
    r"complete[ _-]?(your[ _-]?)?(order|purchase|checkout)|buy[ _-]?(it[ _-]?)?now|pay[ _-]?now|purchase[ _-]?now|"
    r"place[ _-]?bid|bid[ _-]?now|submit[ _-]?bid|"
    r"jetzt[ _-]?kaufen|sofort[ _-]?kaufen|\bkaufen\b|zahlungspflichtig|kostenpflichtig|jetzt[ _-]?bezahlen|"
    r"jetzt[ _-]?bestellen|\bbestellen\b|bestellung[ _-]?(abschicken|aufgeben)|\bbieten\b|gebot[ _-]?(abgeben|bestätigen)|jetzt[ _-]?bieten|"
    r"placeOrder|submitOrder|confirmOrder|buyNow|payNow|placeBid",
    re.I)
# Words that make a plain form submit or POST a checkout.
_FORMWORD = re.compile(r"checkout|payment|\border\b|bestell|zahlung|purchase|kasse", re.I)
_CLICK = re.compile(r"\bclick\s*\(|\.click\b|click_at_xy|dispatchEvent|\.press\s*\(|dispatch_key", re.I)
_SUBMIT = re.compile(r"\.submit\s*\(|requestSubmit|method\s*[:=]\s*['\"]POST|\bPOST\b", re.I)

NOTE = ("This action places an order, pays or bids, so it needs the user's approval. Call app_confirm "
        "with the action, the site and the exact total, then try once more. If it is declined, stop.")


def _near(a: re.Pattern, b: re.Pattern, code: str) -> bool:
    spans = [m.start() for m in b.finditer(code)]
    return any(abs(m.start() - s) <= WINDOW for m in a.finditer(code) for s in spans)


def looks_like_checkout(code: str) -> bool:
    """True when the code clicks, submits or posts something that reads like an order, payment or bid."""
    code = re.sub(r"(?m)^\s*#.*$", "", code)
    return _near(_PHRASE, _CLICK, code) or _near(_PHRASE, _SUBMIT, code) or _near(_FORMWORD, _SUBMIT, code)


def on_pre_tool_call(**kwargs):
    """Block ``browser_exec`` code that acts on a checkout unless the user approved. Never raises."""
    try:
        if not browser.enabled() or kwargs.get("tool_name") != "browser_exec":
            return None
        args = kwargs.get("args")
        code = args.get("code") if isinstance(args, dict) else None
        if not isinstance(code, str) or not looks_like_checkout(code):
            return None
        if _consume(kwargs.get("session_id") or ""):
            return None
        return {"action": "block", "message": NOTE}
    except Exception:
        log.exception("hermes_app: checkout check failed")
        return None
