"""Gmail through the browser: Browser Harness drives the Gmail tab in the logged-in Chrome.
No Gmail API, no Google Cloud project, no OAuth.

Every operation first checks Chrome is signed in to SENDER_EMAIL and refuses otherwise.
Gmail's page structure changes now and then; the selectors used are kept in one place
(_PRELUDE) so a fix is one edit.
"""
from __future__ import annotations

import re
from urllib.parse import quote

from .browser import BrowserError, run_harness
from .config import env

# Runs inside Browser Harness (helpers pre-imported). P = params, emit() = return value.
_PRELUDE = r"""
import re, time
from urllib.parse import quote
BASE = "https://mail.google.com/mail/u/%s/" % P.get("account_index", 0)
ROWS = "div[role=main] tr.zA"          # conversation rows in a list / search view
BODIES = "div[role=main] div.a3s"      # message bodies in an open conversation

def fail(code, detail=""):
    emit({"ok": False, "error": code, "detail": detail})
    release_tabs()
    raise SystemExit(0)

def body_text():
    return js("document.body ? document.body.innerText : ''") or ""

def wait_until(check, timeout=20, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        wait(step)
    return False

def check_account():
    if "accounts.google.com" in (page_info().get("url") or ""):
        fail("not_logged_in", "Chrome is not signed in to Gmail")
    me = P["me"].lower()
    ok = wait_until(lambda: me in (js("document.title") or "").lower() or me in (js("document.documentElement.innerHTML.slice(0, 400000)") or "").lower(), 25)
    if not ok:
        fail("wrong_account", "the Gmail tab is not signed in as " + me)

def ax_nodes(role, name_re):
    out = []
    for n in cdp("Accessibility.getFullAXTree")["nodes"]:
        if n.get("ignored") or not n.get("backendDOMNodeId"):
            continue
        if (n.get("role") or {}).get("value") == role and re.search(name_re, (n.get("name") or {}).get("value") or ""):
            out.append(n)
    return out

def click_node(n):
    cdp("DOM.scrollIntoViewIfNeeded", backendNodeId=n["backendDOMNodeId"])
    q = cdp("DOM.getBoxModel", backendNodeId=n["backendDOMNodeId"])["model"]["content"]
    click_at_xy(sum(q[0::2]) / 4, sum(q[1::2]) / 4)

def click_selector(sel):
    r = js("(() => { const e = document.querySelector(%s); if (!e) return null; e.scrollIntoView({block:'center'}); const b = e.getBoundingClientRect(); return [b.x + Math.min(b.width/2, 300), b.y + b.height/2]; })()" % _json.dumps(sel))
    if not r:
        return False
    click_at_xy(r[0], r[1])
    return True

def search(q):
    goto_url(BASE + "#search/" + quote(q, safe=""))
    wait(2)
    wait_until(lambda: js("document.querySelectorAll(%s).length" % _json.dumps(ROWS)) or "No messages matched" in body_text(), 20)
    wait(1)
    return js("[...document.querySelectorAll(%s)].map(r => r.innerText.replace(/\\s+/g, ' ').trim())" % _json.dumps(ROWS)) or []

def click_send():
    sends = ax_nodes("button", r"^Send\b")
    if not sends:
        fail("no_send_button")
    click_node(sends[-1])
    if not wait_until(lambda: "Message sent" in body_text() or "Sending" in body_text(), 20):
        fail("send_unconfirmed", "no 'Message sent' notice")
    wait_until(lambda: "Message sent" in body_text(), 15)
"""

_HTML_HELPERS = r"""
def insert_html(html, expect, want_img):
    boxes = ax_nodes("textbox", r"Message Body")
    if not boxes:
        fail("body_box_not_found")
    click_node(boxes[-1])
    wait(0.6)
    js("(() => { const el = document.activeElement; if (!el || !el.isContentEditable) return false; "
       "return document.execCommand('insertHTML', false, %s); })()" % _json.dumps(html))
    got = lambda: (js("document.activeElement && document.activeElement.isContentEditable ? document.activeElement.innerText : ''") or "")
    if not wait_until(lambda: expect.lower() in got().lower(), 6):
        fail("body_not_inserted", "the message didn't land in the compose box")
    if want_img and not js("!!(document.activeElement && document.activeElement.querySelector('img'))"):
        fail("logo_not_inserted")

def sent_thread_id(q):
    rows = search(q)
    tid = js("(() => { const r = document.querySelector(%s); if (!r) return null; "
             "const e = r.querySelector('[data-legacy-thread-id]'); return e ? e.getAttribute('data-legacy-thread-id') : null; })()" % _json.dumps(ROWS))
    return rows, tid
"""

