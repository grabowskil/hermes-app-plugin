# hermes_app agent_helpers v3
"""Text-first page helpers for browser_exec (copied into the exec workspace by the hermes_app plugin).

open_page, outline, click, fill, choose, read, capture_json, dismiss_cookies, blocked. They read the page
as compact text so a task needs few calls and no screenshots. Elements are numbered by ``outline``;
the numbers stay valid until the page navigates. Passwords go through ``browser_vault``, never ``fill``.
"""
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from browser_harness.helpers import (  # noqa: E402
    cdp, click_at_xy, current_tab, ensure_real_tab, goto_url, js, list_tabs, type_text, wait_for_load,
    wait_for_network_idle)
from browser_harness.helpers import fill_input as _fill_input, new_tab as _new_tab

NOTES_MAX = 4000

# Page-side library, installed once per document (``window.__hx``); refs live in ``H.refs``.
_LIB = r"""(function(){
if (window.__hx && window.__hx.v === 1) return window.__hx;
const H = {v: 1, refs: [], ids: new Map()};
const SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],' +
  '[role=checkbox],[role=radio],[role=tab],[role=menuitem],[role=switch],[role=combobox],[role=option],' +
  '[role=textbox],[contenteditable=""],[contenteditable=true],[onclick]';
const t = H.t = s => (s || '').replace(/\s+/g, ' ').trim();
H.all = function(root, sel, out) {
  out = out || [];
  root.querySelectorAll(sel).forEach(e => out.push(e));
  root.querySelectorAll('*').forEach(e => {
    if (e.shadowRoot) H.all(e.shadowRoot, sel, out);
    if (e.tagName === 'IFRAME' || e.tagName === 'FRAME') {
      try { if (e.contentDocument) H.all(e.contentDocument, sel, out); } catch (_) {}
    }
  });
  return out;
};
H.vis = function(e) {
  const r = e.getBoundingClientRect();
  if (r.width < 1 || r.height < 1) return false;
  const w = e.ownerDocument.defaultView;
  const s = w && w.getComputedStyle(e);
  return !!s && s.visibility !== 'hidden' && s.display !== 'none';
};
H.off = function(e) {
  let x = 0, y = 0, w = e.ownerDocument.defaultView;
  while (w && w !== w.top && w.frameElement) {
    const f = w.frameElement, r = f.getBoundingClientRect();
    x += r.left + f.clientLeft; y += r.top + f.clientTop; w = w.parent;
  }
  return [x, y];
};
H.inView = function(e) {
  const r = e.getBoundingClientRect(), o = H.off(e), T = window.top || window;
  return r.bottom + o[1] > 0 && r.top + o[1] < T.innerHeight && r.right + o[0] > 0 && r.left + o[0] < T.innerWidth;
};
H.secret = function(e) {
  if (e.tagName !== 'INPUT') return false;
  const ty = (e.type || '').toLowerCase(), ac = (e.getAttribute('autocomplete') || '').toLowerCase();
  return ty === 'password' || ac.includes('cc-') || ac.includes('one-time-code');
};
H.role = function(e) {
  const r = e.getAttribute('role'); if (r) return r;
  const g = e.tagName;
  if (g === 'A') return 'link';
  if (g === 'BUTTON') return 'button';
  if (g === 'SELECT') return 'select';
  if (g === 'TEXTAREA') return 'textbox';
  if (g === 'SUMMARY') return 'summary';
  if (g === 'INPUT') {
    const ty = (e.type || 'text').toLowerCase();
    if (['submit', 'button', 'reset', 'image'].includes(ty)) return 'button';
    if (ty === 'checkbox' || ty === 'radio' || ty === 'password' || ty === 'file') return ty;
    return 'input';
  }
  return e.isContentEditable ? 'textbox' : 'clickable';
};
H.name = function(e) {
  let n = e.getAttribute('aria-label');
  if (!n) {
    const lb = e.getAttribute('aria-labelledby'), root = e.getRootNode();
    if (lb && root.getElementById) n = lb.split(/\s+/).map(i => { const x = root.getElementById(i); return x ? x.textContent : ''; }).join(' ');
  }
  if (!n && e.labels && e.labels.length) n = [...e.labels].map(l => l.textContent).join(' ');
  const g = e.tagName;
  if (!n && g === 'INPUT') {
    const ty = (e.type || '').toLowerCase();
    n = ['submit', 'button', 'reset'].includes(ty) ? e.value : (e.placeholder || e.title || e.name);
  }
  if (!n && (g === 'TEXTAREA' || g === 'SELECT')) n = e.placeholder || e.title || e.name;
  if (!n) n = e.innerText || e.textContent;
  if (!n) n = e.title || ((e.querySelector && e.querySelector('img[alt]')) || {}).alt || '';
  n = t(n);
  return n.length > 60 ? n.slice(0, 57) + '...' : n;
};
H.state = function(e) {
  const g = e.tagName, p = [];
  if (g === 'INPUT' || g === 'TEXTAREA') {
    const ty = (e.type || 'text').toLowerCase();
    if (ty === 'checkbox' || ty === 'radio') p.push(e.checked ? 'checked' : 'unchecked');
    else if (ty === 'file') {}
    else if (H.secret(e)) p.push(e.value ? 'filled' : 'empty');
    else if (e.value) p.push('=' + JSON.stringify(e.value.slice(0, 40)));
  } else if (g === 'SELECT') {
    const o = e.selectedOptions[0];
    p.push('=' + JSON.stringify(o ? t(o.text).slice(0, 40) : ''));
    p.push('options: ' + [...e.options].slice(0, 8).map(o => t(o.text).slice(0, 24)).join('|') + (e.options.length > 8 ? '|...' : ''));
  }
  if (e.disabled || e.getAttribute('aria-disabled') === 'true') p.push('disabled');
  if (e.required) p.push('required');
  const ex = e.getAttribute('aria-expanded'); if (ex) p.push(ex === 'true' ? 'expanded' : 'collapsed');
  if (e.getAttribute('aria-checked') === 'true' || e.getAttribute('aria-selected') === 'true') p.push('on');
  if (g === 'A') {
    try {
      const u = new URL(e.href);
      if (u.protocol.startsWith('http')) p.push((u.origin === location.origin ? '' : u.host) + (u.pathname + u.search).slice(0, 50));
    } catch (_) {}
  }
  return p.join(' ');
};
H.list = function() {
  const seen = new Set(), out = [];
  H.all(document, SEL).forEach(e => { if (!seen.has(e) && H.vis(e)) { seen.add(e); out.push(e); } });
  return out;
};
H.id = function(e) {
  if (!H.ids.has(e)) { H.ids.set(e, H.refs.length); H.refs.push(e); }
  return H.ids.get(e);
};
H.find = function(spec, keep) {
  if (typeof spec === 'number') { const e = H.refs[spec]; return e && e.isConnected ? e : null; }
  const q = t(spec).toLowerCase();
  let c = H.list();
  if (keep) c = c.filter(keep);
  const n = c.map(e => [e, H.name(e).toLowerCase()]);
  const hit = n.find(x => x[1] === q) || n.find(x => x[1].includes(q));
  if (hit) return hit[0];
  if (/^[#.\[]|[>\]]/.test(spec)) { try { const s = H.all(document, spec).find(x => !keep || keep(x)); if (s) return s; } catch (_) {} }
  if (keep) return null;
  let best = null;  // plain element whose own text matches
  H.all(document, '*').forEach(e => {
    if (!H.vis(e) || e.children.length > 3) return;
    if (t(e.innerText).toLowerCase() === q && (!best || e.contains(best) === false && best.contains(e))) best = e;
  });
  return best;
};
H.describe = function(e) { return H.role(e) + ' ' + JSON.stringify(H.name(e)); };
H.hit = function(e) {
  const d = e.ownerDocument, r = e.getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + r.height / 2;
  let h = d.elementFromPoint(cx, cy);
  while (h && h.shadowRoot) { const h2 = h.shadowRoot.elementFromPoint(cx, cy); if (!h2 || h2 === h) break; h = h2; }
  const ok = !!h && (h === e || e.contains(h) || (e.labels && [...e.labels].some(l => l === h || l.contains(h))));
  const o = H.off(e);
  return {ok: ok, x: cx + o[0], y: cy + o[1]};
};
H.press = function(e) {
  const w = e.ownerDocument.defaultView;
  e.focus && e.focus();
  ['pointerdown', 'mousedown', 'pointerup', 'mouseup'].forEach(k => {
    const C = k.startsWith('pointer') && w.PointerEvent ? w.PointerEvent : w.MouseEvent;
    e.dispatchEvent(new C(k, {bubbles: true, cancelable: true, view: w}));
  });
  e.click();
};
return window.__hx = H;
})()"""


