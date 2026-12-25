import json
import sys
import types

import pytest

from hermes_app import host_browser
from hermes_app.accounts import browser, confirm

PROFILE_ARG = "--user-data-dir="
REAL_CONFIGURED = browser._configured_elsewhere


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_APP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_APP_ACCOUNTS", "1")
    monkeypatch.delenv("BROWSER_CDP_URL", raising=False)
    monkeypatch.delenv("BH_AGENT_WORKSPACE", raising=False)
    monkeypatch.delenv("HERMES_APP_BROWSER_PORT", raising=False)
    monkeypatch.setattr(browser, "_checked_at", 0.0)
    monkeypatch.setattr(browser, "_configured_elsewhere", lambda: False)
    confirm._grants.clear()


def test_enabled_flag(monkeypatch):
    for value, expected in (("1", True), ("true", True), ("YES", True), ("0", False), ("", False)):
        monkeypatch.setenv("HERMES_APP_ACCOUNTS", value)
        assert browser.enabled() is expected
    monkeypatch.delenv("HERMES_APP_ACCOUNTS")
    assert not browser.enabled()


def test_launch_arguments(monkeypatch):
    args = browser.launch_args()
    assert f"{PROFILE_ARG}{browser.profile_dir()}" in args
    assert "--remote-debugging-port=9333" in args
    assert "--remote-debugging-address=127.0.0.1" in args
    assert "--use-mock-keychain" not in args
    assert "--no-first-run" in args and "--no-default-browser-check" in args
    monkeypatch.setenv("HERMES_APP_BROWSER_PORT", "9555")
    assert "--remote-debugging-port=9555" in browser.launch_args()
    assert browser.cdp_url() == "http://127.0.0.1:9555"