_SEND_HTML = r"""
name_session("daccotta-mail")
try:
    new_tab(BASE + "?view=cm&fs=1&tf=1&to=" + quote(P["to"]) + "&su=" + quote(P["subject"]))
    wait_for_load(30)
    check_account()
    if not wait_until(lambda: ax_nodes("button", r"^Send\b"), 25):
        fail("compose_not_ready")
    wait(1.5)
    insert_html(P["html"], P["expect"], P["want_img"])
    wait(1.2)
    click_send()
    wait(4)
    rows, tid = sent_thread_id('in:sent to:%s newer_than:1d' % P["to"])
    found = any(P["subject"][:40].lower() in r.lower() for r in rows[:5])
    emit({"ok": True, "verified_in_sent": found, "thread_id": tid})
finally:
    release_tabs()
"""

_REPLY_HTML = r"""
name_session("daccotta-mail")
try:
    new_tab(BASE + "#inbox")
    wait_for_load(30)
    check_account()
    q = ('from:%s OR to:%s subject:"%s"' % (P["to"], P["to"], P["subject"].replace('"', '')))
    rows = search(q)
    if not rows:
        fail("thread_not_found", "no thread with %s and that subject" % P["to"])
    click_selector(ROWS)
    if not wait_until(lambda: ax_nodes("button", r"^Reply$"), 20):
        fail("no_reply_button")
    click_node(ax_nodes("button", r"^Reply$")[-1])
    if not wait_until(lambda: ax_nodes("textbox", r"Message Body"), 15):
        fail("reply_box_not_found")
    insert_html(P["html"], P["expect"], P["want_img"])
    wait(1.2)
    click_send()
    emit({"ok": True, "verified_in_sent": True, "thread_id": None})
finally:
    release_tabs()
"""

_SEND_NEW = r"""
name_session("daccotta-mail")
try:
    url = BASE + "?view=cm&fs=1&tf=1&to=" + quote(P["to"]) + "&su=" + quote(P["subject"]) + "&body=" + quote(P["body"])
    new_tab(url)
    wait_for_load(30)
    check_account()
    if not wait_until(lambda: ax_nodes("button", r"^Send\b"), 25):
        fail("compose_not_ready")
    wait(1.5)
    click_send()
    wait(3)
    rows = search('in:sent to:%s newer_than:1d' % P["to"])
    found = any(P["subject"][:40].lower() in r.lower() for r in rows[:5])
    emit({"ok": True, "verified_in_sent": found})
finally:
    release_tabs()
"""

_REPLY = r"""
name_session("daccotta-mail")
try:
    new_tab(BASE + "#inbox")
    wait_for_load(30)
    check_account()
    rows = search('in:sent to:%s subject:"%s"' % (P["to"], P["subject"].replace('"', '')))
    if not rows:
        fail("thread_not_found", "no sent email to %s with that subject" % P["to"])
    click_selector(ROWS)
    if not wait_until(lambda: ax_nodes("button", r"^Reply$"), 20):
        fail("no_reply_button")
    click_node(ax_nodes("button", r"^Reply$")[-1])
    if not wait_until(lambda: ax_nodes("textbox", r"Message Body"), 15):
        fail("reply_box_not_found")
    click_node(ax_nodes("textbox", r"Message Body")[-1])
    wait(0.5)
    type_text(P["body"])
    wait(1)
    click_send()
    emit({"ok": True})
finally:
    release_tabs()
"""

_CHECK = r"""
name_session("daccotta-mail")
out = {}
try:
    new_tab(BASE + "#inbox")
    wait_for_load(30)
    check_account()
    for item in P["items"]:
        email, after = item["email"], int(item["after"])
        res = {"reply": None, "bounced": False}
        if item.get("check_bounce"):
            res["bounced"] = bool(search('from:mailer-daemon after:%d "%s"' % (after, email)))
        rows = search("from:%s after:%d" % (email, after))
        if rows:
            click_selector(ROWS)
            wait_until(lambda: js("document.querySelectorAll(%s).length" % _json.dumps(BODIES)), 15)
            bodies = js("[...document.querySelectorAll(%s)].map(e => e.innerText)" % _json.dumps(BODIES)) or []
            res["reply"] = {"snippet": rows[0][:300], "text": (bodies[-1] if bodies else rows[0])[:6000]}
        out[email] = res
    emit({"ok": True, "results": out})
finally:
    release_tabs()
"""