def _hx(body):
    """Run ``body`` (JS statements, ``H`` is the page library; ``return`` a JSON-able value)."""
    return js("(()=>{const H=" + _LIB + ",t=H.t;" + body + "})()")


def _host(url):
    host = (urlparse(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _site_notes(url):
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    host = _host(url)
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return ""
    try:
        while "." in host:  # global.shop.example falls back to shop.example
            path = Path(home) / "hermes_app" / "site-notes" / f"{host}.md"
            if path.is_file():
                return path.read_text(encoding="utf-8")[:NOTES_MAX]
            host = host.split(".", 1)[1]
    except OSError:
        pass
    return ""


def _close_twins(url):
    """Close other tabs on the same host: browser_vault fills the first one it finds, which may be an old one."""
    if not _host(url):
        return
    try:
        here = current_tab().get("targetId")
    except Exception:
        here = None
    for tab in list_tabs(include_chrome=False):
        if tab.get("targetId") != here and _host(tab.get("url")) == _host(url):
            try:
                cdp("Target.closeTarget", targetId=tab["targetId"])
            except Exception:
                pass


def new_tab(url="about:blank"):
    """Open url in a tab; a tab already on that host is reused."""
    try:
        if _host(url) and _host(current_tab().get("url")) == _host(url):
            _close_twins(url)
            _awake()
            goto_url(url)
            return current_tab()["targetId"]
    except Exception:
        pass
    _close_twins(url)
    tab = _new_tab(url)
    _awake()
    return tab


def fill_input(selector, text, clear_first=True, timeout=0.0):
    """The stock helper, made to work in a background window."""
    _awake()
    return _fill_input(selector, text, clear_first=clear_first, timeout=timeout)


def open_page(url):
    """Navigate the current tab to url, wait for it to settle, print site notes and the outline."""
    ensure_real_tab()
    _close_twins(url)
    _awake()
    goto_url(url)
    wait_for_load(15)
    wait_for_network_idle(4, 400)
    notes = _site_notes(js("location.href")) or _site_notes(url)
    if notes.strip():
        print("SITE NOTES:\n" + notes.strip() + "\n")
    print(outline())


def outline(limit=80):
    """The visible interactive elements as numbered lines, returned as text: ref role "name" state."""
    r = _hx("""
      const els = H.list().map(e => [H.inView(e) ? 0 : 1, H.id(e), e]);
      els.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
      return {url: location.href, title: document.title, total: els.length,
              lines: els.slice(0, %d).map(x => [x[0], x[1], H.role(x[2]), H.name(x[2]), H.state(x[2])])};
    """ % int(limit))
    out = [f"{r['url']} | {r['title']} | {r['total']} elements"]
    off = False
    for far, ref, role, name, state in r["lines"]:
        if far and not off:
            out.append("-- offscreen --")
            off = True
        out.append(f"{ref} {role} {json.dumps(name, ensure_ascii=False)}" + (f" {state}" if state else ""))
    if r["total"] > limit:
        out.append(f"... +{r['total'] - limit} more (outline(limit={r['total']}))")
    return "\n".join(out)


def _awake():
    """Show the agent's tab (the user may take over there) and let key events work in a background window."""
    try:
        cdp("Target.activateTarget", targetId=current_tab()["targetId"])
        cdp("Emulation.setFocusEmulationEnabled", enabled=True)
    except Exception:
        pass


def _spec(ref_or_text):
    s = str(ref_or_text).strip()
    return int(s) if s.isdigit() else s


# Buttons that spend money. The plugin's checkout check reads the code, so these are clicked by text only.
_BUY = (r"place (your )?order|submit order|confirm (and pay|order|purchase|payment)|complete (your )?(order|purchase|checkout)|"
        r"buy (it )?now|pay now|purchase now|place bid|bid now|submit bid|kaufen|zahlungspflichtig|kostenpflichtig|"
        r"jetzt bezahlen|bestellen\b|bestellung (abschicken|aufgeben)|\bbieten\b|gebot (abgeben|bestätigen)")


def click(ref_or_text):
    """Click an element by outline number, visible text or CSS selector, then wait for the page to settle."""
    _awake()
    by_name = re.search(_BUY, str(ref_or_text), re.I) is not None
    r = _hx("""
      const e = H.find(%s);
      if (!e) return {error: 'no such element (the page may have changed: run outline())'};
      const label = H.name(e) + ' ' + (e.value || '') + ' ' + (e.title || '');
      if (!%s && new RegExp(%s, 'i').test(label)) return {error: 'refused: ' + H.describe(e) +
        ' orders, pays or bids. Call app_confirm first, then click it by its full text.'};
      e.scrollIntoView({block: 'center', inline: 'center'});
      const h = H.hit(e), d = H.describe(e);
      if (h.ok) { H.press(e); return {mode: 'dom', d: d}; }
      return {mode: 'xy', d: d, x: h.x, y: h.y};
    """ % (json.dumps(_spec(ref_or_text)), json.dumps(by_name), json.dumps(_BUY)))
    if r.get("error"):
        print(r["error"])
        return False
    if r["mode"] == "xy":
        click_at_xy(r["x"], r["y"])
    time.sleep(0.3)
    wait_for_load(10)
    wait_for_network_idle(3, 300)
    print(f"clicked {r['d']} ({r['mode']}) -> {js('location.href')}")
    return True


def fill(ref_or_label, text):
    """Type text into an input by outline number, label or CSS selector; refuses password, card and code fields."""
    _awake()
    r = _hx("""
      const e = H.find(%s, x => ['INPUT', 'TEXTAREA'].includes(x.tagName) || x.isContentEditable);
      if (!e) return {error: 'no such input (the page may have changed: run outline())'};
      if (H.secret(e)) return {error: 'refused: ' + H.describe(e) + ' is a password, card or code field. Use browser_vault.'};
      if (!['INPUT', 'TEXTAREA'].includes(e.tagName) && !e.isContentEditable) return {error: H.describe(e) + ' is not an input'};
      e.scrollIntoView({block: 'center'});
      e.focus();
      const text = %s;
      let ok;
      if ('value' in e) {
        const P = e.ownerDocument.defaultView[e.tagName === 'TEXTAREA' ? 'HTMLTextAreaElement' : 'HTMLInputElement'].prototype;
        Object.getOwnPropertyDescriptor(P, 'value').set.call(e, text);
        e.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: text}));
        e.dispatchEvent(new Event('change', {bubbles: true}));
        ok = e.value === text;
      } else {
        e.ownerDocument.execCommand('selectAll');
        ok = e.ownerDocument.execCommand('insertText', false, text);
      }
      return {ok: ok, d: H.describe(e), x: H.hit(e).x, y: H.hit(e).y};
    """ % (json.dumps(_spec(ref_or_label)), json.dumps(text)))
    if r.get("error"):
        print(r["error"])
        return False
    if not r["ok"]:  # the page rewrote the value: type it for real
        click_at_xy(r["x"], r["y"])
        js("document.activeElement && document.activeElement.select && document.activeElement.select()")
        type_text(text)
    print(f"filled {r['d']}")
    return True


def choose(ref, option):
    """Pick an option in a select (or a listbox/combobox: click it, then the option text)."""
    r = _hx("""
      const e = H.find(%s);
      if (!e) return {error: 'no such element (the page may have changed: run outline())'};
      if (e.tagName !== 'SELECT') return {listbox: true};
      const q = %s.toLowerCase(), o = [...e.options];
      const hit = o.find(x => t(x.text).toLowerCase() === q || x.value.toLowerCase() === q) ||
                  o.find(x => t(x.text).toLowerCase().includes(q));
      if (!hit) return {error: 'no such option; options: ' + o.slice(0, 12).map(x => t(x.text)).join('|')};
      e.value = hit.value;
      e.dispatchEvent(new Event('input', {bubbles: true}));
      e.dispatchEvent(new Event('change', {bubbles: true}));
      return {ok: true, d: H.describe(e), v: t(hit.text)};
    """ % (json.dumps(_spec(ref)), json.dumps(str(option))))
    if r.get("error"):
        print(r["error"])
        return False
    if r.get("listbox"):
        return click(ref) and (time.sleep(0.3) or click(option))
    print(f"chose {r['v']!r} in {r['d']}")
    return True


def read(selector=None, limit=6000):
    """The main content as compact text, returned (tables as pipe rows, nav, footer and cookie banners dropped)."""
    r = _hx("""
      const BANNER = /(^|[\\s_-])(cookie|cookies|consent|gdpr|cmp|onetrust|usercentrics|didomi)([\\s_-]|$)/i;
      const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'SVG', 'TEMPLATE', 'NAV', 'FOOTER', 'HEAD', 'SELECT']);
      const BLOCK = new Set(['P', 'DIV', 'SECTION', 'ARTICLE', 'MAIN', 'UL', 'OL', 'LI', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6',
        'TR', 'FORM', 'FIELDSET', 'DETAILS', 'SUMMARY', 'BLOCKQUOTE', 'PRE', 'DL', 'DT', 'DD', 'FIGURE', 'FIGCAPTION', 'HR']);
      const sel = %s;
      const root = sel ? document.querySelector(sel) : (document.querySelector('main,[role=main]') || document.body);
      if (!root) return {error: 'no element matches ' + sel};
      const out = []; let line = '';
      const flush = () => { const x = t(line); if (x) out.push(x); line = ''; };
      const cell = c => t(c.innerText || c.textContent).slice(0, 80);
      function walk(n) {
        if (n.nodeType === 3) { line += n.nodeValue; return; }
        if (n.nodeType !== 1) return;
        const g = n.tagName.toUpperCase();
        if (SKIP.has(g) || n.getAttribute('aria-hidden') === 'true' || n.hidden) return;
        if (n !== root && g !== 'BODY' && BANNER.test((n.id || '') + ' ' + (typeof n.className === 'string' ? n.className : ''))) return;
        const s = n.ownerDocument.defaultView.getComputedStyle(n);
        if (s.display === 'none' || s.visibility === 'hidden') return;
        if (g === 'TABLE') {
          flush();
          [...n.querySelectorAll('tr')].slice(0, 60).forEach(tr => {
            const row = [...tr.children].map(cell).join(' | ');
            if (t(row.replace(/\\|/g, ''))) out.push(row);
          });
          return;
        }
        if (g === 'BR') { flush(); return; }
        if (g === 'IFRAME') { try { if (n.contentDocument && n.contentDocument.body) walk(n.contentDocument.body); } catch (_) {} return; }
        const block = BLOCK.has(g);
        if (block) flush();
        if (/^H[1-6]$/.test(g)) line += '#'.repeat(+g[1]) + ' ';
        if (g === 'LI') line += '- ';
        const kids = g === 'SLOT' && n.assignedNodes().length ? n.assignedNodes({flatten: true}) : n.childNodes;
        if (n.shadowRoot) n.shadowRoot.childNodes.forEach(walk); else kids.forEach(walk);
        if (block) flush();
      }
      walk(root); flush();
      const text = out.filter((x, i) => x !== out[i - 1]).join('\\n');
      return {text: text, title: document.title};
    """ % json.dumps(selector))
    if r.get("error"):
        return r["error"]
    text, limit = r["text"], int(limit)
    return (text[:limit] + (f"\n[+{len(text) - limit} chars; read(selector, limit=...)]" if len(text) > limit else ""))


def capture_json(url_part, action=None, timeout=10):
    """Run action (a callable or click text), return JSON bodies of fetch/XHR responses whose URL contains url_part."""
    from browser_harness.helpers import drain_events
    drain_events()
    if callable(action):
        action()
    elif action:
        click(action)
    seen, done, out = {}, set(), []
    deadline = time.time() + timeout
    while time.time() < deadline:
        for ev in drain_events():
            p, m = ev.get("params", {}), ev.get("method")
            rid = p.get("requestId")
            if m == "Network.responseReceived" and url_part in p.get("response", {}).get("url", "") \
                    and p.get("type") in ("XHR", "Fetch"):
                seen[rid] = (p["response"]["url"], ev.get("session_id"))
            elif m == "Network.loadingFinished" and rid in seen:
                done.add(rid)
        for rid in list(seen):
            if rid in done:
                url, sid = seen.pop(rid)
                try:
                    body = cdp("Network.getResponseBody", session_id=sid, requestId=rid)["body"]
                    out.append({"url": url, "json": json.loads(body)})
                except Exception:
                    pass
        if out and not seen:
            break
        time.sleep(0.15)
    return out


def dismiss_cookies():
    """Click the reject / only-necessary button of a cookie banner (German and English). Returns its text or None."""
    r = _hx("""
      const REJECT = /^(nur (notwendige|erforderliche|essenzielle|essentielle)|notwendige (cookies )?(akzeptieren|zulassen)|erforderliche (cookies )?(akzeptieren|zulassen)|(alle )?(cookies )?ablehnen|alle ablehnen|ablehnen|nicht zustimmen|reject( all)?|decline( all)?|deny( all)?|(use |accept )?(only )?(strictly )?(necessary|essential|required)( cookies)?( only)?|continue without (accepting|agreeing))\\b/i;
      const CONT = /cookie|consent|gdpr|cmp|onetrust|usercentrics|didomi|privacy|datenschutz/i;
      const inBanner = e => {
        for (let n = e; n; n = n.parentNode || n.host || (n.ownerDocument && n.ownerDocument.defaultView && n.ownerDocument.defaultView.frameElement)) {
          if (n.nodeType !== 1) continue;
          const sig = (n.id || '') + ' ' + (typeof n.className === 'string' ? n.className : '') + ' ' + (n.getAttribute('aria-label') || '');
          if (CONT.test(sig) || n.getAttribute('role') === 'dialog' || n.getAttribute('role') === 'alertdialog') return true;
          const p = n.ownerDocument.defaultView.getComputedStyle(n).position;
          if (p === 'fixed' || p === 'sticky') return true;
        }
        return false;
      };
      const c = H.all(document, 'button,a,[role=button],input[type=button],input[type=submit]').filter(e => H.vis(e) && inBanner(e));
      const text = e => t(e.innerText || e.value || e.getAttribute('aria-label') || '');
      const hit = c.find(e => REJECT.test(text(e)));
      if (!hit) return null;
      H.press(hit);
      return text(hit);
    """)
    print(f"cookie banner: clicked {r!r}" if r else "no cookie banner found")
    return r


def blocked():
    """Return "captcha", "code" or "login" when the page needs a human or the vault, else None."""
    return _hx("""
      const visible = sel => H.all(document, sel).some(H.vis);
      const body = t(document.body ? document.body.innerText : '').slice(0, 4000);
      if (visible('.g-recaptcha,.h-captcha,.cf-turnstile,#captcha,[id*=captcha i],iframe[src*=recaptcha],iframe[src*=hcaptcha],iframe[src*=turnstile],iframe[src*=arkoselabs],iframe[src*=funcaptcha]') ||
          /verify (that )?you are (a )?human|are you a robot|ich bin kein roboter|bist du ein mensch|sind sie ein mensch|sicherheits(ü|ue)berpr(ü|ue)fung|just a moment/i.test(body)) return 'captcha';
      const codeIn = H.all(document, 'input').filter(H.vis).some(e =>
        (e.getAttribute('autocomplete') || '').includes('one-time-code') ||
        /otp|verification[-_ ]?code|2fa|totp|sms[-_ ]?code|best(ä|ae)tigungscode|sicherheitscode|einmalcode|einmalpasswort/i.test([e.name, e.id, e.placeholder, e.getAttribute('aria-label')].join(' ')));
      if (codeIn) return 'code';
      if (visible('input[type=password]')) return 'login';
      return null;
    """)
