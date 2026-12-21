"""Spot CAPTCHAs, bot walls and login walls so Timmy stops and hands over.

Timmy never solves or works around a challenge. ``detect`` only looks; the
caller emits ``needs_user`` and the agent loop runs a takeover.

Signals (docs/phase3-contracts.md):
- the ``cf-mitigated: challenge`` response header;
- iframes or scripts from known challenge providers;
- phrases like "verify you are human" on a short, interstitial-looking page;
- a visible password input (``login``).

To keep false alarms down on ordinary pages: a provider *script* alone (many
sites load invisible reCAPTCHA v3 on every page) only counts on a short page,
and phrases only count on a short page or near the top of it.
"""
from __future__ import annotations

from typing import Any

PROVIDERS: list[tuple[str, str]] = [
    ("challenges.cloudflare.com", "captcha"),
    ("hcaptcha.com", "captcha"),
    ("google.com/recaptcha", "captcha"),
    ("gstatic.com/recaptcha", "captcha"),
    ("recaptcha.net", "captcha"),
    ("arkoselabs", "captcha"),
    ("funcaptcha", "captcha"),
    ("geetest", "captcha"),
    ("datadome", "bot_wall"),
    ("captcha-delivery", "bot_wall"),
    ("perimeterx", "bot_wall"),
    ("px-captcha", "captcha"),
    ("px-cdn", "bot_wall"),
]

PHRASES: list[tuple[str, str]] = [
    ("verify you are human", "captcha"),
    ("verify that you are human", "captcha"),
    ("are you a robot", "captcha"),
    ("i'm not a robot", "captcha"),
    ("press and hold", "captcha"),
    ("unusual traffic", "bot_wall"),
    ("checking your browser", "bot_wall"),
    ("checking if the site connection is secure", "bot_wall"),
    ("just a moment...", "bot_wall"),
]

SHORT_PAGE = 2500      # chars of visible text: interstitials are short
TOP_OF_PAGE = 600

# One script for the whole frame: provider srcs, visible text, visible password/secret inputs.
PROBE_JS = r"""() => {
  const vis = (e) => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const frames = [...document.querySelectorAll('iframe[src],frame[src]')].map(e => ({src: e.src, visible: vis(e)}));
  const scripts = [...document.querySelectorAll('script[src]')].map(e => e.src);
  const pw = [...document.querySelectorAll('input[type=password]')].filter(vis).length;
  const body = document.body ? document.body.innerText || '' : '';
  return {frames, scripts, pw, title: document.title || '', text: body.slice(0, 20000)};
}"""


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def classify(*, headers: dict | None = None, frames: list[dict] | None = None,
             scripts: list[str] | None = None, frame_urls: list[str] | None = None,
             text: str = "", title: str = "", password_inputs: int = 0) -> dict | None:
    """Pure decision from collected signals. Returns {kind, evidence} or None."""
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    text_l = (text or "").lower()
    title_l = (title or "").lower()
    short = len(text_l.strip()) < SHORT_PAGE

    if h.get("cf-mitigated", "").strip().lower() == "challenge":
        return {"kind": "bot_wall", "evidence": "response header cf-mitigated: challenge"}

    for f in frames or []:
        src = str(f.get("src", "")).lower()
        for pat, kind in PROVIDERS:
            if pat in src and f.get("visible", True):
                return {"kind": kind, "evidence": f"challenge iframe from {pat}"}
    for u in frame_urls or []:
        ul = u.lower()
        for pat, kind in PROVIDERS:
            if pat in ul and short:
                return {"kind": kind, "evidence": f"challenge frame from {pat}"}

    for phrase, kind in PHRASES:
        if phrase in title_l or (phrase in text_l and (short or phrase in text_l[:TOP_OF_PAGE])):
            return {"kind": kind, "evidence": f'page says "{phrase}"'}

    if short:
        for s in scripts or []:
            sl = s.lower()
            for pat, kind in PROVIDERS:
                if pat in sl:
                    return {"kind": kind, "evidence": f"challenge script from {pat} on a short page"}

    if password_inputs:
        return {"kind": "login", "evidence": "the page has a password field"}
    return None


async def detect(page: Any, response: Any = None) -> dict | None:
    """Look at a Playwright page (and the response that loaded it, if any)."""
    headers: dict = {}
    if response is not None:
        try:
            headers = await response.all_headers()
        except Exception:
            try:
                headers = dict(response.headers)
            except Exception:
                headers = {}
    info: dict = {"frames": [], "scripts": [], "pw": 0, "title": "", "text": ""}
    try:
        info = await page.main_frame.evaluate(PROBE_JS)
    except Exception:
        pass
    pw = int(info.get("pw") or 0)
    frame_urls: list[str] = []
    for fr in page.frames[1:]:
        frame_urls.append(fr.url or "")
        if not pw:
            try:
                sub = await fr.evaluate("() => [...document.querySelectorAll('input[type=password]')]"
                                        ".filter(e => e.getBoundingClientRect().width > 2).length")
                pw += int(sub or 0)
            except Exception:
                pass
    return classify(headers=headers, frames=info.get("frames"), scripts=info.get("scripts"),
                    frame_urls=frame_urls, text=info.get("text") or "", title=info.get("title") or "",
                    password_inputs=pw)


__all__ = ["detect", "classify", "PROVIDERS", "PHRASES"]