def test_macos_launch_does_not_steal_focus(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(host_browser, "_resolve", lambda: ("app", "/Applications/X.app"))
    monkeypatch.setattr(browser.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    browser._launch()
    assert calls[0][:6] == ["/usr/bin/open", "-g", "-n", "-a", "/Applications/X.app", "--args"]


def test_ownership_checks_profile_of_listener(monkeypatch):
    monkeypatch.setattr(browser, "_answers", lambda p: True)
    monkeypatch.setattr(browser, "_listeners", lambda p: [42])
    monkeypatch.setattr(browser, "_command", lambda pid: "chrome --user-data-dir=/somewhere/else")
    assert not browser.running()
    monkeypatch.setattr(browser, "_command", lambda pid: f"chrome {PROFILE_ARG}{browser.profile_dir()} --x")
    assert browser.running()
    monkeypatch.setattr(browser, "_answers", lambda p: False)
    assert not browser.running()


def test_ensure_refuses_foreign_port(monkeypatch):
    launched = []
    monkeypatch.setattr(browser, "_owned", lambda: False)
    monkeypatch.setattr(browser, "_answers", lambda p: True)
    monkeypatch.setattr(browser, "_launch", lambda: launched.append(1))
    assert browser.ensure() is False and not launched


def test_ensure_starts_and_waits(monkeypatch):
    state = {"up": False, "launched": 0}
    monkeypatch.setattr(browser, "_owned", lambda: state["up"])
    monkeypatch.setattr(browser, "_answers", lambda p: state["up"])
    monkeypatch.setattr(host_browser, "_pids", lambda profile: [])

    def launch():
        state["launched"] += 1
        state["up"] = True

    monkeypatch.setattr(browser, "_launch", launch)
    assert browser.ensure() is True and state["launched"] == 1
    assert oct(browser.profile_dir().stat().st_mode & 0o777) == "0o700"
    prefs = json.loads((browser.profile_dir() / "Default" / "Preferences").read_text())
    assert prefs["credentials_enable_service"] is False
    assert browser.ensure() is True and state["launched"] == 1


def test_ensure_times_out_without_raising(monkeypatch):
    monkeypatch.setattr(browser, "START_TIMEOUT", 0.3)
    monkeypatch.setattr(browser, "_owned", lambda: False)
    monkeypatch.setattr(browser, "_answers", lambda p: False)
    monkeypatch.setattr(host_browser, "_pids", lambda profile: [])
    monkeypatch.setattr(browser, "_launch", lambda: None)
    assert browser.ensure() is False
    monkeypatch.setattr(browser, "_launch", lambda: (_ for _ in ()).throw(RuntimeError("no browser")))
    assert browser.ensure() is False


def test_stale_lock_only_removed_when_unused(monkeypatch):
    profile = browser.profile_dir()
    profile.mkdir(parents=True)
    (profile / "SingletonLock").symlink_to("host-123")
    monkeypatch.setattr(host_browser, "_pids", lambda p: [7])
    browser._clean_locks(profile)
    assert (profile / "SingletonLock").is_symlink()
    monkeypatch.setattr(host_browser, "_pids", lambda p: [])
    browser._clean_locks(profile)
    assert not (profile / "SingletonLock").is_symlink()


def test_hook_sets_and_clears_env(monkeypatch):
    ok = {"v": True}
    monkeypatch.setattr(browser, "ensure", lambda: ok["v"])
    browser.on_pre_tool_call(tool_name="browser_exec", task_id="t")
    assert browser.os.environ["BROWSER_CDP_URL"] == "http://127.0.0.1:9333"
    ok["v"] = False
    browser.on_pre_tool_call(tool_name="browser_navigate", task_id="t")
    assert "BROWSER_CDP_URL" not in browser.os.environ


def test_hook_leaves_operator_value_and_other_tools(monkeypatch):
    monkeypatch.setattr(browser, "ensure", lambda: True)
    monkeypatch.setattr(browser, "_configured_elsewhere", REAL_CONFIGURED)
    monkeypatch.setenv("BROWSER_CDP_URL", "http://10.0.0.1:9222")
    browser.on_pre_tool_call(tool_name="browser_exec", task_id="t")
    assert browser.os.environ["BROWSER_CDP_URL"] == "http://10.0.0.1:9222"
    monkeypatch.delenv("BROWSER_CDP_URL")
    monkeypatch.setattr(browser, "_configured_elsewhere", lambda: True)
    browser.on_pre_tool_call(tool_name="browser_exec", task_id="t")
    assert "BROWSER_CDP_URL" not in browser.os.environ
    monkeypatch.setattr(browser, "_configured_elsewhere", lambda: False)
    browser.on_pre_tool_call(tool_name="terminal", task_id="t")
    assert "BROWSER_CDP_URL" not in browser.os.environ
    monkeypatch.setenv("HERMES_APP_ACCOUNTS", "0")
    browser.on_pre_tool_call(tool_name="browser_exec", task_id="t")
    assert "BROWSER_CDP_URL" not in browser.os.environ


def test_hook_never_raises(monkeypatch):
    monkeypatch.setattr(browser, "ensure", lambda: 1 / 0)
    assert browser.on_pre_tool_call(tool_name="browser_exec") is None


def test_helpers_copied_and_updated_but_not_the_agents_own(tmp_path, monkeypatch):
    ws = tmp_path / "home" / "cache" / "browser-use" / "workspace" / "task_1"
    dest = ws / "agent_helpers.py"
    assert browser.install_helpers("task/1") is True
    assert dest.read_text() == browser.HELPERS.read_text()
    assert browser.install_helpers("task/1") is False  # same version
    dest.write_text("# hermes_app agent_helpers v0\nold = 1\n")
    assert browser.install_helpers("task/1") is True
    assert dest.read_text() == browser.HELPERS.read_text()
    dest.write_text("def mine():\n    pass\n")
    assert browser.install_helpers("task/1") is False
    assert dest.read_text() == "def mine():\n    pass\n"
    monkeypatch.setenv("BH_AGENT_WORKSPACE", str(tmp_path / "ws"))
    assert browser.install_helpers("x") is True and (tmp_path / "ws" / "agent_helpers.py").is_file()


def test_helpers_file_has_marker_and_compiles():
    text = browser.HELPERS.read_text()
    assert browser._version(text) is not None
    compile(text, "agent_helpers.py", "exec")


# --- confirm ---

def _consent(monkeypatch, answer, seen=None):
    module = types.ModuleType("tools.approval_prompt")

    def request(message, description, **kw):
        if seen is not None:
            seen.append((message, description))
        return answer

    module.request_elicitation_consent = request
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.approval_prompt", module)


def test_confirm_card_text_and_grant_lifecycle(monkeypatch):
    seen = []
    _consent(monkeypatch, "accept", seen)
    out = json.loads(confirm.handle({"action": "Place order", "site": "www.shop.example", "amount": "23,99 EUR"},
                                    session_id="s1"))
    assert out == {"approved": True}
    assert seen[0][0] == "Place order on www.shop.example: 23,99 EUR"
    assert confirm._consume("s1") is True
    assert confirm._consume("s1") is False  # single use


def test_grant_expires_and_is_per_session(monkeypatch):
    confirm._grant("s1")
    assert confirm._consume("s2") is False
    now = confirm.time.monotonic()
    monkeypatch.setattr(confirm.time, "monotonic", lambda: now + confirm.GRANT_TTL + 1)
    assert confirm._consume("s1") is False


@pytest.mark.parametrize("answer", ["decline", "cancel"])
def test_declined_stores_no_grant(monkeypatch, answer):
    _consent(monkeypatch, answer)
    out = json.loads(confirm.handle({"action": "Pay", "site": "a.example"}, session_id="s1"))
    assert out == {"approved": False}
    assert confirm._consume("s1") is False


def test_confirm_fails_closed(monkeypatch):
    monkeypatch.setitem(sys.modules, "tools.approval_prompt", None)
    assert json.loads(confirm.handle({"action": "Pay", "site": "a.example"}))["approved"] is False
    assert json.loads(confirm.handle({"action": "Pay"}))["approved"] is False


def _exec(code, sid="s1"):
    return confirm.on_pre_tool_call(tool_name="browser_exec", args={"code": code}, session_id=sid)


@pytest.mark.parametrize("code", [
    'click("Place order")',
    "click('Jetzt kaufen')",
    "click('Zahlungspflichtig bestellen')",
    "js(\"[...document.querySelectorAll('button')].find(b => /buy now/i.test(b.innerText)).click()\")",
    "js('document.querySelector(\"#placeOrder\").click()')",
    "js('document.getElementById(\"bid-form\").requestSubmit(); /* Gebot abgeben */')",
    "js(\"fetch('/checkout/pay', {method: 'POST', body: 'x'})\")",
    "js('document.forms[0].submit()  // checkout form')",
    "click('Sofort kaufen')",
])
def test_tripwire_hits(code):
    out = _exec(code)
    assert out["action"] == "block" and "app_confirm" in out["message"]


@pytest.mark.parametrize("code", [
    "print('place order' in read())",
    "text = js('document.body.innerText')\nprint('Jetzt kaufen' in text)",
    "outline()",
    "click('Search')\nprint(read())",
    "open_page('https://www.shop.example/s?q=buy+now')",
    "js(\"document.body.innerText.includes('zahlungspflichtig')\")",
    "fill('Search', 'kaufen')",
    "# click('Place order')\nread()",
])
def test_tripwire_passes_reading(code):
    assert _exec(code) is None


def test_tripwire_grant_is_consumed_once():
    code = "click('Place order')"
    assert _exec(code)["action"] == "block"
    confirm._grant("s1")
    assert _exec(code) is None
    assert _exec(code)["action"] == "block"


def test_tripwire_scope(monkeypatch):
    assert confirm.on_pre_tool_call(tool_name="terminal", args={"code": "click('Place order')"}, session_id="s") is None
    assert confirm.on_pre_tool_call(tool_name="browser_exec", args=None, session_id="s") is None
    monkeypatch.setenv("HERMES_APP_ACCOUNTS", "0")
    assert _exec("click('Place order')") is None