_FIND = r"""
name_session("daccotta-mail")
try:
    new_tab(BASE + "#inbox")
    wait_for_load(30)
    check_account()
    rows = search(P["query"])
    ids = js("[...document.querySelectorAll(%s)].map(r => { const e = r.querySelector('[data-legacy-thread-id]'); "
             "return e ? e.getAttribute('data-legacy-thread-id') : null; })" % _json.dumps(ROWS)) or []
    PRINT_JS = ("(async () => { const ik = (window.GLOBALS || [])[9] || ''; "
                "const r = await fetch(location.pathname + '?ik=' + ik + '&view=pt&search=all&permthid=thread-f:' + BigInt('0x' + '%s').toString(), {credentials: 'include'}); "
                "if (!r.ok) return ''; const d = new DOMParser().parseFromString(await r.text(), 'text/html'); "
                "return (d.body ? d.body.innerText : '').slice(0, 8000); })()")
    found = []
    for i, tid in enumerate(ids[:P["limit"]]):
        text = ""
        if tid:
            wait(1.5)
            text = js(PRINT_JS % tid) or ""
        found.append({"thread_id": tid, "snippet": (rows[i] if i < len(rows) else "")[:300], "text": text})
    emit({"ok": True, "found": found})
finally:
    release_tabs()
"""


class MailError(RuntimeError):
    pass


class BrowserGmail:
    def __init__(self):
        self.me = (env("SENDER_EMAIL") or "").strip().lower()
        if not self.me:
            raise MailError("SENDER_EMAIL is not set in .env")
        self.account_index = int(env("GMAIL_ACCOUNT_INDEX", "0") or 0)

    def _run(self, script: str, params: dict, timeout: int) -> dict:
        params = {**params, "me": self.me, "account_index": self.account_index}
        try:
            res = run_harness(_PRELUDE + script, params, timeout=timeout, owner="daccotta-mail")
        except BrowserError as e:
            raise MailError(str(e)) from e
        if not res.get("ok"):
            raise MailError(f"{res.get('error')}: {res.get('detail', '')}")
        return res

    def send_new(self, to: str, subject: str, body: str) -> dict:
        return self._run(_SEND_NEW, {"to": to, "subject": subject, "body": body}, timeout=180)

    def reply(self, to: str, subject: str, body: str) -> dict:
        return self._run(_REPLY, {"to": to, "subject": subject, "body": body}, timeout=180)

    def send_html(self, to: str, subject: str, html: str, expect: str, want_img: bool = True) -> dict:
        """New email with an HTML body (message + signature with logo). `expect` = opening words,
        used to confirm the body landed before Send is clicked."""
        return self._run(_HTML_HELPERS + _SEND_HTML, {"to": to, "subject": subject, "html": html,
                                                      "expect": expect, "want_img": want_img}, timeout=240)

    def reply_html(self, to: str, subject: str, html: str, expect: str, want_img: bool = True) -> dict:
        return self._run(_HTML_HELPERS + _REPLY_HTML, {"to": to, "subject": subject, "html": html,
                                                       "expect": expect, "want_img": want_img}, timeout=240)

    def find(self, query: str, limit: int = 10) -> list[dict]:
        """Read-only: threads matching a Gmail search -> [{thread_id, snippet, text}]."""
        return self._run(_FIND, {"query": query, "limit": int(limit)}, timeout=90 + 10 * int(limit))["found"]

    def check(self, items: list[dict]) -> dict[str, dict]:
        """items: [{email, after (epoch seconds), check_bounce}] -> {email: {reply, bounced}}"""
        if not items:
            return {}
        return self._run(_CHECK, {"items": items}, timeout=60 + 40 * len(items))["results"]


def strip_quoted(text: str) -> str:
    """Drop the quoted earlier email from a reply."""
    cut = re.split(r"\n\s*On .{0,200}wrote:\s*\n|\n-{2,}\s*Original Message|\n>", text, maxsplit=1)
    return cut[0].strip()


__all__ = ["BrowserGmail", "MailError", "strip_quoted", "quote"]
