"""Readable main text of a page (trafilatura), chunked for the model.

The HTML handed to trafilatura is a copy of the *rendered* DOM with invisible
parts left out (display:none, visibility:hidden, opacity≈0, tiny fonts,
<script>/<style>/<template>/<noscript>, comments). That way text the user
can't see — a favourite place for prompt injections — is not read out as if it
were the article. It is still untrusted either way.
"""
from __future__ import annotations

import warnings
from typing import Any

from .snapshot import chunk_text

# Clone the live DOM, skipping nodes the user can't see. Never mutates the page.
VISIBLE_HTML_JS = r"""() => {
  const SKIP = new Set(['SCRIPT','STYLE','TEMPLATE','NOSCRIPT','SVG','CANVAS','IFRAME','OBJECT','EMBED','LINK','META']);
  const hidden = (el) => {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.visibility === 'collapse') return true;
    if (parseFloat(s.opacity) < 0.05) return true;
    if (parseFloat(s.fontSize) < 4 && (el.innerText || '').trim()) return true;
    if (el.hidden) return true;
    return false;
  };
  const copy = (n) => {
    if (n.nodeType === Node.TEXT_NODE) return document.createTextNode(n.textContent);
    if (n.nodeType !== Node.ELEMENT_NODE) return null;           // comments, PIs
    if (SKIP.has(n.tagName)) return null;
    if (n !== document.body && hidden(n)) return null;
    const c = document.createElement(n.tagName.toLowerCase() === 'body' ? 'body' : n.tagName);
    for (const a of ['href','alt','title','lang']) if (n.hasAttribute && n.hasAttribute(a)) c.setAttribute(a, n.getAttribute(a));
    for (const ch of n.childNodes) { const k = copy(ch); if (k) c.appendChild(k); }
    return c;
  };
  const body = document.body ? copy(document.body) : null;
  const title = document.title ? `<title>${document.title.replace(/</g,'&lt;')}</title>` : '';
  const lang = document.documentElement.getAttribute('lang') || '';
  return `<html lang="${lang}"><head>${title}</head>${body ? body.outerHTML : '<body></body>'}</html>`;
}"""


def main_text(html: str, url: str | None = None) -> str | None:
    """trafilatura's main content as Markdown-ish text, or None if it finds nothing."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import trafilatura  # heavy import: only when reading
    try:
        out = trafilatura.extract(html, url=url, include_comments=False, include_tables=True,
                                  include_links=False, include_images=False, favor_recall=True,
                                  output_format="markdown", deduplicate=True)
    except Exception:
        out = None
    if out and out.strip():
        return out.strip()
    return None


async def page_main_text(page: Any) -> tuple[str, str]:
    """(text, method) for the page: trafilatura on the visible DOM, else the body's innerText."""
    import asyncio

    html = ""
    try:
        html = await page.evaluate(VISIBLE_HTML_JS)
    except Exception:
        html = ""
    if html:
        text = await asyncio.to_thread(main_text, html, page.url)
        if text and len(text) >= 80:
            return text, "readability"
    try:
        body = await page.locator("body").inner_text(timeout=5000)
    except Exception:
        body = ""
    return body.strip(), "inner_text"


def chunks(text: str, max_chars: int) -> list[str]:
    return chunk_text(text, max_chars)


__all__ = ["main_text", "page_main_text", "chunks", "VISIBLE_HTML_JS"]
