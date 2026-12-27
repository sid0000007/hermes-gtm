"""Thin wrappers for reading pages: plain HTTP first, Browser Harness when a real
(logged-in, JS-rendered) browser is needed. No LLM is involved here."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from html import unescape
from pathlib import Path

import requests

MARK = "__DACCOTTA_JSON__"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"


class BrowserError(RuntimeError):
    pass


def harness_bin() -> str:
    found = shutil.which("browser-harness") or str(Path.home() / ".local/bin/browser-harness")
    if not Path(found).exists():
        raise BrowserError("browser-harness not found; install it on this machine first")
    return found


# The script runs inside Browser Harness, where helpers (new_tab, wait_for_load, js, ...)
# are pre-imported. It prints one JSON line after MARK.
_PAGE_SCRIPT = r"""
import json
name_session("daccotta-scout")
try:
    new_tab(URL)
    wait_for_load(25)
    wait(4)
    for _ in range(SCROLLS):
        js("window.scrollBy(0, Math.max(800, window.innerHeight))")
        wait(2.5)
    data = js('''(() => {
        const links = [...document.querySelectorAll('a[href]')]
          .map(a => ({href: a.href, text: (a.innerText || '').trim().slice(0, 160)}))
          .filter(l => l.href.startsWith('http'));
        return JSON.stringify({url: location.href, title: document.title,
                               text: (document.body ? document.body.innerText : '').slice(0, MAXCHARS),
                               links: links.slice(0, 600)});
    })()''')
    print(MARK + data)
finally:
    release_tabs()
"""


def browser_page(url: str, scrolls: int = 3, max_chars: int = 60000, timeout: int = 180) -> dict:
    """Open `url` in the local Chrome via Browser Harness and return {url, title, text, links}."""
    script = (
        _PAGE_SCRIPT.replace("URL", json.dumps(url), 1)
        .replace("SCROLLS", str(int(scrolls)))
        .replace("MAXCHARS", str(int(max_chars)))
        .replace("MARK", json.dumps(MARK))
    )
    payload = run_harness(script, timeout=timeout)
    return json.loads(payload) if isinstance(payload, str) else payload


def run_harness(script: str, params: dict | None = None, timeout: int = 180, owner: str = "daccotta"):
    """Run a script inside Browser Harness. `params` is available to it as the dict P, and
    `emit(obj)` returns obj to us. Returns the last emitted object."""
    prelude = (
        "import json as _json\n"
        f"P = _json.loads({json.dumps(json.dumps(params or {}))})\n"
        f"def emit(obj):\n    print({json.dumps(MARK)} + _json.dumps(obj))\n"
    )
    env = {**os.environ, "BH_OWNER": owner}
    try:
        proc = subprocess.run([harness_bin()], input=prelude + script, capture_output=True, text=True,
                              timeout=timeout, env=env)
    except subprocess.TimeoutExpired as e:
        raise BrowserError(f"browser-harness gave no result (timed out after {timeout}s)") from e
    result = None
    for line in proc.stdout.splitlines():
        if line.startswith(MARK):
            result = json.loads(line[len(MARK):])
    if result is None:
        raise BrowserError(f"browser-harness gave no result (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-600:]}")
    return result


def http_text(url: str, timeout: int = 20, max_chars: int = 30000) -> str:
    """Fetch a public page and return readable text. Raises on HTTP errors."""
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=timeout)
    r.raise_for_status()
    return html_to_text(r.text)[:max_chars]


def html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr)>", "\n", html)
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def emails_in(text: str) -> list[str]:
    found = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    bad = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", "example.com", "sentry", "wixpress")
    out = []
    for e in found:
        e = e.strip(".").lower()
        if not any(b in e for b in bad) and e not in out:
            out.append(e)
    return out


def web_search(query: str, max_results: int = 8) -> list[dict]:
    """Free web search via DuckDuckGo's HTML endpoint. Returns [{title, url, snippet}]."""
    r = requests.post("https://html.duckduckgo.com/html/", data={"q": query}, headers={"User-Agent": UA}, timeout=20)
    r.raise_for_status()
    results = []
    for m in re.finditer(r'(?s)<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</', r.text):
        href = unescape(m.group(1))
        uddg = re.search(r"uddg=([^&]+)", href)
        if uddg:
            href = requests.utils.unquote(uddg.group(1))
        results.append({"title": html_to_text(m.group(2)), "url": href, "snippet": html_to_text(m.group(3))})
        if len(results) >= max_results:
            break
    return results
